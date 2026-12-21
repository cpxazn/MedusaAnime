# coding=utf-8
"""Offline API rename ownership and persistence regressions."""
import sqlite3
from pathlib import Path

from medusa import db, rename_transaction
from medusa.post_processor import PostProcessor
from medusa.server.api.v2 import series_operation
from medusa.tv.episode import Episode

import pytest

from tests.test_perf_rename_discovery import _db_rows, library, organize_env, rename  # noqa: F401


@pytest.mark.parametrize('blob', [False, True])
@pytest.mark.parametrize('missing', ['indexer', 'showid'])
@pytest.mark.parametrize('filename', ['source.mkv', 'source.srt', 'target.mkv', 'target.srt'])
def test_null_identity_blocks_alias(library, monkeypatch, missing, filename, blob):  # noqa: F811
    source = library(1, 'source.mkv')
    sidecar = source.with_suffix('.srt')
    sidecar.write_bytes(b'sub')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    owner = _db_rows()[0]
    owner[missing] = None
    alias = str(source.parent) + '/extra/.././' + filename
    db.DBConnection().action(
        'INSERT INTO tv_episodes(indexer, showid, season, episode, location) VALUES (?, ?, 1, 2, ?)',
        [owner['indexer'], owner['showid'], alias.encode() if blob else alias])
    rename('s1e1')
    assert source.read_bytes() == b'source.mkv'
    assert sidecar.read_bytes() == b'sub'
    assert _db_rows()[0]['location'] == str(source)


@pytest.mark.parametrize('failure', ['ABORT', 'IGNORE', None])
def test_dirty_cache_requires_persistence(library, organize_env, monkeypatch, failure):  # noqa: F811
    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    cached = organize_env['series'].get_episode(1, 1)
    cached.name = 'Pending edit'
    cached.release_name = 'Unsaved'
    cached.file_size = 12345
    assert cached.dirty
    con = db.DBConnection()
    if failure:
        action = "ABORT, 'blocked'" if failure == 'ABORT' else 'IGNORE'
        con.action('CREATE TEMP TRIGGER block BEFORE UPDATE OF location ON tv_episodes '
                   'BEGIN SELECT RAISE(' + action + '); END')
    if failure == 'ABORT':
        with pytest.raises(sqlite3.IntegrityError, match='blocked'):
            rename('s1e1')
    else:
        rename('s1e1')
    assert (source if failure else target).read_bytes() == b'source.mkv'
    assert not (target if failure else source).exists()
    assert _db_rows()[0]['location'] == str(source if failure else target)
    assert cached.location == _db_rows()[0]['location']
    assert (cached.name, cached.release_name, cached.file_size, cached.dirty) == ('Pending edit', 'Unsaved', 12345, True)
    assert con.selectOne('SELECT name FROM tv_episodes')['name'] == 'Episode 1'


def _foreign_scan(sql):
    return sql.startswith('SELECT') and 'FROM tv_episodes WHERE indexer IS NOT' in sql


@pytest.mark.parametrize('common, writes', [(False, False), (True, False), (True, True)])
def test_ownership_work(library, monkeypatch, common, writes):  # noqa: F811
    sources = [library(n, 'ep-{0}.mkv'.format(n)) for n in range(1, 5)]
    for source in sources:
        source.with_suffix('.en.srt').write_bytes(b'sub')
    con = db.DBConnection()
    connection = con.connection
    folder = 'ep-1' if common else 'other'
    with connection:
        connection.executemany(
            'INSERT INTO tv_episodes(indexer, showid, season, episode, location) VALUES (999, 101, 1, ?, ?)',
            ((n, '/{0}/background-{1}.mkv'.format(folder, n)) for n in range(18000)))
    original = Episode.rename

    def rename_and_write(self, **kwargs):
        original(self, **kwargs)
        con.action('UPDATE tv_episodes SET name = ? WHERE episode_id = 100', [str(self.episode)])

    if writes:
        monkeypatch.setattr(Episode, 'rename', rename_and_write)
    factory = db.DBConnection._dict_factory
    steps = rows = raw_rows = 0
    retained = []
    normalize = series_operation._norm_path
    check = series_operation._RenameBatch._check_foreign_paths

    def count_raw(path):
        nonlocal raw_rows
        if '/background-' in path:
            raw_rows += 1
        return normalize(path)

    def count_conflicts(batch, paths):
        check(batch, paths)
        retained.append(sum(value is None for value in batch.owners.values()))

    monkeypatch.setattr(series_operation, '_norm_path', count_raw)
    monkeypatch.setattr(series_operation._RenameBatch, '_check_foreign_paths', count_conflicts)

    def count_rows(cursor, row):
        nonlocal rows
        result = factory(cursor, row)
        if 'episode_id' in result and 'location' in result:
            rows += 1
        return result

    def progress():
        nonlocal steps
        steps += 1
        return 0

    monkeypatch.setattr(db.DBConnection, '_dict_factory', staticmethod(count_rows))
    # Include the series read and ID rechecks, but not Episode.get_sql's
    # existing per-episode subtitles SELECT or the UPDATE itself.
    statements = []
    connection.set_trace_callback(lambda sql: statements.append((steps, sql)))
    connection.set_progress_handler(progress, 1)
    try:
        rename('s1e1', 's1e2', 's1e3', 's1e4')
    finally:
        connection.set_progress_handler(None, 0)
        connection.set_trace_callback(None)
    statements.append((steps, ''))
    ownership = sum(end - start for (start, sql), (end, _) in zip(statements, statements[1:])
                    if sql.startswith('SELECT') and 'tv_episodes' in sql
                    and not ' '.join(sql.split()).startswith('SELECT episode_id, subtitles FROM'))
    scans = 4 if writes else 1
    print('common', common, 'writes', writes, 'total', steps, 'ownership', ownership,
          'owner rows', rows, 'raw rows', raw_rows, 'retained conflicts', retained)
    assert sum(_foreign_scan(sql) for _, sql in statements) == scans
    assert raw_rows == 18000 * scans
    assert retained == [0] * scans
    assert rows <= (24 if writes else 8)
    assert ownership < (720000 if writes else 180000)
    for source, row in zip(sources, _db_rows()):
        assert Path(row['location']).read_bytes() == source.name.encode()
        assert not source.exists()
        assert Path(row['location']).with_suffix('.en.srt').read_bytes() == b'sub'


