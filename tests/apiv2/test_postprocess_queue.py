# coding=utf-8
"""Regression coverage for atomic PostProcessQueue admission and lookup."""
from __future__ import unicode_literals

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from medusa import app
from medusa.process_tv import PostProcessQueueItem
from medusa.search.queue import PostProcessQueue

import pytest


async def _request(http_client, create_url, auth_headers, method, path, payload=None):
    kwargs = dict(auth_headers)
    kwargs['method'] = method
    if payload is not None:
        kwargs['body'] = json.dumps(payload)
        kwargs['headers'] = {'Content-Type': 'application/json'}
    return await http_client.fetch(create_url(path), raise_error=False, **kwargs)


@pytest.fixture
def postprocess_queue(monkeypatch):
    queue = PostProcessQueue()
    monkeypatch.setattr(app, 'post_processor_queue_scheduler', SimpleNamespace(action=queue))
    monkeypatch.setattr(app, 'PROCESS_METHOD', 'copy')
    monkeypatch.setattr(app, 'PROCESS_AUTOMATICALLY', False)
    monkeypatch.setattr(app, 'TV_DOWNLOAD_DIR', '')
    return queue


@pytest.mark.gen_test
async def test_post_admits_new_job_and_get_resolves_pending_uuid(
        http_client, create_url, auth_headers, postprocess_queue):
    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage/', 'resource': 'episode.mkv'}
    )
    assert response.code == 201
    payload = json.loads(response.body)
    identifier = payload['queueItem']['identifier']
    assert payload['status'] == 'success'
    assert len(postprocess_queue.queue) == 1
    assert postprocess_queue.queue[0].identifier == identifier

    item_response = await _request(
        http_client, create_url, auth_headers, 'GET', '/postprocess/{0}'.format(identifier)
    )
    assert item_response.code == 200
    item_payload = json.loads(item_response.body)
    assert item_payload['identifier'] == identifier
    assert item_payload['state'] == 'pending'

    list_response = await _request(
        http_client, create_url, auth_headers, 'GET', '/postprocess'
    )
    assert list_response.code == 200
    items = json.loads(list_response.body)
    assert [item['identifier'] for item in items] == [identifier]
    assert items[0]['state'] == 'pending'


@pytest.mark.gen_test
async def test_duplicate_pending_submission_returns_real_queued_uuid(
        http_client, create_url, auth_headers, postprocess_queue):
    first = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage/', 'resource': 'episode.mkv'}
    )
    assert first.code == 201
    first_id = json.loads(first.body)['queueItem']['identifier']

    second = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv'}
    )
    assert second.code == 202
    body = json.loads(second.body)
    assert body['status'] == 'already_queued'
    assert 'already queued' in body['message']
    assert body['queueItem']['identifier'] == first_id
    assert len(postprocess_queue.queue) == 1


@pytest.mark.gen_test
async def test_duplicate_running_submission_returns_running_uuid(
        http_client, create_url, auth_headers, postprocess_queue):
    first = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv'}
    )
    first_id = json.loads(first.body)['queueItem']['identifier']
    running = postprocess_queue.queue.pop(0)
    running.inProgress = True
    postprocess_queue.current_item = running

    second = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv'}
    )
    assert second.code == 202
    body = json.loads(second.body)
    assert body['status'] == 'already_running'
    assert 'already running' in body['message']
    assert body['queueItem']['identifier'] == first_id

    item_response = await _request(
        http_client, create_url, auth_headers, 'GET', '/postprocess/{0}'.format(first_id)
    )
    assert item_response.code == 200
    assert json.loads(item_response.body)['state'] == 'running'


@pytest.mark.gen_test
async def test_conflicting_submission_is_rejected_with_active_job_id(
        http_client, create_url, auth_headers, postprocess_queue):
    first = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv', 'force': False}
    )
    first_id = json.loads(first.body)['queueItem']['identifier']

    conflict = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv', 'force': True}
    )
    assert conflict.code == 409
    error = json.loads(conflict.body)['error']
    assert first_id in error
    assert 'force' in error
    assert len(postprocess_queue.queue) == 1
    assert postprocess_queue.queue[0].force is False

    method_conflict = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv', 'force': False, 'process_method': 'move'}
    )
    assert method_conflict.code == 409
    assert 'process_method' in json.loads(method_conflict.body)['error']

    priority_conflict = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv', 'force': False, 'is_priority': True}
    )
    # Unversioned priority is rejected before reservation.
    assert priority_conflict.code == 400
    assert 'is_priority' in json.loads(priority_conflict.body)['error']


