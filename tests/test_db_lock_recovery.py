# coding=utf-8
"""Exercise database retries with real SQLite locks and disk-full errors."""

import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from medusa import db
from medusa.tv.cache import Cache

import pytest


@pytest.fixture
def locked_database(monkeypatch, tmp_path):
    """Give the database wrapper a second connection that can block reads or commits."""
    filename = str(tmp_path / 'locked.db')
    connection = sqlite3.connect(filename, timeout=0)
    connection.execute('CREATE TABLE records (id INTEGER PRIMARY KEY, value INTEGER, payload BLOB)')
    connection.execute('INSERT INTO records (id, value) VALUES (1, 0)')
    connection.commit()
    blocker = sqlite3.connect(filename, timeout=0)

    database = object.__new__(db.DBConnection)
    database.filename = filename
    database.row_type = 'dict'
    database.connection = connection
    monkeypatch.setitem(db.db_locks, filename, threading.RLock())
    sleep = Mock()
    monkeypatch.setattr(db.time, 'sleep', sleep)
    monkeypatch.setattr(db.logger, 'log', Mock())

    yield database, blocker, sleep
    blocker.rollback()
    blocker.close()
    connection.close()


def test_validated_batch_rechecks_under_writer_lock_after_commit_retry(locked_database):
    database, other, sleep = locked_database
    other.execute('BEGIN')
    other.execute('SELECT * FROM records').fetchall()
    sleep.side_effect = lambda seconds: other.rollback()
    checks = []

    def validate(connection, written):
        assert connection.in_transaction
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            other.execute('UPDATE records SET value = 10')
        checks.append((written, connection.execute('SELECT value FROM records').fetchone()['value']))
        if len(checks) == 4:
            raise ValueError('changed during retry')

    with pytest.raises(ValueError, match='changed during retry'):
        database.mass_action(iter([['UPDATE records SET value = value + 1']]), transaction_check=validate)
    assert checks == [(False, 0), (True, 1)] * 2
    assert not database.connection.in_transaction
    assert database.selectOne('SELECT value FROM records')['value'] == 0


def read_record(database, method):
    """Read the same row through each public read interface."""
    query = 'SELECT value FROM records WHERE id = ?'
    if method == 'batch':
        return database.mass_action([[query, [1]]], fetchall=True)
    return getattr(database, method)(query, [1])


def increment_record(database, method):
    """Use a non-idempotent write to detect accidental duplicate execution."""
    query = 'UPDATE records SET value = value + 1 WHERE id = ?'
    if method == 'batch':
        return database.mass_action([[query, [1]]])
    return database.action(query, [1])


@pytest.mark.parametrize('method,expected', [
    ('select', [{'value': 0}]), ('selectOne', {'value': 0}), ('batch', [[{'value': 0}]]),
])
@pytest.mark.parametrize('release_after', [1, 4])
def test_read_recovers_after_lock_release(locked_database, method, expected, release_after):
    """A transient lock triggers a retry and returns actual rows, never None."""
    database, blocker, sleep = locked_database
    blocker.execute('BEGIN EXCLUSIVE')

    def release_lock(seconds):
        if sleep.call_count == release_after:
            blocker.rollback()

    sleep.side_effect = release_lock

    assert read_record(database, method) == expected
    assert sleep.call_count == release_after
    assert all(call.args == (1,) for call in sleep.call_args_list)


@pytest.mark.parametrize('method', ['select', 'selectOne', 'batch'])
def test_read_exhaustion_raises_original_database_error(locked_database, method):
    """A persistent lock must remain distinguishable from an empty result set."""
    database, blocker, sleep = locked_database
    blocker.execute('BEGIN EXCLUSIVE')

    with pytest.raises(sqlite3.OperationalError, match='database is locked'):
        read_record(database, method)

    assert sleep.call_count == 4
    assert not database.connection.in_transaction


@pytest.mark.parametrize('method', ['action', 'batch'])
@pytest.mark.parametrize('lock_at_commit', [False, True])
def test_write_recovers_exactly_once(locked_database, method, lock_at_commit):
    """Retry execution or commit failures without applying an increment twice."""
    database, blocker, sleep = locked_database
    if lock_at_commit:
        blocker.execute('BEGIN')
        blocker.execute('SELECT * FROM records').fetchall()
    else:
        blocker.execute('BEGIN EXCLUSIVE')

    def release_lock(seconds):
        assert not database.connection.in_transaction
        blocker.rollback()

    sleep.side_effect = release_lock
    increment_record(database, method)

    sleep.assert_called_once_with(1)
    assert database.selectOne('SELECT value FROM records')['value'] == 1
    assert not database.connection.in_transaction


@pytest.mark.parametrize('method', ['action', 'batch'])
def test_commit_exhaustion_rolls_back_write(locked_database, method):
    """Exhausted commit retries raise and leave no pending or persisted changes."""
    database, blocker, sleep = locked_database
    blocker.execute('BEGIN')
    blocker.execute('SELECT * FROM records').fetchall()

    with pytest.raises(sqlite3.OperationalError, match='database is locked'):
        increment_record(database, method)

    assert sleep.call_count == 4
    assert not database.connection.in_transaction
    blocker.rollback()
    assert database.selectOne('SELECT value FROM records')['value'] == 0


def test_outer_transaction_retries_only_the_failed_batch_attempt(locked_database, monkeypatch):
    """A busy retry must not replay writes from the failed savepoint attempt."""
    database, _, _ = locked_database
    original_execute = database._execute
    failures = [True]

    def flaky_execute(query, args=None, fetchall=False, fetchone=False):
        if 'payload' in query and failures[0]:
            failures[0] = False
            raise sqlite3.OperationalError('database is locked')
        return original_execute(query, args, fetchall=fetchall, fetchone=fetchone)

    monkeypatch.setattr(database, '_execute', flaky_execute)
    with database.transaction():
        database.mass_action([
            ['UPDATE records SET value = value + 1 WHERE id = 1'],
            ['UPDATE records SET payload = payload WHERE id = 1'],
        ])

    assert database.selectOne('SELECT value FROM records')['value'] == 1


