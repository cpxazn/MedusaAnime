# coding=utf-8
"""Regression tests for alias API writes and matcher/cache consistency."""
from __future__ import unicode_literals

import json
import logging
import sqlite3
import threading
from collections import defaultdict
from types import SimpleNamespace

from medusa import app, db, name_cache, scene_exceptions
from medusa.helpers import get_show
from medusa.search_templates import SearchTemplates
from medusa.tv.series import Series

import pytest

TVDB = 1


class FakeSeries(object):
    """Minimal library show used by the real name cache and matcher helpers."""

    def __init__(self, series_id, name, is_anime=False):
        self.indexer = TVDB
        self.indexerid = series_id
        self.name = name
        self.is_anime = is_anime
        self.start_year = None
        self.title = name
        self.imdb_year = 0

    @property
    def series_id(self):
        return self.indexerid


@pytest.fixture
def alias_db(tmp_path, monkeypatch):
    """Provide disposable main.db scene_exceptions and cache.db scene_names tables."""
    monkeypatch.setattr(app, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(app, 'APPLICATION_DB', 'main.db')
    monkeypatch.setattr(db, 'db_cons', {})
    monkeypatch.setattr(db, 'db_locks', {})
    monkeypatch.setattr(scene_exceptions, 'exceptions_cache', defaultdict(lambda: defaultdict(set)))
    monkeypatch.setattr(name_cache, 'name_cache', {})
    monkeypatch.setattr(name_cache, 'name_cache_lock', threading.RLock())
    monkeypatch.setattr(name_cache, '_retired_names', defaultdict(set), raising=False)
    monkeypatch.setattr(app, 'showList', [])

    main = db.DBConnection()
    main.action(
        'CREATE TABLE scene_exceptions '
        '(exception_id INTEGER PRIMARY KEY, indexer INTEGER, series_id INTEGER, title TEXT, '
        'season NUMERIC DEFAULT -1, custom NUMERIC DEFAULT 0)'
    )
    main.action(
        'CREATE TABLE search_templates ('
        'search_template_id INTEGER PRIMARY KEY AUTOINCREMENT, template TEXT, title TEXT, '
        'indexer INTEGER, series_id INTEGER, season INTEGER, enabled INTEGER DEFAULT 1, '
        '`default` INTEGER DEFAULT 1, season_search INTEGER DEFAULT 0)'
    )
    cache_db = db.DBConnection('cache.db')
    cache_db.action('CREATE TABLE scene_names (indexer_id INTEGER, name TEXT, indexer NUMERIC)')

    yield SimpleNamespace(main=main, cache=cache_db)

    main.connection.close()
    cache_db.connection.close()


async def _request(http_client, create_url, auth_headers, method, path, payload=None):
    kwargs = dict(auth_headers)
    kwargs['method'] = method
    if payload is not None:
        kwargs['body'] = json.dumps(payload)
        kwargs['headers'] = {'Content-Type': 'application/json'}
    return await http_client.fetch(create_url(path), raise_error=False, **kwargs)


def _insert_alias(env, indexer, series_id, title, season=-1, custom=1):
    env.main.action(
        'INSERT INTO scene_exceptions (indexer, series_id, title, season, custom) VALUES (?, ?, ?, ?, ?)',
        [indexer, series_id, title, season, custom]
    )


def _normalized_titles(show, season=-1):
    return {exception.title for exception in scene_exceptions.get_scene_exceptions(show, season)}


@pytest.mark.gen_test
async def test_alias_lifecycle_refreshes_matcher_and_name_cache_without_restart(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """Create, season override, rename/move and delete update caches immediately."""
    monkeypatch.setattr(
        scene_exceptions, 'retrieve_exceptions',
        lambda *args, **kwargs: pytest.fail('alias writes must not fetch upstream exception lists')
    )

    old_show = FakeSeries(123, 'Alpha Show')
    new_show = FakeSeries(456, 'Beta Show')
    unrelated = FakeSeries(789, 'Unrelated Show')
    monkeypatch.setattr(app, 'showList', [old_show, new_show, unrelated])

    _insert_alias(alias_db, TVDB, 123, 'Nonlocal Old', -1, custom=0)
    _insert_alias(alias_db, TVDB, 456, 'Nonlocal New', -1, custom=0)
    _insert_alias(alias_db, TVDB, 789, 'Unrelated Alias', 1, custom=0)
    scene_exceptions.refresh_exceptions_cache()
    name_cache.addNameToCache('Unrelated Show', TVDB, 789)

    # POST a local series-level alias: immediately visible to the matcher and search helper.
    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/alias',
        {'series': 'tvdb123', 'name': 'Local Alias', 'type': 'local'}
    )
    assert response.code == 201
    alias_id = json.loads(response.body)['id']

    assert _normalized_titles(old_show, -1) == {'Local Alias', 'Nonlocal Old'}
    assert 'Local Alias' in Series.get_all_possible_names(old_show, -1)
    assert get_show('Local Alias') is old_show
    assert name_cache.retrieveNameFromCache('Local Alias') == (TVDB, 123)
    assert _normalized_titles(unrelated, 1) == {'Unrelated Alias'}
    assert get_show('Unrelated Alias') is unrelated

    # POST a season override and immediately resolve season-specific aliases.
    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/alias',
        {'series': 'tvdb123', 'name': 'Local Season Two', 'type': 'local', 'season': 2}
    )
    assert response.code == 201
    season_id = json.loads(response.body)['id']

    assert _normalized_titles(old_show, 2) == {'Local Season Two'}
    assert scene_exceptions.get_season_from_name(old_show, 'local season two') == 2
    assert 'Local Season Two' in Series.get_all_possible_names(old_show, 2)

    # PUT changes season from all-season to season 0 (specials) and renames the alias.
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(alias_id),
        {'id': alias_id, 'series': 'tvdb123', 'name': 'Special Alias', 'type': 'local', 'season': 0}
    )
    assert response.code == 204
    assert 'Local Alias' not in _normalized_titles(old_show, -1)
    assert _normalized_titles(old_show, 0) == {'Special Alias'}
    assert scene_exceptions.get_season_from_name(old_show, 'Special Alias') == 0
    assert name_cache.retrieveNameFromCache('Local Alias') != (TVDB, 123)
    assert name_cache.retrieveNameFromCache('Special Alias') == (TVDB, 123)
    assert get_show('Special Alias') is old_show

    # PUT moves the alias to another series and season, updating both old and new identities.
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(alias_id),
        {'id': alias_id, 'series': 'tvdb456', 'name': 'Moved Alias', 'type': 'local', 'season': 3}
    )
    assert response.code == 204
    assert 'Special Alias' not in _normalized_titles(old_show, 0)
    assert _normalized_titles(new_show, 3) == {'Moved Alias'}
    assert _normalized_titles(new_show, -1) == {'Nonlocal New'}
    assert name_cache.retrieveNameFromCache('Special Alias') != (TVDB, 123)
    assert name_cache.retrieveNameFromCache('Moved Alias') == (TVDB, 456)
    assert get_show('Moved Alias') is new_show
    assert get_show('Nonlocal Old') is old_show

    # DELETE removes the alias from the matcher/name cache while keeping non-local aliases.
    response = await _request(http_client, create_url, auth_headers, 'DELETE', '/alias/{0}'.format(alias_id))
    assert response.code == 204
    assert 'Moved Alias' not in _normalized_titles(new_show, 3)
    assert name_cache.retrieveNameFromCache('Moved Alias') != (TVDB, 456)
    assert get_show('Moved Alias') is None
    assert _normalized_titles(new_show, -1) == {'Nonlocal New'}
    assert get_show('Nonlocal New') is new_show

    # Season overrides remain independently addressable and deletable.
    response = await _request(http_client, create_url, auth_headers, 'DELETE', '/alias/{0}'.format(season_id))
    assert response.code == 204
    assert scene_exceptions.get_season_scene_exceptions(old_show, 2) == set()
    assert get_show('Local Season Two') is None


