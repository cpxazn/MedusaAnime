# coding=utf-8
"""Exercise MAL list pagination through the HTTP handler and client parser."""
import json
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import Mock

from medusa import app, scene_exceptions
from medusa.clients.myanimelist import MyAnimeListClient
from medusa.helpers import anime_matcher
from medusa.session.core import MedusaSession

import pytest

from requests import Response, Timeout


@pytest.fixture
def mal(monkeypatch):
    monkeypatch.setattr(app, 'USE_MAL_API', True)
    monkeypatch.setattr(app, 'MAL_ACCESS_TOKEN', 'offline')
    monkeypatch.setattr(app, 'showList', [])
    monkeypatch.setattr(MyAnimeListClient, '_seasonal_cache', OrderedDict(), raising=False)
    get = Mock()
    monkeypatch.setattr(MedusaSession, 'get', get)
    return get


def _page(ids, following=None):
    response = Response()
    response.status_code = 200
    response._content = json.dumps({
        'data': [{'node': {'id': i, 'title': 'Title {0}'.format(i),
                           'start_season': {'year': 2020 + i % 2, 'season': 'fall'},
                           'media_type': 'tv' if i % 2 else 'movie'}} for i in ids],
        'paging': {'next': 'https://api.myanimelist.net/v2/anime?offset={0}'.format(following)}
        if following is not None else {},
    }).encode()
    return response


@pytest.mark.gen_test
async def test_season_retry_same_page_and_filter(http_client, create_url, mal):
    mal.side_effect = [_page(range(1, 101), 100), Timeout(), _page([100, 101])]
    url = create_url('/anime/seasonal', year=2026, fields='animeId', animeType='TV', page=2, limit=50)
    response = await http_client.fetch(url)
    assert json.loads(response.body) == {'items': [{'animeId': 101}], 'page': 2, 'limit': 50,
                                         'total': 51, 'hasNextPage': False}
    assert [call.kwargs['params']['offset'] for call in mal.call_args_list] == [0, 100, 100]


@pytest.mark.gen_test
async def test_season_timeout_then_complete_refetch(http_client, create_url, mal):
    first = _page(range(1, 101), 100)
    mal.side_effect = [first, Timeout(), Timeout()]
    url = create_url('/anime/seasonal', year=2026, limit=200)
    response = await http_client.fetch(url, raise_error=False)
    assert response.code == 500
    assert 'incomplete' in json.loads(response.body)['error'].lower()
    assert 'X-Pagination-Count' not in response.headers
    assert mal.call_count == 3
    mal.side_effect = [first, _page([100, 101])]
    response = await http_client.fetch(url)
    assert [item['animeId'] for item in json.loads(response.body)] == list(range(1, 102))
    assert response.headers['X-Pagination-Count'] == '101'


@pytest.mark.gen_test
async def test_season_repeated_next_fails_closed(http_client, create_url, mal):
    mal.side_effect = [_page([1], 1), _page([2], 1)]
    response = await http_client.fetch(create_url('/anime/seasonal', year=2026), raise_error=False)
    assert response.code == 500
    assert mal.call_count == 2


@pytest.mark.gen_test
async def test_season_full_page_without_paging_probes_next(http_client, create_url, mal):
    first = _page(range(1, 101))
    first._content = json.dumps({'data': first.json()['data']}).encode()
    mal.side_effect = [first, _page([101])]
    response = await http_client.fetch(create_url('/anime/seasonal', year=2026, limit=100, page=2))
    assert [item['animeId'] for item in json.loads(response.body)] == [101]
    assert response.headers['X-Pagination-Count'] == '101'


@pytest.mark.gen_test
async def test_exact_full_season_without_next(http_client, create_url, mal):
    mal.side_effect = [_page(range(1, 101))]
    response = await http_client.fetch(create_url('/anime/seasonal', year=2026, limit=100))
    assert [row['animeId'] for row in json.loads(response.body)] == list(range(1, 101))
    assert 'rel="next"' not in response.headers['Link']
    assert mal.call_count == 1


