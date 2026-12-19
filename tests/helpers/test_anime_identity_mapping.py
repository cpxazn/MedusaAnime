# coding=utf-8
"""Regression tests for AniDB XML mapping, ID validation and cache lifetimes."""
from decimal import Decimal
from types import SimpleNamespace

from dogpile.cache.api import NO_VALUE

from medusa import app
from medusa import cache as medusa_cache
from medusa.clients.anime import AnimeSeries
from medusa.helpers import anime_matcher
from medusa.helpers.anime_matcher import mapped_tvdb_id, match_anime_to_show, positive_id
from medusa.indexers.config import INDEXER_TVDBV2
from medusa.show.recommendations import anidb as anidb_recommendations
from medusa.show.recommendations import recommended as recommendations
from medusa.show.recommendations import trakt as trakt_recommendations
from medusa.show.recommendations.recommended import (
    cached_aid_to_tvdb,
    cached_tvdb_to_aid,
    create_key,
)
from medusa.tv.series import SeriesIdentifier

import pytest

from simpleanidb import Anidb

ANIME_LIST_XML = """<?xml version='1.0' encoding='UTF-8'?>
<anime-list>
  <anime anidbid='100' tvdbid='222' defaulttvdbseason='1'/>
  <anime anidbid='200' tvdbid='333'><title>Nested mapping</title></anime>
  <anime anidbid='300' tvdbid='unknown'/>
  <anime anidbid='400'/>
</anime-list>
"""

ANIME_LIST_WITHOUT_100 = """<?xml version='1.0' encoding='UTF-8'?>
<anime-list>
  <anime anidbid='101' tvdbid='333'/>
</anime-list>
"""

ANIME_TITLES_XML = """<?xml version='1.0' encoding='UTF-8'?>
<animetitles>
  <anime aid='5'><title xml:lang='en' type='main'>Main Break title</title></anime>
  <anime><title xml:lang='en' type='main'>Main Break orphan</title></anime>
  <anime aid='not-a-number'><title xml:lang='en' type='main'>Main Break sentinel</title></anime>
  <anime aid='6'><title xml:lang='en' type='main'>Main Break nested</title></anime>
</animetitles>
"""

MALFORMED_IDS = [
    True,
    False,
    1.5,
    100.0,
    float('inf'),
    float('-inf'),
    float('nan'),
    '1_000',
    '١٠٠',
    ' 100',
    '100 ',
    '+100',
    '-1',
    '0',
    0,
    -1,
    'unknown',
    '12abc',
    '100\n',
    '1000000000',
    10 ** 9,
    None,
    '',
    Decimal('100'),
]


def _anidb(tmp_path, filename, payload, **kwargs):
    """Build an Anidb instance backed only by a local XML file (no network)."""
    (tmp_path / filename).write_text(payload, encoding='utf-8')
    return Anidb(cache_dir=str(tmp_path), auto_download=False, **kwargs)


def _anime(**fields):
    return AnimeSeries(anime_id=1, source='myanimelist', **fields)


class _CatalogueAnidb(Anidb):
    """Real XML parser with call counters; no upstream API is stubbed."""

    def __init__(self, *args, **kwargs):
        super(_CatalogueAnidb, self).__init__(*args, **kwargs)
        self.aid_calls = []
        self.tvdb_calls = []

    def aid_to_tvdb_id(self, aid):
        self.aid_calls.append(aid)
        return super(_CatalogueAnidb, self).aid_to_tvdb_id(aid)

    def tvdb_id_to_aid(self, tvdbid):
        self.tvdb_calls.append(tvdbid)
        return super(_CatalogueAnidb, self).tvdb_id_to_aid(tvdbid)


class _FakeCatalogue(object):
    """Stub the upstream catalogue object, never the decorated cache function."""

    def __init__(self, aid_to_tvdb=None, tvdb_to_aid=None):
        self.aid_to_tvdb = aid_to_tvdb if aid_to_tvdb is not None else (lambda aid: None)
        self.tvdb_to_aid = tvdb_to_aid if tvdb_to_aid is not None else (lambda tvdbid: [])
        self.aid_calls = []
        self.tvdb_calls = []

    def aid_to_tvdb_id(self, aid):
        self.aid_calls.append(aid)
        return self.aid_to_tvdb(aid)

    def tvdb_id_to_aid(self, tvdbid):
        self.tvdb_calls.append(tvdbid)
        return self.tvdb_to_aid(tvdbid)