def test_many_paths_and_paged_conflicts(library):  # noqa: F811
    sources = [library(n, 'video-{0}.mkv'.format(n)) for n in range(1, 55)]
    connection = db.DBConnection().connection
    locations = [str(sources[0])] * 901 + [str(sources[-1].parent) + '/./' + sources[-1].name]
    with connection:
        connection.executemany(
            'INSERT INTO tv_episodes(indexer, showid, season, episode, location) VALUES (999, 102, 1, ?, ?)',
            enumerate(locations))
    statements = []
    connection.set_trace_callback(statements.append)
    try:
        rename(*['s1e{0}'.format(n) for n in range(1, 55)])
    finally:
        connection.set_trace_callback(None)
    assert sources[0].read_bytes() == b'video-1.mkv'
    assert sources[-1].read_bytes() == b'video-54.mkv'
    assert not any(source.exists() for source in sources[1:-1])
    assert sum(_foreign_scan(sql) for sql in statements) == 1


def test_cache_loaded_during_batch(library, organize_env, monkeypatch):  # noqa: F811
    library(1, 'first.mkv')
    second = library(2, 'second.mkv')
    series = organize_env['series']
    del series.episodes[1][2]
    original = Episode.rename

    def load_later(self, **kwargs):
        original(self, **kwargs)
        if self.episode == 1:
            cached = series.get_episode(1, 2)
            assert cached.location == str(second)
            cached.name = 'Unsaved edit'

    monkeypatch.setattr(Episode, 'rename', load_later)
    rename('s1e1', 's1e2')
    cached = series.get_episode(1, 2)
    moved = Path(_db_rows()[1]['location'])
    assert not second.exists() and moved.read_bytes() == b'second.mkv'
    assert cached.location == str(moved)
    assert cached.name == 'Unsaved edit' and cached.dirty


def test_outstanding_cursor(library):  # noqa: F811
    first = library(1, 'first.mkv')
    library(2, 'second.mkv')
    cursor = db.DBConnection().action('SELECT * FROM tv_episodes')
    try:
        assert cursor.fetchone()
        rename('s1e1')
        assert cursor.fetchone()
    finally:
        cursor.close()
    assert not first.exists()
    assert Path(_db_rows()[0]['location']).read_bytes() == b'first.mkv'


@pytest.mark.parametrize('during_scan', [False, True])
def test_concurrent_metadata(library, organize_env, monkeypatch, during_scan):  # noqa: F811
    first = library(1, 'first.mkv')
    second = library(2, 'second.mkv')
    cache = organize_env['series'].episodes[1]
    del cache[2]
    con = db.DBConnection()
    preloaded = []
    move = rename_transaction._publish
    scan = PostProcessor.list_associated_files

    def edit():
        with sqlite3.connect(con.path) as writer:
            writer.execute('UPDATE tv_episodes SET watched = 1 WHERE episode = 2')
        writer.close()

    def during_move(path, *args, **kwargs):
        if path == str(first):
            preloaded.append(2 in cache)
            if not during_scan:
                edit()
        return move(path, *args, **kwargs)

    def during_discovery(self, path, **kwargs):
        files = scan(self, path, **kwargs)
        if during_scan and path == str(second):
            edit()
        return files

    monkeypatch.setattr(rename_transaction, '_publish', during_move)
    monkeypatch.setattr(PostProcessor, 'list_associated_files', during_discovery)
    rename('s1e1', 's1e2')
    row = con.selectOne('SELECT watched, location FROM tv_episodes WHERE episode = 2')
    assert row['watched'] == 1
    assert preloaded == [False]
    assert not first.exists()
    assert row['location'] == str(second)
    assert second.read_bytes() == b'second.mkv'