@pytest.mark.gen_test
async def test_empty_season(http_client, create_url, mal):
    mal.return_value = _page([])
    response = await http_client.fetch(create_url('/anime/seasonal', year=2026, fields='animeId'))
    assert json.loads(response.body) == {'items': [], 'page': 1, 'limit': 20, 'total': 0, 'hasNextPage': False}
    assert mal.call_count == 1


@pytest.mark.gen_test
async def test_search_second_page_with_details(http_client, create_url, mal):
    mal.side_effect = lambda url, params, **kwargs: _page([1, 3, 5][:params['limit']], 2 if params['limit'] == 2 else None)
    url = create_url('/anime/search', q='Title', includeDetails='true', page=2, limit=2)
    response = await http_client.fetch(url)
    assert [row['animeId'] for row in json.loads(response.body)] == [5]
    assert response.headers['X-Pagination-Count'] == '3'
    assert 'rel="next"' not in response.headers['Link']


@pytest.mark.gen_test
async def test_scraped_search_second_page(http_client, create_url, mal, monkeypatch):
    monkeypatch.setattr(app, 'USE_MAL_API', False)
    response = Response()
    response.status_code = 200
    response._content = b'<a href="/anime/1/a">A</a><a href="/anime/2/b">B</a>'
    mal.return_value = response
    result = await http_client.fetch(create_url('/anime/search', q='Title', page=2, limit=1))
    assert [row['animeId'] for row in json.loads(result.body)] == [2]
    assert result.headers['X-Pagination-Count'] == '2'


@pytest.mark.gen_test
async def test_search_later_page_error_is_not_a_total(http_client, create_url, mal):
    mal.side_effect = [_page([1], 1), Timeout(), Timeout()]
    url = create_url('/anime/search', q='Title', includeDetails='true', limit=1)
    response = await http_client.fetch(url, raise_error=False)
    assert response.code == 500
    assert 'X-Pagination-Count' not in response.headers
    assert mal.call_count == 3


@pytest.mark.gen_test
async def test_search_pages(http_client, create_url, mal):
    def search(url, params, **kwargs):
        offset = params.get('offset', 0)
        end = min(offset + params['limit'], 105)
        return _page(range(offset + 1, end + 1), end if end < 105 else None)

    mal.side_effect = search
    for number, expected in ((1, [1, 3]), (2, [5, 7]), (53, [104])):
        url = create_url('/anime/search', q='Title', fields='animeId', page=number, limit=2)
        response = await http_client.fetch(url)
        assert json.loads(response.body) == [{'animeId': i} for i in expected]
        assert response.headers['X-Pagination-Count'] == '105'
        assert response.headers['X-Pagination-Total'] == '53'
        assert response.headers['X-Pagination-Page'] == str(number)
        assert ('rel="next"' in response.headers['Link']) == (number < 53)
        assert ('rel="last"' in response.headers['Link']) == (number < 53)

    # Global UI search sends the selected season too; it must not constrain the result.
    url = create_url('/anime/search', q='Title', year=2026, season='SPRING', limit=200)
    response = await http_client.fetch(url)
    assert [row['animeId'] for row in json.loads(response.body)] == list(range(1, 106, 2)) + list(range(2, 105, 2))
    assert all(call.kwargs['params']['limit'] <= 100 for call in mal.call_args_list)


