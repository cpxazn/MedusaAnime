# coding=utf-8
"""Regression tests for atomic add-show reservation (ADD-02 / CMD-01)."""
from __future__ import unicode_literals

import asyncio
import json
import threading
from types import SimpleNamespace

from medusa import app
from medusa.clients.anime import AnimeSeries
from medusa.indexers.config import INDEXER_TVDBV2, INDEXER_TVMAZE
from medusa.queues.show_queue import (
    DuplicateAddShowException,
    QueueItemAdd,
    ShowAlreadyExistsException,
    ShowQueue,
)
from medusa.server.api.v2 import anime as anime_api
from medusa.server.api.v2.anime import AnimeHandler

import pytest

from tornado.httpclient import AsyncHTTPClient


SERIES_OPTIONS = {
    'default_status': None,
    'quality': {'preferred': [], 'allowed': []},
    'season_folders': None,
    'lang': None,
    'subtitles': None,
    'anime': None,
    'scene': None,
    'paused': None,
    'blacklist': None,
    'whitelist': None,
    'anime_release_group_fallback_groups': None,
    'anime_release_group_fallback_days': None,
    'default_status_after': None,
    'root_dir': '/anime',
    'show_lists': None,
}


@pytest.fixture
def isolated_queue(monkeypatch):
    """Use a real ShowQueue with an empty library and fixed defaults."""
    monkeypatch.setattr(app, 'showList', [])
    monkeypatch.setattr(app, 'INDEXER_DEFAULT_LANGUAGE', 'en')
    monkeypatch.setattr(app, 'PREFERRED_ANIME_RELEASE_GROUPS', [])
    queue = ShowQueue()
    monkeypatch.setattr(app, 'show_queue_scheduler', SimpleNamespace(action=queue))
    return queue


@pytest.fixture
def anime_client(monkeypatch):
    """Provide a deterministic MAL details client for anime add requests."""
    anime = AnimeSeries(
        anime_id=1, source='myanimelist', title_english='Atomic Anime', tvdb_id=1234
    )
    client = SimpleNamespace(get_details=lambda anime_id: anime)
    monkeypatch.setattr(AnimeHandler, '_get_client', lambda self, source: client)
    monkeypatch.setattr(anime_api, 'find_owned_tvdb_series', lambda tvdb_id: None)
    return anime


def _json_headers():
    return {'Content-Type': 'application/json'}


def _threaded_fetch(url, method, body, auth_headers, barrier):
    barrier.wait(timeout=15)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    client = AsyncHTTPClient(force_instance=True)
    try:
        response = loop.run_until_complete(
            client.fetch(url, method=method, body=body, headers=_json_headers(),
                         raise_error=False, **auth_headers)
        )
        return response.code, json.loads(response.body)
    finally:
        client.close()
        loop.close()


async def _fetch_concurrently(calls, auth_headers):
    barrier = threading.Barrier(len(calls))
    loop = asyncio.get_running_loop()
    futures = [
        loop.run_in_executor(None, _threaded_fetch, url, method, body, auth_headers, barrier)
        for url, method, body in calls
    ]
    return await asyncio.gather(*futures)


def _series_body(tvdb_id=1234, **options):
    merged = {'rootDir': '/anime'}
    merged.update(options)
    return json.dumps({'id': {'tvdb': str(tvdb_id)}, 'options': merged})


def _anime_body(**overrides):
    body = {'anime_id': 1, 'source': 'myanimelist', 'root_dir': '/anime'}
    body.update(overrides)
    return json.dumps(body)


@pytest.mark.gen_test
async def test_duplicate_series_post_reuses_original_job(http_client, create_url, auth_headers, isolated_queue):
    url = create_url('/series')
    body = _series_body()

    first = await http_client.fetch(url, method='POST', body=body, headers=_json_headers(),
                                    raise_error=False, **auth_headers)
    second = await http_client.fetch(url, method='POST', body=body, headers=_json_headers(),
                                     raise_error=False, **auth_headers)

    first_data = json.loads(first.body)
    second_data = json.loads(second.body)
    assert first.code == 201
    assert second.code == 202
    assert first_data['identifier'] == second_data['identifier']
    assert len(isolated_queue.queue) == 1
    assert isolated_queue.queue[0].identifier == first_data['identifier']


@pytest.mark.gen_test
async def test_conflicting_series_post_returns_conflict_and_keeps_original(
        http_client, create_url, auth_headers, isolated_queue):
    url = create_url('/series')

    first = await http_client.fetch(url, method='POST', body=_series_body(rootDir='/anime'),
                                    headers=_json_headers(), raise_error=False, **auth_headers)
    original = isolated_queue.queue[0]
    original_identifier = original.identifier
    original_root_dir = original.root_dir

    second = await http_client.fetch(url, method='POST', body=_series_body(rootDir='/other'),
                                     headers=_json_headers(), raise_error=False, **auth_headers)

    assert first.code == 201
    assert second.code == 409
    assert len(isolated_queue.queue) == 1
    assert isolated_queue.queue[0] is original
    assert original.identifier == original_identifier
    assert original.root_dir == original_root_dir


