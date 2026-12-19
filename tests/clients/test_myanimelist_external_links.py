# coding=utf-8
"""ID-01: MAL cross-reference IDs come only from trusted external-link sections.

Unrelated page links (related anime, comments) must never become authoritative
AniDB/AniList IDs, canonical link formats must parse, and conflicting trusted
evidence must be refused and routed to review instead of auto-add or
title-owned matching. Fixtures are static HTML; no network access.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

from bs4 import BeautifulSoup

from medusa import app
from medusa.clients.anime import AnimeSeries
from medusa.clients.myanimelist import MyAnimeListClient
from medusa.helpers.anime_matcher import match_anime_to_show
from medusa.indexers.config import INDEXER_TVDBV2
from medusa.server.api.v2 import anime as anime_api
from medusa.tv.series import SeriesIdentifier

import pytest


TITLE = 'Sample Anime'
ANIDB_CANONICAL = 'https://anidb.net/anime/1735'
ANIDB_LEGACY = 'https://anidb.net/perl-bin/animedb.pl?show=anime&aid=1735'
ANILIST_CANONICAL = 'https://anilist.co/anime/999'


def _page(*sections):
    return ('<html><body><h1 class="title-name">{0}</h1>{1}</body></html>'
            .format(TITLE, ''.join(sections)))


def _stats_table(links):
    rows = ''.join('<tr><th class="title-th">External</th><td class="title-names">'
                   '<a href="{0}">{0}</a></td></tr>'.format(url) for url in links)
    return ('<table class="statistics-table"><tr><th class="title-th">Score</th>'
            '<td class="title-names">8.00</td></tr>{0}</table>'.format(rows))


def _external_links(links):
    items = ''.join('<li><a href="{0}">{0}</a></li>'.format(url) for url in links)
    return ('<section class="external-links"><h2 class="post-title">External Links</h2>'
            '<ul>{0}</ul></section>'.format(items))


def _related_section(link, title='Unrelated Sequel'):
    return ('<div class="related-anime"><h2>Related Anime</h2><table><tr><td>'
            '<a href="https://myanimelist.net/anime/9999">{0}</a> '
            '<a href="{1}">AniDB</a></td></tr></table></div>'.format(title, link))


def _comments_section(link):
    return ('<div class="border_top comments"><p>fan comment</p>'
            '<a href="{0}">unrelated series</a></div>'.format(link))


def _parse(page_html):
    client = MyAnimeListClient.__new__(MyAnimeListClient)
    soup = BeautifulSoup(page_html, 'html.parser')
    return client._parse_anime_details(soup, 21)


def _conflicts(anime):
    return tuple(getattr(anime, 'external_id_conflicts', ()) or ())


# --- parser -----------------------------------------------------------------

def test_related_section_aid_is_ignored_and_canonical_link_wins():
    # The related-anime section appears first in document order and carries a
    # different series' aid=; only the trusted external-links section counts.
    anime = _parse(_page(
        _related_section('https://anidb.net/perl-bin/animedb.pl?show=anime&aid=9999'),
        _external_links([ANIDB_CANONICAL, ANILIST_CANONICAL])))
    assert anime.anidb_id == 1735
    assert anime.anilist_id == 999
    assert _conflicts(anime) == ()
    provenance = anime.external_id_provenance
    assert provenance['anidb_id'] == {
        'value': 1735, 'sections': ['external-links'], 'urls': [ANIDB_CANONICAL]}
    assert provenance['anilist_id']['sections'] == ['external-links']


def test_statistics_table_aid_format_still_extracts():
    anime = _parse(_page(_stats_table([ANIDB_LEGACY, ANILIST_CANONICAL])))
    assert anime.anidb_id == 1735
    assert anime.anilist_id == 999
    assert anime.external_id_provenance['anidb_id']['sections'] == ['statistics-table']


def test_unrelated_page_links_never_map():
    anime = _parse(_page(
        _comments_section('https://anidb.net/perl-bin/animedb.pl?show=anime&aid=9999'),
        '<div class="user_post"><a href="https://anilist.co/anime/88">another post</a></div>'))
    assert anime.anidb_id is None
    assert anime.anilist_id is None
    assert _conflicts(anime) == ()
    assert getattr(anime, 'external_id_provenance', None) is None


def test_conflicting_trusted_ids_are_refused():
    anime = _parse(_page(_external_links([
        'https://anidb.net/perl-bin/animedb.pl?show=anime&aid=100',
        'https://anidb.net/anime/200',
        ANILIST_CANONICAL])))
    assert anime.anidb_id is None
    assert anime.anilist_id == 999
    assert _conflicts(anime) == ('anidb_id',)


def test_duplicate_and_multihost_links_are_not_conflicting():
    anime = _parse(_page(_external_links([
        ANIDB_CANONICAL,
        'https://www.anidb.net/anime/1735',
        ANIDB_LEGACY])))
    assert anime.anidb_id == 1735
    assert _conflicts(anime) == ()


@pytest.mark.parametrize('spoof', [
    'https://anidb.net.malicious.tld/perl-bin/animedb.pl?show=anime&aid=5',
    'https://evil.tld/anidb.net/perl-bin/animedb.pl?show=anime&aid=6',
    'https://***@anidb.net/anime/7',
    '//anidb.net/anime/8',
])
def test_spoofed_hosts_and_users_are_rejected(spoof):
    anime = _parse(_page(_external_links([spoof])))
    assert anime.anidb_id is None
    assert _conflicts(anime) == ()


def test_enrich_propagates_conflict_from_scraped_page():
    client = MyAnimeListClient.__new__(MyAnimeListClient)
    soup = BeautifulSoup(_page(_external_links([
        'https://anidb.net/anime/100', 'https://anidb.net/anime/200'])), 'html.parser')
    client._get = MagicMock(return_value=soup)
    anime = client._enrich_with_scraped_detail_page(
        AnimeSeries(anime_id=21, source='myanimelist', mal_id=21), 21)
    assert anime.anidb_id is None
    assert _conflicts(anime) == ('anidb_id',)


# --- matcher ------------------------------------------------------------------

def _show(title, tvdb_id):
    return SimpleNamespace(indexer=INDEXER_TVDBV2, indexerid=tvdb_id, series_id=tvdb_id,
                           title=title, name=title, start_year=None, is_anime=True,
                           identifier=SeriesIdentifier(INDEXER_TVDBV2, tvdb_id))


def test_conflicting_ids_never_map_nor_become_owned_by_title(monkeypatch):
    show = _show(TITLE, 12)
    lookup = MagicMock(return_value=12)
    monkeypatch.setattr('medusa.helpers.anime_matcher.cached_aid_to_tvdb', lookup)
    monkeypatch.setattr(app, 'showList', [show])

    anime = AnimeSeries(anime_id=21, source='myanimelist', title_english=TITLE, anidb_id=100)
    anime.external_id_conflicts = ('anidb_id',)
    assert match_anime_to_show(anime) is None
    lookup.assert_not_called()


# --- add guard ------------------------------------------------------------------

@pytest.fixture
def add_backend(monkeypatch):
    queue = SimpleNamespace(queue=[], current_item=None)
    queue.addShow = MagicMock(return_value=SimpleNamespace(to_json={'queued': True}))
    monkeypatch.setattr(app, 'show_queue_scheduler', SimpleNamespace(action=queue))
    monkeypatch.setattr(app, 'showList', [])
    lookup = MagicMock(return_value=None)
    monkeypatch.setattr('medusa.helpers.anime_matcher.cached_aid_to_tvdb', lookup)

    owned = {}
    monkeypatch.setattr(anime_api, 'find_owned_tvdb_series', lambda tvdb_id: owned.get(tvdb_id))
    monkeypatch.setattr(anime_api, 'find_similar_anime', lambda anime, limit=5: [])
    return SimpleNamespace(queue=queue, lookup=lookup, owned=owned)


def _add(anime_obj, add_backend):
    handler = anime_api.AnimeHandler.__new__(anime_api.AnimeHandler)
    handler._get_client = lambda source: SimpleNamespace(get_details=lambda anime_id: anime_obj)
    handler._search_tvdb_candidates = lambda anime: []
    return handler._add_anime_item({'anime_id': anime_obj.anime_id}, dry_run=False)


def test_add_guard_needs_review_on_conflicting_ids(add_backend):
    # Proves no admission: the conflicting ID would map to an owned series,
    # yet the add must be refused before identity or title matching.
    parsed = _parse(_page(_external_links([
        'https://anidb.net/perl-bin/animedb.pl?show=anime&aid=100',
        'https://anidb.net/anime/200'])))
    add_backend.lookup.return_value = 101
    add_backend.owned[101] = _show('Wrongly Mapped Show', 101)

    result = _add(parsed, add_backend)
    assert (result['outcome'], result['status']) == ('needs_review', 422)
    assert result['matched'] is False
    assert result['conflictingExternalIds'] == ['anidb_id']
    add_backend.queue.addShow.assert_not_called()


def test_add_guard_queues_canonical_mapped_id(add_backend):
    parsed = _parse(_page(_external_links([ANIDB_CANONICAL])))
    add_backend.lookup.return_value = 31337

    result = _add(parsed, add_backend)
    assert (result['outcome'], result['status']) == ('queued', 201)
    assert result['tvdbId'] == 31337
    add_backend.lookup.assert_called_once_with(1735)
    assert add_backend.queue.addShow.call_args[0][1] == 31337


def test_add_guard_ignores_unrelated_aid(add_backend):
    parsed = _parse(_page(
        _comments_section('https://anidb.net/perl-bin/animedb.pl?show=anime&aid=9999')))
    add_backend.lookup.return_value = 101

    result = _add(parsed, add_backend)
    assert result['outcome'] == 'mapping_failed'
    assert result['matched'] is False
    add_backend.lookup.assert_not_called()
    add_backend.queue.addShow.assert_not_called()


# --- revision 1: section scoping must be exact-token, never heading-based ----

def test_bare_external_links_heading_grants_no_ownership():
    # A heading alone does not prove ownership: the AniDB link sits under the
    # "Related Anime" heading inside the same parent, and nothing here is trusted.
    anime = _parse(_page(
        '<div><h2>External Links</h2><div>No links</div><h2>Related Anime</h2>'
        '<a href="https://anidb.net/anime/999">wrong</a></div>'))
    assert anime.anidb_id is None
    assert anime.anilist_id is None
    assert _conflicts(anime) == ()
    assert getattr(anime, 'external_id_provenance', None) is None


@pytest.mark.parametrize('css_class', ['comment-statistics', 'not-external-links',
                                       'statistics-extra', 'external-links-spoof'])
def test_substring_class_tokens_are_not_trusted(css_class):
    anime = _parse(_page(
        '<div class="{0}"><a href="{1}">wrong</a></div>'.format(css_class, ANIDB_CANONICAL)))
    assert anime.anidb_id is None
    assert _conflicts(anime) == ()


@pytest.mark.parametrize('wrapper', ['comments', 'reviews', 'related-anime'])
def test_trusted_class_nested_in_untrusted_section_rejected(wrapper):
    anime = _parse(_page(
        '<div class="{0}"><div class="external-links">'
        '<a href="{1}">wrong</a></div></div>'.format(wrapper, ANIDB_CANONICAL)))
    assert anime.anidb_id is None
    assert _conflicts(anime) == ()

    anime = _parse(_page(
        '<div class="{0}"><table class="statistics-table">'
        '<tr><td><a href="{1}">wrong</a></td></tr></table></div>'.format(wrapper, ANIDB_CANONICAL)))
    assert anime.anidb_id is None
    assert _conflicts(anime) == ()


# --- revision 1: strict ID and URL validation ---------------------------------

@pytest.mark.parametrize('bad', [
    'https://anidb.net/anime/0',
    'https://anidb.net/anime/١٢٣',
    'https://anidb.net/anime/1234567890123',
    'https://anidb.net/perl-bin/animedb.pl?show=anime&aid=0',
    'https://anidb.net/perl-bin/animedb.pl?show=anime&aid=١٢٣',
    'https://anidb.net/perl-bin/animedb.pl?aid=abc',
    'https://anidb.net/perl-bin/animedb.pl?aid=1&aid=2',
    'https://anidb.net/perl-bin/animedb.pl?aid=',
    'https://anidb.net:8443/anime/1735',
    'https://anidb.net:999999/anime/1735',
    'https://user@anidb.net/anime/1735',
    'https://@anidb.net/anime/1735',
    'https://anilist.co/anime/１２３',
    'https://anilist.co/anime/0',
])
def test_malformed_zero_nonascii_oversize_and_ambiguous_links_rejected(bad):
    anime = _parse(_page(_external_links([bad])))
    assert anime.anidb_id is None
    assert anime.anilist_id is None
    assert _conflicts(anime) == ()


@pytest.mark.parametrize('good, expected', [
    ('https://anilist.co/anime/123/naruto', ('anilist_id', 123)),
    ('https://anilist.co/anime/123/Naruto-Q', ('anilist_id', 123)),
    ('https://anidb.net/anime/1735/', ('anidb_id', 1735)),
    ('https://anidb.net:443/perl-bin/animedb.pl?show=anime&aid=1735', ('anidb_id', 1735)),
])
def test_canonical_slug_default_port_and_trailing_slash_accepted(good, expected):
    anime = _parse(_page(_external_links([good])))
    field, value = expected
    assert getattr(anime, field) == value
    assert _conflicts(anime) == ()


def test_malformed_url_does_not_interrupt_other_evidence():
    anime = _parse(_page(_external_links([
        'https://anidb.net:notaport/anime/5',
        'http://[bad/anidb.net/anime/6',
        ANIDB_CANONICAL])))
    assert anime.anidb_id == 1735
    assert _conflicts(anime) == ()


# --- revision 1: catalogue vs scraped conflicts --------------------------------

def _client_with_page(page_html):
    client = MyAnimeListClient.__new__(MyAnimeListClient)
    client._get = MagicMock(return_value=BeautifulSoup(page_html, 'html.parser'))
    return client


def test_catalog_and_scrape_conflicting_anidb_requires_review():
    client = _client_with_page(_page(_external_links(['https://anidb.net/anime/200'])))
    anime = client._enrich_with_scraped_detail_page(
        AnimeSeries(anime_id=21, source='myanimelist', mal_id=21, anidb_id=100), 21)
    assert anime.anidb_id is None
    assert _conflicts(anime) == ('anidb_id',)
    provenance = anime.external_id_provenance['anidb_id']
    assert provenance['conflict'] is True
    assert provenance['values'] == [100, 200]


def test_catalog_value_with_conflicting_scrape_page_requires_review():
    client = _client_with_page(_page(_external_links([
        'https://anidb.net/anime/200', 'https://anidb.net/anime/300'])))
    anime = client._enrich_with_scraped_detail_page(
        AnimeSeries(anime_id=21, source='myanimelist', mal_id=21, anidb_id=100), 21)
    assert anime.anidb_id is None
    assert _conflicts(anime) == ('anidb_id',)
    assert anime.external_id_provenance['anidb_id']['values'] == [100, 200, 300]


def test_catalog_value_matching_scrape_is_kept():
    client = _client_with_page(_page(_external_links([ANIDB_CANONICAL])))
    anime = client._enrich_with_scraped_detail_page(
        AnimeSeries(anime_id=21, source='myanimelist', mal_id=21, anidb_id=1735), 21)
    assert anime.anidb_id == 1735
    assert _conflicts(anime) == ()
    assert anime.external_id_provenance['anidb_id']['value'] == 1735


def test_add_guard_refuses_catalog_scrape_conflict(add_backend):
    # Full admission path: MAL catalogue ID 100 would map to an owned series,
    # but the scraped page vouches for 200, so the add must be refused.
    client = _client_with_page(_page(_external_links(['https://anidb.net/anime/200'])))
    merged = client._enrich_with_scraped_detail_page(
        AnimeSeries(anime_id=21, source='myanimelist', mal_id=21, anidb_id=100,
                    title_english=TITLE), 21)
    add_backend.lookup.return_value = 101
    add_backend.owned[101] = _show('Wrongly Mapped Show', 101)

    result = _add(merged, add_backend)
    assert (result['outcome'], result['status']) == ('needs_review', 422)
    assert result['conflictingExternalIds'] == ['anidb_id']
    add_backend.lookup.assert_not_called()
    add_backend.queue.addShow.assert_not_called()
