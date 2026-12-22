# coding=utf-8
"""Regression tests for episode PATCH validation and atomic persistence."""
from __future__ import unicode_literals

import json
import shutil
import sqlite3
from datetime import date

from medusa import app, db, scene_exceptions, ws
from medusa.common import (
    ARCHIVED,
    DOWNLOADED,
    FAILED,
    IGNORED,
    INVALID,
    Quality,
    SKIPPED,
    SNATCHED,
    SNATCHED_BEST,
    SNATCHED_PROPER,
    SUBTITLED,
    UNAIRED,
    UNSET,
    WANTED,
    statusStrings,
)
from medusa.databases import cache_db, main_db
from medusa.indexers.config import INDEXER_TVDBV2
from medusa.indexers.exceptions import IndexerError
from medusa.tv.episode import Episode, RelativeNumber
from medusa.tv.series import Series

import pytest


class _OfflineIndexerApi(object):
    """Interrupt external indexer transport during missing-episode lookups."""

    def __getitem__(self, key):
        raise IndexerError('indexer transport disabled in tests')


@pytest.fixture(scope='session')
def episode_schema_template(tmp_path_factory):
    """Build the pristine SQLite schema once; each test gets its own file copy."""
    template_dir = tmp_path_factory.mktemp('episode_schema')
    old_values = {
        'DATA_DIR': app.DATA_DIR,
        'APPLICATION_DB': app.APPLICATION_DB,
        'CACHE_DIR': app.CACHE_DIR,
        'SYS_ENCODING': app.SYS_ENCODING,
        'SUBTITLES_DIR': app.SUBTITLES_DIR,
    }
    app.DATA_DIR = str(template_dir)
    app.APPLICATION_DB = 'main.db'
    app.CACHE_DIR = str(template_dir / 'cache')
    app.SYS_ENCODING = 'utf-8'
    app.SUBTITLES_DIR = ''
    main_name = 'template_main.db'
    cache_name = 'template_cache.db'
    try:
        db.upgradeDatabase(db.DBConnection(main_name), main_db.InitialSchema)
        db.upgradeDatabase(db.DBConnection(cache_name), cache_db.InitialSchema)
    finally:
        for name in (main_name, cache_name):
            connection = db.db_cons.pop(name, None)
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
            db.db_locks.pop(name, None)
        for key, value in old_values.items():
            setattr(app, key, value)

    return template_dir / main_name, template_dir / cache_name


@pytest.fixture
def episode_patch_env(tmp_path, monkeypatch, episode_schema_template):
    """Expose a real SQLite-backed Series/Episode model to the API handler."""
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    db_path = data_dir / 'main.db'
    template_main, template_cache = episode_schema_template
    shutil.copyfile(str(template_main), str(db_path))
    shutil.copyfile(str(template_cache), str(data_dir / 'cache.db'))

    monkeypatch.setattr(app, 'DATA_DIR', str(data_dir))
    monkeypatch.setattr(app, 'APPLICATION_DB', 'main.db')
    monkeypatch.setattr(app, 'SYS_ENCODING', 'utf-8')
    monkeypatch.setattr(app, 'SUBTITLES_DIR', '')
    monkeypatch.setattr(app, 'CREATE_MISSING_SHOW_DIRS', False)
    monkeypatch.setattr(app, 'ADD_SHOWS_WO_DIR', False)
    monkeypatch.setattr(app, 'CACHE_DIR', str(data_dir / 'cache'))
    monkeypatch.setattr(app, 'QUALITY_DEFAULT', Quality.HDTV)
    monkeypatch.setattr(app, 'SEASON_FOLDERS_DEFAULT', 0)
    monkeypatch.setattr(app, 'SUBTITLES_DEFAULT', 0)
    monkeypatch.setattr(app, 'SUBTITLES_MULTI', 0)
    monkeypatch.setattr(app, 'AIRDATE_EPISODES', False)
    monkeypatch.setattr(app, 'metadata_provider_dict', {})
    monkeypatch.setattr(app, 'showList', [])
    monkeypatch.setattr(db, 'db_cons', {})
    monkeypatch.setattr(db, 'db_locks', {})

    series = Series(INDEXER_TVDBV2, 123, quality=Quality.HDTV, season_folders=0, enabled_subtitles=0)
    series.name = 'Example Show'
    series.start_year = 2024
    series._location = ''
    series.indexer_api = _OfflineIndexerApi()
    series.save_to_db()
    series.reset_dirty()
    monkeypatch.setattr(app, 'showList', [series])

    save_calls = []
    original_save = Episode.save_to_db

    def recording_save(episode_self):
        save_calls.append((episode_self.season, episode_self.episode))
        return original_save(episode_self)

    monkeypatch.setattr(Episode, 'save_to_db', recording_save)

    ws_events = []
    original_message = ws.Message

    class RecordingMessage(original_message):
        def push(self):
            ws_events.append((self.event, self.data))

    monkeypatch.setattr(ws, 'Message', RecordingMessage)

    def add_episode(season, episode_number, status=SKIPPED, quality=Quality.SDTV,
                    watched=False, cached=False, absolute_number=0):
        connection = db.DBConnection()
        connection.action(
            'INSERT INTO tv_episodes (indexer, showid, indexerid, season, episode, name, '
            'description, airdate, hasnfo, hastbn, status, quality, location, file_size, '
            'release_name, subtitles, subtitles_searchcount, subtitles_lastsearch, is_proper, '
            'scene_season, scene_episode, absolute_number, scene_absolute_number, version, '
            'release_group, manually_searched, watched) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (series.indexer, series.series_id, series.series_id, season, episode_number,
             'Episode {0}'.format(episode_number), '', 1, 0, 0, status, quality, '', 0, '',
             '', 0, '', 0, None, 0, absolute_number, 0, 0, '', 0, int(watched)),
        )
        episode = Episode(series, season, episode_number)
        if cached:
            series.episodes.setdefault(season, {})[episode_number] = episode
        return episode

    def persisted(season, episode_number):
        connection = sqlite3.connect(str(db_path))
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                'SELECT * FROM tv_episodes '
                'WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?',
                (series.indexer, series.series_id, season, episode_number)
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            connection.close()

    def raw_update(season, episode_number, **fields):
        assignments = ', '.join('{0} = ?'.format(key) for key in fields)
        args = list(fields.values()) + [series.indexer, series.series_id, season, episode_number]
        connection = sqlite3.connect(str(db_path))
        try:
            connection.execute(
                'UPDATE tv_episodes SET ' + assignments +
                ' WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?',
                args
            )
            connection.commit()
        finally:
            connection.close()

    def episode_count():
        connection = sqlite3.connect(str(db_path))
        try:
            return connection.execute('SELECT COUNT(*) FROM tv_episodes').fetchone()[0]
        finally:
            connection.close()

    yield {
        'series': series,
        'add_episode': add_episode,
        'persisted': persisted,
        'raw_update': raw_update,
        'episode_count': episode_count,
        'db_path': db_path,
        'save_calls': save_calls,
        'ws_events': ws_events,
    }

    for connection in list(db.db_cons.values()):
        try:
            connection.close()
        except Exception:
            pass


async def patch_episodes(http_client, create_url, auth_headers, path, body):
    return await http_client.fetch(
        create_url(path), method='PATCH', body=json.dumps(body),
        headers={'Content-Type': 'application/json'}, raise_error=False, **auth_headers
    )


async def patch_episodes_raw(http_client, create_url, auth_headers, path, body):
    return await http_client.fetch(
        create_url(path), method='PATCH', body=body,
        headers={'Content-Type': 'application/json'}, raise_error=False, **auth_headers
    )


async def request_episode(http_client, create_url, auth_headers, method, path):
    return await http_client.fetch(
        create_url(path), method=method, raise_error=False, **auth_headers
    )