@pytest.mark.gen_test
async def test_conflicting_anime_add_returns_conflict_and_keeps_original(
        http_client, create_url, auth_headers, isolated_queue, anime_client):
    url = create_url('/anime/add')

    first = await http_client.fetch(url, method='POST', body=_anime_body(root_dir='/anime'),
                                    headers=_json_headers(), raise_error=False, **auth_headers)
    original = isolated_queue.queue[0]
    original_identifier = original.identifier

    second = await http_client.fetch(url, method='POST', body=_anime_body(root_dir='/other'),
                                     headers=_json_headers(), raise_error=False, **auth_headers)
    second_data = json.loads(second.body)

    assert first.code == 201
    assert second.code == 409
    assert second_data['action'] == 'conflict'
    assert second_data['outcome'] == 'error'
    assert len(isolated_queue.queue) == 1
    assert isolated_queue.queue[0] is original
    assert original.identifier == original_identifier


@pytest.mark.gen_test
async def test_concurrent_series_posts_admit_once(http_client, create_url, auth_headers, isolated_queue):
    url = create_url('/series')
    body = _series_body()
    results = await _fetch_concurrently([(url, 'POST', body)] * 4, auth_headers)

    codes = [code for code, _ in results]
    payloads = [payload for _, payload in results]
    assert codes.count(201) == 1
    assert codes.count(202) == 3
    identifiers = {payload['identifier'] for payload in payloads}
    assert len(identifiers) == 1
    assert len(isolated_queue.queue) == 1
    assert isolated_queue.queue[0].identifier == next(iter(identifiers))


@pytest.mark.gen_test
async def test_concurrent_anime_adds_admit_once(http_client, create_url, auth_headers,
                                                isolated_queue, anime_client):
    url = create_url('/anime/add')
    body = _anime_body()
    results = await _fetch_concurrently([(url, 'POST', body)] * 4, auth_headers)

    codes = [code for code, _ in results]
    assert codes.count(201) == 1
    assert codes.count(202) == 3
    created = [payload for code, (_, payload) in zip(codes, results) if code == 201][0]
    assert len(isolated_queue.queue) == 1
    assert isolated_queue.queue[0].identifier == created['identifier']

    # Direct handler inspection keeps the original job UUID on the already_queued result.
    handler = AnimeHandler.__new__(AnimeHandler)
    handler._get_client = lambda source: anime_api.AnimeHandler._get_client(handler, source)
    duplicate = handler._add_anime_item({'anime_id': 1, 'source': 'myanimelist', 'root_dir': '/anime'})
    assert duplicate['status'] == 202
    assert duplicate['action'] == 'already_queued'
    assert duplicate['outcome'] == 'already_queued'
    assert duplicate['queueItem']['identifier'] == created['identifier']
    assert len(isolated_queue.queue) == 1


@pytest.mark.gen_test
async def test_mixed_concurrent_series_and_anime_adds_share_lock(
        http_client, create_url, auth_headers, isolated_queue, anime_client):
    series_url = create_url('/series')
    anime_url = create_url('/anime/add')
    calls = [
        (series_url, 'POST', _series_body()),
        (anime_url, 'POST', _anime_body()),
        (series_url, 'POST', _series_body()),
        (anime_url, 'POST', _anime_body()),
    ]
    results = await _fetch_concurrently(calls, auth_headers)

    codes = [code for code, _ in results]
    assert codes.count(201) == 1
    assert all(code in (202, 409) for code in codes if code != 201)
    assert len(isolated_queue.queue) == 1
    created_payloads = [payload for code, (_, payload) in zip(codes, results) if code == 201]
    assert isolated_queue.queue[0].identifier == created_payloads[0]['identifier']


@pytest.mark.gen_test
async def test_running_add_job_blocks_second_admission(
        http_client, create_url, auth_headers, isolated_queue):
    started = threading.Event()
    release = threading.Event()
    item, created = isolated_queue.reserve_add_show(
        INDEXER_TVDBV2, 1234, None, **SERIES_OPTIONS
    )
    assert created

    def blocked_run():
        item.inProgress = True
        started.set()
        release.wait(timeout=10)

    item.run = blocked_run
    isolated_queue.queue.remove(item)
    isolated_queue.current_item = item
    item.start()
    try:
        assert started.wait(timeout=10)
        url = create_url('/series')
        matching = await http_client.fetch(url, method='POST', body=_series_body(),
                                           headers=_json_headers(), raise_error=False, **auth_headers)
        assert matching.code == 202
        assert json.loads(matching.body)['identifier'] == item.identifier
        assert isolated_queue.queue == []

        conflicting = await http_client.fetch(url, method='POST', body=_series_body(rootDir='/other'),
                                              headers=_json_headers(), raise_error=False, **auth_headers)
        assert conflicting.code == 409
        assert isolated_queue.queue == []
    finally:
        release.set()
        item.join(timeout=10)