@pytest.mark.gen_test
async def test_alias_write_failure_leaves_matcher_and_name_cache_untouched(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """A rolled back write must not refresh or clear any cache."""
    show = FakeSeries(123, 'Alpha Show')
    monkeypatch.setattr(app, 'showList', [show])

    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/alias',
        {'series': 'tvdb123', 'name': 'Original Alias', 'type': 'local'}
    )
    assert response.code == 201
    alias_id = json.loads(response.body)['id']
    assert _normalized_titles(show, -1) == {'Original Alias'}
    assert name_cache.retrieveNameFromCache('Original Alias') == (TVDB, 123)

    alias_db.main.action(
        'CREATE TRIGGER reject_update BEFORE UPDATE ON scene_exceptions '
        "BEGIN SELECT RAISE(ABORT, 'update blocked'); END"
    )
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(alias_id),
        {'id': alias_id, 'series': 'tvdb123', 'name': 'Rolled Back Alias', 'type': 'local'}
    )
    assert response.code == 500
    assert _normalized_titles(show, -1) == {'Original Alias'}
    assert name_cache.retrieveNameFromCache('Original Alias') == (TVDB, 123)
    assert name_cache.retrieveNameFromCache('Rolled Back Alias') != (TVDB, 123)
    assert alias_db.main.select('SELECT title FROM scene_exceptions WHERE exception_id = ?', [alias_id]) == [
        {'title': 'Original Alias'}
    ]

    alias_db.main.action('DROP TRIGGER reject_update')
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(alias_id),
        {'id': alias_id, 'series': 'tvdb123', 'name': 'Retried Alias', 'type': 'local'}
    )
    assert response.code == 204
    assert _normalized_titles(show, -1) == {'Retried Alias'}
    assert name_cache.retrieveNameFromCache('Retried Alias') == (TVDB, 123)

    alias_db.main.action(
        'CREATE TRIGGER reject_delete BEFORE DELETE ON scene_exceptions '
        "BEGIN SELECT RAISE(ABORT, 'delete blocked'); END"
    )
    response = await _request(http_client, create_url, auth_headers, 'DELETE', '/alias/{0}'.format(alias_id))
    assert response.code == 500
    assert _normalized_titles(show, -1) == {'Retried Alias'}
    assert name_cache.retrieveNameFromCache('Retried Alias') == (TVDB, 123)

    alias_db.main.action('DROP TRIGGER reject_delete')
    response = await _request(http_client, create_url, auth_headers, 'DELETE', '/alias/{0}'.format(alias_id))
    assert response.code == 204
    assert _normalized_titles(show, -1) == set()
    assert name_cache.retrieveNameFromCache('Retried Alias') != (TVDB, 123)


@pytest.mark.gen_test
async def test_legacy_null_season_get_put_and_refresh_are_safe(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """Legacy SQL NULL seasons are readable, repaired on refresh and normalized on write."""
    show = FakeSeries(123, 'Alpha Show')
    valid_show = FakeSeries(456, 'Valid Show')
    monkeypatch.setattr(app, 'showList', [show, valid_show])

    _insert_alias(alias_db, TVDB, 123, 'Legacy Null', None, custom=1)
    _insert_alias(alias_db, TVDB, 456, 'Valid Alias', 2, custom=0)

    scene_exceptions.refresh_exceptions_cache()
    assert _normalized_titles(show, -1) == {'Legacy Null'}
    assert _normalized_titles(valid_show, 2) == {'Valid Alias'}
    assert alias_db.main.select(
        'SELECT season FROM scene_exceptions WHERE series_id = 123 AND title = ?', ['Legacy Null']
    ) == [{'season': -1}]

    # GET must serialize legacy NULL as an all-season alias instead of comparing None >= 0.
    response = await _request(http_client, create_url, auth_headers, 'GET', '/alias?series=tvdb123')
    assert response.code == 200
    aliases = json.loads(response.body)
    assert len(aliases) == 1
    assert aliases[0]['season'] is None

    # Explicit null season on POST is stored as -1.
    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/alias',
        {'series': 'tvdb123', 'name': 'Explicit Null', 'type': 'local', 'season': None}
    )
    assert response.code == 201
    explicit_id = json.loads(response.body)['id']
    assert alias_db.main.select(
        'SELECT season FROM scene_exceptions WHERE exception_id = ?', [explicit_id]
    ) == [{'season': -1}]
    assert 'Explicit Null' in _normalized_titles(show, -1)

    # GET -> PUT round-trip preserves the all-season sentinel as SQL -1, not NULL.
    response = await _request(http_client, create_url, auth_headers, 'GET', '/alias/{0}'.format(explicit_id))
    assert response.code == 200
    payload = json.loads(response.body)
    assert payload['season'] is None
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(explicit_id), payload
    )
    assert response.code == 204
    assert alias_db.main.select(
        'SELECT season FROM scene_exceptions WHERE exception_id = ?', [explicit_id]
    ) == [{'season': -1}]
    assert 'Explicit Null' in _normalized_titles(show, -1)

    # Specimen season 0 must round-trip as zero, not NULL or -1.
    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/alias',
        {'series': 'tvdb123', 'name': 'Specials Alias', 'type': 'local', 'season': 0}
    )
    assert response.code == 201
    specials_id = json.loads(response.body)['id']
    assert alias_db.main.select(
        'SELECT season FROM scene_exceptions WHERE exception_id = ?', [specials_id]
    ) == [{'season': 0}]
    response = await _request(http_client, create_url, auth_headers, 'GET', '/alias/{0}'.format(specials_id))
    assert response.code == 200
    payload = json.loads(response.body)
    assert payload['season'] == 0
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(specials_id), payload
    )
    assert response.code == 204
    assert alias_db.main.select(
        'SELECT season FROM scene_exceptions WHERE exception_id = ?', [specials_id]
    ) == [{'season': 0}]
    assert 'Specials Alias' in _normalized_titles(show, 0)

    scene_exceptions.refresh_exceptions_cache()
    assert _normalized_titles(valid_show, 2) == {'Valid Alias'}
    assert 'Explicit Null' in _normalized_titles(show, -1)
    assert 'Specials Alias' in _normalized_titles(show, 0)