@pytest.fixture
def recommendation_cache(monkeypatch):
    """Configure the real region object captured by the decorators."""
    region = medusa_cache.recommended_series_cache
    monkeypatch.setattr(region, '__dict__', region.__dict__.copy())
    region.configure('dogpile.cache.memory', replace_existing_backend=True)
    return region


def _owned(tvdb_id, title='Owned Show'):
    return SimpleNamespace(indexer=INDEXER_TVDBV2, indexerid=tvdb_id, series_id=tvdb_id,
                           title=title, name=title, start_year=None, is_anime=True,
                           identifier=SeriesIdentifier(INDEXER_TVDBV2, tvdb_id))


# --- XML parsing --------------------------------------------------------------

def test_childless_anime_mapping_is_not_discarded(tmp_path):
    """A childless <anime> element still carries a valid tvdbid attribute."""
    anidb = _anidb(tmp_path, 'anime-list.xml', ANIME_LIST_XML)
    assert anidb.aid_to_tvdb_id(100) == '222'


def test_nested_anime_mapping_still_works(tmp_path):
    anidb = _anidb(tmp_path, 'anime-list.xml', ANIME_LIST_XML)
    assert anidb.aid_to_tvdb_id(200) == '333'


def test_absent_anime_mapping_returns_none(tmp_path):
    anidb = _anidb(tmp_path, 'anime-list.xml', ANIME_LIST_XML)
    assert anidb.aid_to_tvdb_id(999) is None
    assert anidb.aid_to_tvdb_id(400) is None


def test_unknown_sentinel_passes_through_library_verbatim(tmp_path):
    """The library mirrors the catalogue; sentinel validation happens at the app edge."""
    anidb = _anidb(tmp_path, 'anime-list.xml', ANIME_LIST_XML)
    assert anidb.aid_to_tvdb_id(300) == 'unknown'


def test_search_skips_orphan_and_sentinel_aids(tmp_path):
    """Anime entries without a numeric aid are skipped instead of crashing int()."""
    anidb = _anidb(tmp_path, 'anime-titles.xml.gz', ANIME_TITLES_XML)
    results = anidb.search(term='Main Break')
    assert sorted(anime.aid for anime in results) == [5, 6]


@pytest.mark.parametrize('malformed', [True, 1.5, '1_000', '١٠٠', '1000000000',
                                       "100' or @anidbid='100"])
def test_library_lookups_reject_malformed_ids(tmp_path, malformed):
    anidb = _anidb(tmp_path, 'anime-list.xml', ANIME_LIST_XML)
    (tmp_path / 'anime-titles.xml.gz').write_text(ANIME_TITLES_XML, encoding='utf-8')
    assert anidb.aid_to_tvdb_id(malformed) is None
    assert anidb.tvdb_id_to_aid(malformed) == []
    assert anidb.search(aid=malformed) == []


# --- ID validation at input and mapping output --------------------------------

@pytest.mark.parametrize('malformed', MALFORMED_IDS)
def test_malformed_ids_never_alias_or_raise(malformed):
    assert positive_id(malformed) is None
    assert mapped_tvdb_id(_anime(tvdb_id=malformed)) is None


@pytest.mark.parametrize('malformed', MALFORMED_IDS)
def test_malformed_anidb_ids_never_reach_lookup(recommendation_cache, monkeypatch, malformed):
    catalogue = _FakeCatalogue(aid_to_tvdb=lambda aid: 222)
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    assert mapped_tvdb_id(_anime(anidb_id=malformed)) is None
    assert catalogue.aid_calls == []


@pytest.mark.parametrize('malformed', MALFORMED_IDS)
def test_malformed_cache_inputs_never_touch_cache_or_upstream(recommendation_cache, monkeypatch,
                                                              malformed):
    catalogue = _FakeCatalogue(aid_to_tvdb=lambda aid: 222,
                               tvdb_to_aid=lambda tvdbid: ['100'])
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    assert cached_aid_to_tvdb(malformed) is None
    assert cached_tvdb_to_aid(malformed) == []
    assert catalogue.aid_calls == []
    assert catalogue.tvdb_calls == []