@pytest.mark.gen_test
@pytest.mark.parametrize('invalid_status', [
    999, 8, -3, True, '3', None, INVALID, UNSET, UNAIRED, SNATCHED,
    SNATCHED_PROPER, SUBTITLED, SNATCHED_BEST,
])
async def test_single_patch_rejects_invalid_status_without_persisting(
        episode_patch_env, http_client, create_url, auth_headers, invalid_status):
    """Invalid and internal raw statuses must be rejected before mutating or writing."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': invalid_status}
    )

    assert response.code == 400
    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
@pytest.mark.parametrize('current_status, target_status', [
    (SKIPPED, ARCHIVED),
    (WANTED, ARCHIVED),
    (SKIPPED, FAILED),
    (WANTED, FAILED),
    (IGNORED, FAILED),
    (UNAIRED, SKIPPED),
    (UNSET, WANTED),
    (INVALID, WANTED),
])
async def test_single_patch_rejects_unsupported_status_transitions(
        episode_patch_env, http_client, create_url, auth_headers, current_status, target_status):
    """Transitions outside the Web UI/MCP policy are rejected without persistence."""
    episode = episode_patch_env['add_episode'](1, 1, status=current_status)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': target_status}
    )

    assert response.code == 400
    assert episode_patch_env['persisted'](1, 1)['status'] == current_status
    assert episode.status == current_status
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
@pytest.mark.parametrize('current_status, target_status, expected_name', [
    (SKIPPED, WANTED, 'wanted'),
    (WANTED, DOWNLOADED, 'downloaded'),
    (WANTED, SKIPPED, 'skipped'),
    (SKIPPED, IGNORED, 'ignored'),
    (DOWNLOADED, ARCHIVED, 'archived'),
    (SNATCHED, FAILED, 'failed'),
    (SNATCHED_PROPER, FAILED, 'failed'),
    (SNATCHED_BEST, FAILED, 'failed'),
    (DOWNLOADED, FAILED, 'failed'),
    (ARCHIVED, FAILED, 'failed'),
    (UNAIRED, WANTED, 'wanted'),
])
async def test_single_patch_accepts_ui_and_mcp_status_targets(
        episode_patch_env, http_client, create_url, auth_headers,
        current_status, target_status, expected_name, monkeypatch):
    """Supported UI/MCP targets persist and render through the real serializer."""
    monkeypatch.setattr(app, 'USE_FAILED_DOWNLOADS', True)
    episode_patch_env['add_episode'](1, 1, status=current_status)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': target_status}
    )

    assert response.code == 200
    assert json.loads(response.body) == {'status': target_status}
    assert episode_patch_env['persisted'](1, 1)['status'] == target_status
    assert episode_patch_env['save_calls'] == []
    assert [event[0] for event in episode_patch_env['ws_events']] == ['episodeUpdated']
    assert episode_patch_env['ws_events'][0][1]['status'] == statusStrings[target_status]
    stored = Episode(episode_patch_env['series'], 1, 1)
    assert stored.status_name == statusStrings[target_status]
    assert stored.status_name.lower() == expected_name


@pytest.mark.gen_test
@pytest.mark.parametrize('invalid_quality', [
    6, 131072, 3, 40, 192, -1, True, '2', None,
])
async def test_single_patch_rejects_non_scalar_quality_masks(
        episode_patch_env, http_client, create_url, auth_headers, invalid_quality):
    """Combined profile/bitmask values must not save as an episode quality."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED, quality=Quality.SDTV)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'quality': invalid_quality}
    )

    assert response.code == 400
    assert episode_patch_env['persisted'](1, 1)['quality'] == Quality.SDTV
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
@pytest.mark.parametrize('target_quality', [
    Quality.NA, Quality.SDTV, Quality.FULLHDTV, Quality.FULLHDWEBDL, Quality.UHD_8K_BLURAY,
])
async def test_single_patch_accepts_scalar_quality_and_serializes(
        episode_patch_env, http_client, create_url, auth_headers, target_quality):
    """A single saved quality value remains renderable as quality_name."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED, quality=Quality.SDTV)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'quality': target_quality}
    )

    assert response.code == 200
    assert episode_patch_env['persisted'](1, 1)['quality'] == target_quality
    stored = Episode(episode_patch_env['series'], 1, 1)
    assert stored.quality_name == Quality.qualityStrings[target_quality]


@pytest.mark.gen_test
async def test_single_patch_rejects_unknown_field_atomically(
        episode_patch_env, http_client, create_url, auth_headers):
    """A supported field must not persist when a sibling field is unsupported."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': WANTED, 'unsupported': True}
    )

    assert response.code == 400
    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
async def test_single_patch_rejects_raw_empty_and_colliding_structures(
        episode_patch_env, http_client, create_url, auth_headers):
    """Raw flat payloads must be non-empty and structurally valid before flattening."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)

    for body in (
        {},
        {'status': WANTED, 'bad': {}},
        {'status': {}},
        {'bad': 1, 'bad.x': 2},
        {'status': WANTED, 'bad': {}, 'bad.x': 2},
    ):
        response = await patch_episodes(
            http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01', body
        )
        assert response.code == 400, body

    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
@pytest.mark.parametrize('raw_body', ['{', '{"status": 3', 'not json', '[]'])
async def test_single_patch_rejects_malformed_json_cleanly(
        episode_patch_env, http_client, create_url, auth_headers, raw_body):
    """Malformed JSON returns 400 and never saves; it must not escape as a 500."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)

    response = await patch_episodes_raw(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01', raw_body
    )

    assert response.code == 400
    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED

    response = await patch_episodes_raw(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes', raw_body
    )

    assert response.code == 400
    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
async def test_multi_patch_rejects_empty_payload(
        episode_patch_env, http_client, create_url, auth_headers):
    """An empty multi-PATCH request has no fields to apply and is rejected."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes', {}
    )

    assert response.code == 400
    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
async def test_single_patch_missing_episode_is_not_created(
        episode_patch_env, http_client, create_url, auth_headers):
    """An absent valid episode slug must be 404 and must not insert a row."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e99',
        {'status': WANTED}
    )

    assert response.code == 404
    assert episode_patch_env['persisted'](1, 99) is None
    assert episode_patch_env['episode_count']() == 1
    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
@pytest.mark.parametrize('path', [
    '/series/tvdb123junk/episodes/s01e01',
    '/series/tvdb123/episodes/s01e01-tail',
])
async def test_single_patch_rejects_non_complete_identifiers(
        episode_patch_env, http_client, create_url, auth_headers, path):
    """Trailing junk must not fall back to a valid parent or child identifier."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)

    response = await patch_episodes(
        http_client, create_url, auth_headers, path, {'status': WANTED}
    )

    assert response.code == 400
    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED
    assert episode_patch_env['episode_count']() == 1
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
async def test_multi_patch_strict_and_missing_identifiers_do_not_touch_neighbors(
        episode_patch_env, http_client, create_url, auth_headers):
    """Strict/missing child keys are rejected per row while later valid rows still run."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)
    episode_patch_env['add_episode'](1, 2, status=SKIPPED)
    episode_patch_env['add_episode'](1, 4, status=IGNORED, cached=True)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {
            's01e01': {'status': WANTED},
            's01e99': {'status': WANTED},
            's01e01-tail': {'status': WANTED},
            's01e02': {'status': WANTED},
        }
    )
    payload = json.loads(response.body)

    assert response.code == 207
    assert payload == {
        's01e01': {'status': 200, 'accepted': {'status': WANTED}, 'rejected': {}},
        's01e99': {'status': 404, 'accepted': {}, 'rejected': {'status': WANTED}},
        's01e01-tail': {'status': 400, 'accepted': {}, 'rejected': {'status': WANTED}},
        's01e02': {'status': 200, 'accepted': {'status': WANTED}, 'rejected': {}},
    }
    assert episode_patch_env['persisted'](1, 1)['status'] == WANTED
    assert episode_patch_env['persisted'](1, 2)['status'] == WANTED
    assert episode_patch_env['persisted'](1, 99) is None
    assert episode_patch_env['persisted'](1, 4)['status'] == IGNORED
    assert episode_patch_env['episode_count']() == 3
    assert episode_patch_env['save_calls'] == []
    assert [
        (event[0], event[1]['identifier'], event[1]['status'])
        for event in episode_patch_env['ws_events']
    ] == [
        ('episodeUpdated', 's01e01', 'Wanted'),
        ('episodeUpdated', 's01e02', 'Wanted'),
    ]


