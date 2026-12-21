# coding=utf-8
"""Offline rename DB benchmark (explicit collection only).

From checkout root with test dependencies: python -B -m pytest -q -s -p no:cacheprovider tests/benchmarks/rename_db.py
Repeat for timing dispersion. Each timing and VM sample gets fresh migrated DBs and
four media/subtitle pairs. Only VM samples use progress, trace and decoder hooks.
Lock = Medusa main DB mutex held inside foreign checks, not SQLite write time.
External commits happen between moves, not concurrently with a held cursor.
Compare worst-case showid collisions across indexers against unrelated shows
with 25 episodes each before interpreting the composite index replay.

The separate SQL experiment measures lookup work only, not migration/storage,
trigger costs or Python normalization. The shadow index is a hypothesis, NOT a
migration: require an atomic build, verified triggers/schema, stable OS/cwd/codec
(or rebuild), dirty-row draining and full-scan fallback on uncertain coverage.
An expression index on a Python normalizer would break unregistered raw writers;
a raw equality index misses aliases. Covering the existing scan keeps semantics.
"""
import sqlite3
from contextlib import closing
from pathlib import Path
from time import perf_counter

from medusa import db
from medusa.databases.main_db import MainSanityCheck
from medusa.server.api.v2.series_operation import _RenameBatch, _norm_path
from medusa.tv.episode import Episode

import pytest

from tests.test_perf_rename_discovery import _db_rows, library, organize_env, rename  # noqa: F401


INSERT = 'INSERT INTO tv_episodes(indexer, showid, season, episode, location) VALUES (?, ?, 1, ?, ?)'
FOREIGN = '(indexer IS NOT ? OR showid IS NOT ?)'
SIZES = (1000, 17000, 50000)


def _seed(connection, size, distributed=False):
    def rows():
        for n in range(size):
            path = '/ep-1/other/Season 01/background-{0}.mkv'.format(n)
            showid = 102 + n // 25 if distributed else 101
            yield 999, showid, n, path if n % 2 else path.encode()

    with connection:
        connection.executemany(INSERT, rows())


class _Mutex:
    def __init__(self, lock):
        self.lock = lock
        self.scanning = False
        self.holds = []

    def __enter__(self):
        self.lock.acquire()
        self.start = perf_counter()

    def __exit__(self, *exc):
        elapsed = perf_counter() - self.start
        self.lock.release()
        if self.scanning:
            self.holds.append(elapsed)


@pytest.mark.parametrize('size,distributed', [(n, False) for n in SIZES] + [(max(SIZES), True)])
@pytest.mark.parametrize('writes', ['quiet', 'shared', 'external'])
@pytest.mark.parametrize('vm', [False, True])
def test_handler(library, monkeypatch, size, distributed, writes, vm):  # noqa: F811
    sources = [library(n, 'ep-{0}.mkv'.format(n)) for n in range(1, 5)]
    for path in sources:
        path.with_suffix('.en.srt').write_bytes(b'sub')
    con = db.DBConnection()
    connection = con.connection
    _seed(connection, size, distributed)
    MainSanityCheck(con).fix_missing_table_indexes()
    mutex = _Mutex(db.db_locks[con.filename])
    monkeypatch.setitem(db.db_locks, con.filename, mutex)
    check = _RenameBatch._check_foreign_paths
    move = Episode.rename
    decode = db.DBConnection._unicode_text_factory
    steps = rows = commits = 0
    scans = []
    statements = []

    def scan(batch, paths):
        mutex.scanning = True
        start = perf_counter()
        try:
            check(batch, paths)
        finally:
            scans.append(perf_counter() - start)
            mutex.scanning = False

    def count(raw):
        nonlocal rows
        if mutex.scanning:
            rows += 1  # All foreign rows are nonempty in this fixture.
        return decode(raw)

    def tick():
        nonlocal steps
        steps += 1
        return 0

    def between_moves(episode, **kwargs):
        nonlocal commits
        result = move(episode, **kwargs)
        if commits < len(sources) - 1:
            with writer:
                changed = writer.execute('UPDATE tv_episodes SET name = ? WHERE episode_id = 100 AND indexer = 999',
                                         (str(episode.episode),)).rowcount
            assert changed == 1
            commits += 1
        return result

    monkeypatch.setattr(_RenameBatch, '_check_foreign_paths', scan)
    with closing(sqlite3.connect(con.path)) as other:
        writer = other if writes == 'external' else connection
        if writes != 'quiet':
            monkeypatch.setattr(Episode, 'rename', between_moves)
        if vm:
            monkeypatch.setattr(db.DBConnection, '_unicode_text_factory', staticmethod(count))
            connection.set_progress_handler(tick, 1)
            connection.set_trace_callback(lambda sql: statements.append((steps, mutex.scanning, sql)))
        start = perf_counter()
        try:
            rename('s1e1', 's1e2', 's1e3', 's1e4')
        finally:
            elapsed = perf_counter() - start
            connection.set_progress_handler(None, 0)
            connection.set_trace_callback(None)
    assert len(scans) == len(mutex.holds) == commits + 1
    persisted = _db_rows()
    assert len(persisted) == len(sources)
    for path, row in zip(sources, persisted):
        target = Path(row['location'])
        assert not path.exists() and target.read_bytes() == path.name.encode()
        assert not path.with_suffix('.en.srt').exists() and target.with_suffix('.en.srt').read_bytes() == b'sub'
    print('foreign', size, 'distributed' if distributed else 'collision', writes, 'commits', commits, 'scans', len(scans))
    if vm:
        statements.append((steps, False, ''))
        foreign = [(end - begin, sql) for (begin, active, sql), (end, _, _) in zip(statements, statements[1:]) if active]
        assert len(foreign) == len(scans) and rows == size * len(scans)
        print('foreign rows', rows, 'foreign VM', sum(work for work, _ in foreign), 'main connection VM', steps)
        if writes == 'quiet':
            print(foreign[0][1], _plan(connection, foreign[0][1], ()))
            if size == max(SIZES):
                expensive = []
                for (begin, active, sql), (end, _, _) in zip(statements, statements[1:]):
                    if not active and end - begin >= size and sql.startswith('SELECT'):
                        expensive.append(sql)
                        print('other VM', end - begin, ' '.join(sql.split())[:140], _plan(connection, sql, ()))
                # Replay only reads, outside the handler metrics. No changes to owner filtering.
                connection.execute('CREATE INDEX bench_series ON tv_episodes(indexer, showid)')
                connection.execute('CREATE INDEX bench_episode ON tv_episodes(indexer, showid, season, episode)')
                for sql in expensive:
                    before = steps
                    connection.set_progress_handler(tick, 1)
                    try:
                        result = connection.execute(sql).fetchall()
                    finally:
                        connection.set_progress_handler(None, 0)
                    print('indexed replay VM', steps - before, 'rows', len(result), _plan(connection, sql, ()))
    else:
        print('ms handler {:.2f} scan {:.2f} mutex sum {:.2f} max {:.2f}'.format(
            elapsed * 1000, sum(scans) * 1000, sum(mutex.holds) * 1000, max(mutex.holds) * 1000))