@pytest.mark.parametrize('malformed', MALFORMED_IDS)
def test_malformed_mapping_output_is_not_cached_or_aliased(recommendation_cache, monkeypatch,
                                                           malformed):
    catalogue = _FakeCatalogue(aid_to_tvdb=lambda aid: malformed)
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)

    assert cached_aid_to_tvdb(100) is None
    assert mapped_tvdb_id(_anime(anidb_id=100)) is None
    # Invalid output is not cached, so the next lookup reaches the catalogue again.
    assert cached_aid_to_tvdb(100) is None
    assert catalogue.aid_calls == [100, 100, 100]
    assert recommendation_cache.get(create_key('anidb_to_tvdb', None)(100)) is NO_VALUE
    assert recommendation_cache.get(create_key('anidb_to_tvdb_v2', None)(100)) is NO_VALUE


@pytest.mark.parametrize('malformed', MALFORMED_IDS)
def test_malformed_reverse_mapping_output_is_not_cached_or_aliased(recommendation_cache, monkeypatch,
                                                                   malformed):
    catalogue = _FakeCatalogue(tvdb_to_aid=lambda tvdbid: [malformed])
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)

    assert cached_tvdb_to_aid(222) == []
    assert cached_tvdb_to_aid(222) == []
    assert catalogue.tvdb_calls == [222, 222]
    assert recommendation_cache.get(create_key('tvdb_to_anidb', None)(222)) is NO_VALUE
    assert recommendation_cache.get(create_key('tvdb_to_anidb_v2', None)(222)) is NO_VALUE


def test_sentinel_tvdb_id_falls_back_to_anidb_mapping(monkeypatch):
    monkeypatch.setattr(anime_matcher, 'cached_aid_to_tvdb', lambda aid: 222)
    assert mapped_tvdb_id(_anime(tvdb_id='unknown', anidb_id=100)) == 222


def test_valid_anidb_mapping_is_returned_as_int(monkeypatch):
    monkeypatch.setattr(anime_matcher, 'cached_aid_to_tvdb', lambda aid: '222')
    assert mapped_tvdb_id(_anime(anidb_id=100)) == 222


def test_valid_ids_are_cached_and_avoid_upstream_work(recommendation_cache, monkeypatch):
    catalogue = _FakeCatalogue(aid_to_tvdb=lambda aid: '222',
                               tvdb_to_aid=lambda tvdbid: ['100'])
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)

    assert cached_aid_to_tvdb('100') == 222
    assert cached_aid_to_tvdb(100) == 222
    assert catalogue.aid_calls == [100]
    assert cached_tvdb_to_aid('222') == [100]
    assert cached_tvdb_to_aid(222) == [100]
    assert catalogue.tvdb_calls == [222]


# --- Real decorator cache invalidation and local XML lifetimes ----------------

def test_first_lookup_after_legacy_cached_none_resolves_without_title_fallback(
        recommendation_cache, tmp_path, monkeypatch):
    """A legacy cached None must not force a second request or title fallback."""
    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=False)
    (tmp_path / 'anime-list.xml').write_text(ANIME_LIST_XML, encoding='utf-8')
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    region = recommendation_cache

    legacy_miss_key = create_key('anidb_to_tvdb', None)(100)
    neighbour_key = create_key('anidb_to_tvdb', None)(101)
    unrelated_key = create_key('tvdb_to_anidb', None)(222)
    region.set(legacy_miss_key, None)
    region.set(neighbour_key, 333)
    region.set(unrelated_key, ['100'])

    owned = _owned(222)
    monkeypatch.setattr(app, 'showList', [owned])
    anime = _anime(title_english='Different Title', anidb_id=100)

    assert match_anime_to_show(anime) is owned
    assert catalogue.aid_calls == [100]
    assert mapped_tvdb_id(anime) == 222
    assert catalogue.aid_calls == [100]
    assert region.get(neighbour_key) == 333
    assert region.get(unrelated_key) == ['100']


