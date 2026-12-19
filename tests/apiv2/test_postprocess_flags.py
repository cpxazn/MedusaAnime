# coding=utf-8
"""Regression coverage for independent postprocess flag parsing and dir fallback."""
from __future__ import unicode_literals

import itertools
import json
from types import SimpleNamespace

from medusa import app
from medusa.search.queue import PostProcessQueue

import pytest


BOOL_FLAGS = ('force', 'is_priority', 'delete_on', 'failed', 'ignore_subs')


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
    # These app settings validate inside their property setters, so patch the
    # underlying attributes to keep the request-handler view deterministic.
    monkeypatch.setattr(app, '_PROCESS_AUTOMATICALLY', False)
    monkeypatch.setattr(app, '_TV_DOWNLOAD_DIR', '')
    return queue


@pytest.mark.gen_test
async def test_every_boolean_flag_pair_is_parsed_independently(
        http_client, create_url, auth_headers, postprocess_queue):
    """Each flag must reflect only its own request key (is_priority/ignore_subs coupling guard)."""
    for index, combo in enumerate(itertools.product([False, True], repeat=len(BOOL_FLAGS))):
        resource = 'combo-{0:02d}.mkv'.format(index)
        payload = {'proc_dir': '/stage', 'resource': resource}
        payload.update(dict(zip(BOOL_FLAGS, combo)))

        response = await _request(
            http_client, create_url, auth_headers, 'POST', '/postprocess', payload
        )
        if payload['is_priority']:
            assert response.code == 400
            assert not any(item.resource_name == resource for item in postprocess_queue.queue)
            continue
        assert response.code == 201, (resource, response.code, response.body)
        body = json.loads(response.body)
        for flag, value in zip(BOOL_FLAGS, combo):
            assert body['queueItem']['config'][flag] is value, (resource, flag, combo)

        queued = [item for item in postprocess_queue.queue if item.resource_name == resource]
        assert len(queued) == 1
        for flag, value in zip(BOOL_FLAGS, combo):
            assert getattr(queued[0], flag) is value, (resource, flag, combo)


@pytest.mark.gen_test
async def test_omitted_flags_default_to_false(
        http_client, create_url, auth_headers, postprocess_queue):
    """Omitted flags keep their existing False defaults; priority is never implicit."""
    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'defaults.mkv'}
    )
    assert response.code == 201
    config = json.loads(response.body)['queueItem']['config']
    for flag in BOOL_FLAGS:
        assert config[flag] is False


@pytest.mark.gen_test
async def test_malformed_booleans_are_rejected_before_enqueue(
        http_client, create_url, auth_headers, postprocess_queue):
    """Any non-JSON-boolean flag value is a 400 and must not enqueue or reserve."""
    for flag in BOOL_FLAGS:
        for bad_value in ('true', '1', 1, 0, None, [], {}):
            payload = {'proc_dir': '/stage', 'resource': 'bad-{0}.mkv'.format(flag)}
            payload[flag] = bad_value
            response = await _request(
                http_client, create_url, auth_headers, 'POST', '/postprocess', payload
            )
            assert response.code == 400, (flag, bad_value, response.code, response.body)
        assert len(postprocess_queue.queue) == 0, flag


@pytest.mark.gen_test
async def test_missing_proc_dir_uses_configured_download_dir(
        http_client, create_url, auth_headers, postprocess_queue, monkeypatch):
    """The configured fallback must actually be used instead of an unconditional 400."""
    monkeypatch.setattr(app, '_PROCESS_AUTOMATICALLY', True)
    monkeypatch.setattr(app, '_TV_DOWNLOAD_DIR', '/downloads')

    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'resource': 'fallback.mkv'}
    )
    assert response.code == 201, (response.code, response.body)
    assert json.loads(response.body)['queueItem']['config']['path'] == '/downloads'
    assert len(postprocess_queue.queue) == 1
    assert postprocess_queue.queue[0].path == '/downloads'


@pytest.mark.gen_test
async def test_missing_proc_dir_rejected_when_still_missing(
        http_client, create_url, auth_headers, postprocess_queue, monkeypatch):
    """Only a still-missing directory is rejected; both unconfigured variants 400."""
    for automatically, download_dir in ((False, '/downloads'), (True, '')):
        monkeypatch.setattr(app, '_PROCESS_AUTOMATICALLY', automatically)
        monkeypatch.setattr(app, '_TV_DOWNLOAD_DIR', download_dir)

        response = await _request(
            http_client, create_url, auth_headers, 'POST', '/postprocess',
            {'resource': 'nowhere.mkv'}
        )
        assert response.code == 400, (automatically, download_dir, response.body)
        assert 'proc_dir' in json.loads(response.body)['error']
    assert len(postprocess_queue.queue) == 0


@pytest.mark.gen_test
async def test_explicit_proc_dir_wins_over_configured_dir(
        http_client, create_url, auth_headers, postprocess_queue, monkeypatch):
    monkeypatch.setattr(app, '_PROCESS_AUTOMATICALLY', True)
    monkeypatch.setattr(app, '_TV_DOWNLOAD_DIR', '/downloads')

    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/postprocess',
        {'proc_dir': '/stage', 'resource': 'explicit.mkv'}
    )
    assert response.code == 201
    assert json.loads(response.body)['queueItem']['config']['path'] == '/stage'


@pytest.mark.gen_test
@pytest.mark.parametrize('field', ['proc_dir', 'resource'])
async def test_invalid_target_never_queues_a_scan(
        http_client, create_url, auth_headers, postprocess_queue, monkeypatch, field):
    monkeypatch.setattr(app, '_PROCESS_AUTOMATICALLY', True)
    monkeypatch.setattr(app, '_TV_DOWNLOAD_DIR', '/downloads')
    for invalid in (False, 0, [], {}, None, True, 1, ['a'], {'a': 1}, '   ', 'a\x00b'):
        for options in ({}, {'proc_dir': '/stage', 'is_priority': True}):
            payload = dict(options)
            payload[field] = invalid
            response = await _request(http_client, create_url, auth_headers, 'POST', '/postprocess', payload)
            assert response.code == 400, (field, invalid, response.body)
            assert not postprocess_queue.queue


@pytest.mark.gen_test
@pytest.mark.parametrize('option', ['is_priority', 'delete_on', 'failed', 'force', 'proc_type', 'process_method'])
async def test_risky_options_require_explicit_directory(
        http_client, create_url, auth_headers, postprocess_queue, monkeypatch, option):
    monkeypatch.setattr(app, '_PROCESS_AUTOMATICALLY', True)
    monkeypatch.setattr(app, '_TV_DOWNLOAD_DIR', '/downloads')
    for target in ({}, {'proc_dir': '', 'resource': 'job.nzb'}, {'resource': 'one.mkv'}):
        value = {'proc_type': 'failed', 'process_method': 'move'}.get(option, True)
        payload = {**target, option: value}
        response = await _request(http_client, create_url, auth_headers, 'POST', '/postprocess', payload)
        assert response.code == 400, (option, response.body)
        assert not postprocess_queue.queue
