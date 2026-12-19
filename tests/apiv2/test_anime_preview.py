# coding=utf-8
"""Tests for preview (dry_run) and boolean flag validation on anime add endpoints.

Covers P1 ADD-01: a preview request must never enqueue work, malformed boolean
flags must be rejected before any queue admission, and legitimate absent /
explicit-false / bulk boolean-true behaviour is preserved.
"""
from __future__ import unicode_literals

import contextlib
import json
from unittest.mock import MagicMock, patch

from medusa import app
from medusa.clients.anime import AnimeSeries
from medusa.server.api.v2.anime import AnimeHandler

import pytest

MALFORMED_FLAGS = [
    pytest.param(None, id='null'),
    pytest.param(1, id='int-one'),
    pytest.param(0, id='int-zero'),
    pytest.param('true', id='string-true'),
    pytest.param('false', id='string-false'),
    pytest.param('1', id='string-one'),
    pytest.param('true ', id='string-true-padded'),
    pytest.param([True], id='list'),
]


def _make_anime(**kwargs):
    defaults = dict(anime_id=1, source='livechart', tvdb_id=666)
    defaults.update(kwargs)
    return AnimeSeries(**defaults)


@contextlib.contextmanager
def mocked_add():
    """Patch the anime client and show queue with call-tracking mocks."""
    client = MagicMock()
    client.get_details.return_value = _make_anime()
    queue_item = MagicMock()
    queue_item.to_json = {'show_id': 1}
    scheduler = MagicMock()
    scheduler.action.addShow.return_value = queue_item

    with patch.object(AnimeHandler, '_get_client', return_value=client), \
            patch('medusa.server.api.v2.anime.find_owned_tvdb_series', return_value=None), \
            patch('medusa.server.api.v2.anime.mapped_tvdb_id', return_value=666), \
            patch.object(app, 'show_queue_scheduler', scheduler):
        yield client, scheduler


async def _post_json(http_client, create_url, url, payload, **query):
    response = await http_client.fetch(
        create_url(url, **query),
        method='POST',
        body=json.dumps(payload),
        headers={'Content-Type': 'application/json'},
        raise_error=False,
    )
    return response


# ---------------------------------------------------------------------------
# POST /anime/add — single add does not support preview and must say so
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_single_add_preview_true_is_rejected_without_admission(http_client, create_url):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/add',
            {'anime_id': 1, 'source': 'livechart', 'root_dir': '/anime', 'dry_run': True},
        )

    assert response.code == 400
    data = json.loads(response.body)
    assert 'bulk-add' in data['error']
    client.get_details.assert_not_called()
    scheduler.action.addShow.assert_not_called()


@pytest.mark.gen_test
async def test_single_add_preview_false_still_executes(http_client, create_url):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/add',
            {'anime_id': 1, 'source': 'livechart', 'root_dir': '/anime', 'dry_run': False},
        )

    assert response.code == 201
    scheduler.action.addShow.assert_called_once()


@pytest.mark.gen_test
async def test_single_add_preview_absent_still_executes(http_client, create_url):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/add',
            {'anime_id': 1, 'source': 'livechart', 'root_dir': '/anime'},
        )

    assert response.code == 201
    scheduler.action.addShow.assert_called_once()


@pytest.mark.gen_test
@pytest.mark.parametrize('flag_value', MALFORMED_FLAGS)
async def test_single_add_malformed_dry_run_rejected_before_any_work(http_client, create_url, flag_value):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/add',
            {'anime_id': 1, 'source': 'livechart', 'root_dir': '/anime', 'dry_run': flag_value},
        )

    assert response.code == 400
    data = json.loads(response.body)
    assert 'dry_run' in data['error']
    client.get_details.assert_not_called()
    scheduler.action.addShow.assert_not_called()


@pytest.mark.gen_test
@pytest.mark.parametrize('flag_value', MALFORMED_FLAGS)
async def test_single_add_malformed_verify_rejected_before_any_work(http_client, create_url, flag_value):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/add',
            {'anime_id': 1, 'source': 'livechart', 'verify': flag_value},
        )

    assert response.code == 400
    data = json.loads(response.body)
    assert 'verify' in data['error']
    client.get_details.assert_not_called()
    scheduler.action.addShow.assert_not_called()


@pytest.mark.gen_test
async def test_single_add_preview_via_query_is_rejected_without_admission(http_client, create_url):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/add',
            {'anime_id': 1, 'source': 'livechart', 'root_dir': '/anime'},
            dry_run='true',
        )

    assert response.code == 400
    data = json.loads(response.body)
    assert 'body' in data['error']
    scheduler.action.addShow.assert_not_called()


# ---------------------------------------------------------------------------
# POST /anime/bulk-add — strict top-level booleans, preview never enqueues
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_bulk_add_boolean_preview_queues_nothing(http_client, create_url):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/bulk-add',
            {
                'defaults': {'source': 'livechart', 'root_dir': '/anime'},
                'items': [{'anime_id': 1}],
                'dry_run': True,
            },
        )

    assert response.code == 200
    data = json.loads(response.body)
    assert data['dryRun'] is True
    assert data['results'][0]['action'] == 'would_add'
    assert data['results'][0]['outcome'] == 'ready_to_add'
    scheduler.action.addShow.assert_not_called()