@pytest.mark.gen_test
async def test_multi_patch_rejects_series_slug_with_trailing_junk(
        episode_patch_env, http_client, create_url, auth_headers):
    """A malformed parent slug must not target a valid series in multi PATCH."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123junk/episodes',
        {'s01e01': {'status': WANTED}}
    )

    assert response.code == 400
    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
async def test_multi_patch_preserves_mixed_outcomes_structure_and_next_rows(
        episode_patch_env, http_client, create_url, auth_headers):
    """Mixed valid/missing/unknown/structure/status rows report and write independently."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)
    episode_patch_env['add_episode'](1, 3, status=IGNORED, cached=True)
    episode_patch_env['add_episode'](1, 4, status=SKIPPED)
    episode_patch_env['add_episode'](1, 5, status=SKIPPED)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {
            's01e01': {'status': WANTED},
            's01e02': {'status': WANTED},
            's01e03': {'status': WANTED, 'unsupported': True},
            's01e04': {'status': 99},
            's01e05': {'status': INVALID},
        }
    )
    payload = json.loads(response.body)

    assert response.code == 207
    assert payload == {
        's01e01': {'status': 200, 'accepted': {'status': WANTED}, 'rejected': {}},
        's01e02': {'status': 404, 'accepted': {}, 'rejected': {'status': WANTED}},
        's01e03': {
            'status': 400,
            'accepted': {},
            'rejected': {'status': WANTED, 'unsupported': True},
        },
        's01e04': {'status': 400, 'accepted': {}, 'rejected': {'status': 99}},
        's01e05': {'status': 400, 'accepted': {}, 'rejected': {'status': INVALID}},
    }
    assert episode_patch_env['persisted'](1, 1)['status'] == WANTED
    assert episode_patch_env['persisted'](1, 2) is None
    assert episode_patch_env['persisted'](1, 3)['status'] == IGNORED
    assert episode_patch_env['persisted'](1, 4)['status'] == SKIPPED
    assert episode_patch_env['persisted'](1, 5)['status'] == SKIPPED
    assert episode_patch_env['series'].episodes[1][3].status == IGNORED
    assert episode_patch_env['save_calls'] == []
    assert [
        (event[0], event[1]['identifier'], event[1]['status'])
        for event in episode_patch_env['ws_events']
    ] == [('episodeUpdated', 's01e01', 'Wanted')]


@pytest.mark.gen_test
async def test_multi_patch_structural_failures_do_not_abort_batch(
        episode_patch_env, http_client, create_url, auth_headers):
    """Empty objects, collisions and malformed rows return 400 and next rows execute."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)
    episode_patch_env['add_episode'](1, 2, status=SKIPPED)
    episode_patch_env['add_episode'](1, 3, status=SKIPPED)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {
            's01e01': {},
            's01e02': {'bad': 1, 'bad.x': 2},
            's01e03': {'status': WANTED},
        }
    )
    payload = json.loads(response.body)

    assert response.code == 207
    assert payload['s01e01'] == {'status': 400, 'accepted': {}, 'rejected': {}}
    assert payload['s01e02']['status'] == 400
    assert payload['s01e02']['accepted'] == {}
    assert payload['s01e02']['rejected'] == {'bad': 1, 'bad.x': 2}
    assert payload['s01e03'] == {'status': 200, 'accepted': {'status': WANTED}, 'rejected': {}}
    assert episode_patch_env['persisted'](1, 1)['status'] == SKIPPED
    assert episode_patch_env['persisted'](1, 2)['status'] == SKIPPED
    assert episode_patch_env['persisted'](1, 3)['status'] == WANTED
    assert episode_patch_env['save_calls'] == []
    assert [
        (event[0], event[1]['identifier'], event[1]['status'])
        for event in episode_patch_env['ws_events']
    ] == [('episodeUpdated', 's01e03', 'Wanted')]


@pytest.mark.gen_test
async def test_multi_patch_uncached_existing_episode_is_updated(
        episode_patch_env, http_client, create_url, auth_headers):
    """An existing row absent from Series cache is found and updated, not 404."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)
    series = episode_patch_env['series']
    assert series.episodes == {}

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {'s01e01': {'status': WANTED}}
    )

    assert response.code == 207
    assert json.loads(response.body) == {
        's01e01': {'status': 200, 'accepted': {'status': WANTED}, 'rejected': {}}
    }
    assert episode_patch_env['persisted'](1, 1)['status'] == WANTED
    assert episode_patch_env['save_calls'] == []
    assert [
        (event[0], event[1]['identifier'], event[1]['status'])
        for event in episode_patch_env['ws_events']
    ] == [('episodeUpdated', 's01e01', 'Wanted')]


@pytest.mark.gen_test
async def test_multi_patch_uncached_legacy_series_override_is_updated(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    """A legacy Series override cannot break cold batch lookup or abort the row."""
    env = episode_patch_env
    env['add_episode'](1, 1, status=SKIPPED)
    series = env['series']
    assert series.episodes == {}

    def legacy_get_episode(season, episode):
        raise AssertionError('legacy override must not receive db_only')

    monkeypatch.setattr(series, 'get_episode', legacy_get_episode)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {'s01e01': {'status': WANTED}}
    )

    assert response.code == 207
    assert json.loads(response.body) == {
        's01e01': {'status': 200, 'accepted': {'status': WANTED}, 'rejected': {}}
    }
    assert env['persisted'](1, 1)['status'] == WANTED
    assert env['save_calls'] == []
    assert [
        (event[0], event[1]['identifier'], event[1]['status'])
        for event in env['ws_events']
    ] == [('episodeUpdated', 's01e01', 'Wanted')]


@pytest.mark.gen_test
@pytest.mark.parametrize('status_name, status_code, expected_constant', [
    ('wanted', 3, WANTED),
    ('skipped', 5, SKIPPED),
    ('ignored', 7, IGNORED),
])
async def test_named_mcp_status_codes_agree_with_persisted_status(
        episode_patch_env, http_client, create_url, auth_headers,
        status_name, status_code, expected_constant):
    """The MCP named Wanted/Skipped/Ignored wire codes remain accepted by PATCH."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED if expected_constant != SKIPPED else WANTED)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': status_code}
    )

    assert response.code == 200
    assert json.loads(response.body) == {'status': status_code}
    assert status_code == expected_constant
    assert episode_patch_env['persisted'](1, 1)['status'] == expected_constant
    stored = Episode(episode_patch_env['series'], 1, 1)
    assert stored.status_name == statusStrings[expected_constant]
    assert stored.status_name.lower() == status_name


@pytest.mark.gen_test
async def test_multi_patch_preserves_quality_and_watched_ui_updates(
        episode_patch_env, http_client, create_url, auth_headers):
    """Valid Web UI quality/watched patches still persist and report accepted values."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED, quality=Quality.SDTV, watched=False)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {'s01e01': {'quality': Quality.FULLHDTV, 'watched': True}}
    )

    assert response.code == 207
    assert json.loads(response.body) == {
        's01e01': {
            'status': 200,
            'accepted': {'quality': Quality.FULLHDTV, 'watched': True},
            'rejected': {},
        }
    }
    row = episode_patch_env['persisted'](1, 1)
    assert row['quality'] == Quality.FULLHDTV
    assert bool(row['watched']) is True


@pytest.mark.gen_test
async def test_absolute_zero_non_anime_lookup_rejected_by_get_patch_delete(
        episode_patch_env, http_client, create_url, auth_headers):
    """e0 must not select a normal episode whose default absolute number is zero."""
    episode_patch_env['add_episode'](1, 1, status=WANTED, absolute_number=0)
    before = episode_patch_env['persisted'](1, 1)

    get_response = await request_episode(
        http_client, create_url, auth_headers, 'GET', '/series/tvdb123/episodes/e0'
    )
    patch_response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/e0',
        {'status': SKIPPED}
    )
    delete_response = await request_episode(
        http_client, create_url, auth_headers, 'DELETE', '/series/tvdb123/episodes/e0'
    )

    assert (get_response.code, patch_response.code, delete_response.code) == (404, 404, 404)
    assert episode_patch_env['persisted'](1, 1) == before
    assert episode_patch_env['episode_count']() == 1
    assert episode_patch_env['save_calls'] == []
    assert episode_patch_env['ws_events'] == []