@pytest.mark.gen_test
async def test_indexers_with_same_numeric_id_are_independent(
        http_client, create_url, auth_headers, isolated_queue):
    url = create_url('/series')
    tvdb = await http_client.fetch(url, method='POST', body=_series_body(1234),
                                   headers=_json_headers(), raise_error=False, **auth_headers)
    tvmaze = await http_client.fetch(
        url, method='POST',
        body=json.dumps({'id': {'tvmaze': '1234'}, 'options': {'rootDir': '/anime'}}),
        headers=_json_headers(), raise_error=False, **auth_headers
    )

    assert tvdb.code == 201
    assert tvmaze.code == 201
    assert json.loads(tvdb.body)['identifier'] != json.loads(tvmaze.body)['identifier']
    assert len(isolated_queue.queue) == 2
    assert {(item.indexer, item.indexer_id) for item in isolated_queue.queue} == {
        (INDEXER_TVDBV2, 1234), (INDEXER_TVMAZE, 1234)
    }


def test_queue_reservation_conflict_and_library_errors(isolated_queue, monkeypatch):
    first, created = isolated_queue.reserve_add_show(
        INDEXER_TVDBV2, 1234, None, root_dir='/anime'
    )
    assert created

    reused, created_again = isolated_queue.reserve_add_show(
        INDEXER_TVDBV2, 1234, None, root_dir='/anime'
    )
    assert reused is first
    assert created_again is False
    assert len(isolated_queue.queue) == 1

    with pytest.raises(DuplicateAddShowException) as conflict:
        isolated_queue.reserve_add_show(INDEXER_TVDBV2, 1234, None, root_dir='/other')
    assert conflict.value.queue_item is first

    existing_show = SimpleNamespace(indexer=INDEXER_TVDBV2, indexerid=5678, series_id=5678, title='Owned')
    monkeypatch.setattr(app, 'showList', [existing_show])
    with pytest.raises(ShowAlreadyExistsException):
        isolated_queue.reserve_add_show(INDEXER_TVDBV2, 5678, None, root_dir='/anime')


def test_queue_add_show_wires_through_reservation(isolated_queue):
    first = isolated_queue.addShow(INDEXER_TVDBV2, 1234, None, root_dir='/anime')
    second = isolated_queue.addShow(INDEXER_TVDBV2, 1234, None, root_dir='/anime')
    assert isinstance(first, QueueItemAdd)
    assert second is first
    assert len(isolated_queue.queue) == 1

    with pytest.raises(DuplicateAddShowException):
        isolated_queue.addShow(INDEXER_TVDBV2, 1234, None, root_dir='/other')
    assert len(isolated_queue.queue) == 1


@pytest.mark.gen_test
async def test_duplicate_anime_http_add_returns_original_identifier(
        http_client, create_url, auth_headers, isolated_queue, anime_client):
    url = create_url('/anime/add')
    first = await http_client.fetch(url, method='POST', body=_anime_body(),
                                    headers=_json_headers(), raise_error=False, **auth_headers)
    second = await http_client.fetch(url, method='POST', body=_anime_body(),
                                     headers=_json_headers(), raise_error=False, **auth_headers)

    first_data = json.loads(first.body)
    second_data = json.loads(second.body)
    assert first.code == 201
    assert second.code == 202
    assert second_data['identifier'] == first_data['identifier']
    assert len(isolated_queue.queue) == 1


@pytest.mark.gen_test
async def test_bulk_anime_add_conflict_returns_mcp_allowed_outcome(
        http_client, create_url, auth_headers, isolated_queue, anime_client):
    isolated_queue.reserve_add_show(INDEXER_TVDBV2, 1234, '/anime/Atomic Anime', root_dir='/other')
    url = create_url('/anime/bulk-add')
    body = json.dumps({
        'defaults': {'source': 'myanimelist', 'root_dir': '/anime'},
        'items': [{'anime_id': 1}],
        'dry_run': False,
    })
    response = await http_client.fetch(
        url, method='POST', body=body, headers=_json_headers(), raise_error=False, **auth_headers
    )
    assert response.code == 200
    payload = json.loads(response.body)
    item = payload['results'][0]
    assert item['success'] is False
    assert item['action'] == 'conflict'
    assert item['outcome'] == 'error'