@pytest.mark.gen_test
async def test_finished_job_allows_new_submission_and_keeps_history_lookup(
        http_client, create_url, auth_headers, postprocess_queue):
    first = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv'}
    )
    first_id = json.loads(first.body)['queueItem']['identifier']
    finished = postprocess_queue.queue.pop(0)
    finished.inProgress = False
    finished.success = True
    postprocess_queue.current_item = finished
    postprocess_queue.history.append(finished)

    second = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv'}
    )
    assert second.code == 201
    second_id = json.loads(second.body)['queueItem']['identifier']
    assert second_id != first_id
    assert len(postprocess_queue.queue) == 1

    old_response = await _request(
        http_client, create_url, auth_headers, 'GET', '/postprocess/{0}'.format(first_id)
    )
    assert old_response.code == 200
    assert json.loads(old_response.body)['state'] == 'finished'

    new_response = await _request(
        http_client, create_url, auth_headers, 'GET', '/postprocess/{0}'.format(second_id)
    )
    assert new_response.code == 200
    assert json.loads(new_response.body)['state'] == 'pending'


@pytest.mark.gen_test
async def test_failed_history_state_and_unknown_identifier_404(
        http_client, create_url, auth_headers, postprocess_queue):
    first = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'episode.mkv'}
    )
    first_id = json.loads(first.body)['queueItem']['identifier']
    failed = postprocess_queue.queue.pop(0)
    failed.inProgress = False
    failed.success = False
    postprocess_queue.history.append(failed)

    failed_response = await _request(
        http_client, create_url, auth_headers, 'GET', '/postprocess/{0}'.format(first_id)
    )
    assert failed_response.code == 200
    assert json.loads(failed_response.body)['state'] == 'failed'

    missing = await _request(
        http_client, create_url, auth_headers, 'GET', '/postprocess/00000000-0000-0000-0000-000000000000'
    )
    assert missing.code == 404


def test_queue_key_normalizes_separators_and_empty_resource():
    queue = PostProcessQueue()
    first = PostProcessQueueItem(
        path='stage/sub/', resource_name=None, process_method='copy', proc_type=''
    )
    second = PostProcessQueueItem(
        path='stage\\sub', resource_name='', process_method='copy', proc_type=''
    )
    third = PostProcessQueueItem(
        path='stage/other', resource_name='', process_method='copy', proc_type=''
    )

    assert queue.add_item(first) is first
    assert queue.add_item(second) is first
    assert queue.add_item(third) is third
    assert queue.queue == [first, third]


def test_add_item_returns_existing_and_raises_on_conflict():
    queue = PostProcessQueue()
    first = PostProcessQueueItem(path='/stage', resource_name='a.mkv', process_method='copy', proc_type='')
    same = PostProcessQueueItem(path='/stage', resource_name='a.mkv', process_method='copy', proc_type='')
    conflicting = PostProcessQueueItem(
        path='/stage', resource_name='a.mkv', process_method='move', proc_type=''
    )

    assert queue.add_item(first) is first
    assert queue.add_item(same) is first
    with pytest.raises(ValueError, match=first.identifier):
        queue.add_item(conflicting)


def test_reserve_item_is_atomic_under_concurrency():
    queue = PostProcessQueue()
    workers = 12
    barrier = threading.Barrier(workers)

    def reserve(index):
        item = PostProcessQueueItem(
            path='/stage', resource_name='race.mkv', process_method='copy', proc_type=''
        )
        barrier.wait()
        return queue.reserve_item(item)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(reserve, range(workers)))

    statuses = [result[0] for result in results]
    assert statuses.count('queued') == 1
    assert statuses.count('already_queued') == workers - 1
    queued_id = next(result[1].identifier for result in results if result[0] == 'queued')
    assert all(result[1].identifier == queued_id for result in results)
    assert len(queue.queue) == 1


