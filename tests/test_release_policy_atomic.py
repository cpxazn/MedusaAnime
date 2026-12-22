# coding=utf-8
"""POLICY-01 regression tests: transactional release policy replacement.

Updating config.release.blacklist / whitelist / fallbackGroups / fallbackDays
must commit as ONE SQLite transaction. On failure, neither the database nor
the in-memory series state may change.
"""
from __future__ import unicode_literals

import json
import os
import sqlite3
import threading
from unittest.mock import Mock, patch

from medusa import app as medusa_app
from medusa import db
from medusa.indexers.config import INDEXER_TVDBV2
from medusa.search_templates import SearchTemplates
from medusa.server.core import get_apiv2_handlers
from medusa.tv import Series

import pytest

from six import iteritems

from tests.series_schema import create_series_table

import tornado.web

TEST_API_KEY = '***'
SERIES_ID = 240083
SLUG = 'tvdb{0}'.format(SERIES_ID)

OLD_WHITELIST = ['SubsPlease']
OLD_BLACKLIST = ['OldBad']
OLD_FALLBACK_GROUPS = ['SubsPlease', 'Erai-raws']
OLD_FALLBACK_DAYS = 3


# --- API test fixtures (mirrors tests/apiv2/conftest.py) -------------------

@pytest.fixture(scope='session')
def app():
    medusa_app.APP_VERSION = '0.0.0'
    return tornado.web.Application(get_apiv2_handlers(''))


@pytest.fixture
def auth_headers(app_config):
    username = app_config('WEB_USERNAME', 'user')
    password = app_config('WEB_PASSWORD', 'password')
    return dict(auth_username=username, auth_password=password)


@pytest.fixture
def create_url(app_config, base_url):
    def create(url, **kwargs):
        api_key = app_config('API_KEY', TEST_API_KEY)
        params = dict(api_key=api_key)
        params.update(kwargs)
        q = '?' + ('&'.join(['{0}={1}'.format(k, v) for k, v in iteritems(params)])) if params else ''
        return '{base}{url}{query}'.format(base=base_url, url=url, query=q)
    return create


# --- Database fixtures ------------------------------------------------------