@pytest.mark.gen_test
async def test_non_anime_positive_absolute_lookup_rejected(
        episode_patch_env, http_client, create_url, auth_headers):
    """Non-anime series must not resolve absolute-number episode slugs."""
    episode_patch_env['add_episode'](1, 2, status=WANTED, absolute_number=7)
    before = episode_patch_env['persisted'](1, 2)

    get_response = await request_episode(
        http_client, create_url, auth_headers, 'GET', '/series/tvdb123/episodes/e7'
    )
    patch_response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/e7',
        {'status': SKIPPED}
    )
    delete_response = await request_episode(
        http_client, create_url, auth_headers, 'DELETE', '/series/tvdb123/episodes/e7'
    )

    assert (get_response.code, patch_response.code, delete_response.code) == (404, 404, 404)
    assert episode_patch_env['persisted'](1, 2) == before
    assert episode_patch_env['episode_count']() == 1
    assert episode_patch_env['save_calls'] == []
    assert episode_patch_env['ws_events'] == []


@pytest.mark.gen_test
async def test_anime_absolute_lookup_preserves_unique_positive_and_rejects_zero_or_ambiguous(
        episode_patch_env, http_client, create_url, auth_headers):
    """Anime absolute lookups keep unique positive resolution but reject zero/ambiguous hits."""
    series = episode_patch_env['series']
    series.anime = 1
    episode_patch_env['add_episode'](1, 1, status=WANTED, absolute_number=5)
    episode_patch_env['add_episode'](2, 3, status=SKIPPED, absolute_number=12)
    episode_patch_env['add_episode'](1, 9, status=IGNORED, absolute_number=0)

    zero_before = episode_patch_env['persisted'](1, 9)
    zero_get = await request_episode(
        http_client, create_url, auth_headers, 'GET', '/series/tvdb123/episodes/e0'
    )
    zero_patch = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/e0',
        {'status': WANTED}
    )
    zero_delete = await request_episode(
        http_client, create_url, auth_headers, 'DELETE', '/series/tvdb123/episodes/e0'
    )
    assert (zero_get.code, zero_patch.code, zero_delete.code) == (404, 404, 404)
    assert episode_patch_env['persisted'](1, 9) == zero_before

    get_response = await request_episode(
        http_client, create_url, auth_headers, 'GET', '/series/tvdb123/episodes/e5'
    )
    assert get_response.code == 200
    fetched = json.loads(get_response.body)
    assert (fetched['season'], fetched['episode']) == (1, 1)

    patch_response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/e5',
        {'status': IGNORED}
    )
    assert patch_response.code == 200
    assert episode_patch_env['persisted'](1, 1)['status'] == IGNORED

    delete_response = await request_episode(
        http_client, create_url, auth_headers, 'DELETE', '/series/tvdb123/episodes/e12'
    )
    assert delete_response.code == 204
    assert episode_patch_env['persisted'](2, 3) is None

    episode_patch_env['add_episode'](3, 1, status=WANTED, absolute_number=20)
    episode_patch_env['add_episode'](4, 2, status=SKIPPED, absolute_number=20)
    duplicate_one = episode_patch_env['persisted'](3, 1)
    duplicate_two = episode_patch_env['persisted'](4, 2)
    dup_get = await request_episode(
        http_client, create_url, auth_headers, 'GET', '/series/tvdb123/episodes/e20'
    )
    dup_patch = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/e20',
        {'status': IGNORED}
    )
    dup_delete = await request_episode(
        http_client, create_url, auth_headers, 'DELETE', '/series/tvdb123/episodes/e20'
    )
    assert (dup_get.code, dup_patch.code, dup_delete.code) == (404, 404, 404)
    assert episode_patch_env['persisted'](3, 1) == duplicate_one
    assert episode_patch_env['persisted'](4, 2) == duplicate_two


@pytest.mark.gen_test
async def test_patch_rejects_stale_cached_transition_without_clobbering_persisted_state(
        episode_patch_env, http_client, create_url, auth_headers):
    """Authoritative SQLite state, not a stale cached episode, decides and receives writes."""
    cached = episode_patch_env['add_episode'](
        1, 1, status=DOWNLOADED, quality=Quality.SDTV, watched=False, cached=True
    )
    episode_patch_env['raw_update'](
        1, 1, status=SKIPPED, quality=Quality.SDDVD, watched=1
    )
    assert cached.status == DOWNLOADED
    assert episode_patch_env['series'].episodes[1][1] is cached

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': ARCHIVED}
    )

    assert response.code == 400
    row = episode_patch_env['persisted'](1, 1)
    assert row['status'] == SKIPPED
    assert row['quality'] == Quality.SDDVD
    assert bool(row['watched']) is True
    assert episode_patch_env['save_calls'] == []
    assert episode_patch_env['ws_events'] == []


@pytest.mark.gen_test
async def test_single_patch_uses_persisted_state_and_updates_only_requested_fields(
        episode_patch_env, http_client, create_url, auth_headers):
    """A valid patch from a stale cache updates only its column and refreshes the cache."""
    cached = episode_patch_env['add_episode'](
        1, 1, status=DOWNLOADED, quality=Quality.SDTV, watched=False, cached=True
    )
    episode_patch_env['raw_update'](
        1, 1, status=SKIPPED, quality=Quality.SDDVD, watched=1
    )

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'quality': Quality.FULLHDTV}
    )

    assert response.code == 200
    assert json.loads(response.body) == {'quality': Quality.FULLHDTV}
    row = episode_patch_env['persisted'](1, 1)
    assert row['status'] == SKIPPED
    assert row['quality'] == Quality.FULLHDTV
    assert bool(row['watched']) is True
    assert cached.status == SKIPPED
    assert cached.quality == Quality.FULLHDTV
    assert cached.watched is True
    assert episode_patch_env['save_calls'] == []
    assert len(episode_patch_env['ws_events']) == 1
    event, data = episode_patch_env['ws_events'][0]
    assert event == 'episodeUpdated'
    assert data['identifier'] == 's01e01'
    assert data['status'] == 'Skipped'
    assert data['quality'] == Quality.FULLHDTV
    assert data['watched'] is True


@pytest.mark.gen_test
async def test_multi_patch_uses_persisted_state_for_each_row(
        episode_patch_env, http_client, create_url, auth_headers):
    """Multi PATCH validates each row against its own persisted state and preserves siblings."""
    first = episode_patch_env['add_episode'](
        1, 1, status=DOWNLOADED, quality=Quality.SDTV, watched=False, cached=True
    )
    second = episode_patch_env['add_episode'](
        1, 2, status=DOWNLOADED, quality=Quality.SDTV, watched=False, cached=True
    )
    episode_patch_env['raw_update'](
        1, 1, status=SKIPPED, quality=Quality.SDDVD, watched=1
    )
    episode_patch_env['raw_update'](
        1, 2, status=SKIPPED, quality=Quality.SDDVD, watched=1
    )

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {
            's01e01': {'status': ARCHIVED},
            's01e02': {'status': WANTED},
        }
    )

    assert response.code == 207
    assert json.loads(response.body) == {
        's01e01': {'status': 400, 'accepted': {}, 'rejected': {'status': ARCHIVED}},
        's01e02': {'status': 200, 'accepted': {'status': WANTED}, 'rejected': {}},
    }
    first_row = episode_patch_env['persisted'](1, 1)
    assert (first_row['status'], first_row['quality'], bool(first_row['watched'])) == (
        SKIPPED, Quality.SDDVD, True
    )
    second_row = episode_patch_env['persisted'](1, 2)
    assert (second_row['status'], second_row['quality'], bool(second_row['watched'])) == (
        WANTED, Quality.SDDVD, True
    )
    assert first.status == DOWNLOADED
    assert second.status == WANTED
    assert second.quality == Quality.SDDVD
    assert second.watched is True
    assert episode_patch_env['save_calls'] == []
    events = [event for event in episode_patch_env['ws_events']
              if event[0] == 'episodeUpdated']
    assert len(events) == 1
    event, data = events[0]
    assert data['identifier'] == 's01e02'
    assert data['status'] == 'Wanted'
    assert data['quality'] == Quality.SDDVD
    assert data['watched'] is True