def test_update_scene_exceptions_rollback_preserves_cache_and_rows(alias_db):
    """A failed alias replacement transaction leaves DB and matcher cache unchanged."""
    show = FakeSeries(123, 'Alpha Show')
    _insert_alias(alias_db, TVDB, 123, 'Existing Alias', None, custom=1)
    scene_exceptions.refresh_exceptions_cache()
    scene_exceptions.update_scene_exceptions(show, [
        {'title': 'Existing Alias', 'season': None, 'custom': 1}
    ])
    assert _normalized_titles(show, -1) == {'Existing Alias'}
    assert alias_db.main.select(
        'SELECT season FROM scene_exceptions WHERE series_id = 123'
    ) == [{'season': -1}]

    alias_db.main.action(
        'CREATE TRIGGER reject_insert BEFORE INSERT ON scene_exceptions '
        "BEGIN SELECT RAISE(ABORT, 'insert blocked'); END"
    )
    with pytest.raises(sqlite3.DatabaseError):
        scene_exceptions.update_scene_exceptions(show, [
            {'title': 'Replacement Alias', 'season': 2, 'custom': 1}
        ])
    assert _normalized_titles(show, -1) == {'Existing Alias'}
    assert alias_db.main.select(
        'SELECT title, season FROM scene_exceptions WHERE series_id = 123'
    ) == [{'title': 'Existing Alias', 'season': -1}]


def test_update_scene_exceptions_rejects_malformed_payload_before_delete(alias_db):
    """A bad later item cannot partially replace a valid alias payload."""
    show = FakeSeries(123, 'Alpha Show')
    _insert_alias(alias_db, TVDB, 123, 'Existing Alias', -1, custom=1)
    scene_exceptions.refresh_exceptions_cache()

    with pytest.raises(ValueError):
        scene_exceptions.update_scene_exceptions(show, [
            {'title': 'Replacement Alias', 'season': -1, 'custom': 1},
            None,
        ])

    assert _normalized_titles(show, -1) == {'Existing Alias'}
    assert alias_db.main.select(
        'SELECT title FROM scene_exceptions WHERE series_id = 123'
    ) == [{'title': 'Existing Alias'}]


def test_update_scene_exceptions_refreshes_cache_after_outer_commit(alias_db):
    """The old cache remains live until the enclosing transaction commits."""
    show = FakeSeries(123, 'Alpha Show')
    _insert_alias(alias_db, TVDB, 123, 'Existing Alias', -1, custom=1)
    scene_exceptions.refresh_exceptions_cache()

    with db.DBConnection().transaction():
        scene_exceptions.update_scene_exceptions(show, [
            {'title': 'Replacement Alias', 'season': -1, 'custom': 1},
        ])
        assert _normalized_titles(show, -1) == {'Existing Alias'}

    assert _normalized_titles(show, -1) == {'Replacement Alias'}


def test_search_templates_malformed_payload_preserves_rows_and_memory(alias_db):
    """Validation happens before remove_custom and before memory publication."""
    show = FakeSeries(123, 'Alpha Show')
    templates = SearchTemplates(show)
    templates.main_db_con.action(
        'INSERT INTO search_templates '
        '(template, title, indexer, series_id, season, enabled, `default`, season_search) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        ['%SN Old', 'Existing Custom', TVDB, 123, -1, 1, 0, 0],
    )
    templates.read_from_db()
    old_templates = templates.templates

    with pytest.raises(ValueError):
        templates.update([
            {'template': '%SN New', 'title': 'New Custom', 'season': -1, 'enabled': 1},
            {'template': 'missing required fields'},
        ])

    assert templates.templates is old_templates
    assert templates.main_db_con.select(
        'SELECT title FROM search_templates WHERE series_id = ?', [123]
    ) == [{'title': 'Existing Custom'}]


def test_search_templates_publish_after_outer_commit(alias_db):
    """The live template list changes only when the enclosing DB commit lands."""
    show = FakeSeries(123, 'Alpha Show')
    templates = SearchTemplates(show)
    templates.read_from_db()
    old_templates = templates.templates

    with db.DBConnection().transaction():
        templates.update([{
            'template': '%SN New', 'title': 'New Custom', 'season': -1,
            'enabled': 1, 'default': 0, 'seasonSearch': 0,
        }])
        assert templates.templates is old_templates

    assert [template.title for template in templates.templates] == ['New Custom']