@pytest.mark.gen_test
async def test_bulk_add_preview_absent_executes(http_client, create_url):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/bulk-add',
            {
                'defaults': {'source': 'livechart', 'root_dir': '/anime'},
                'items': [{'anime_id': 1}],
            },
        )

    assert response.code == 200
    data = json.loads(response.body)
    assert data['dryRun'] is False
    assert data['successes'] == 1
    scheduler.action.addShow.assert_called_once()


@pytest.mark.gen_test
async def test_bulk_add_preview_false_executes(http_client, create_url):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/bulk-add',
            {
                'defaults': {'source': 'livechart', 'root_dir': '/anime'},
                'items': [{'anime_id': 1}],
                'dry_run': False,
            },
        )

    assert response.code == 200
    data = json.loads(response.body)
    assert data['dryRun'] is False
    assert data['successes'] == 1
    scheduler.action.addShow.assert_called_once()


@pytest.mark.gen_test
@pytest.mark.parametrize('flag_value', MALFORMED_FLAGS)
async def test_bulk_add_malformed_dry_run_rejected_before_any_work(http_client, create_url, flag_value):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/bulk-add',
            {
                'defaults': {'source': 'livechart', 'root_dir': '/anime'},
                'items': [{'anime_id': 1}],
                'dry_run': flag_value,
            },
        )

    assert response.code == 400
    data = json.loads(response.body)
    assert 'dry_run' in data['error']
    client.get_details.assert_not_called()
    scheduler.action.addShow.assert_not_called()


@pytest.mark.gen_test
@pytest.mark.parametrize('flag_value', MALFORMED_FLAGS)
async def test_bulk_add_malformed_verify_rejected_before_any_work(http_client, create_url, flag_value):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/bulk-add',
            {
                'defaults': {'source': 'livechart', 'root_dir': '/anime'},
                'items': [{'anime_id': 1}],
                'verify': flag_value,
            },
        )

    assert response.code == 400
    data = json.loads(response.body)
    assert 'verify' in data['error']
    client.get_details.assert_not_called()
    scheduler.action.addShow.assert_not_called()


@pytest.mark.gen_test
async def test_bulk_add_preview_via_query_is_rejected_without_admission(http_client, create_url):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/bulk-add',
            {
                'defaults': {'source': 'livechart', 'root_dir': '/anime'},
                'items': [{'anime_id': 1}],
            },
            dry_run='true',
        )

    assert response.code == 400
    data = json.loads(response.body)
    assert 'body' in data['error']
    client.get_details.assert_not_called()
    scheduler.action.addShow.assert_not_called()


@pytest.mark.gen_test
@pytest.mark.parametrize('flag', ['dry_run', 'verify'])
async def test_bulk_add_flags_in_defaults_rejected(http_client, create_url, flag):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/bulk-add',
            {
                'defaults': {'source': 'livechart', 'root_dir': '/anime', flag: True},
                'items': [{'anime_id': 1}],
            },
        )

    assert response.code == 400
    data = json.loads(response.body)
    assert flag in data['error']
    client.get_details.assert_not_called()
    scheduler.action.addShow.assert_not_called()


@pytest.mark.gen_test
@pytest.mark.parametrize('flag_value', [True, False, 'true', '1', None])
async def test_bulk_add_item_level_preview_flag_never_queues(http_client, create_url, flag_value):
    with mocked_add() as (client, scheduler):
        response = await _post_json(
            http_client, create_url, '/anime/bulk-add',
            {
                'defaults': {'source': 'livechart', 'root_dir': '/anime'},
                'items': [{'anime_id': 1}, {'anime_id': 2, 'dry_run': flag_value}],
            },
        )

    assert response.code == 200
    data = json.loads(response.body)
    assert data['results'][1]['success'] is False
    assert data['results'][1]['outcome'] == 'invalid'
    assert 'dry_run' in data['results'][1]['error']
    # Only the flag-free item may reach the queue.
    assert scheduler.action.addShow.call_count == 1
    assert data['results'][0]['success'] is True


@pytest.mark.gen_test
@pytest.mark.parametrize('endpoint', ['/anime/add', '/anime/bulk-add'])
@pytest.mark.parametrize('body', ['{', '[{"dry_run":true}]', '"preview"'])
async def test_invalid_request_body_is_a_client_error(http_client, create_url, endpoint, body):
    with mocked_add() as (client, scheduler):
        response = await http_client.fetch(create_url(endpoint), method='POST', body=body,
                                           headers={'Content-Type': 'application/json'}, raise_error=False)
    assert response.code == 400
    client.get_details.assert_not_called()
    scheduler.action.addShow.assert_not_called()