@pytest.mark.gen_test
async def test_crashed_add_job_unblocks_fresh_retry_and_path_list_normalization(
        http_client, create_url, auth_headers, isolated_queue):
    from datetime import datetime

    crashed, created = isolated_queue.reserve_add_show(
        INDEXER_TVDBV2, 1234, None, **SERIES_OPTIONS
    )
    assert created
    crashed.start_time = datetime.utcnow()
    crashed.inProgress = True
    crashed.success = None
    isolated_queue.queue.remove(crashed)
    isolated_queue.current_item = crashed

    url = create_url('/series')
    retried = await http_client.fetch(
        url, method='POST',
        body=json.dumps({
            'id': {'tvdb': '1234'},
            'options': {'rootDir': '/anime/', 'release': {}},
        }),
        headers=_json_headers(), raise_error=False, **auth_headers
    )
    assert retried.code == 201
    retried_id = json.loads(retried.body)['identifier']
    assert retried_id != crashed.identifier

    # Trailing slash and None vs [] release lists must reuse the pending job.
    reused = await http_client.fetch(
        url, method='POST',
        body=_series_body(1234, rootDir='/anime'),
        headers=_json_headers(), raise_error=False, **auth_headers
    )
    assert reused.code == 202
    assert json.loads(reused.body)['identifier'] == retried_id


def test_legacy_v1_and_trakt_callers_handle_reservation_exceptions(isolated_queue, monkeypatch):
    from medusa.schedulers import trakt_checker
    from medusa.server.api.v1 import core as v1_core

    isolated_queue.reserve_add_show(INDEXER_TVDBV2, 1234, '/shows/Example', root_dir='/shows')

    monkeypatch.setattr(app, 'ROOT_DIRS', ['0', '/other'])
    monkeypatch.setattr(app, 'QUALITY_DEFAULT', 0)
    monkeypatch.setattr(app, 'SEASON_FOLDERS_DEFAULT', True)
    monkeypatch.setattr(app, 'TRAKT_START_PAUSED', False)
    monkeypatch.setattr(trakt_checker.Show, 'find_by_id', lambda *a, **kw: None)
    # Must not raise DuplicateAddShowException or ShowAlreadyExistsException
    trakt_checker.TraktChecker.add_show(INDEXER_TVDBV2, 1234, 'Example', 5)

    monkeypatch.setattr(app, 'STATUS_DEFAULT', 5)
    monkeypatch.setattr(app, 'STATUS_DEFAULT_AFTER', 3)
    monkeypatch.setattr(app, 'ADD_SHOWS_WO_DIR', True)
    monkeypatch.setattr(v1_core.Show, 'find_by_id', lambda *a, **kw: None)
    monkeypatch.setattr(v1_core.helpers, 'make_dir', lambda *a, **kw: True)
    monkeypatch.setattr(v1_core.helpers, 'chmod_as_parent', lambda *a, **kw: None)

    cmd = v1_core.CMD_ShowAddExisting.__new__(v1_core.CMD_ShowAddExisting)
    cmd.indexerid = 1234
    cmd.location = '/other/Example'
    cmd.initial = []
    cmd.archive = []
    cmd.season_folders = 1
    cmd.subtitles = 0
    monkeypatch.setattr(cmd, '_get_language', lambda: 'en', raising=False)
    # Bypass indexer lookup by testing CMD_ShowAddNew / CMD_ShowAddExisting run path with mocked indexer
    monkeypatch.setattr(
        v1_core, 'indexerApi',
        lambda *a, **kw: SimpleNamespace(
            config={'id': INDEXER_TVDBV2},
            indexer=lambda *ia, **ikw: SimpleNamespace(search=lambda q, **sq: {'data': {'results': [{'name': 'Example', 'indexer': INDEXER_TVDBV2}]}}),
        ),
    )
    existing_show = SimpleNamespace(indexer=INDEXER_TVDBV2, indexerid=1234, series_id=1234, title='Example')
    monkeypatch.setattr(app, 'showList', [existing_show])

    # Run with indexer stubbed via direct SeriesIdentifier check in ShowQueue
    res_new = v1_core.CMD_ShowAddNew.__new__(v1_core.CMD_ShowAddNew)
    res_new.indexerid = 1234
    res_new.location = '/other'
    res_new.initial = []
    res_new.archive = []
    res_new.season_folders = 1
    res_new.lang = 'en'
    res_new.subtitles = 0
    res_new.anime = 0
    res_new.scene = 0
    res_new.status = None
    res_new.future_status = None

    monkeypatch.setattr(res_new, 'run', v1_core.CMD_ShowAddNew.run.__get__(res_new))
    monkeypatch.setattr(
        v1_core, 'indexerApi',
        lambda idx=None: SimpleNamespace(
            indexer=lambda *ia, **ikw: {'data': {'results': [{'name': 'Example', 'indexer': INDEXER_TVDBV2}]}}
        ),
    )
    out = res_new.run()
    assert out['result'] == 'failure'