def _plan(connection, sql, args):
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        return [row[3] for row in cursor.execute('EXPLAIN QUERY PLAN ' + sql, args)]


def _probe(connection, label, target, sql, args):
    steps = 0

    def tick():
        nonlocal steps
        steps += 1
        return 0

    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        connection.set_progress_handler(tick, 1)
        try:
            rows = cursor.execute(sql, args).fetchall()
        finally:
            connection.set_progress_handler(None, 0)
    print(label, 'VM', steps, 'rows', len(rows), _plan(connection, sql, args))
    return {key for key, raw in rows if raw and _norm_path(db.DBConnection._unicode_text_factory(raw)) == target}


@pytest.mark.parametrize('size', SIZES)
def test_lookup_options(organize_env, size):  # noqa: F811
    con = db.DBConnection()
    root = str(organize_env['show_root'])
    target = _norm_path(root + '/é%_film.mkv')
    alias = root + '/extra/.././é%_film.mkv'
    identity = (organize_env['series'].indexer, 101)
    print('SQLite', sqlite3.sqlite_version, 'background', size)
    with closing(sqlite3.connect(con.path)) as cx, closing(sqlite3.connect(con.path)) as raw:
        _seed(cx, size)
        with cx:
            cx.executemany(INSERT, [(None, 101, 1, alias), (identity[0], None, 2, alias.encode()),
                                    (None, None, 3, target), (999, 102, 4, target.encode()),
                                    (999, 102, 5, None), (999, 102, 6, ''), (*identity, 7, target)])
        cx.executescript("""
            CREATE INDEX covering ON tv_episodes(location, indexer, showid);
            CREATE TABLE shadow(id INTEGER PRIMARY KEY, path TEXT);
            CREATE INDEX lookup ON shadow(path);
            CREATE TRIGGER added AFTER INSERT ON tv_episodes BEGIN
                INSERT OR REPLACE INTO shadow VALUES (NEW.episode_id, NULL);
            END;
            CREATE TRIGGER changed AFTER UPDATE ON tv_episodes BEGIN
                INSERT OR REPLACE INTO shadow VALUES (NEW.episode_id, NULL);
            END;
        """)
        with cx:
            cx.executemany('INSERT INTO shadow VALUES (?, ?)', (
                (key, _norm_path(db.DBConnection._unicode_text_factory(value)) if value else '')
                for key, value in cx.execute('SELECT episode_id, CAST(location AS BLOB) FROM tv_episodes')))
        # Unregistered writer: previously unrelated row becomes an alias, plus a new malformed BLOB.
        with raw:
            raw.execute('UPDATE tv_episodes SET location = ? WHERE episode_id = 1', (alias.encode(),))
            raw.execute(INSERT, (999, 103, 8, alias.encode() + b'\xff'))
        select = 'SELECT episode_id, CAST(location AS BLOB) FROM tv_episodes '
        args = (target,) + identity
        all_ids = _probe(cx, 'covering', target, select + 'INDEXED BY covering WHERE ' + FOREIGN, identity)
        exact = _probe(cx, 'exact', target, select + 'WHERE location IN (?, ?) AND ' + FOREIGN, (target, target.encode()) + identity)
        indexed = _probe(cx, 'shadow', target, select + 'WHERE episode_id IN (SELECT id FROM shadow WHERE path = ? OR path IS NULL) AND ' + FOREIGN, args)
        assert len(all_ids) == 6 and len(exact) == 2 and indexed == all_ids