def test_outer_transaction_retries_commit_without_replaying_writes(locked_database):
    """A reader can block commit; retrying commit must not increment twice."""
    database, blocker, sleep = locked_database
    blocker.execute('BEGIN')
    blocker.execute('SELECT * FROM records').fetchall()
    sleep.side_effect = lambda seconds: blocker.rollback()

    with database.transaction():
        database.action('UPDATE records SET value = value + 1 WHERE id = 1')

    sleep.assert_called_once_with(1)
    assert database.selectOne('SELECT value FROM records')['value'] == 1
    assert not database.connection.in_transaction


def test_nested_transaction_rolls_back_only_its_savepoint(locked_database):
    """A caught inner failure cannot leave its rows in the outer commit."""
    database, _, _ = locked_database
    with database.transaction():
        database.action('INSERT INTO records (id, value) VALUES (2, 20)')
        with pytest.raises(ValueError, match='inner'):
            with database.transaction():
                database.action('INSERT INTO records (id, value) VALUES (3, 30)')
                raise ValueError('inner')
        database.action('INSERT INTO records (id, value) VALUES (4, 40)')

    rows = database.select('SELECT id FROM records ORDER BY id')
    assert [row['id'] for row in rows] == [1, 2, 4]


def test_post_commit_callback_can_reenter_after_lock_release(locked_database):
    """Callbacks run with neither the DB lock nor transaction state held."""
    database, _, _ = locked_database
    called = []

    def callback():
        assert not db._transaction_depth(database.filename)
        lock = db.db_locks[database.filename]
        assert lock.acquire(blocking=False)
        lock.release()
        with database.transaction():
            database.action('INSERT INTO records (id, value) VALUES (2, 20)')
        called.append(True)

    with database.transaction():
        database.after_commit(callback)
        database.action('UPDATE records SET value = 10 WHERE id = 1')

    assert called == [True]
    assert database.selectOne('SELECT value FROM records WHERE id = 2')['value'] == 20


def test_post_commit_callback_is_discarded_on_rollback(locked_database):
    """A rolled-back outer transaction must not publish its side effects."""
    database, _, _ = locked_database
    called = []
    with pytest.raises(ValueError, match='rollback'):
        with database.transaction():
            database.after_commit(lambda: called.append(True))
            database.action('UPDATE records SET value = 10 WHERE id = 1')
            raise ValueError('rollback')

    assert called == []
    assert database.selectOne('SELECT value FROM records')['value'] == 0


@pytest.mark.parametrize('release_lock', [False, True])
def test_provider_cache_lookup_handles_lock(locked_database, release_lock):
    """Exercise the reported cache path without flattening a None batch result."""
    database, blocker, sleep = locked_database
    database.action('CREATE TABLE provider (indexer INTEGER, indexerid INTEGER, season INTEGER, episodes TEXT)')
    database.action('CREATE TABLE lastSearch (provider TEXT, time INTEGER)')
    database.action('INSERT INTO lastSearch VALUES (?, ?)', ['provider', 123])
    cache = Cache(SimpleNamespace(get_id=lambda: 'provider', name='Provider'))
    cache.provider_db = database
    episode = SimpleNamespace(series=SimpleNamespace(indexer=1, series_id=123), season=1, episode=1)
    blocker.execute('BEGIN EXCLUSIVE')

    if release_lock:
        sleep.side_effect = lambda seconds: blocker.rollback()
        assert cache.find_episodes([episode]) == {}
        sleep.assert_called_once_with(1)
        assert database.selectOne('SELECT time FROM lastSearch')['time'] > 123
    else:
        with pytest.raises(sqlite3.OperationalError, match='database is locked'):
            cache.find_episodes([episode])
        assert sleep.call_count == 4
        blocker.rollback()
        assert database.selectOne('SELECT time FROM lastSearch')['time'] == 123


@pytest.mark.parametrize('method', ['action', 'batch'])
def test_disk_full_raises_and_rolls_back(locked_database, method):
    """Disk-full errors must not be swallowed or leave a partially committed batch."""
    database, _, sleep = locked_database
    connection = database.connection
    pages = connection.execute('PRAGMA page_count').fetchone()[0]
    connection.execute('PRAGMA max_page_count = {0}'.format(pages))
    query = 'INSERT INTO records (id, value, payload) VALUES (2, 0, zeroblob(100000))'

    with pytest.raises(sqlite3.OperationalError, match='database or disk is full'):
        if method == 'batch':
            database.mass_action([['UPDATE records SET value = 1'], [query]])
        else:
            database.action(query)

    sleep.assert_not_called()
    assert not connection.in_transaction
    assert database.select('SELECT id, value FROM records') == [{'id': 1, 'value': 0}]


@pytest.mark.parametrize('method', ['action', 'batch'])
def test_unrelated_constraint_error_is_not_retried(locked_database, method):
    """Preserve non-retryable errors and end their transactions cleanly."""
    database, _, sleep = locked_database
    query = 'INSERT INTO records (id, value) VALUES (1, 99)'

    with pytest.raises(sqlite3.IntegrityError):
        if method == 'batch':
            database.mass_action([['UPDATE records SET value = 1'], [query]])
        else:
            database.action(query)

    sleep.assert_not_called()
    assert not database.connection.in_transaction
    assert database.selectOne('SELECT value FROM records')['value'] == 0