@pytest.mark.gen_test
async def test_search_non_divisible_cap_follows_next_to_partial_final_page(
        http_client, create_url, mal):
    def search(url, params, **kwargs):
        offset = params['offset']
        end = min(offset + params['limit'], 25)
        response = _page(range(offset + 1, end + 1), end if end < 25 else None)
        body = response.json()
        for item in body['data']:
            item['node']['start_season']['year'] = 2020
        response._content = json.dumps(body).encode()
        return response

    mal.side_effect = search
    parameters = {'q': 'Title', 'source': 'myanimelist', 'fields': 'animeId',
                  'limit': 20, 'maxResults': 25}
    first = await http_client.fetch(create_url('/anime/search', page=1, **parameters))
    assert first.code == 200
    assert [row['animeId'] for row in json.loads(first.body)] == list(range(1, 21))
    assert first.headers['X-Pagination-Total'] == '2'
    assert 'rel="next"' in first.headers['Link']

    second = await http_client.fetch(create_url('/anime/search', page=2, **parameters))
    assert second.code == 200
    assert [row['animeId'] for row in json.loads(second.body)] == list(range(21, 26))
    assert second.headers['X-Pagination-Count'] == '25'
    assert 'rel="next"' not in second.headers['Link']

    calls_before_rejected_page = mal.call_count
    third = await http_client.fetch(
        create_url('/anime/search', page=3, **parameters), raise_error=False)
    assert third.code == 400
    assert mal.call_count == calls_before_rejected_page


@pytest.mark.gen_test
async def test_catalog_projection_reuses_complete_season(http_client, create_url, mal, monkeypatch):
    lookup = Mock(wraps=anime_matcher.mapped_tvdb_id)
    monkeypatch.setattr(anime_matcher, 'mapped_tvdb_id', lookup)
    mal.side_effect = [_page([5, 4], 2), _page([4, 3, 1])] * 2
    for page, expected in ((1, [5, 3]), (2, [1])):
        url = create_url('/anime/seasonal', year=2026, fields='animeId', animeType='TV', page=page, limit=2)
        response = await http_client.fetch(url)
        assert json.loads(response.body) == {'items': [{'animeId': i} for i in expected], 'total': 3,
                                             'page': page, 'limit': 2, 'hasNextPage': page == 1}
    assert (lookup.call_count, mal.call_count) == (0, 2)
    response = await http_client.fetch(create_url('/anime/seasonal', year=2026, fields='animeId'))
    assert json.loads(response.body)['items'] == [{'animeId': i} for i in (5, 4, 3, 1)]
    assert (lookup.call_count, mal.call_count) == (0, 2)


@pytest.mark.gen_test
async def test_season_ownership_is_request_local(http_client, create_url, mal, monkeypatch):
    mal.return_value = _page([5, 4, 3, 2, 1])
    library = [SimpleNamespace(is_anime=True, title='Original', name='Original', start_year=None,
                               identifier=SimpleNamespace(slug='tvdb11'))]
    monkeypatch.setattr(app, 'showList', library)
    alias = SimpleNamespace(title='TITLE-3')
    aliases = Mock(side_effect=lambda show: {-1: [alias]} if show is library[0] else {})
    monkeypatch.setattr(anime_matcher, 'get_all_scene_exceptions', aliases)
    lookup = Mock(wraps=anime_matcher.mapped_tvdb_id)
    monkeypatch.setattr(anime_matcher, 'mapped_tvdb_id', lookup)

    async def fetch(**params):
        url = create_url('/anime/seasonal', year=2026, animeType='tv', limit=1, **params)
        return json.loads((await http_client.fetch(url)).body)

    result = await fetch(fields='animeId,matched,match', page=2)
    assert result == {'items': [{'animeId': 3, 'matched': True, 'match': {'slug': 'tvdb11', 'title': 'Original'}}],
                      'total': 3, 'limit': 1, 'page': 2, 'hasNextPage': True}
    assert [call.args[0].anime_id for call in lookup.call_args_list] == [3]
    lookup.reset_mock()
    assert await fetch(fields='animeId', matched='false', page=2) == {
        'items': [{'animeId': 1}], 'total': 2, 'limit': 1, 'page': 2, 'hasNextPage': False}
    assert [call.args[0].anime_id for call in lookup.call_args_list] == [5, 3, 1]
    assert aliases.call_count == 1  # Both requests share the unchanged library index.
    alias.title = 'Title 1'
    assert (await fetch(fields='animeId', matched='true'))['items'] == [{'animeId': 1}]
    library.append(SimpleNamespace(is_anime=True, title='Title 5', name='Title 5', start_year=2021,
                                   identifier=SimpleNamespace(slug='tvdb12')))
    assert await fetch(fields='animeId', matched='true') == {
        'items': [{'animeId': 5}], 'total': 2, 'limit': 1, 'page': 1, 'hasNextPage': True}
    assert mal.call_count == 1