def test_download_handler_check_postprocess_survives_active_conflict(monkeypatch):
    from medusa.schedulers import download_handler as dh_module

    queue = PostProcessQueue()
    manual_job = PostProcessQueueItem(
        path='/stage', resource_name='first.mkv', process_method='copy', proc_type=''
    )
    assert queue.reserve_item(manual_job)[0] == 'queued'

    monkeypatch.setattr(app, 'post_processor_queue_scheduler', SimpleNamespace(action=queue))
    monkeypatch.setattr(app, 'TORRENT_METHOD', 'qbittorrent')
    monkeypatch.setattr(app, 'NZB_METHOD', 'sabnzbd')
    monkeypatch.setattr(dh_module.Show, 'find_by_id', lambda *a, **kw: None)

    rows = [
        {'info_hash': 'h1', 'resource': 'first.mkv', 'client_status': 0, 'provider': 'P',
         'part_of_batch': False, 'indexer_id': 1, 'showid': 10, 'season': 1, 'episode': 1},
        {'info_hash': 'h2', 'resource': 'second.mkv', 'client_status': 0, 'provider': 'P',
         'part_of_batch': False, 'indexer_id': 1, 'showid': 10, 'season': 1, 'episode': 2},
    ]
    fake_db = SimpleNamespace(
        select=lambda query, args=None: (
            rows if 'provider_type = ?' in query
            else [r for r in rows if args and r['info_hash'] == args[0]]
        )
    )
    monkeypatch.setattr(dh_module.db, 'DBConnection', lambda *a, **kw: fake_db)

    status_1 = dh_module.ClientStatus(status_string='Completed')
    status_1.destination = '/stage'
    status_1.resource = 'first.mkv'
    status_2 = dh_module.ClientStatus(status_string='Completed')
    status_2.destination = '/stage'
    status_2.resource = 'second.mkv'
    statuses = {'h1': status_1, 'h2': status_2}

    client = SimpleNamespace(get_status=lambda info_hash: statuses[info_hash])
    monkeypatch.setattr(dh_module, 'GenericClient', type(client))

    worker = dh_module.DownloadHandler()
    worker._check_postprocess(client)

    assert len(queue.queue) == 2
    assert queue.queue[0] is manual_job
    assert queue.queue[1].resource_name == 'second.mkv'


def test_home_postprocess_run_async_returns_real_uuid_and_handles_conflict(monkeypatch):
    from medusa.server.web.home.post_process import HomePostProcess

    queue = PostProcessQueue()
    monkeypatch.setattr(app, 'post_processor_queue_scheduler', SimpleNamespace(action=queue))

    handler = HomePostProcess.__new__(HomePostProcess)
    status_calls = []
    handler.set_status = lambda status_code, reason=None: status_calls.append(status_code)

    first = json.loads(handler.processEpisode(
        proc_dir='/stage', nzbName='ep.mkv', process_method='copy',
        force='0', is_priority='0', delete_on='0', failed='0', proc_type='auto',
        ignore_subs='0', run_async='1',
    ))
    assert first['status'] == 'success'
    first_id = first['queueItem']['identifier']
    assert len(queue.queue) == 1
    assert queue.queue[0].identifier == first_id

    duplicate = json.loads(handler.processEpisode(
        proc_dir='/stage', nzbName='ep.mkv', process_method='copy',
        force='0', is_priority='0', delete_on='0', failed='0', proc_type='auto',
        ignore_subs='0', run_async='1',
    ))
    assert duplicate['status'] == 'already_queued'
    assert duplicate['queueItem']['identifier'] == first_id
    assert len(queue.queue) == 1

    conflict = json.loads(handler.processEpisode(
        proc_dir='/stage', nzbName='ep.mkv', process_method='copy',
        force='1', is_priority='0', delete_on='0', failed='0', proc_type='auto',
        ignore_subs='0', run_async='1',
    ))
    assert status_calls == [409]
    assert conflict['status'] == 'conflict'
    assert first_id in conflict['message']
    assert len(queue.queue) == 1


@pytest.mark.gen_test
async def test_postprocess_v2_fallback_add_item_includes_location_identifier(
        http_client, create_url, auth_headers, monkeypatch):
    class _LegacyQueue(object):
        def __init__(self):
            self.queue = []

        def add_item(self, item):
            self.queue.append(item)
            return item

    legacy_queue = _LegacyQueue()
    monkeypatch.setattr(app, 'post_processor_queue_scheduler', SimpleNamespace(action=legacy_queue))
    monkeypatch.setattr(app, 'PROCESS_METHOD', 'copy')
    monkeypatch.setattr(app, 'PROCESS_AUTOMATICALLY', False)
    monkeypatch.setattr(app, 'TV_DOWNLOAD_DIR', '')

    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'legacy.mkv'}
    )
    assert response.code == 201
    identifier = json.loads(response.body)['queueItem']['identifier']
    assert response.headers['Location'].endswith('/postprocess/{0}'.format(identifier))