def test_first_lookup_after_legacy_reverse_and_derived_misses_resolves(
        recommendation_cache, tmp_path, monkeypatch):
    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=False)
    (tmp_path / 'anime-list.xml').write_text(ANIME_LIST_XML, encoding='utf-8')
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    monkeypatch.setattr(recommendations, 'show_in_library', lambda *args, **kwargs: None)
    region = recommendation_cache

    legacy_miss_key = create_key('tvdb_to_anidb', None)(222)
    neighbour_key = create_key('tvdb_to_anidb', None)(333)
    series = SimpleNamespace(aid=100, title='Childless Show', rating_permanent='80',
                             count_permanent='10', picture=SimpleNamespace(url=''))
    legacy_derived_key = anidb_recommendations.create_key_from_anidb_series(
        'anidb', None)(None, series)
    derived_neighbour_key = anidb_recommendations.create_key_from_anidb_series(
        'anidb', None)(None, SimpleNamespace(aid=101))
    region.set(legacy_miss_key, [])
    region.set(neighbour_key, ['100'])
    region.set(legacy_derived_key, None)
    region.set(derived_neighbour_key, 'neighbour')

    popular = anidb_recommendations.AnidbPopular()
    show = popular._create_recommended_show(series=series)
    assert show is not None
    assert positive_id(show.ids['tvdb_id']) == 222
    assert catalogue.aid_calls == [100]
    again = popular._create_recommended_show(series=series)
    assert again.ids['tvdb_id'] == show.ids['tvdb_id']
    assert catalogue.aid_calls == [100]
    assert region.get(neighbour_key) == ['100']
    assert region.get(derived_neighbour_key) == 'neighbour'

    assert cached_tvdb_to_aid(222) == [100]
    assert catalogue.tvdb_calls == [222]


def test_local_xml_replacement_after_miss_resolves_on_same_singleton(
        recommendation_cache, tmp_path, monkeypatch):
    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=False)
    list_path = tmp_path / 'anime-list.xml'
    list_path.write_text(ANIME_LIST_WITHOUT_100, encoding='utf-8')
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    reads = []
    original_read = catalogue._read_file

    def counting_read(file_path):
        reads.append(file_path)
        return original_read(file_path)

    monkeypatch.setattr(catalogue, '_read_file', counting_read)

    assert mapped_tvdb_id(_anime(anidb_id=100)) is None
    assert catalogue.aid_calls == [100]
    assert len(reads) == 1

    # Repeating a miss on unchanged XML reuses the parsed tree.
    assert mapped_tvdb_id(_anime(anidb_id=100)) is None
    assert catalogue.aid_calls == [100, 100]
    assert len(reads) == 1

    # Replace the local catalogue; the same singleton must notice and re-read it.
    list_path.write_text("<anime-list><anime anidbid='100' tvdbid='222'/></anime-list>",
                         encoding='utf-8')
    assert mapped_tvdb_id(_anime(anidb_id=100)) == 222
    assert catalogue.aid_calls == [100, 100, 100]
    assert len(reads) == 2

    # The valid result cache hit avoids further upstream/parser work.
    assert mapped_tvdb_id(_anime(anidb_id=100)) == 222
    assert catalogue.aid_calls == [100, 100, 100]
    assert len(reads) == 2

    # A new singleton has its own parsed XML lifetime; the result cache is separate.
    list_path.write_text("<anime-list><anime anidbid='100' tvdbid='333'/></anime-list>",
                         encoding='utf-8')
    fresh = Anidb(cache_dir=str(tmp_path), auto_download=False)
    assert fresh.aid_to_tvdb_id(100) == '333'
    assert mapped_tvdb_id(_anime(anidb_id=100)) == 222


def test_local_xml_replacement_with_auto_download_does_not_fetch(
        recommendation_cache, tmp_path, monkeypatch):
    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=True)
    list_path = tmp_path / 'anime-list.xml'
    list_path.write_text(ANIME_LIST_WITHOUT_100, encoding='utf-8')
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    monkeypatch.setattr(catalogue, 'download_anime_list',
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('download')))
    # Initial load also uses the local file because it is fresh; bypass the guard fail for it.
    monkeypatch.setattr(catalogue, 'auto_download', False)
    assert catalogue.aid_to_tvdb_id(100) is None
    list_path.write_text("<anime-list><anime anidbid='100' tvdbid='222'/></anime-list>",
                         encoding='utf-8')
    monkeypatch.setattr(catalogue, 'auto_download', True)
    assert catalogue.aid_to_tvdb_id(100) == '222'