@pytest.mark.gen_test
async def test_single_patch_preserves_unrelated_dirty_cache_edits(
        episode_patch_env, http_client, create_url, auth_headers):
    """Committing a narrow patch must not save or clear unrelated in-memory edits."""
    cached = episode_patch_env['add_episode'](
        1, 1, status=DOWNLOADED, quality=Quality.SDTV, watched=False, cached=True
    )
    cached.name = 'Unsaved dirty title'
    assert cached.dirty is True

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': ARCHIVED}
    )

    assert response.code == 200
    row = episode_patch_env['persisted'](1, 1)
    assert row['status'] == ARCHIVED
    assert row['name'] == 'Episode 1'
    assert cached.status == ARCHIVED
    assert cached.name == 'Unsaved dirty title'
    assert cached.dirty is True
    assert episode_patch_env['save_calls'] == []
    assert len(episode_patch_env['ws_events']) == 1
    assert episode_patch_env['ws_events'][0][1]['status'] == 'Archived'


@pytest.mark.gen_test
async def test_single_patch_preserves_unrelated_dirty_patch_field_cache_edit(
        episode_patch_env, http_client, create_url, auth_headers):
    """A dirty non-requested patch field in cache must survive a status-only commit."""
    cached = episode_patch_env['add_episode'](
        1, 1, status=DOWNLOADED, quality=Quality.SDTV, watched=False, cached=True
    )
    cached.quality = Quality.FULLHDTV
    assert cached.dirty is True

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': ARCHIVED}
    )

    assert response.code == 200
    row = episode_patch_env['persisted'](1, 1)
    assert (row['status'], row['quality'], bool(row['watched'])) == (
        ARCHIVED, Quality.SDTV, False
    )
    assert cached.status == ARCHIVED
    assert cached.quality == Quality.FULLHDTV
    assert cached.dirty is True
    assert episode_patch_env['save_calls'] == []


@pytest.mark.gen_test
async def test_single_patch_archived_preserves_persisted_quality_and_watched(
        episode_patch_env, http_client, create_url, auth_headers):
    """A valid Archived transition updates only status even when other persisted fields differ."""
    cached = episode_patch_env['add_episode'](
        1, 1, status=DOWNLOADED, quality=Quality.SDTV, watched=False, cached=True
    )
    episode_patch_env['raw_update'](
        1, 1, status=DOWNLOADED, quality=Quality.SDDVD, watched=1
    )

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': ARCHIVED}
    )

    assert response.code == 200
    row = episode_patch_env['persisted'](1, 1)
    assert (row['status'], row['quality'], bool(row['watched'])) == (
        ARCHIVED, Quality.SDDVD, True
    )
    assert cached.status == ARCHIVED
    assert cached.quality == Quality.SDDVD
    assert cached.watched is True
    assert episode_patch_env['save_calls'] == []
    assert len(episode_patch_env['ws_events']) == 1
    ws_data = episode_patch_env['ws_events'][0][1]
    assert (ws_data['status'], ws_data['quality'], ws_data['watched']) == (
        'Archived', Quality.SDDVD, True
    )


@pytest.mark.gen_test
async def test_single_patch_concurrent_change_rejects_without_overwrite_or_ws(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    """A conditional UPDATE that loses a race reports conflict and leaves winner state intact."""
    cached = episode_patch_env['add_episode'](
        1, 1, status=WANTED, quality=Quality.SDTV, watched=False, cached=True
    )
    raced = []
    original_select = db.DBConnection.select

    def racing_select(connection, query, args=None):
        rows = original_select(connection, query, args)
        if not raced and query.startswith('SELECT status, quality, watched') and 'FROM tv_episodes' in query:
            raced.append(True)
            racer = sqlite3.connect(str(episode_patch_env['db_path']))
            try:
                racer.execute(
                    'UPDATE tv_episodes SET status = ?, quality = ?, watched = ? '
                    'WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?',
                    (IGNORED, Quality.SDDVD, 1, 1, 123, 1, 1)
                )
                racer.commit()
            finally:
                racer.close()
        return rows

    monkeypatch.setattr(db.DBConnection, 'select', racing_select)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': SKIPPED}
    )

    assert raced == [True]
    assert response.code == 409
    row = episode_patch_env['persisted'](1, 1)
    assert (row['status'], row['quality'], bool(row['watched'])) == (
        IGNORED, Quality.SDDVD, True
    )
    assert cached.status == WANTED
    assert episode_patch_env['save_calls'] == []
    assert episode_patch_env['ws_events'] == []


@pytest.mark.gen_test
async def test_single_patch_concurrent_delete_returns_not_found_without_insert(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    """A row deleted after validation is not resurrected by an upsert or reported as success."""
    episode_patch_env['add_episode'](1, 1, status=WANTED, cached=True)
    raced = []
    original_select = db.DBConnection.select

    def racing_select(connection, query, args=None):
        rows = original_select(connection, query, args)
        if not raced and query.startswith('SELECT status, quality, watched') and 'FROM tv_episodes' in query:
            raced.append(True)
            racer = sqlite3.connect(str(episode_patch_env['db_path']))
            try:
                racer.execute(
                    'DELETE FROM tv_episodes '
                    'WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?',
                    (1, 123, 1, 1)
                )
                racer.commit()
            finally:
                racer.close()
        return rows

    monkeypatch.setattr(db.DBConnection, 'select', racing_select)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': SKIPPED}
    )

    assert raced == [True]
    assert response.code == 404
    assert episode_patch_env['persisted'](1, 1) is None
    assert episode_patch_env['episode_count']() == 0
    assert episode_patch_env['save_calls'] == []
    assert episode_patch_env['ws_events'] == []


@pytest.mark.gen_test
async def test_multi_patch_concurrent_change_and_delete_do_not_stop_batch(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    """Per-row conflicts/deletions report individually and later rows still commit."""
    episode_patch_env['add_episode'](1, 1, status=WANTED, cached=True)
    episode_patch_env['add_episode'](1, 2, status=WANTED, cached=True)
    episode_patch_env['add_episode'](1, 3, status=WANTED, cached=True)
    raced = set()
    original_mass_action = db.DBConnection.mass_action

    def racing_mass_action(connection, querylist, *args, **kwargs):
        for query, query_args in querylist:
            if (query.startswith('UPDATE tv_episodes SET status') and len(query_args) > 4
                    and query_args[1:3] == [1, 123]):
                season, episode = query_args[3], query_args[4]
                if season == 1 and episode in (1, 2) and (season, episode) not in raced:
                    raced.add((season, episode))
                    racer = sqlite3.connect(str(episode_patch_env['db_path']))
                    try:
                        if episode == 1:
                            racer.execute(
                                'UPDATE tv_episodes SET status = ? '
                                'WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?',
                                (IGNORED, 1, 123, 1, 1)
                            )
                        else:
                            racer.execute(
                                'DELETE FROM tv_episodes '
                                'WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?',
                                (1, 123, 1, 2)
                            )
                        racer.commit()
                    finally:
                        racer.close()
        return original_mass_action(connection, querylist, *args, **kwargs)

    monkeypatch.setattr(db.DBConnection, 'mass_action', racing_mass_action)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {
            's01e01': {'status': SKIPPED},
            's01e02': {'status': SKIPPED},
            's01e03': {'status': SKIPPED},
        }
    )

    assert raced == {(1, 1), (1, 2)}
    assert response.code == 207
    payload = json.loads(response.body)
    assert payload['s01e01'] == {
        'status': 409,
        'accepted': {},
        'rejected': {'status': SKIPPED},
    }
    assert payload['s01e02'] == {
        'status': 404,
        'accepted': {},
        'rejected': {'status': SKIPPED},
    }
    assert payload['s01e03'] == {
        'status': 200,
        'accepted': {'status': SKIPPED},
        'rejected': {},
    }
    assert episode_patch_env['persisted'](1, 1)['status'] == IGNORED
    assert episode_patch_env['persisted'](1, 2) is None
    assert episode_patch_env['persisted'](1, 3)['status'] == SKIPPED
    assert episode_patch_env['episode_count']() == 2
    assert episode_patch_env['save_calls'] == []
    assert len(episode_patch_env['ws_events']) == 1
    assert episode_patch_env['ws_events'][0][1]['identifier'] == 's01e03'