def test_concurrent_refresh_cannot_overwrite_newer_alias_state(alias_db, monkeypatch):
    """Serialize refreshes so an in-flight old read cannot swap stale state last."""
    show = FakeSeries(123, 'Alpha Show')
    _insert_alias(alias_db, TVDB, 123, 'Old Alias', -1, custom=1)
    scene_exceptions.refresh_exceptions_cache()
    assert _normalized_titles(show, -1) == {'Old Alias'}

    real_connection = db.DBConnection
    first_select = [True]
    entered = threading.Event()
    release = threading.Event()

    class DelayedConnection(real_connection):
        def select(self, query, args=None):
            rows = real_connection.select(self, query, args)
            if first_select[0]:
                first_select[0] = False
                entered.set()
                release.wait(5)
            return rows

    monkeypatch.setattr(scene_exceptions.db, 'DBConnection', DelayedConnection)
    errors = []

    def refresh():
        try:
            scene_exceptions.refresh_exceptions_cache()
        except Exception as error:
            errors.append(error)

    first = threading.Thread(target=refresh)
    first.start()
    assert entered.wait(5)

    alias_db.main.action(
        'UPDATE scene_exceptions SET title = ? WHERE series_id = 123', ['New Alias']
    )
    second = threading.Thread(target=refresh)
    second.start()
    second.join(0.2)
    assert second.is_alive()

    release.set()
    first.join(5)
    second.join(5)
    assert not errors
    assert _normalized_titles(show, -1) == {'New Alias'}


def test_refresh_failure_preserves_existing_exceptions_cache(alias_db, monkeypatch):
    """The replacement cache is swapped only after a successful rebuild."""
    show = FakeSeries(123, 'Alpha Show')
    _insert_alias(alias_db, TVDB, 123, 'Existing Alias', -1, custom=1)
    scene_exceptions.refresh_exceptions_cache()
    assert _normalized_titles(show, -1) == {'Existing Alias'}

    class BrokenConnection(object):
        def select(self, *args, **kwargs):
            raise RuntimeError('database unavailable')

        def action(self, *args, **kwargs):
            raise RuntimeError('database unavailable')

    monkeypatch.setattr(scene_exceptions.db, 'DBConnection', lambda *args: BrokenConnection())
    with pytest.raises(RuntimeError):
        scene_exceptions.refresh_exceptions_cache()
    assert _normalized_titles(show, -1) == {'Existing Alias'}


@pytest.mark.gen_test
async def test_deleting_shared_alias_preserves_other_owner_and_unrelated_series(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """A shared normalized name still resolves to another series after alias removal."""
    show_a = FakeSeries(123, 'Alpha Show')
    show_b = FakeSeries(456, 'Beta Show')
    show_c = FakeSeries(789, 'Gamma Show')
    monkeypatch.setattr(app, 'showList', [show_a, show_b, show_c])

    _insert_alias(alias_db, TVDB, 123, 'Shared.Show', -1, custom=1)
    _insert_alias(alias_db, TVDB, 123, 'Keep Nonlocal', -1, custom=0)
    _insert_alias(alias_db, TVDB, 456, 'Shared Show', -1, custom=0)
    _insert_alias(alias_db, TVDB, 789, 'Gamma Alias', -1, custom=0)
    scene_exceptions.refresh_exceptions_cache()

    # Make the shared normalized name resolve to show A before deleting A's alias.
    name_cache.addNameToCache('Shared Show', TVDB, 456)
    name_cache.addNameToCache('Keep Nonlocal', TVDB, 123)
    name_cache.addNameToCache('Gamma Alias', TVDB, 789)
    name_cache.name_cache['shared show'] = (TVDB, 123)
    alias_db.cache.action(
        'INSERT INTO scene_names (indexer_id, name, indexer) VALUES (?, ?, ?)',
        [123, 'shared show', TVDB]
    )
    assert name_cache.retrieveNameFromCache('Shared Show') == (TVDB, 123)

    alias_id = alias_db.main.select(
        'SELECT exception_id FROM scene_exceptions WHERE series_id = 123 AND title = ?', ['Shared.Show']
    )[0]['exception_id']
    response = await _request(
        http_client, create_url, auth_headers, 'DELETE', '/alias/{0}'.format(alias_id)
    )
    assert response.code == 204

    # Shared normalized name falls back to the other still-owning series.
    assert name_cache.retrieveNameFromCache('Shared Show') == (TVDB, 456)
    assert get_show('Shared Show') is show_b
    assert _normalized_titles(show_b, -1) == {'Shared Show'}
    # A's non-local alias is preserved in the matcher and becomes resolvable by name.
    assert _normalized_titles(show_a, -1) == {'Keep Nonlocal'}
    assert get_show('Keep Nonlocal') is show_a
    assert name_cache.retrieveNameFromCache('Keep Nonlocal') == (TVDB, 123)
    # Unrelated series cache and name mappings remain intact.
    assert _normalized_titles(show_c, -1) == {'Gamma Alias'}
    assert name_cache.retrieveNameFromCache('Gamma Alias') == (TVDB, 789)
    assert get_show('Gamma Alias') is show_c


@pytest.mark.gen_test
async def test_series_alias_snapshot_and_templates_invalidate_on_both_owners(
        alias_db, http_client, create_url, auth_headers, monkeypatch, create_tvshow):
    """Loaded series snapshots and initialized templates refresh on rename, move and delete."""
    show_a = create_tvshow(indexer=TVDB, indexerid=123)
    show_a.name = 'Alpha Show'
    show_b = create_tvshow(indexer=TVDB, indexerid=456)
    show_b.name = 'Beta Show'
    monkeypatch.setattr(app, 'showList', [show_a, show_b])

    _insert_alias(alias_db, TVDB, 123, 'Old Alias', -1, custom=1)
    _insert_alias(alias_db, TVDB, 456, 'Beta Alias', -1, custom=0)
    scene_exceptions.refresh_exceptions_cache()

    for show in (show_a, show_b):
        show._search_templates = SearchTemplates(show)
        show._search_templates.generate()
    alias_db.main.action(
        'UPDATE search_templates SET enabled = 0 WHERE indexer = ? AND series_id = ? AND title = ?',
        [TVDB, 123, 'Alpha Show']
    )
    alias_db.main.action(
        'UPDATE search_templates SET enabled = 0 WHERE indexer = ? AND series_id = ? AND title = ?',
        [TVDB, 456, 'Beta Show']
    )
    alias_db.main.action(
        'INSERT INTO search_templates '
        '(template, title, indexer, series_id, season, enabled, `default`, season_search) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        ['custom template', 'Alpha Show', TVDB, 123, -1, 0, 0, 0]
    )

    # Populate the real loaded Series._aliases snapshots.
    assert {alias.title for alias in show_a.aliases} == {'Old Alias'}
    assert {alias.title for alias in show_b.aliases} == {'Beta Alias'}

    alias_id = alias_db.main.select(
        'SELECT exception_id FROM scene_exceptions WHERE series_id = 123 AND title = ?', ['Old Alias']
    )[0]['exception_id']

    # Rename within the same owner.
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(alias_id),
        {'id': alias_id, 'series': 'tvdb123', 'name': 'Renamed Alias', 'type': 'local', 'season': 2}
    )
    assert response.code == 204
    assert {alias.title for alias in show_a.aliases} == {'Renamed Alias'}
    assert all(t.title != 'Old Alias' for t in show_a._search_templates.templates)
    assert any(t.title == 'Renamed Alias' for t in show_a._search_templates.templates)
    assert alias_db.main.select(
        'SELECT enabled FROM search_templates WHERE indexer = ? AND series_id = ? AND title = ? '
        'AND `default` = 1',
        [TVDB, 123, 'Alpha Show']
    ) == [{'enabled': 0}, {'enabled': 0}]
    assert alias_db.main.select(
        'SELECT template, enabled FROM search_templates '
        'WHERE indexer = ? AND series_id = ? AND `default` = 0',
        [TVDB, 123]
    ) == [{'template': 'custom template', 'enabled': 0}]

    # Reassign to another owner and keep both owners' snapshots/templates current.
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(alias_id),
        {'id': alias_id, 'series': 'tvdb456', 'name': 'Moved Alias', 'type': 'local', 'season': 3}
    )
    assert response.code == 204
    assert show_a.aliases == set()
    assert {alias.title for alias in show_b.aliases} == {'Beta Alias', 'Moved Alias'}
    assert all(t.title not in ('Renamed Alias', 'Moved Alias') for t in show_a._search_templates.templates)
    assert any(t.title == 'Moved Alias' for t in show_b._search_templates.templates)
    assert alias_db.main.select(
        'SELECT enabled FROM search_templates WHERE indexer = ? AND series_id = ? AND title = ?',
        [TVDB, 456, 'Beta Show']
    ) == [{'enabled': 0}, {'enabled': 0}]
    assert alias_db.main.select(
        'SELECT template, enabled FROM search_templates '
        'WHERE indexer = ? AND series_id = ? AND `default` = 0',
        [TVDB, 123]
    ) == [{'template': 'custom template', 'enabled': 0}]

    # Delete from the new owner and remove its generated alias templates.
    response = await _request(http_client, create_url, auth_headers, 'DELETE', '/alias/{0}'.format(alias_id))
    assert response.code == 204
    assert {alias.title for alias in show_b.aliases} == {'Beta Alias'}
    assert all(t.title != 'Moved Alias' for t in show_b._search_templates.templates)
    assert alias_db.main.select(
        'SELECT enabled FROM search_templates WHERE indexer = ? AND series_id = ? AND title = ?',
        [TVDB, 456, 'Beta Show']
    ) == [{'enabled': 0}, {'enabled': 0}]