def test_derived_miss_is_not_cached_and_resolves_after_local_replacement(
        recommendation_cache, tmp_path, monkeypatch):
    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=False)
    list_path = tmp_path / 'anime-list.xml'
    list_path.write_text(ANIME_LIST_WITHOUT_100, encoding='utf-8')
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    monkeypatch.setattr(recommendations, 'show_in_library', lambda *args, **kwargs: None)
    series = SimpleNamespace(aid=100, title='Childless Show', rating_permanent='80',
                             count_permanent='10', picture=SimpleNamespace(url=''))
    popular = anidb_recommendations.AnidbPopular()

    assert popular._create_recommended_show(series=series) is None
    assert recommendation_cache.get(anidb_recommendations.create_key_from_anidb_series(
        'anidb_v2', None)(None, series)) is NO_VALUE
    assert recommendation_cache.get(anidb_recommendations.create_key_from_anidb_series(
        'anidb', None)(None, series)) is NO_VALUE

    list_path.write_text("<anime-list><anime anidbid='100' tvdbid='222'/></anime-list>",
                         encoding='utf-8')
    show = popular._create_recommended_show(series=series)
    assert show is not None
    assert positive_id(show.ids['tvdb_id']) == 222
    assert catalogue.aid_calls == [100, 100]
    assert popular._create_recommended_show(series=series).ids['tvdb_id'] == show.ids['tvdb_id']
    assert catalogue.aid_calls == [100, 100]


def test_stale_invalid_entries_in_versioned_namespaces_are_replaced(
        recommendation_cache, tmp_path, monkeypatch):
    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=False)
    (tmp_path / 'anime-list.xml').write_text(ANIME_LIST_XML, encoding='utf-8')
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    monkeypatch.setattr(recommendations, 'show_in_library', lambda *args, **kwargs: None)
    region = recommendation_cache

    region.set(create_key(recommendations.ANIDB_TO_TVDB_NAMESPACE, None)(100), None)
    region.set(create_key(recommendations.TVDB_TO_ANIDB_NAMESPACE, None)(222), [])
    series = SimpleNamespace(aid=100, title='Childless Show', rating_permanent='80',
                             count_permanent='10', picture=SimpleNamespace(url=''))
    derived_key = anidb_recommendations.create_key_from_anidb_series(
        anidb_recommendations.ANIDB_RECOMMENDED_NAMESPACE, None)(None, series)
    region.set(derived_key, None)

    assert mapped_tvdb_id(_anime(anidb_id=100)) == 222
    assert catalogue.aid_calls == [100]
    assert cached_tvdb_to_aid(222) == [100]
    assert catalogue.tvdb_calls == [222]
    popular = anidb_recommendations.AnidbPopular()
    show = popular._create_recommended_show(series=series)
    assert show is not None
    assert positive_id(show.ids['tvdb_id']) == 222
    assert catalogue.aid_calls == [100]


def test_conflicting_anidb_id_skips_lookup_and_cache_mutation(recommendation_cache, monkeypatch):
    catalogue = _FakeCatalogue(aid_to_tvdb=lambda aid: 222)
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    region = recommendation_cache
    legacy_miss_key = create_key('anidb_to_tvdb', None)(100)
    region.set(legacy_miss_key, None)
    anime = _anime(anidb_id=100)
    anime.external_id_conflicts = ('anidb_id',)

    assert mapped_tvdb_id(anime) is None
    assert catalogue.aid_calls == []
    assert region.get(legacy_miss_key) is None


# --- Trakt derived recommendation classification ------------------------------

def _trakt_show(language='jp', country='US', trakt_id=42, tvdb_id=222):
    return SimpleNamespace(
        trakt=trakt_id,
        tvdb=tvdb_id,
        title='Japanese Show',
        ratings={'rating': '80', 'votes': '10'},
        ids={'ids': {'slug': 'japanese-show', 'tvdb': tvdb_id}},
        genres=['Action'],
        overview='Overview',
        country=country,
        language=language,
    )