def test_season_cache_bounds_and_isolation(mal, monkeypatch):
    clock = Mock(return_value=10)
    monkeypatch.setattr('medusa.clients.myanimelist.monotonic', clock)
    monkeypatch.setattr(MyAnimeListClient, 'SEASONAL_CACHE_SIZE', 2)
    monkeypatch.setattr(MyAnimeListClient, 'SEASONAL_CACHE_TTL', 60)
    mal.side_effect = [_page([i]) for i in range(1, 10)]

    def fetch(year=2026, season='spring', sort=None):
        return MyAnimeListClient().get_seasonal(year, season, sort)

    rows = fetch()
    rows[0].genres.append('changed')
    rows.clear()
    hit = fetch(season='SPRING', sort='anime_num_list_users')
    assert hit[0].anime_id == 1 and hit[0].genres == []
    hit[0].title_synonyms.append('changed')
    assert fetch()[0].title_synonyms == []
    assert fetch(2027)[0].anime_id == 2
    assert fetch(season='fall')[0].anime_id == 3
    assert fetch()[0].anime_id == 4
    assert fetch(sort='anime_score')[0].anime_id == 5
    clock.return_value = 70
    assert fetch()[0].anime_id == 6
    monkeypatch.setattr(app, 'USE_MAL_API', False)
    monkeypatch.setattr(MyAnimeListClient, '_get', lambda *args: None)
    assert fetch() == []


@pytest.mark.gen_test
async def test_first_page_failure_does_not_cache_fallback(http_client, create_url, mal):
    mal.side_effect = [Timeout(), Timeout(), _page([7])]
    url = create_url('/anime/seasonal', year=2026, fields='animeId')
    assert json.loads((await http_client.fetch(url)).body)['items'] == []
    assert json.loads((await http_client.fetch(url)).body)['items'] == [{'animeId': 7}]


@pytest.mark.gen_test
@pytest.mark.parametrize(('status', 'changes'), [
    (206, {}), (302, {}), (200, {'id': True}), (200, {'num_list_users': 'bad'}),
    (200, {'mean': -52}), (200, {'mean': 10.1}), (200, {'start_date': '2026-99-99'}),
    (200, {'end_date': '2026-02-29'}), (200, {'start_season': {'season': 'garbage'}}),
    (200, {'id': -1}), (200, {'title': []}), (200, {'genres': [{'name': 5}]}),
    (200, {'id': 1000000000}), (200, {'pictures': [{'large': []}]}), (200, {'tvdb_id': True}),
    (200, {'alternative_titles': {'synonyms': 'bad'}}), (200, {'start_season': {'year': False}}),
])
async def test_invalid_season_page_recovers(http_client, create_url, mal, status, changes):
    broken = _page([2])
    body = broken.json()
    body['data'][0]['node'].update(changes)
    broken._content = json.dumps(body).encode()
    broken.status_code = status
    first = _page([1], 1)
    mal.side_effect = [first, broken, broken]
    url = create_url('/anime/seasonal', year=2026, fields='animeId')
    failure = await http_client.fetch(url, raise_error=False)
    mal.side_effect = [first, _page([3])]
    recovered = await http_client.fetch(url, raise_error=False)
    assert (failure.code, recovered.code, json.loads(recovered.body).get('items')) == (
        500, 200, [{'animeId': 1}, {'animeId': 3}])
    assert 'X-Pagination-Count' not in failure.headers
    assert [call.kwargs['params']['offset'] for call in mal.call_args_list[-2:]] == [0, 1]