@pytest.mark.gen_test
async def test_invalid_season_inputs_and_post_response_matches_get(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """Reject malformed seasons and serialize POST like GET."""
    show = FakeSeries(123, 'Alpha Show')
    monkeypatch.setattr(app, 'showList', [show])

    invalid_seasons = [True, False, 1.5, '1.5', 'abc', '', '-2', -2, 1000, '1e2', [], {}, [1]]
    for invalid in invalid_seasons:
        response = await _request(
            http_client, create_url, auth_headers, 'POST', '/alias',
            {'series': 'tvdb123', 'name': 'Bad Season', 'type': 'local', 'season': invalid}
        )
        assert response.code == 400, invalid
    assert alias_db.main.select('SELECT COUNT(*) AS count FROM scene_exceptions') == [{'count': 0}]

    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/alias',
        {'series': 'tvdb123', 'name': 'All Season', 'type': 'local'}
    )
    assert response.code == 201
    created = json.loads(response.body)
    assert set(created) == {'id', 'series', 'name', 'season', 'type'}
    assert created['season'] is None
    assert created['type'] == 'local'
    response = await _request(http_client, create_url, auth_headers, 'GET', '/alias/{0}'.format(created['id']))
    assert response.code == 200
    assert json.loads(response.body) == created

    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/alias',
        {'series': 'tvdb123', 'name': 'Specials', 'type': 'local', 'season': 0}
    )
    assert response.code == 201
    specials = json.loads(response.body)
    assert specials['season'] == 0
    response = await _request(http_client, create_url, auth_headers, 'GET', '/alias/{0}'.format(specials['id']))
    assert json.loads(response.body) == specials

    response = await _request(
        http_client, create_url, auth_headers, 'POST', '/alias',
        {'series': 'tvdb123', 'name': 'String Season', 'type': 'local', 'season': '2'}
    )
    assert response.code == 201
    assert json.loads(response.body)['season'] == 2

    for invalid in invalid_seasons:
        response = await _request(
            http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(created['id']),
            {'id': created['id'], 'series': 'tvdb123', 'name': 'Changed', 'type': 'local', 'season': invalid}
        )
        assert response.code == 400, invalid
    assert alias_db.main.select(
        'SELECT title, season FROM scene_exceptions WHERE exception_id = ?', [created['id']]
    ) == [{'title': 'All Season', 'season': -1}]