@pytest.fixture(autouse=True)
def isolate_database(tmp_path, monkeypatch):
    """Point medusa's main DB at a per-test real SQLite file."""
    monkeypatch.setattr(medusa_app, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(db, 'db_cons', {})
    monkeypatch.setattr(db, 'db_locks', {})
    yield
    for connection in list(db.db_cons.values()):
        connection.close()


@pytest.fixture
def release_db(isolate_database):
    """Create real blacklist/whitelist/tv_shows tables with the OLD policy."""
    main_db_con = db.DBConnection()
    main_db_con.action(
        'CREATE TABLE blacklist (show_id INTEGER, range TEXT, keyword TEXT, indexer_id NUMERIC)')
    main_db_con.action(
        'CREATE TABLE whitelist (show_id INTEGER, range TEXT, keyword TEXT, indexer_id NUMERIC)')
    main_db_con.action(
        'CREATE TABLE tv_shows (indexer NUMERIC, indexer_id NUMERIC, '
        'anime_release_group_fallback_groups TEXT, anime_release_group_fallback_days NUMERIC)')
    main_db_con.action(
        'INSERT INTO tv_shows (indexer, indexer_id, anime_release_group_fallback_groups, '
        'anime_release_group_fallback_days) VALUES (?, ?, ?, ?)',
        [INDEXER_TVDBV2, SERIES_ID, json.dumps(OLD_FALLBACK_GROUPS), OLD_FALLBACK_DAYS])
    for keyword in OLD_WHITELIST:
        main_db_con.action(
            'INSERT INTO whitelist (show_id, keyword, indexer_id) VALUES (?, ?, ?)',
            [SERIES_ID, keyword, INDEXER_TVDBV2])
    for keyword in OLD_BLACKLIST:
        main_db_con.action(
            'INSERT INTO blacklist (show_id, keyword, indexer_id) VALUES (?, ?, ?)',
            [SERIES_ID, keyword, INDEXER_TVDBV2])
    return main_db_con


def read_policy():
    """Read the committed policy through a separate raw SQLite connection.

    A brand-new connection only sees COMMITTED rows, so partial uncommitted
    writes cannot leak into the assertions.
    """
    path = os.path.join(medusa_app.DATA_DIR, medusa_app.APPLICATION_DB)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        policy = {
            'whitelist': [row['keyword'] for row in
                          con.execute('SELECT keyword FROM whitelist ORDER BY keyword')],
            'blacklist': [row['keyword'] for row in
                          con.execute('SELECT keyword FROM blacklist ORDER BY keyword')],
        }
        row = con.execute(
            'SELECT anime_release_group_fallback_groups, anime_release_group_fallback_days '
            'FROM tv_shows').fetchone()
        policy['fallback_groups'] = json.loads(row['anime_release_group_fallback_groups'])
        policy['fallback_days'] = int(row['anime_release_group_fallback_days'])
        return policy
    finally:
        con.close()


def old_policy():
    return {'whitelist': sorted(OLD_WHITELIST), 'blacklist': sorted(OLD_BLACKLIST),
            'fallback_groups': list(OLD_FALLBACK_GROUPS), 'fallback_days': OLD_FALLBACK_DAYS}


def build_series():
    """A real Series instance with minimal state (no indexer/DB load)."""
    series = Series.__new__(Series)
    series.__dict__['_TV__dirty'] = False
    series.__dict__['_TV__ignored_properties'] = {
        'episodes', 'next_aired', 'release_groups', 'imdb_info', 'last_file_check', 'lock'}
    series.__dict__['lock'] = threading.Lock()
    series.indexer = INDEXER_TVDBV2
    series.indexerid = SERIES_ID
    series.name = 'Test Series'
    series._release_groups = None
    # Mirror the plain/private state the real __init__ would have set, so the
    # API patch handler's PatchField hasattr() checks see a normal series.
    series._aliases = set()
    series._location = ''
    series._show_lists = ''
    series._templates = None
    series._search_templates = Mock()
    series.externals = {}
    series.imdb_id = ''
    series.imdb_info = {}
    series.network = ''
    series.genre = ''
    series.classification = ''
    series.runtime = 0
    series.plot = None
    series.quality = 0
    series.season_folders = 0
    series.status = 'Unknown'
    series._airs = ''
    series.airdate_offset = 0
    series.start_year = 0
    series.paused = 0
    series.air_by_date = 0
    series.subtitles = 0
    series.notify_list = {}
    series.dvd_order = 0
    series.lang = 'en-US'
    series._last_update_indexer = 1
    series.last_file_check = None
    series.sports = 0
    series.anime = 0
    series.scene = 0
    series._release_required_words = ''
    series._release_ignored_words = ''
    series.release_ignored_exclude = 0
    series.release_required_exclude = 0
    series.default_ep_status = 5
    series.episodes = {}
    series._prev_airdate_revision = None
    series._next_aired = 0
    series._indexer_api = None
    series.anime_release_group_last_switch = None
    series.anime_release_group_fallback_groups = list(OLD_FALLBACK_GROUPS)
    series.anime_release_group_fallback_days = OLD_FALLBACK_DAYS
    return series


@pytest.fixture
def series(release_db):
    return build_series()


@pytest.fixture
def api_series(release_db):
    series = build_series()
    series.save_to_db = Mock()
    series.to_json = Mock(return_value={'id': {'slug': SLUG}})
    return series


# --- Failure injection ------------------------------------------------------

@pytest.fixture
def arm_db_failure(monkeypatch):
    """Raise sqlite3.OperationalError on the nth execution of a matching query."""
    state = {'matcher': None, 'nth': 1, 'hits': 0}
    original = db.DBConnection._execute

    def _execute(self, query, args=None, fetchall=False, fetchone=False):
        if state['matcher'] and state['matcher'] in query:
            state['hits'] += 1
            if state['hits'] == state['nth']:
                raise sqlite3.OperationalError('injected database failure')
        return original(self, query, args=args, fetchall=fetchall, fetchone=fetchone)

    monkeypatch.setattr(db.DBConnection, '_execute', _execute)

    def arm(matcher, nth=1):
        state.update(matcher=matcher, nth=nth, hits=0)
    return arm


async def patch_series(http_client, create_url, auth_headers, series, payload):
    with patch('medusa.server.api.v2.series.Series.find_by_identifier', return_value=series), \
            patch('medusa.server.api.v2.series.ws.Message'), \
            patch('medusa.tv.series.short_group_names', side_effect=lambda groups: list(groups)):
        return await http_client.fetch(
            create_url('/series/' + SLUG), method='PATCH',
            body=json.dumps(payload), headers={'Content-Type': 'application/json'},
            raise_error=False, **auth_headers)


def assert_memory_untouched(series):
    assert series.whitelist == OLD_WHITELIST
    assert series.blacklist == OLD_BLACKLIST
    assert series.anime_release_group_fallback_groups == OLD_FALLBACK_GROUPS
    assert series.anime_release_group_fallback_days == OLD_FALLBACK_DAYS


# --- Tests ------------------------------------------------------------------

def test_update_release_policy_second_insert_failure_keeps_old_state(series, arm_db_failure):
    """A failure on the 2nd whitelist INSERT must roll back the whole replacement."""
    assert series.whitelist == OLD_WHITELIST
    assert series.blacklist == OLD_BLACKLIST

    arm_db_failure('INSERT INTO [whitelist]', 2)

    with pytest.raises(sqlite3.OperationalError):
        series.update_release_policy(blacklist=['NewBad'],
                                     whitelist=['SubsPlease', 'Erai-raws'],
                                     fallback_groups=['Judas'],
                                     fallback_days=7)

    assert_memory_untouched(series)
    assert read_policy() == old_policy()


def test_update_release_policy_success_commits_everything(series):
    """A successful update persists lists AND fallback columns atomically."""
    with patch('medusa.tv.series.short_group_names', side_effect=lambda groups: groups):
        series.update_release_policy(blacklist=['NewBad'],
                                     whitelist=['Erai-raws'],
                                     fallback_groups=['Judas'],
                                     fallback_days=5)

    assert series.whitelist == ['Erai-raws']
    assert series.blacklist == ['NewBad']
    assert series.anime_release_group_fallback_groups == ['Judas']
    assert series.anime_release_group_fallback_days == 5
    assert read_policy() == {'whitelist': ['Erai-raws'], 'blacklist': ['NewBad'],
                             'fallback_groups': ['Judas'], 'fallback_days': 5}


def test_update_release_policy_preserves_clean_dirty_state(series):
    """Publishing already-persisted fallback columns must not dirty a clean row."""
    assert series.dirty is False
    with patch('medusa.tv.series.short_group_names', side_effect=lambda groups: groups):
        series.update_release_policy(fallback_groups=['Judas'], fallback_days=5)

    assert series.anime_release_group_fallback_groups == ['Judas']
    assert series.anime_release_group_fallback_days == 5
    assert series.dirty is False


def test_update_release_policy_preserves_existing_dirty_state(series):
    """Publication must not clear unrelated unsaved changes."""
    series.__dict__['_TV__dirty'] = True
    with patch('medusa.tv.series.short_group_names', side_effect=lambda groups: groups):
        series.update_release_policy(fallback_groups=['Judas'], fallback_days=5)

    assert series.dirty is True


@pytest.mark.gen_test
async def test_api_mixed_patch_persists_normalized_fallback_policy(
        series, release_db, http_client, create_url, auth_headers):
    """A real combined save writes the same normalized policy as the model."""
    release_db.action('DROP TABLE tv_shows')
    create_series_table(release_db.connection)
    release_db.action(
        'CREATE TABLE imdb_info (imdb_info_id INTEGER PRIMARY KEY, indexer NUMERIC, '
        'indexer_id INTEGER, imdb_id TEXT, title TEXT, year NUMERIC)')
    release_db.action(
        'INSERT INTO tv_shows (indexer, indexer_id, anime_release_group_fallback_groups, '
        'anime_release_group_fallback_days) VALUES (?, ?, ?, ?)',
        [INDEXER_TVDBV2, SERIES_ID, json.dumps(OLD_FALLBACK_GROUPS), OLD_FALLBACK_DAYS])
    series.to_json = Mock(return_value={'id': {'slug': SLUG}})

    response = await patch_series(http_client, create_url, auth_headers, series, {
        'language': 'ja',
        'config': {'release': {
            'fallbackGroups': ['  Judas  '],
            'fallbackDays': 7,
        }}},
    )

    assert response.code == 200
    assert read_policy()['fallback_groups'] == ['Judas']
    assert read_policy()['fallback_days'] == 7
    assert series.lang == 'ja'
    assert series.anime_release_group_fallback_groups == ['Judas']
    assert series.anime_release_group_fallback_days == 7
    assert series.dirty is False


@pytest.mark.gen_test
async def test_api_property_setter_error_rolls_back_partial_alias_writes(
        api_series, release_db, http_client, create_url, auth_headers):
    """A real property setter error aborts the transaction after its INSERT."""
    release_db.action(
        'CREATE TABLE scene_exceptions '
        '(exception_id INTEGER PRIMARY KEY, indexer INTEGER, series_id INTEGER, title TEXT, '
        'season NUMERIC DEFAULT -1, custom NUMERIC DEFAULT 0)')
    release_db.action(
        'INSERT INTO scene_exceptions (indexer, series_id, title, season, custom) '
        'VALUES (?, ?, ?, ?, ?)', [INDEXER_TVDBV2, SERIES_ID, 'Existing Alias', -1, 1])

    def fail_after_partial_write(series_obj, exceptions):
        db.DBConnection().action(
            'INSERT INTO scene_exceptions (indexer, series_id, title, season, custom) '
            'VALUES (?, ?, ?, ?, ?)',
            [INDEXER_TVDBV2, SERIES_ID, 'Partial Alias', -1, 1])
        raise AttributeError('property setter failed after partial work')

    with patch('medusa.tv.series.update_scene_exceptions', side_effect=fail_after_partial_write):
        response = await patch_series(http_client, create_url, auth_headers, api_series, {
            'config': {'aliases': [{
                'title': 'Replacement Alias', 'season': -1, 'custom': 1,
            }]},
        })

    assert response.code == 500
    assert api_series.save_to_db.mock_calls == []
    assert api_series._aliases == set()
    assert release_db.select(
        'SELECT title FROM scene_exceptions WHERE series_id = ?', [SERIES_ID]
    ) == [{'title': 'Existing Alias'}]


def test_update_release_policy_name_resolution_failure_writes_nothing(series, arm_db_failure):
    """If short_group_names blows up, nothing must even reach the database."""
    # Any real write to the whitelist table would raise through the injection.
    arm_db_failure('INSERT INTO [whitelist]', 1)

    with patch('medusa.tv.series.short_group_names', side_effect=RuntimeError('AniDB down')):
        with pytest.raises(RuntimeError):
            series.update_release_policy(whitelist=['Erai-raws'], fallback_days=9)

    assert_memory_untouched(series)
    assert read_policy() == old_policy()


@pytest.mark.gen_test
async def test_api_combined_patch_failure_rolls_back_everything(api_series, arm_db_failure,
                                                                http_client, create_url,
                                                                auth_headers):
    """Fail the tv_shows UPDATE mid-patch: no table and no memory may change."""
    arm_db_failure('UPDATE [tv_shows]', 1)

    response = await patch_series(http_client, create_url, auth_headers, api_series, {
        'config': {'release': {
            'blacklist': ['NewBad'],
            'whitelist': ['Erai-raws'],
            'fallbackGroups': ['Judas'],
            'fallbackDays': 7,
        }}})

    assert response.code == 500
    assert api_series.save_to_db.mock_calls == []
    assert_memory_untouched(api_series)
    assert read_policy() == old_policy()


@pytest.mark.gen_test
@pytest.mark.parametrize('release_payload', [
    {'fallbackDays': -1},
    {'fallbackDays': True},
    {'fallbackDays': 'abc'},
    {'blacklist': ['']},
    {'whitelist': [123]},
    {'whitelist': 'SubsPlease'},
    {'blacklist': ['GoodBut'], 'fallbackDays': -1},
])
async def test_api_invalid_release_policy_rejected_before_writes(
        release_payload, api_series, http_client, create_url, auth_headers):
    """Invalid release policy fields get 400 with zero DB writes and zero mutation."""
    response = await patch_series(
        http_client, create_url, auth_headers, api_series, {'config': {'release': release_payload}})

    assert response.code == 400
    assert api_series.save_to_db.mock_calls == []
    assert_memory_untouched(api_series)
    assert read_policy() == old_policy()


@pytest.mark.gen_test
async def test_api_deliberate_clear(api_series, http_client, create_url, auth_headers):
    """Empty lists and 0 days are a deliberate clear and must fully persist."""
    response = await patch_series(http_client, create_url, auth_headers, api_series, {
        'config': {'release': {
            'blacklist': [],
            'whitelist': [],
            'fallbackGroups': [],
            'fallbackDays': 0,
        }}})

    assert response.code == 200
    accepted = json.loads(response.body)
    assert accepted == {'config': {'release': {
        'blacklist': [], 'whitelist': [], 'fallbackGroups': [], 'fallbackDays': 0}}}
    assert read_policy() == {'whitelist': [], 'blacklist': [],
                             'fallback_groups': [], 'fallback_days': 0}
    assert api_series.whitelist == []
    assert api_series.blacklist == []
    assert api_series.anime_release_group_fallback_groups == []
    assert api_series.anime_release_group_fallback_days == 0
    api_series.save_to_db.assert_called_once_with()


def test_whitelist_and_blacklist_setters_stay_atomic(series, arm_db_failure):
    """series.whitelist/blacklist setters commit fully or not at all."""
    with patch('medusa.tv.series.short_group_names', side_effect=lambda groups: groups):
        series.whitelist = ['Erai-raws', 'Judas']

    assert series.whitelist == ['Erai-raws', 'Judas']
    assert read_policy()['whitelist'] == ['Erai-raws', 'Judas']

    arm_db_failure('INSERT INTO [blacklist]', 2)
    with patch('medusa.tv.series.short_group_names', side_effect=lambda groups: groups):
        with pytest.raises(sqlite3.OperationalError):
            series.blacklist = ['NewBad', 'OtherBad']

    policy = read_policy()
    assert series.blacklist == OLD_BLACKLIST
    assert policy['blacklist'] == OLD_BLACKLIST
    # Previous successful write survived; no partial rows from the failed one.
    assert policy['whitelist'] == ['Erai-raws', 'Judas']


@pytest.mark.gen_test
async def test_api_mixed_payload_failure_does_not_leak_non_release_fields(
        api_series, arm_db_failure, http_client, create_url, auth_headers):
    """Mixed PATCH failure in update_release_policy must not mutate app.showList fields."""
    arm_db_failure('UPDATE [tv_shows]', 1)

    response = await patch_series(http_client, create_url, auth_headers, api_series, {
        'language': 'ja',
        'config': {
            'paused': True,
            'qualities': {'allowed': [2]},
            'release': {
                'blacklist': ['NewBad'],
                'whitelist': ['Erai-raws'],
                'fallbackGroups': ['Judas'],
                'fallbackDays': 7,
            },
        },
    })

    assert response.code == 500
    assert api_series.save_to_db.mock_calls == []
    assert api_series.lang == 'en-US'
    assert api_series.paused == 0
    assert api_series.quality == 0
    assert api_series.dirty is False
    assert_memory_untouched(api_series)
    assert read_policy() == old_policy()


@pytest.mark.gen_test
async def test_api_mixed_payload_save_to_db_failure_reverts_non_release_fields(
        api_series, http_client, create_url, auth_headers):
    """If save_to_db fails after patching non-release fields, revert them in memory."""
    api_series.save_to_db.side_effect = sqlite3.OperationalError('disk full')

    response = await patch_series(http_client, create_url, auth_headers, api_series, {
        'language': 'ja',
        'config': {
            'paused': True,
            'qualities': {'allowed': [2]},
        },
    })

    assert response.code == 500
    assert api_series.lang == 'en-US'
    assert api_series.paused == 0
    assert api_series.quality == 0
    assert api_series.dirty is False


@pytest.mark.gen_test
async def test_api_mixed_payload_success_updates_both_release_and_series_fields(
        api_series, http_client, create_url, auth_headers):
    """A valid mixed PATCH persists release policy atomically and updates non-release fields."""
    response = await patch_series(http_client, create_url, auth_headers, api_series, {
        'language': 'ja',
        'config': {
            'paused': True,
            'release': {
                'whitelist': ['Erai-raws'],
                'fallbackDays': 5,
            },
        },
    })

    assert response.code == 200
    accepted = json.loads(response.body)
    assert accepted == {
        'language': 'ja',
        'config': {
            'paused': True,
            'release': {
                'whitelist': ['Erai-raws'],
                'fallbackDays': 5,
            },
        },
    }
    assert api_series.lang == 'ja'
    assert api_series.paused == 1
    assert api_series.whitelist == ['Erai-raws']
    assert api_series.anime_release_group_fallback_days == 5
    api_series.save_to_db.assert_called_once_with()
    assert read_policy() == {
        'whitelist': ['Erai-raws'],
        'blacklist': sorted(OLD_BLACKLIST),
        'fallback_groups': list(OLD_FALLBACK_GROUPS),
        'fallback_days': 5,
    }


@pytest.mark.gen_test
async def test_api_alias_template_later_save_failure_rolls_back_all_state(
        api_series, release_db, http_client, create_url, auth_headers):
    """A later save failure rolls back alias/template rows and both memory lists."""
    release_db.action(
        'CREATE TABLE scene_exceptions '
        '(exception_id INTEGER PRIMARY KEY, indexer INTEGER, series_id INTEGER, title TEXT, '
        'season NUMERIC DEFAULT -1, custom NUMERIC DEFAULT 0)'
    )
    release_db.action(
        'CREATE TABLE search_templates ('
        'search_template_id INTEGER PRIMARY KEY AUTOINCREMENT, template TEXT, title TEXT, '
        'indexer INTEGER, series_id INTEGER, season INTEGER, enabled INTEGER DEFAULT 1, '
        '`default` INTEGER DEFAULT 1, season_search INTEGER DEFAULT 0)'
    )
    release_db.action(
        'INSERT INTO scene_exceptions (indexer, series_id, title, season, custom) '
        'VALUES (?, ?, ?, ?, ?)', [INDEXER_TVDBV2, SERIES_ID, 'Existing Alias', -1, 1])
    release_db.action(
        'INSERT INTO search_templates '
        '(template, title, indexer, series_id, season, enabled, `default`, season_search) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        ['%SN Old', 'Existing Alias', INDEXER_TVDBV2, SERIES_ID, -1, 1, 0, 0])

    api_series._aliases = set()
    api_series._search_templates = SearchTemplates(api_series)
    api_series._search_templates.read_from_db()
    old_templates = list(api_series._search_templates.templates)
    api_series.save_to_db.side_effect = sqlite3.OperationalError('later save failed')

    response = await patch_series(http_client, create_url, auth_headers, api_series, {
        'config': {
            'aliases': [{'title': 'Replacement Alias', 'season': -1, 'custom': 1}],
            'searchTemplates': [{
                'template': '%SN New', 'title': 'New Custom', 'season': -1,
                'enabled': 1, 'default': 0, 'seasonSearch': 0,
            }],
        },
    })

    assert response.code == 500
    assert api_series._aliases == set()
    assert api_series._search_templates.templates == old_templates
    assert release_db.select(
        'SELECT title FROM scene_exceptions WHERE series_id = ?', [SERIES_ID]
    ) == [{'title': 'Existing Alias'}]
    assert release_db.select(
        'SELECT title FROM search_templates WHERE series_id = ?', [SERIES_ID]
    ) == [{'title': 'Existing Alias'}]