@pytest.mark.gen_test
@pytest.mark.parametrize('key', ['error', 'errors'])
@pytest.mark.parametrize('later', [False, True])
async def test_season_error_envelope_never_cached(http_client, create_url, mal, key, later):
    broken = _page([])
    broken._content = json.dumps({'data': [], key: 'incomplete'}).encode()
    first = _page([1], 1)
    mal.side_effect = ([first] if later else []) + [broken]
    url = create_url('/anime/seasonal', year=2026, fields='animeId')
    failure = await http_client.fetch(url, raise_error=False)
    mal.side_effect = [first, _page([3])]
    recovered = await http_client.fetch(url)
    assert (failure.code, json.loads(recovered.body)['items']) == (500, [{'animeId': 1}, {'animeId': 3}])
    assert [call.kwargs['params']['offset'] for call in mal.call_args_list[-2:]] == [0, 1]


@pytest.mark.parametrize('value', ['2026', '2026-02', '2024-02-29', None])
def test_partial_dates_and_score_bounds(value):
    for score in (0, 10, None):
        assert MyAnimeListClient._valid_list_node({'title': 'Valid', 'id': 1, 'mean': score, 'start_date': value})


@pytest.mark.gen_test
@pytest.mark.parametrize('content', [b'null', b'{'])
async def test_invalid_season_json_fails_before_fallback(http_client, create_url, mal, content):
    broken = _page([1])
    broken._content = content
    mal.side_effect = [broken, _page([2])]
    url = create_url('/anime/seasonal', year=2026, fields='animeId')
    assert (await http_client.fetch(url, raise_error=False)).code == 500
    assert json.loads((await http_client.fetch(url)).body)['items'] == [{'animeId': 2}]


@pytest.mark.gen_test
async def test_alias_index_tracks_library_revision(http_client, create_url, mal, monkeypatch):
    mal.return_value = _page([1, 2, 3])
    library = [SimpleNamespace(is_anime=True, indexer=1, series_id=i, title='Other', name='Other',
                               start_year=None, identifier=SimpleNamespace(slug='tvdb{0}'.format(i)))
               for i in (1, 2, 3)]
    monkeypatch.setattr(app, 'showList', library)
    monkeypatch.setattr(scene_exceptions, 'exceptions_cache', {})
    select = Mock(return_value=[dict(indexer=1, series_id=1, title='Title 1', custom=True, season=-1)])
    monkeypatch.setattr(scene_exceptions.db, 'DBConnection', lambda: SimpleNamespace(select=select))
    scene_exceptions.refresh_exceptions_cache()
    aliases = Mock(wraps=anime_matcher.get_all_scene_exceptions)
    monkeypatch.setattr(anime_matcher, 'get_all_scene_exceptions', aliases)

    async def fetch(page):
        url = create_url('/anime/seasonal', year=2026, fields='animeId,matched', limit=1, page=page)
        return json.loads((await http_client.fetch(url)).body)['items']

    for page in (1, 2, 3):
        assert await fetch(page) == [{'animeId': page, 'matched': page == 1}]
    assert aliases.call_count == 3
    select.return_value[0]['title'] = 'Title 2'
    scene_exceptions.refresh_exceptions_cache(library[0])
    assert await fetch(1) == [{'animeId': 1, 'matched': False}]
    assert await fetch(2) == [{'animeId': 2, 'matched': True}]
    library.pop(0)
    assert await fetch(2) == [{'animeId': 2, 'matched': False}]
    library[0].title = 'Title 3'
    assert await fetch(3) == [{'animeId': 3, 'matched': True}]
    library[0].title = 'Other'
    library[0].name = 'Title 1'
    assert await fetch(3) == [{'animeId': 3, 'matched': False}]
    assert await fetch(1) == [{'animeId': 1, 'matched': True}]
    assert mal.call_count == 1