@pytest.mark.gen_test
async def test_legacy_negative_and_null_seasons_are_read_and_repaired(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """All-season GET includes every negative legacy season and refreshes repair them."""
    show = FakeSeries(123, 'Alpha Show')
    monkeypatch.setattr(app, 'showList', [show])
    _insert_alias(alias_db, TVDB, 123, 'Null Season', None, custom=1)
    _insert_alias(alias_db, TVDB, 123, 'Minus Two', -2, custom=1)
    _insert_alias(alias_db, TVDB, 123, 'Minus One', -1, custom=0)
    _insert_alias(alias_db, TVDB, 123, 'Specials', 0, custom=1)
    _insert_alias(alias_db, TVDB, 123, 'Season Two', 2, custom=0)

    response = await http_client.fetch(
        create_url('/alias', series='tvdb123', season=-1), raise_error=False, **auth_headers
    )
    assert response.code == 200
    all_season = json.loads(response.body)
    assert {(item['name'], item['season']) for item in all_season} == {
        ('Null Season', None), ('Minus Two', None), ('Minus One', None)
    }
    response = await http_client.fetch(
        create_url('/alias', series='tvdb123', season=0), raise_error=False, **auth_headers
    )
    assert json.loads(response.body) == [{
        'id': alias_db.main.select(
            'SELECT exception_id FROM scene_exceptions WHERE title = ?', ['Specials']
        )[0]['exception_id'],
        'series': 'tvdb123', 'name': 'Specials', 'season': 0, 'type': 'local'
    }]

    scene_exceptions.refresh_exceptions_cache()
    assert _normalized_titles(show, -1) == {'Null Season', 'Minus Two', 'Minus One'}
    assert _normalized_titles(show, 0) == {'Specials'}
    assert _normalized_titles(show, 2) == {'Season Two'}
    assert {
        row['title']: row['season'] for row in alias_db.main.select(
            'SELECT title, season FROM scene_exceptions WHERE series_id = 123'
        )
    } == {
        'Null Season': -1, 'Minus Two': -1, 'Minus One': -1, 'Specials': 0, 'Season Two': 2
    }


@pytest.mark.gen_test
async def test_put_succeeds_with_unrelated_shared_connection_write(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """Row count, not connection-wide total_changes, decides success."""
    show = FakeSeries(123, 'Alpha Show')
    monkeypatch.setattr(app, 'showList', [show])
    _insert_alias(alias_db, TVDB, 123, 'Original Alias', -1, custom=1)
    alias_id = alias_db.main.select(
        'SELECT exception_id FROM scene_exceptions WHERE title = ?', ['Original Alias']
    )[0]['exception_id']
    scene_exceptions.refresh_exceptions_cache()

    real_connection = db.DBConnection
    injected = [False]

    class InjectingConnection(real_connection):
        def action(self, query, args=None, fetchall=False, fetchone=False):
            if (not injected[0] and query and
                    query.lstrip().upper().startswith('UPDATE SCENE_EXCEPTIONS')):
                injected[0] = True
                real_connection.action(
                    self,
                    'INSERT INTO scene_exceptions (indexer, series_id, title, season, custom) '
                    'VALUES (?, ?, ?, ?, ?)',
                    [TVDB, 999, 'Concurrent Other', -1, 0]
                )
            return real_connection.action(self, query, args, fetchall=fetchall, fetchone=fetchone)

    monkeypatch.setattr(db, 'DBConnection', InjectingConnection)
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(alias_id),
        {'id': alias_id, 'series': 'tvdb123', 'name': 'Updated Alias', 'type': 'local'}
    )
    assert response.code == 204
    assert injected[0]
    assert alias_db.main.select(
        'SELECT title FROM scene_exceptions WHERE exception_id = ?', [alias_id]
    ) == [{'title': 'Updated Alias'}]
    assert alias_db.main.select(
        'SELECT title FROM scene_exceptions WHERE series_id = 999'
    ) == [{'title': 'Concurrent Other'}]
    assert _normalized_titles(show, -1) == {'Updated Alias'}
    assert name_cache.retrieveNameFromCache('Updated Alias') == (TVDB, 123)


@pytest.mark.gen_test
async def test_put_cas_rejects_stale_identity_and_null_old_season_matches(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """A guarded UPDATE detects a concurrent owner change and matches legacy NULL seasons."""
    show_a = FakeSeries(123, 'Alpha Show')
    show_b = FakeSeries(456, 'Beta Show')
    monkeypatch.setattr(app, 'showList', [show_a, show_b])
    _insert_alias(alias_db, TVDB, 123, 'Original Alias', -1, custom=1)
    _insert_alias(alias_db, TVDB, 123, 'Legacy Null', None, custom=1)
    rows = alias_db.main.select('SELECT exception_id, title FROM scene_exceptions')
    alias_id = {row['title']: row['exception_id'] for row in rows}['Original Alias']
    legacy_id = {row['title']: row['exception_id'] for row in rows}['Legacy Null']
    scene_exceptions.refresh_exceptions_cache()
    name_cache.refresh_name_cache_for_series(show_a)

    real_connection = db.DBConnection
    mutated = [False]

    class RacingConnection(real_connection):
        def select(self, query, args=None):
            rows = real_connection.select(self, query, args)
            if (not mutated[0] and query and 'FROM scene_exceptions WHERE exception_id = ?' in query
                    and args == [alias_id]):
                mutated[0] = True
                real_connection.action(
                    self,
                    'UPDATE scene_exceptions SET indexer = ?, series_id = ?, title = ?, season = ? '
                    'WHERE exception_id = ?',
                    [TVDB, 456, 'Concurrent Owner', 3, alias_id]
                )
            return rows

    monkeypatch.setattr(db, 'DBConnection', RacingConnection)
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(alias_id),
        {'id': alias_id, 'series': 'tvdb123', 'name': 'Attempted Alias', 'type': 'local'}
    )
    assert response.code == 409
    assert mutated[0]
    assert alias_db.main.select(
        'SELECT series_id, title, season FROM scene_exceptions WHERE exception_id = ?', [alias_id]
    ) == [{'series_id': 456, 'title': 'Concurrent Owner', 'season': 3}]
    assert _normalized_titles(show_a, -1) == {'Original Alias', 'Legacy Null'}
    assert name_cache.retrieveNameFromCache('Attempted Alias') != (TVDB, 123)
    assert name_cache.retrieveNameFromCache('Concurrent Owner') != (TVDB, 456)

    monkeypatch.setattr(db, 'DBConnection', real_connection)
    # Null-safe compare-and-swap still matches a legacy SQL NULL season.
    response = await _request(
        http_client, create_url, auth_headers, 'PUT', '/alias/{0}'.format(legacy_id),
        {'id': legacy_id, 'series': 'tvdb123', 'name': 'Repaired Legacy', 'type': 'local', 'season': 2}
    )
    assert response.code == 204
    assert alias_db.main.select(
        'SELECT title, season FROM scene_exceptions WHERE exception_id = ?', [legacy_id]
    ) == [{'title': 'Repaired Legacy', 'season': 2}]


@pytest.mark.gen_test
async def test_delete_cas_rejects_concurrent_title_change(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """DELETE must not remove a row whose title changed after it was read."""
    show = FakeSeries(123, 'Alpha Show')
    monkeypatch.setattr(app, 'showList', [show])
    _insert_alias(alias_db, TVDB, 123, 'Original Alias', -1, custom=1)
    alias_id = alias_db.main.select(
        'SELECT exception_id FROM scene_exceptions WHERE title = ?', ['Original Alias']
    )[0]['exception_id']
    scene_exceptions.refresh_exceptions_cache()
    name_cache.refresh_name_cache_for_series(show)

    real_connection = db.DBConnection
    mutated = [False]

    class RacingConnection(real_connection):
        def select(self, query, args=None):
            rows = real_connection.select(self, query, args)
            if (not mutated[0] and query and 'FROM scene_exceptions WHERE exception_id = ?' in query
                    and args == [alias_id]):
                mutated[0] = True
                real_connection.action(
                    self, 'UPDATE scene_exceptions SET title = ? WHERE exception_id = ?',
                    ['Changed Title', alias_id]
                )
            return rows

    monkeypatch.setattr(db, 'DBConnection', RacingConnection)
    response = await _request(http_client, create_url, auth_headers, 'DELETE', '/alias/{0}'.format(alias_id))
    assert response.code == 409
    assert mutated[0]
    assert alias_db.main.select(
        'SELECT title FROM scene_exceptions WHERE exception_id = ?', [alias_id]
    ) == [{'title': 'Changed Title'}]
    assert _normalized_titles(show, -1) == {'Original Alias'}
    assert name_cache.retrieveNameFromCache('Original Alias') == (TVDB, 123)


def test_name_cache_locking_blocks_readers_and_writers_during_refresh(
        alias_db, monkeypatch):
    """Add and retrieve names share the refresh lock."""
    show = FakeSeries(123, 'Alpha Show')
    monkeypatch.setattr(app, 'showList', [show])
    _insert_alias(alias_db, TVDB, 123, 'Old Alias', -1, custom=1)
    scene_exceptions.refresh_exceptions_cache()
    name_cache.refresh_name_cache_for_series(show)
    alias_db.main.action('UPDATE scene_exceptions SET title = ? WHERE series_id = 123', ['New Alias'])

    real_connection = db.DBConnection
    entered = threading.Event()
    release = threading.Event()
    paused = [False]

    class PausingConnection(real_connection):
        def mass_action(self, *args, **kwargs):
            if self.filename == 'cache.db' and not paused[0]:
                paused[0] = True
                entered.set()
                release.wait(5)
            return real_connection.mass_action(self, *args, **kwargs)

    monkeypatch.setattr(db, 'DBConnection', PausingConnection)
    errors = []

    def refresh():
        try:
            name_cache.refresh_name_cache_for_series(show)
        except Exception as error:
            errors.append(error)

    refresh_thread = threading.Thread(target=refresh)
    refresh_thread.start()
    assert entered.wait(5)

    def add():
        try:
            name_cache.addNameToCache('Discovered Alias', TVDB, 123)
        except Exception as error:
            errors.append(error)

    def lookup():
        try:
            name_cache.retrieveNameFromCache('Old Alias')
        except Exception as error:
            errors.append(error)

    add_thread = threading.Thread(target=add)
    lookup_thread = threading.Thread(target=lookup)
    add_thread.start()
    lookup_thread.start()
    add_thread.join(0.2)
    lookup_thread.join(0.2)
    assert add_thread.is_alive()
    assert lookup_thread.is_alive()

    release.set()
    refresh_thread.join(5)
    add_thread.join(5)
    lookup_thread.join(5)
    assert not errors
    assert name_cache.retrieveNameFromCache('New Alias') == (TVDB, 123)
    assert name_cache.retrieveNameFromCache('Discovered Alias') == (TVDB, 123)


def test_stale_lookup_cannot_reinsert_removed_alias_ownership(alias_db, monkeypatch):
    """A stale lookup after refresh must not restore deleted alias ownership."""
    show = FakeSeries(123, 'Alpha Show')
    monkeypatch.setattr(app, 'showList', [show])
    _insert_alias(alias_db, TVDB, 123, 'Stale Alias', -1, custom=1)
    scene_exceptions.refresh_exceptions_cache()
    name_cache.refresh_name_cache_for_series(show)
    assert name_cache.retrieveNameFromCache('Stale Alias') == (TVDB, 123)

    alias_db.main.action('DELETE FROM scene_exceptions WHERE series_id = 123')
    name_cache.refresh_name_cache_for_series(show)
    assert name_cache.retrieveNameFromCache('Stale Alias') != (TVDB, 123)

    # Simulate an in-flight lookup that resolved the old alias before deletion.
    name_cache.addNameToCache('Stale Alias', TVDB, 123)
    assert name_cache.retrieveNameFromCache('Stale Alias') != (TVDB, 123)
    assert get_show('Stale Alias') is None


def test_full_rebuild_and_unchanged_refresh_avoid_scene_name_rewrites(alias_db, monkeypatch):
    """Unchanged rebuilds/searches perform no scene_names writes and changes batch together."""
    show_a = FakeSeries(123, 'Alpha Show')
    show_b = FakeSeries(456, 'Beta Show')
    show_c = FakeSeries(789, 'Gamma Show')
    monkeypatch.setattr(app, 'showList', [show_a, show_b, show_c])
    monkeypatch.setattr(name_cache, 'retrieve_exceptions', lambda *args, **kwargs: None)
    _insert_alias(alias_db, TVDB, 123, 'Alpha Alias', -1, custom=1)
    _insert_alias(alias_db, TVDB, 456, 'Beta Alias', -1, custom=1)
    _insert_alias(alias_db, TVDB, 789, 'Gamma Alias', -1, custom=1)
    scene_exceptions.refresh_exceptions_cache()
    name_cache.build_name_cache()

    writes = []

    def trace(sql):
        if sql.lstrip().upper().startswith(('INSERT', 'DELETE', 'UPDATE', 'REPLACE')):
            writes.append(sql)

    alias_db.cache.connection.set_trace_callback(trace)
    try:
        name_cache.build_name_cache()
        assert [sql for sql in writes if 'scene_names' in sql.lower()] == []
        name_cache.build_name_cache(show_a)
        assert [sql for sql in writes if 'scene_names' in sql.lower()] == []
    finally:
        alias_db.cache.connection.set_trace_callback(None)

    alias_db.main.action(
        'UPDATE scene_exceptions SET title = ? WHERE indexer = ? AND series_id = ?',
        ['Alpha Renamed', TVDB, 123]
    )
    alias_db.main.action(
        'UPDATE scene_exceptions SET title = ? WHERE indexer = ? AND series_id = ?',
        ['Beta Renamed', TVDB, 456]
    )
    real_connection = db.DBConnection
    batch_calls = []

    class CountingConnection(real_connection):
        def mass_action(self, querylist=None, *args, **kwargs):
            if self.filename == 'cache.db' and querylist and 'scene_names' in querylist[0][0]:
                batch_calls.append(querylist)
            return real_connection.mass_action(self, querylist, *args, **kwargs)

    monkeypatch.setattr(db, 'DBConnection', CountingConnection)
    alias_db.cache.connection.set_trace_callback(trace)
    try:
        writes[:] = []
        name_cache.build_name_cache()
        scene_name_writes = [sql for sql in writes if 'scene_names' in sql.lower()]
        assert len(batch_calls) == 1
        assert len(scene_name_writes) == len(batch_calls[0])
        # Only the two changed series are rewritten; Gamma Show is untouched.
        assert not any('gamma' in sql.lower() for sql in scene_name_writes)
        assert sum('DELETE FROM scene_names' in sql for sql in scene_name_writes) == 2
    finally:
        alias_db.cache.connection.set_trace_callback(None)


def test_save_name_cache_deduplicates_rows_and_logs_derived_cache_failures(
        alias_db, monkeypatch, caplog):
    """Persisting the name cache is atomic/deduped and derived cache errors are visible."""
    show = FakeSeries(123, 'Alpha Show')
    monkeypatch.setattr(app, 'showList', [show])
    _insert_alias(alias_db, TVDB, 123, 'Existing Alias', -1, custom=1)
    scene_exceptions.refresh_exceptions_cache()
    name_cache.refresh_name_cache_for_series(show)

    name_cache.saveNameCacheToDb()
    name_cache.saveNameCacheToDb()
    rows = alias_db.cache.select(
        'SELECT indexer, indexer_id, name, COUNT(*) AS count FROM scene_names '
        'GROUP BY indexer, indexer_id, name'
    )
    assert all(row['count'] == 1 for row in rows)
    assert {row['name'] for row in rows} == {'alpha show', 'existing alias'}

    # A derived-cache write failure keeps the in-memory cache and logs a warning.
    alias_db.main.action(
        'INSERT INTO scene_exceptions (indexer, series_id, title, season, custom) '
        'VALUES (?, ?, ?, ?, 1)',
        [TVDB, 123, 'New Alias', -1]
    )
    alias_db.cache.action(
        'CREATE TRIGGER reject_scene_name BEFORE INSERT ON scene_names '
        "BEGIN SELECT RAISE(ABORT, 'blocked'); END"
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger='medusa.name_cache'):
        name_cache.refresh_name_cache_for_series(show)
    assert any('persist' in record.getMessage().lower() or 'scene_names' in record.getMessage().lower()
               for record in caplog.records)
    assert name_cache.retrieveNameFromCache('New Alias') == (TVDB, 123)
    persisted = {
        row['name'] for row in alias_db.cache.select(
            'SELECT name FROM scene_names WHERE indexer = ? AND indexer_id = ?', [TVDB, 123]
        )
    }
    assert 'new alias' not in persisted

    alias_db.cache.action('DROP TRIGGER reject_scene_name')
    name_cache.refresh_name_cache_for_series(show)
    persisted = {
        row['name'] for row in alias_db.cache.select(
            'SELECT name FROM scene_names WHERE indexer = ? AND indexer_id = ?', [TVDB, 123]
        )
    }
    assert persisted == {'alpha show', 'existing alias', 'new alias'}


@pytest.mark.gen_test
async def test_stale_derived_scene_names_owner_is_not_trusted(
        alias_db, http_client, create_url, auth_headers, monkeypatch):
    """Fallback owner comes from current series/alias data, not a stale scene_names row."""
    show_a = FakeSeries(123, 'Alpha Show')
    show_b = FakeSeries(456, 'Shared Show')
    show_c = FakeSeries(789, 'Gamma Show')
    monkeypatch.setattr(app, 'showList', [show_a, show_b, show_c])
    _insert_alias(alias_db, TVDB, 123, 'Shared.Show', -1, custom=1)
    _insert_alias(alias_db, TVDB, 789, 'Gamma Alias', -1, custom=0)
    scene_exceptions.refresh_exceptions_cache()
    alias_db.cache.action(
        'INSERT INTO scene_names (indexer_id, name, indexer) VALUES (?, ?, ?)',
        [789, 'shared show', TVDB]
    )
    name_cache.addNameToCache('Shared.Show', TVDB, 123)
    assert name_cache.retrieveNameFromCache('Shared Show') == (TVDB, 123)

    alias_id = alias_db.main.select(
        'SELECT exception_id FROM scene_exceptions WHERE series_id = 123 AND title = ?', ['Shared.Show']
    )[0]['exception_id']
    response = await _request(http_client, create_url, auth_headers, 'DELETE', '/alias/{0}'.format(alias_id))
    assert response.code == 204
    assert name_cache.retrieveNameFromCache('Shared Show') == (TVDB, 456)
    assert get_show('Shared Show') is show_b
    assert name_cache.retrieveNameFromCache('Gamma Alias') != (TVDB, 456)
    assert _normalized_titles(show_c, -1) == {'Gamma Alias'}