def _trakt_provider(monkeypatch, tmp_path, poster_lookups):
    provider = trakt_recommendations.TraktPopular.__new__(trakt_recommendations.TraktPopular)
    provider.cache_subfolder = 'trakt'
    provider.source = 'trakt'
    provider.default_img_src = 'trakt-default.png'
    provider.recommender = trakt_recommendations.TraktPopular.TITLE
    provider.tvdb_api_v2 = SimpleNamespace(config={'artwork_prefix': '{image}'})
    poster_path = tmp_path / 'cache' / 'images' / 'trakt' / '222-poster.jpg'
    poster_path.parent.mkdir(parents=True)
    poster_path.write_bytes(b'poster')

    def check_cache_for_poster(tvdb_id):
        poster_lookups.append(tvdb_id)
        return '222-poster.jpg'

    provider.check_cache_for_poster = check_cache_for_poster
    monkeypatch.setattr(app, 'CACHE_DIR', str(tmp_path / 'cache'))
    monkeypatch.setattr(recommendations, 'show_in_library', lambda *args, **kwargs: None)
    monkeypatch.setattr(recommendations.helpers, 'download_file',
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('download')))
    return provider


def test_trakt_japanese_cached_recommendation_refreshes_without_refetching_poster(
        recommendation_cache, tmp_path, monkeypatch):
    """A Japanese recommendation cached before a catalogue update must resolve from cache."""
    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=False)
    list_path = tmp_path / 'anime-list.xml'
    list_path.write_text(ANIME_LIST_WITHOUT_100, encoding='utf-8')
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    poster_lookups = []
    provider = _trakt_provider(monkeypatch, tmp_path, poster_lookups)
    show = _trakt_show()

    first = provider._create_recommended_show(show, subcat='popular')
    assert first.is_anime is False
    assert poster_lookups == [222]

    list_path.write_text("<anime-list><anime anidbid='100' tvdbid='222'/></anime-list>",
                         encoding='utf-8')
    assert cached_tvdb_to_aid(222) == [100]
    tvdb_calls = list(catalogue.tvdb_calls)

    refreshed = provider._create_recommended_show(show, subcat='popular')
    assert refreshed.is_anime is True
    assert refreshed.ids['aid'] == 100
    assert poster_lookups == [222]

    again = provider._create_recommended_show(show, subcat='popular')
    assert again.is_anime is True
    assert poster_lookups == [222]
    assert catalogue.tvdb_calls == tvdb_calls


@pytest.mark.parametrize('previous_aid', [None, 101])
def test_trakt_changed_tvdb_rebuilds_cached_identity(recommendation_cache, tmp_path, monkeypatch, previous_aid):
    catalogue = _FakeCatalogue(tvdb_to_aid=lambda tvdbid: ['100'] if tvdbid == 222 else [])
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    posters = []
    provider = _trakt_provider(monkeypatch, tmp_path, posters)
    previous = provider._create_recommended_show(_trakt_show(tvdb_id=999))
    if previous_aid:
        previous.ids['aid'] = previous_aid
        previous.is_anime = True
        recommendation_cache.set('trakt_42', previous)
    for _ in range(2):
        current = provider._create_recommended_show(_trakt_show(tvdb_id=222))
        assert current.ids['tvdb_id'] == 222
        assert current.ids['aid'] == 100
        assert recommendation_cache.get('trakt_42').ids == current.ids
    assert previous.ids.get('aid') == previous_aid
    assert posters == [999, 222]


def test_trakt_non_japanese_legacy_cache_entry_is_not_refreshed_or_evicted(
        recommendation_cache, monkeypatch):
    """Non-Japanese cached objects and legacy keys keep their existing behavior."""
    region = recommendation_cache
    sentinel = SimpleNamespace(is_anime=False, marker='legacy')
    region.set('trakt_42', sentinel)
    catalogue = _FakeCatalogue(tvdb_to_aid=lambda tvdbid: ['100'])
    monkeypatch.setattr(recommendations.LazyApi, 'anidb_api', catalogue)
    provider = trakt_recommendations.TraktPopular.__new__(trakt_recommendations.TraktPopular)
    show = _trakt_show(language='en', country='US')

    assert provider._create_recommended_show(show, subcat='popular') is sentinel
    assert catalogue.tvdb_calls == []
    assert region.get('trakt_42') is sentinel


# --- Stable XML parse/signature binding ---------------------------------------