@pytest.mark.gen_test
async def test_single_patch_database_failure_does_not_publish_or_mutate_cache(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    """A failed conditional write must not update the cached episode or announce success."""
    cached = episode_patch_env['add_episode'](
        1, 1, status=WANTED, quality=Quality.SDTV, watched=False, cached=True
    )

    def failing_mass_action(*args, **kwargs):
        raise sqlite3.OperationalError('disk I/O error')

    monkeypatch.setattr(db.DBConnection, 'mass_action', failing_mass_action)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
        {'status': SKIPPED}
    )

    assert response.code == 500
    row = episode_patch_env['persisted'](1, 1)
    assert (row['status'], row['quality'], bool(row['watched'])) == (
        WANTED, Quality.SDTV, False
    )
    assert cached.status == WANTED
    assert cached.dirty is False
    assert episode_patch_env['save_calls'] == []
    assert episode_patch_env['ws_events'] == []


@pytest.mark.gen_test
@pytest.mark.parametrize('series_slug', [
    'tvdb' + '1' * 4400,
    'tvdb' + str(2 ** 63),
    'tvdb' + '9' * 19,
])
async def test_malformed_parent_identifier_is_rejected_without_500(
        episode_patch_env, http_client, create_url, auth_headers, series_slug):
    """Huge/unparseable/overflowing parent ids return 400 and leave rows untouched."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)
    before = episode_patch_env['persisted'](1, 1)

    get_response = await request_episode(
        http_client, create_url, auth_headers, 'GET',
        '/series/{0}/episodes/s01e01'.format(series_slug)
    )
    patch_response = await patch_episodes(
        http_client, create_url, auth_headers,
        '/series/{0}/episodes/s01e01'.format(series_slug), {'status': WANTED}
    )
    delete_response = await request_episode(
        http_client, create_url, auth_headers, 'DELETE',
        '/series/{0}/episodes/s01e01'.format(series_slug)
    )
    batch_response = await patch_episodes(
        http_client, create_url, auth_headers,
        '/series/{0}/episodes'.format(series_slug), {'s01e01': {'status': WANTED}}
    )

    assert (get_response.code, patch_response.code, delete_response.code,
            batch_response.code) == (400, 400, 400, 400)
    assert episode_patch_env['persisted'](1, 1) == before
    assert episode_patch_env['episode_count']() == 1
    assert episode_patch_env['save_calls'] == []
    assert episode_patch_env['ws_events'] == []


@pytest.mark.gen_test
@pytest.mark.parametrize('child_slug', [
    'e' + '9' * 4400,
    's01e' + '9' * 20,
    's' + '9' * 20 + 'e01',
])
async def test_huge_child_identifier_is_rejected_and_batch_continues(
        episode_patch_env, http_client, create_url, auth_headers, child_slug):
    """Malformed child ids return 400 in single and batch requests without aborting neighbors."""
    episode_patch_env['add_episode'](1, 1, status=SKIPPED)
    episode_patch_env['add_episode'](1, 2, status=SKIPPED)
    first_before = episode_patch_env['persisted'](1, 1)

    single_response = await patch_episodes(
        http_client, create_url, auth_headers,
        '/series/tvdb123/episodes/{0}'.format(child_slug), {'status': WANTED}
    )
    batch_response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {
            's01e01': {'status': WANTED},
            child_slug: {'status': WANTED},
            's01e02': {'status': SKIPPED},
        }
    )

    assert single_response.code == 400
    assert batch_response.code == 207
    payload = json.loads(batch_response.body)
    assert payload['s01e01'] == {'status': 200, 'accepted': {'status': WANTED}, 'rejected': {}}
    assert payload[child_slug] == {
        'status': 400,
        'accepted': {},
        'rejected': {'status': WANTED},
    }
    assert payload['s01e02'] == {
        'status': 200,
        'accepted': {'status': SKIPPED},
        'rejected': {},
    }
    assert episode_patch_env['persisted'](1, 1)['status'] == WANTED
    assert episode_patch_env['persisted'](1, 2)['status'] == SKIPPED
    assert first_before['status'] == SKIPPED
    assert episode_patch_env['save_calls'] == []
    assert len(episode_patch_env['ws_events']) == 2


@pytest.mark.gen_test
@pytest.mark.parametrize('slug', ['s01e01', 'e9', '2024-02-29'])
async def test_patch_refreshes_committed_selectors_before_later_save(
        episode_patch_env, http_client, create_url, auth_headers, slug):
    env = episode_patch_env
    env['series'].anime = 1
    cached = env['add_episode'](1, 1, absolute_number=5, cached=True)
    cached.name = 'Pending title'
    day = date(2024, 2, 29)
    env['raw_update'](1, 1, absolute_number=9, airdate=day.toordinal())
    response = await patch_episodes(http_client, create_url, auth_headers, '/series/tvdb123/episodes/' + slug,
                                    {'watched': True})
    assert response.code == 200
    cached.save_to_db()
    saved = env['persisted'](1, 1)
    assert (saved['absolute_number'], saved['airdate'], saved['name']) == (9, day.toordinal(), 'Pending title')
    assert env['ws_events'][0][1]['identifier'] == 'e09'


@pytest.mark.gen_test
@pytest.mark.parametrize('column', ['status', 'quality', 'watched'])
async def test_patch_nullable_state_is_not_a_conflict(
        episode_patch_env, http_client, create_url, auth_headers, column):
    env = episode_patch_env
    env['add_episode'](1, 1, cached=True)
    env['raw_update'](1, 1, **{column: None})
    response = await patch_episodes(http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
                                    {'watched': True})
    assert response.code == 200
    row = env['persisted'](1, 1)
    assert row['watched'] == 1
    if column != 'watched':
        assert row[column] is None


@pytest.mark.gen_test
@pytest.mark.parametrize('dirty', [False, True], ids=['clean', 'dirty-title'])
async def test_wanted_publication_and_later_save(
        episode_patch_env, http_client, create_url, auth_headers, dirty):
    """A pending title must not turn stale siblings into edits on the next save."""
    env = episode_patch_env
    cached = env['add_episode'](1, 1, status=DOWNLOADED, quality=Quality.SDTV, watched=False, cached=True)
    if dirty:
        cached.name = 'Pending title'
    env['raw_update'](1, 1, status=SKIPPED, quality=Quality.SDDVD, watched=1)
    assert (cached.status, cached.quality, cached.watched) == (DOWNLOADED, Quality.SDTV, False)
    path = '/series/tvdb123/episodes/s01e01'
    response = await patch_episodes(http_client, create_url, auth_headers, path, {'status': WANTED})
    assert response.code == 200
    row = env['persisted'](1, 1)
    assert (row['name'], row['status'], row['quality'], row['watched']) == ('Episode 1', WANTED, Quality.SDDVD, 1)
    assert cached.dirty is dirty
    assert cached.name == ('Pending title' if dirty else 'Episode 1')
    assert env['save_calls'] == []
    [(event, message)] = env['ws_events']
    assert (event, message['identifier']) == ('episodeUpdated', 's01e01')
    fetched = await request_episode(http_client, create_url, auth_headers, 'GET', path)
    assert fetched.code == 200
    data = json.loads(fetched.body)
    if not dirty:
        cached.name = 'Pending title'
    cached.save_to_db()
    saved = env['persisted'](1, 1)
    assert saved['name'] == 'Pending title'
    assert {
        'GET': (data['status'], data['quality'], data['watched']),
        'websocket': (message['status'], message['quality'], message['watched']),
        'later save': (saved['status'], saved['quality'], saved['watched']),
    } == {
        'GET': ('Wanted', Quality.SDDVD, True),
        'websocket': ('Wanted', Quality.SDDVD, True),
        'later save': (WANTED, Quality.SDDVD, 1),
    }


@pytest.mark.gen_test
@pytest.mark.parametrize('reassign', [False, 'reassigned', 'duplicate'], ids=['stable', 'reassigned', 'duplicate'])
async def test_absolute_patch_binding_at_write(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch, reassign):
    """An absolute selector must still identify the same episode at UPDATE time."""
    env = episode_patch_env
    env['series'].anime = 1
    episodes = [env['add_episode'](1, n, absolute_number=n + 8, cached=True) for n in (1, 2)]
    writes = []
    original = db.DBConnection.mass_action

    def before_write(connection, querylist, *args, **kwargs):
        if not writes and 'UPDATE tv_episodes' in querylist[0][0]:
            writes.append(True)
            if reassign:
                racer = sqlite3.connect(str(env['db_path']))
                try:
                    with racer:
                        if reassign == 'duplicate':
                            racer.execute('UPDATE tv_episodes SET absolute_number = 9')
                        else:
                            racer.execute('UPDATE tv_episodes SET absolute_number = '
                                          'CASE episode WHEN 1 THEN 10 ELSE 9 END')
                finally:
                    racer.close()
        return original(connection, querylist, *args, **kwargs)

    monkeypatch.setattr(db.DBConnection, 'mass_action', before_write)
    response = await patch_episodes(http_client, create_url, auth_headers, '/series/tvdb123/episodes/e9',
                                    {'status': WANTED})
    assert writes == [True]
    rows = [env['persisted'](1, n) for n in (1, 2)]
    numbers = {False: [9, 10], 'reassigned': [10, 9], 'duplicate': [9, 9]}
    assert [row['absolute_number'] for row in rows] == numbers[reassign]
    expected = [SKIPPED if reassign else WANTED, SKIPPED]
    assert (response.code, [row['status'] for row in rows]) == (409 if reassign else 200, expected)
    assert [episode.status for episode in episodes] == expected
    assert [data['identifier'] for _, data in env['ws_events']] == ([] if reassign else ['e09'])


@pytest.mark.gen_test
@pytest.mark.parametrize('method', ['GET', 'PATCH', 'DELETE'])
@pytest.mark.parametrize('slug', ['0001-01-01', '2024-02-29'])
async def test_airdate_selector_excludes_unknown(
        episode_patch_env, http_client, create_url, auth_headers, method, slug):
    """Ordinal one is a missing date, never an alternate identifier."""
    env = episode_patch_env
    env['add_episode'](1, 1)
    env['add_episode'](1, 2)
    env['raw_update'](1, 2, airdate=date(2024, 2, 29).toordinal())
    unknown = env['persisted'](1, 1)
    dated = env['persisted'](1, 2)
    path = '/series/tvdb123/episodes/' + slug
    if method == 'PATCH':
        response = await patch_episodes(http_client, create_url, auth_headers, path, {'status': WANTED})
    else:
        response = await request_episode(http_client, create_url, auth_headers, method, path)
    if slug == '0001-01-01':
        row = env['persisted'](1, 1)
        selected = json.loads(response.body)['episode'] if method == 'GET' and response.code == 200 else None
        assert (response.code, selected, row and row['status']) == (404, None, SKIPPED)
        assert env['ws_events'] == []
    elif method == 'DELETE':
        assert response.code == 204
        dated = None
    elif method == 'PATCH':
        assert response.code == 200
        dated['status'] = WANTED
    else:
        assert response.code == 200
        assert json.loads(response.body)['episode'] == 2
    assert env['persisted'](1, 1) == unknown
    assert env['persisted'](1, 2) == dated


@pytest.mark.gen_test
@pytest.mark.parametrize('enabled', [False, True], ids=['disabled', 'enabled'])
async def test_failed_download_gate(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch, enabled):
    """Even a qualifying source may only become Failed when the feature is enabled."""
    monkeypatch.setattr(app, 'USE_FAILED_DOWNLOADS', enabled)
    env = episode_patch_env
    cached = env['add_episode'](1, 1, status=DOWNLOADED, cached=True)
    response = await patch_episodes(http_client, create_url, auth_headers, '/series/tvdb123/episodes/s01e01',
                                    {'status': FAILED})
    expected = FAILED if enabled else DOWNLOADED
    assert (response.code, env['persisted'](1, 1)['status']) == (200 if enabled else 400, expected)
    assert cached.status == expected
    assert [data['status'] for _, data in env['ws_events']] == (['Failed'] if enabled else [])


@pytest.mark.gen_test
@pytest.mark.parametrize('abort', [False, True], ids=['normal', 'abort'])
async def test_batch_middle_write_failure(
        episode_patch_env, http_client, create_url, auth_headers, abort):
    """A rolled-back statement must not suppress either successful neighbor."""
    env = episode_patch_env
    episodes = [env['add_episode'](1, n, cached=True) for n in (1, 2, 3)]
    if abort:
        db.DBConnection().action(
            'CREATE TRIGGER reject_middle BEFORE UPDATE ON tv_episodes WHEN OLD.episode = 2 '
            "BEGIN SELECT RAISE(ABORT, 'reject middle episode'); END"
        )
    slugs = ['s01e01', 's01e02', 's01e03']
    body = {slug: {'status': WANTED} for slug in slugs}
    response = await patch_episodes(http_client, create_url, auth_headers, '/series/tvdb123/episodes', body)
    expected = [WANTED, SKIPPED if abort else WANTED, WANTED]
    stored = [env['persisted'](1, n)['status'] for n in (1, 2, 3)]
    assert (response.code, stored) == (207, expected)
    assert [episode.status for episode in episodes] == expected
    assert [data['identifier'] for _, data in env['ws_events']] == (['s01e01', 's01e03'] if abort else slugs)
    outcomes = {slug: {'status': 200, 'accepted': body[slug], 'rejected': {}} for slug in slugs}
    if abort:
        outcomes['s01e02'] = {'status': 500, 'accepted': {}, 'rejected': body['s01e02']}
    assert json.loads(response.body) == outcomes


def test_db_only_lookup_loads_cold_row_and_returns_none_for_missing(episode_patch_env):
    env = episode_patch_env
    env['add_episode'](1, 1, status=WANTED, cached=False)
    env['series'].episodes.clear()

    found = Episode.find_by_series_and_episode(env['series'], RelativeNumber(1, 1), db_only=True)
    missing = Episode.find_by_series_and_episode(env['series'], RelativeNumber(1, 99), db_only=True)

    assert found is not None
    assert (found.season, found.episode) == (1, 1)
    assert missing is None


def test_db_only_lookup_bypasses_legacy_series_override(episode_patch_env, monkeypatch):
    """An older Series override cannot turn a library-only lookup upstream."""
    env = episode_patch_env
    env['add_episode'](1, 1, status=WANTED, cached=False)
    series = env['series']
    series.episodes.clear()

    def legacy_get_episode(*args, **kwargs):
        raise AssertionError('legacy lookup should not be called')

    monkeypatch.setattr(series, 'get_episode', legacy_get_episode)

    found = Episode.find_by_series_and_episode(series, RelativeNumber(1, 1), db_only=True)
    missing = Episode.find_by_series_and_episode(series, RelativeNumber(1, 99), db_only=True)

    assert found is not None
    assert (found.season, found.episode) == (1, 1)
    assert missing is None


@pytest.mark.gen_test
async def test_batch_warm_selectors_use_one_fused_read_each(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    env = episode_patch_env
    env['add_episode'](1, 1, status=WANTED, cached=True)
    env['add_episode'](1, 2, status=WANTED, cached=True)
    reads = []
    original_select = db.DBConnection.select

    def recording_select(connection, query, args=None):
        if 'FROM tv_episodes' in query:
            reads.append(query)
        return original_select(connection, query, args)

    monkeypatch.setattr(db.DBConnection, 'select', recording_select)
    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {'s01e01': {'status': SKIPPED}, 's01e02': {'status': SKIPPED}}
    )

    assert response.code == 207
    assert len(reads) == 2
    assert all('identity_count' in query for query in reads)
    assert env['persisted'](1, 1)['status'] == SKIPPED
    assert env['persisted'](1, 2)['status'] == SKIPPED


@pytest.mark.gen_test
async def test_batch_absolute_selector_rejects_duplicate_identity_without_writes(
        episode_patch_env, http_client, create_url, auth_headers):
    env = episode_patch_env
    env['add_episode'](1, 1, status=WANTED, cached=True, absolute_number=1)
    env['add_episode'](1, 2, status=WANTED, cached=True, absolute_number=1)

    response = await patch_episodes(
        http_client, create_url, auth_headers, '/series/tvdb123/episodes',
        {'e1': {'status': SKIPPED}}
    )

    payload = json.loads(response.body)
    assert response.code == 207
    assert payload['e1']['status'] == 404
    assert env['persisted'](1, 1)['status'] == WANTED
    assert env['persisted'](1, 2)['status'] == WANTED
    assert env['ws_events'] == []


async def _patch_series(http_client, create_url, auth_headers, body):
    return await http_client.fetch(
        create_url('/series/tvdb123'), method='PATCH', body=json.dumps(body),
        headers={'Content-Type': 'application/json'}, raise_error=False, **auth_headers
    )


@pytest.mark.gen_test
async def test_mixed_series_patch_commits_release_and_normal_fields_together(
        episode_patch_env, http_client, create_url, auth_headers):
    env = episode_patch_env
    series = env['series']

    response = await _patch_series(http_client, create_url, auth_headers, {
        'language': 'ja',
        'config': {'paused': True, 'release': {'blacklist': ['NewBad']}},
    })

    assert response.code == 200
    con = sqlite3.connect(str(env['db_path']))
    con.row_factory = sqlite3.Row
    try:
        row = con.execute('SELECT lang, paused FROM tv_shows WHERE indexer = 1 AND indexer_id = 123').fetchone()
        keywords = [r[0] for r in con.execute(
            'SELECT keyword FROM blacklist WHERE show_id = 123 AND indexer_id = 1'
        )]
    finally:
        con.close()
    assert (row['lang'], row['paused']) == ('ja', 1)
    assert 'NewBad' in keywords
    assert series.lang == 'ja'
    assert series.paused == 1
    assert 'NewBad' in series.release_groups.blacklist


@pytest.mark.gen_test
async def test_mixed_series_patch_failure_rolls_back_db_and_memory(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    env = episode_patch_env
    series = env['series']
    old_lang = series.lang
    old_paused = series.paused
    original_action = db.DBConnection.action
    injected = []

    def failing_action(connection, query, args=None, **kwargs):
        if query.startswith('UPDATE [tv_shows]') and not injected:
            injected.append(query)
            raise sqlite3.OperationalError('injected later series save failure')
        return original_action(connection, query, args, **kwargs)

    monkeypatch.setattr(db.DBConnection, 'action', failing_action)
    response = await _patch_series(http_client, create_url, auth_headers, {
        'language': 'ja',
        'config': {'paused': True, 'release': {'blacklist': ['NewBad']}},
    })

    assert response.code == 500
    assert injected
    con = sqlite3.connect(str(env['db_path']))
    con.row_factory = sqlite3.Row
    try:
        row = con.execute('SELECT lang, paused FROM tv_shows WHERE indexer = 1 AND indexer_id = 123').fetchone()
        keywords = [r[0] for r in con.execute(
            'SELECT keyword FROM blacklist WHERE show_id = 123 AND indexer_id = 1'
        )]
    finally:
        con.close()
    assert (row['lang'], row['paused']) == (old_lang, old_paused)
    assert 'NewBad' not in keywords
    assert series.lang == old_lang
    assert series.paused == old_paused
    assert 'NewBad' not in series.release_groups.blacklist
    assert env['ws_events'] == []


def _prepare_webui_series(env):
    series = env['series']
    series.init_search_templates()
    # Materialize the lazy policy object before taking the rollback snapshot.
    series.release_groups.load()
    series.reset_dirty()
    env['ws_events'][:] = []
    return series


def _webui_patch_payload():
    return {
        'language': 'ja',
        'config': {
            'aliases': [{'title': 'NewAlias', 'season': -1, 'custom': 1}],
            'paused': True,
            'searchTemplates': [{
                'template': '%SN Custom%0XE',
                'title': 'CustomTitle',
                'season': -1,
                'enabled': True,
                'default': False,
                'seasonSearch': False,
            }],
            'release': {'blacklist': ['NewBad']},
        },
    }


def _raw_series_rows(db_path):
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    try:
        result = {}
        for table in ('tv_shows', 'scene_exceptions', 'search_templates', 'blacklist', 'whitelist'):
            rows = [dict(row) for row in con.execute('SELECT * FROM ' + table)]
            result[table] = sorted(rows, key=repr)
        return result
    finally:
        con.close()


def _memory_series_state(series):
    templates = series._search_templates.templates if series._search_templates is not None else None
    return {
        'lang': series.lang,
        'paused': series.paused,
        'dirty': series.dirty,
        'aliases': set(series._aliases),
        'templates': list(templates) if templates is not None else None,
        'blacklist': list(series.release_groups.blacklist),
        'whitelist': list(series.release_groups.whitelist),
        'fallback_groups': series.anime_release_group_fallback_groups,
        'fallback_days': series.anime_release_group_fallback_days,
        'exceptions': scene_exceptions.snapshot_scene_exceptions(series),
        'exception_revision': scene_exceptions.exceptions_cache_revision,
    }


@pytest.mark.gen_test
async def test_webui_combined_series_patch_commits_all_writes(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    env = episode_patch_env
    series = _prepare_webui_series(env)
    name_cache_calls = []
    monkeypatch.setattr('medusa.tv.series.build_name_cache', name_cache_calls.append)

    response = await _patch_series(http_client, create_url, auth_headers, _webui_patch_payload())

    assert response.code == 200
    rows = _raw_series_rows(env['db_path'])
    assert rows['tv_shows'][0]['lang'] == 'ja'
    assert rows['tv_shows'][0]['paused'] == 1
    assert any(row['title'] == 'NewAlias' for row in rows['scene_exceptions'])
    assert any(row['title'] == 'CustomTitle' for row in rows['search_templates'])
    assert any(row['keyword'] == 'NewBad' for row in rows['blacklist'])
    assert series.lang == 'ja'
    assert series.paused == 1
    assert any(getattr(alias, 'title', None) == 'NewAlias' for alias in series._aliases)
    assert any(template.title == 'CustomTitle' for template in series._search_templates.templates)
    assert 'NewBad' in series.release_groups.blacklist
    assert name_cache_calls == [series]
    assert [event[0] for event in env['ws_events']] == ['showUpdated']


@pytest.mark.gen_test
async def test_webui_combined_series_patch_later_save_failure_rolls_back_everything(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    env = episode_patch_env
    series = _prepare_webui_series(env)
    before_rows = _raw_series_rows(env['db_path'])
    before_memory = _memory_series_state(series)
    name_cache_calls = []
    monkeypatch.setattr('medusa.tv.series.build_name_cache', name_cache_calls.append)
    original_action = db.DBConnection.action
    injected = []

    def failing_action(connection, query, args=None, **kwargs):
        if query.startswith('UPDATE [tv_shows]') and not injected:
            injected.append(query)
            raise sqlite3.OperationalError('injected later series save failure')
        return original_action(connection, query, args, **kwargs)

    monkeypatch.setattr(db.DBConnection, 'action', failing_action)
    response = await _patch_series(http_client, create_url, auth_headers, _webui_patch_payload())

    assert response.code == 500
    assert injected
    assert _raw_series_rows(env['db_path']) == before_rows
    assert _memory_series_state(series) == before_memory
    assert name_cache_calls == []
    assert env['ws_events'] == []


@pytest.mark.gen_test
async def test_webui_combined_series_patch_template_failure_rolls_back_aliases_and_caches(
        episode_patch_env, http_client, create_url, auth_headers, monkeypatch):
    env = episode_patch_env
    series = _prepare_webui_series(env)
    before_rows = _raw_series_rows(env['db_path'])
    before_memory = _memory_series_state(series)
    name_cache_calls = []
    monkeypatch.setattr('medusa.tv.series.build_name_cache', name_cache_calls.append)
    original_execute = db.DBConnection._execute
    injected = []

    def failing_execute(connection, query, args=None, fetchall=False, fetchone=False):
        if (query.startswith('UPDATE [search_templates]') and args
                and 'CustomTitle' in args and not injected):
            injected.append(query)
            raise sqlite3.OperationalError('injected later template write failure')
        return original_execute(connection, query, args, fetchall=fetchall, fetchone=fetchone)

    monkeypatch.setattr(db.DBConnection, '_execute', failing_execute)
    response = await _patch_series(http_client, create_url, auth_headers, _webui_patch_payload())

    assert response.code == 500
    assert injected
    assert _raw_series_rows(env['db_path']) == before_rows
    assert _memory_series_state(series) == before_memory
    assert name_cache_calls == []
    assert env['ws_events'] == []