def test_xml_replace_after_parse_before_signature_is_not_cached_stale(tmp_path):
    """A replacement during the cache-invalidation read must not bind old XML to the new file."""
    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=False)
    list_path = tmp_path / 'anime-list.xml'
    list_path.write_text(ANIME_LIST_WITHOUT_100, encoding='utf-8')
    assert catalogue.aid_to_tvdb_id(100) is None

    list_path.write_text("<anime-list><anime anidbid='100' tvdbid='999'/></anime-list>",
                         encoding='utf-8')
    final_xml = "<anime-list><anime anidbid='100' tvdbid='222'/></anime-list>"
    original_read = catalogue._read_file
    raced = []

    def racing_read(file_path):
        tree = original_read(file_path)
        if not raced:
            raced.append(True)
            list_path.write_text(final_xml, encoding='utf-8')
        return tree

    catalogue._read_file = racing_read
    try:
        assert catalogue.aid_to_tvdb_id(100) == '222'
        assert catalogue.aid_to_tvdb_id(100) == '222'
    finally:
        catalogue._read_file = original_read
    assert len(raced) == 1


@pytest.mark.parametrize('reverse', [False, True])
def test_delayed_catalogue_reader_cannot_republish_stale_tree(tmp_path, monkeypatch, reverse):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=False)
    path = tmp_path / 'anime-list.xml'
    path.write_text("<anime-list><anime anidbid='100' tvdbid='999'/></anime-list>")
    original = catalogue._get_xml
    ready, resume = Event(), Event()

    def delayed(*args, **kwargs):
        tree = original(*args, **kwargs)
        ready.set()
        assert resume.wait(10)
        return tree

    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(catalogue, '_get_xml', delayed)
        if reverse:
            old = pool.submit(catalogue.tvdb_id_to_aid, 999)
        else:
            old = pool.submit(catalogue.aid_to_tvdb_id, 100)
        try:
            assert ready.wait(10)
            monkeypatch.setattr(catalogue, '_get_xml', original)
            replacement = tmp_path / 'new.xml'
            replacement.write_text("<anime-list><anime anidbid='100' tvdbid='222'/></anime-list>")
            replacement.replace(path)
            assert catalogue.aid_to_tvdb_id(100) == '222'
        finally:
            resume.set()
        assert old.result() == (['100'] if reverse else '999')

    assert catalogue.aid_to_tvdb_id(100) == '222'
    assert catalogue.tvdb_id_to_aid(222) == ['100']
    assert catalogue.tvdb_id_to_aid(999) == []


def test_initial_xml_parse_race_does_not_mark_stale_tree_fresh(tmp_path):
    """An initial load racing a replacement must keep the signature bound to the parsed file."""
    catalogue = _CatalogueAnidb(cache_dir=str(tmp_path), auto_download=False)
    list_path = tmp_path / 'anime-list.xml'
    list_path.write_text("<anime-list><anime anidbid='100' tvdbid='999'/></anime-list>",
                         encoding='utf-8')
    final_xml = "<anime-list><anime anidbid='100' tvdbid='222'/></anime-list>"
    original_read = catalogue._read_file
    raced = []

    def racing_read(file_path):
        tree = original_read(file_path)
        if not raced:
            raced.append(True)
            list_path.write_text(final_xml, encoding='utf-8')
        return tree

    catalogue._read_file = racing_read
    try:
        assert catalogue.aid_to_tvdb_id(100) == '222'
        assert catalogue.aid_to_tvdb_id(100) == '222'
    finally:
        catalogue._read_file = original_read
    assert len(raced) == 1


# --- Recommended cache namespace lookup ---------------------------------------

def test_get_all_recommended_series_from_cache_uses_versioned_anidb_namespace(recommendation_cache):
    """Seeded anidb indexes read versioned entries and ignore stale legacy keys."""
    region = recommendation_cache
    new_show = SimpleNamespace(name='new')
    neighbour_show = SimpleNamespace(name='neighbour')
    legacy_show = SimpleNamespace(name='legacy')
    imdb_show = SimpleNamespace(name='imdb')

    assert (anidb_recommendations.ANIDB_RECOMMENDED_NAMESPACE
            == recommendations.RECOMMENDED_SERIES_NAMESPACES['anidb'])
    region.set('anidb', [100, 101, 102])
    region.set('anidb_v2_100', new_show)
    region.set('anidb_101', legacy_show)
    region.set('anidb_v2_102', neighbour_show)
    region.set('imdb', [5])
    region.set('imdb_5', imdb_show)

    assert recommendations.get_all_recommended_series_from_cache(['anidb']) == [new_show, neighbour_show]
    assert region.get('anidb_101') is legacy_show
    assert recommendations.get_all_recommended_series_from_cache('imdb') == [imdb_show]
