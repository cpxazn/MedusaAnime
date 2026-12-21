# coding=utf-8
"""Offline rename discovery and ownership checks."""
import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

from medusa import app, db, helpers, rename_events, rename_transaction
from medusa.post_processor import PostProcessor
from medusa.season_discovery import AssociationIndex
from medusa.server.api.v2.series_operation import SeriesOperationHandler
from medusa.tv.episode import Episode

import pytest

from tests.apiv2.test_series_organize_season_folders import _db_rows, _insert_episode, organize_env  # noqa: F401


@pytest.fixture
def library(organize_env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app, 'USE_SYNOINDEX', False)
    series = organize_env['series']
    root = organize_env['show_root']

    def add(number, filename, season=1):
        path = root / filename
        path.write_bytes(filename.encode())
        _insert_episode(series, season, number, path)
        series.get_episode(season, number)
        return path

    return add


def rename(*slugs):
    body = json.dumps({'type': 'RENAME_EPISODES', 'episodes': slugs})
    handler = SimpleNamespace(request=SimpleNamespace(body=body), _created=lambda: 201)
    assert SeriesOperationHandler.post(handler, 'tvdb101') == 201


@pytest.mark.parametrize('count', [2, 32])
def test_discovery_cost(library, monkeypatch, count):
    slugs = []
    for number in range(1, count + 1):
        library(number, 'source-{0}.mkv'.format(number))
        slugs.append('s1e{0}'.format(number))
    select = db.DBConnection.select
    reads = []

    def measure(self, query, args=None):
        rows = select(self, query, args)
        if 'tv_episodes' in query.lower():
            reads.append((' '.join(query.lower().split()), len(rows)))
        return rows

    monkeypatch.setattr(db.DBConnection, 'select', measure)
    rename(*slugs)
    discovery = [(sql, n) for sql, n in reads if not sql.startswith('select episode_id, subtitles')]
    print('sources', count, 'discovery', len(discovery), 'rows', sum(n for _, n in discovery), 'all', len(reads))
    assert [Path(row['location']).read_bytes() for row in _db_rows()] == [
        'source-{0}.mkv'.format(i).encode() for i in range(1, count + 1)]
    assert all('source-' not in Path(row['location']).name for row in _db_rows())
    assert len(discovery) <= count + 1
    assert sum(n for _, n in discovery) <= 3 * count


def test_shared_coordinates(library, monkeypatch):
    source = library(1, 'pair.mkv')
    library(2, 'pair.mkv')
    library(1, 'pair.mkv', season=2)
    calls = []
    original = Episode.rename

    def record(self, **kwargs):
        calls.append([(ep.season, ep.episode) for ep in [self] + self.related_episodes])
        return original(self, **kwargs)

    monkeypatch.setattr(Episode, 'rename', record)
    rename('s1e1', 's1e2', 's1e1')
    assert calls == [[(1, 1), (1, 2), (2, 1)]]
    assert not source.exists()
    target, = {Path(row['location']) for row in _db_rows()}
    assert target.read_bytes() == b'pair.mkv'


@pytest.mark.parametrize('when', ['initial', 'between', 'scan', 'unrelated'])
def test_owner_change(library, monkeypatch, when):
    first = library(1, 'first.mkv')
    second = library(2, 'second.mkv')
    other = library(3, 'other.mkv')
    db.DBConnection().action('UPDATE tv_episodes SET indexer = 999 WHERE episode = 3')
    edits = []

    def edit():
        with sqlite3.connect(db.DBConnection().path) as writer:
            location = str(other) if when == 'unrelated' else str(second.parent) + '/./second.mkv'
            writer.execute('UPDATE tv_episodes SET location = ?, name = ? WHERE indexer = 999', (location, 'edit'))
        writer.close()
        edits.append(location)

    if when == 'initial':
        edit()
    elif when == 'scan':
        # Even an exhaustive handler-side check immediately before rename sees no conflict.
        original = Episode.rename

        def recheck(self, **kwargs):
            owners = db.DBConnection().select('SELECT indexer, episode, location FROM tv_episodes')
            assert [(row['indexer'], row['episode']) for row in owners
                    if Path(row['location']) == Path(self.location)] == [(self.series.indexer, self.episode)]
            return original(self, **kwargs)

        monkeypatch.setattr(Episode, 'rename', recheck)
        scan = PostProcessor.list_associated_files

        def during_scan(self, path, **kwargs):
            files = scan(self, path, **kwargs)
            if path == str(second):
                edit()
            return files

        monkeypatch.setattr(PostProcessor, 'list_associated_files', during_scan)
    else:
        original = Episode.rename

        def after_first(self, **kwargs):
            original(self, **kwargs)
            if self.episode == 1:
                edit()

        monkeypatch.setattr(Episode, 'rename', after_first)
    rename('s1e1', 's1e2')
    assert not first.exists()
    assert edits == [next(iter(_db_rows(indexer=999)))['location']]
    if when == 'unrelated':
        assert not second.exists()
        assert Path(_db_rows()[1]['location']).read_bytes() == b'second.mkv'
    else:
        assert second.exists()
        assert second.read_bytes() == b'second.mkv'
        assert _db_rows()[1]['location'] == str(second)


@pytest.mark.parametrize('conflict', ['destination', 'sidecar', 'sidecar_destination', 'existing', 'none'])
def test_companion_guard(library, monkeypatch, conflict):
    source = library(1, 'source.mkv')
    sidecar = source.with_suffix('.srt')
    sidecar.write_bytes(b'subtitle')
    target = source.with_name('renamed.mkv')
    subtitle = target.with_suffix('.srt')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'renamed')
    if conflict == 'existing':
        subtitle.write_bytes(b'existing')
    elif conflict != 'none':
        path = {'destination': target, 'sidecar': sidecar, 'sidecar_destination': subtitle}[conflict]
        library(2, 'other.mkv')
        db.DBConnection().action('UPDATE tv_episodes SET showid = 102, location = ? WHERE episode = 2',
                                 [str(path.parent) + '/./' + path.name])
    rename('s1e1')
    if conflict == 'none':
        assert target.read_bytes() == b'source.mkv'
        assert subtitle.read_bytes() == b'subtitle'
        assert not source.exists() and not sidecar.exists()
        assert _db_rows()[0]['location'] == str(target)
    else:
        assert source.read_bytes() == b'source.mkv'
        assert sidecar.read_bytes() == b'subtitle'
        assert _db_rows()[0]['location'] == str(source)
        assert not target.exists()
        if conflict == 'existing':
            assert subtitle.read_bytes() == b'existing'
        else:
            assert not subtitle.exists()


@pytest.mark.parametrize('shared', [False, True])
@pytest.mark.parametrize('conflict', [False, True])
def test_refresh_covers_later_plans(library, monkeypatch, shared, conflict):
    first = library(1, 'first.mkv')
    second = library(2, 'second.mkv')
    third = library(3, 'third.mkv')
    for number in (4, 5):
        library(number, 'other-{0}.mkv'.format(number))
    con = db.DBConnection()
    con.action('UPDATE tv_episodes SET showid = 102 WHERE episode > 3')
    original = Episode.rename
    edits = []

    def edit(self, **kwargs):
        original(self, **kwargs)
        if self.episode == 1:
            sql = 'UPDATE tv_episodes SET location = ?, name = ? WHERE showid = 102 AND episode = ?'
            args = [(str(second), 'one', 4), (str(third if conflict else first), 'two', 5)]
            if shared:
                con.mass_action([(sql, arg) for arg in args])
            else:
                with sqlite3.connect(con.path) as writer:
                    writer.executemany(sql, args)
                writer.close()
            edits.extend(args)

    monkeypatch.setattr(Episode, 'rename', edit)
    rename('s1e1', 's1e2', 's1e3')
    assert len(edits) == 2
    assert not first.exists()
    assert second.read_bytes() == b'second.mkv'
    assert third.exists() == conflict
    assert Path(_db_rows()[2]['location']).read_bytes() == b'third.mkv'


def test_shared_file_growth(library, monkeypatch):
    source = library(1, 'multi.mkv')
    for number in range(2, 17):
        library(number, 'multi.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'complete')
    select = db.DBConnection.select
    reads = []

    def measure(self, query, args=None):
        rows = select(self, query, args)
        if 'tv_episodes' in query.lower() and 'subtitles' not in query.lower():
            reads.append(len(rows))
        return rows

    monkeypatch.setattr(db.DBConnection, 'select', measure)
    rename(*['s1e{0}'.format(n) for n in range(1, 17)])
    print('shared discovery', len(reads), 'rows', sum(reads))
    assert len(reads) <= 2
    assert sum(reads) == 16
    assert not source.exists()
    assert source.with_name('complete.mkv').read_bytes() == b'multi.mkv'
    assert [row['location'] for row in _db_rows()] == [str(source.with_name('complete.mkv'))] * 16


@pytest.mark.parametrize('background', [32, 1800])
def test_library_growth(library, monkeypatch, background):
    first = library(1, 'first.mkv')
    second = library(2, 'second.mkv')
    con = db.DBConnection()
    sql = 'INSERT INTO tv_episodes(indexer, showid, season, episode, location) VALUES (999, 101, 1, ?, ?)'
    con.mass_action([(sql, [n, str(first.parent / 'unrelated-{0}.mkv'.format(n))]) for n in range(background)] +
                    [(sql, [background, str(second.parent) + '/./second.mkv'])])
    reads = []
    select = db.DBConnection.select

    def measure(self, query, args=None):
        rows = select(self, query, args)
        if 'tv_episodes' in query.lower() and 'subtitles' not in query.lower():
            reads.append(len(rows))
        return rows

    monkeypatch.setattr(db.DBConnection, 'select', measure)
    rename('s1e1', 's1e2')
    print('background', background, 'page sizes', reads)
    assert not first.exists()
    assert second.read_bytes() == b'second.mkv'
    assert max(reads) <= 4
    assert sum(reads) <= 6
    assert len(reads) <= 4


@pytest.mark.parametrize('change', ['location', 'file'])
def test_planned_source_drift(library, monkeypatch, change):
    first = library(1, 'first.mkv')
    second = library(2, 'second.mkv')
    replacement = first.with_name('replacement.mkv')
    replacement.write_bytes(b'other content')
    original = Episode.rename

    def after_first(self, **kwargs):
        original(self, **kwargs)
        if self.episode == 1:
            if change == 'file':
                replacement.replace(second)
            else:
                db.DBConnection().action('UPDATE tv_episodes SET location = ? WHERE episode = 2', [str(replacement)])

    monkeypatch.setattr(Episode, 'rename', after_first)
    rename('s1e1', 's1e2')
    assert not first.exists()
    if change == 'file':
        assert second.read_bytes() == b'other content'
        assert _db_rows()[1]['location'] == str(second)
    else:
        assert second.read_bytes() == b'second.mkv'
        assert replacement.read_bytes() == b'other content'
        assert _db_rows()[1]['location'] == str(replacement)


def test_unrelated_writes_do_not_rescan_library(library, monkeypatch):
    sources = [library(n, 'ep-{0}.mkv'.format(n)) for n in range(1, 5)]
    con = db.DBConnection()
    sql = 'INSERT INTO tv_episodes(indexer, showid, season, episode, location) VALUES (999, 101, 1, ?, ?)'
    con.mass_action([(sql, [n, str(sources[0].parent / 'bg-{0}.mkv'.format(n))]) for n in range(1800)])
    reads = []
    select = db.DBConnection.select

    def measure(self, query, args=None):
        rows = select(self, query, args)
        if 'tv_episodes' in query.lower() and 'subtitles' not in query.lower():
            reads.append(len(rows))
        return rows

    monkeypatch.setattr(db.DBConnection, 'select', measure)
    original = Episode.rename

    def write_unrelated(self, **kwargs):
        original(self, **kwargs)
        with sqlite3.connect(con.path) as writer:
            writer.execute('UPDATE tv_episodes SET name = ? WHERE indexer = 999 AND episode = 0',
                           ['tick-{0}'.format(self.episode)])
        writer.close()

    monkeypatch.setattr(Episode, 'rename', write_unrelated)
    rename('s1e1', 's1e2', 's1e3', 's1e4')
    assert all(not src.exists() for src in sources)
    assert all('ep-' not in os.path.basename(row['location']) for row in _db_rows())
    assert sum(reads) <= 40


@pytest.fixture
def local_events(monkeypatch, tmp_path):
    if sys.platform != 'linux':
        pytest.skip('requires Linux inotify')
    # Exercise real kernel events on disposable files even on a FUSE test mount.
    monkeypatch.setattr(rename_events, '_local_devices', lambda: {tmp_path.stat().st_dev})


def test_filesystem_scan_scaling_with_noise(library, monkeypatch, local_events):
    from collections import Counter

    root = library(1, 'ep-1.mkv').parent
    subs = root / 'Subs'
    subs.mkdir()
    (subs / 'ep-1.en.srt').write_bytes(b'sub-1')
    for n in range(2, 13):
        library(n, 'ep-{0}.mkv'.format(n))
        (subs / 'ep-{0}.en.srt'.format(n)).write_bytes('sub-{0}'.format(n).encode())
    for i in range(120):
        (root / 'noise-{0}.nfo'.format(i)).write_bytes(b'noise')

    counts = Counter()
    orig_listdir = os.listdir
    orig_scandir = os.scandir

    def counted_listdir(path='.'):
        names = orig_listdir(path)
        if str(path) in (str(root), str(subs)):
            counts['listdir'] += 1
            counts['listed_entries'] += len(names)
        return names

    monkeypatch.setattr(os, 'listdir', counted_listdir)
    orig_has_media = helpers.has_media_extension

    def counted_scandir(path='.'):
        counts['scandir'] += 1
        return orig_scandir(path)

    def counted_media(path):
        counts['has_media'] += 1
        return orig_has_media(path)

    monkeypatch.setattr(os, 'scandir', counted_scandir)
    monkeypatch.setattr(helpers, 'has_media_extension', counted_media)
    rename(*['s1e{0}'.format(n) for n in range(1, 13)])

    print(counts)
    assert counts['listdir'] <= 1
    assert counts['listed_entries'] <= 12  # only deferred cleanup of Subs
    assert counts['scandir'] <= 6  # root + Subs scanned once for discovery, plus deferred cleanup
    assert counts['has_media'] < 250  # linear in directory size, not 12 * 140
    rows = _db_rows()
    assert len(rows) == 12
    for row in rows:
        moved = Path(row['location'])
        assert moved.exists()
        assert (subs / (moved.stem + '.en.srt')).exists()


@pytest.mark.parametrize('mode', ['atime', 'inplace_rewrite'])
def test_atime_only_vs_inplace_rewrite(library, monkeypatch, mode):
    source = library(1, 'first.mkv')
    orig_bytes = source.read_bytes()
    orig_stat = os.lstat(source)
    orig_lstat = os.lstat
    scan = PostProcessor.list_associated_files
    atime_bumped = {'active': False}

    def lstat_with_atime(path, *args, **kwargs):
        st = orig_lstat(path, *args, **kwargs)
        if atime_bumped['active'] and os.path.abspath(str(path)) == str(source):
            values = list(st)
            values[7] = st.st_atime + 5
            return os.stat_result(values, {
                'st_atime_ns': st.st_atime_ns + 5_000_000_000,
                'st_mtime_ns': st.st_mtime_ns,
                'st_ctime_ns': st.st_ctime_ns,
            })
        return st

    monkeypatch.setattr(os, 'lstat', lstat_with_atime)

    def mutate_during_scan(self, path, **kwargs):
        files = scan(self, path, **kwargs)
        if path == str(source):
            if mode == 'atime':
                atime_bumped['active'] = True
            else:
                replacement = b'X' * len(orig_bytes)
                assert len(replacement) == len(orig_bytes)
                source.write_bytes(replacement)
                os.utime(source, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        return files

    monkeypatch.setattr(PostProcessor, 'list_associated_files', mutate_during_scan)
    rename('s1e1')
    if mode == 'atime':
        assert not source.exists()
        moved = Path(_db_rows()[0]['location'])
        assert moved.read_bytes() == orig_bytes
    else:
        assert source.exists()
        assert source.read_bytes() == b'X' * len(orig_bytes)
        assert _db_rows()[0]['location'] == str(source)


def test_stale_cached_episode_object_still_renames(library, organize_env):  # noqa: F811
    series = organize_env['series']
    source = library(1, 'first.mkv')
    cached = series.get_episode(1, 1)
    cached._location = str(source.with_name('stale-old.mkv'))
    cached.name = 'Stale Cached Name'
    cached.reset_dirty()

    rename('s1e1')
    assert not source.exists()
    db_loc = _db_rows()[0]['location']
    assert Path(db_loc).read_bytes() == b'first.mkv'
    assert cached.location == db_loc


def test_companion_drift_between_moves_invalidates_index(library, monkeypatch):
    first = library(1, 'first.mkv')
    second = library(2, 'second.mkv')
    original = Episode.rename

    def add_sub_after_first(self, **kwargs):
        original(self, **kwargs)
        if self.episode == 1:
            second.with_suffix('.en.srt').write_bytes(b'late sub')

    monkeypatch.setattr(Episode, 'rename', add_sub_after_first)
    rename('s1e1', 's1e2')
    assert not first.exists() and not second.exists()
    assert not second.with_suffix('.en.srt').exists()
    moved_second = Path(_db_rows()[1]['location'])
    assert moved_second.with_suffix('.en.srt').read_bytes() == b'late sub'


@pytest.mark.parametrize('watched, change', [
    (True, 'link'), (False, 'link'), (False, 'directory'), (False, 'archive'), (True, 'archive'), (True, 'late_archive'),
])
def test_classification_during_move(library, monkeypatch, tmp_path, watched, change):
    first = library(1, 'one.mkv')
    second = library(2, 'two.mkv')
    devices = {first.stat().st_dev} if watched else set()
    monkeypatch.setattr(rename_events, '_local_devices', lambda: devices)
    competitor = second.with_suffix('.en.mkv')
    target = competitor
    subtitle = second.with_suffix('.en.srt')
    if change.endswith('archive'):
        # RAR4 containing one empty stored file named two.mkv.
        archive = bytes.fromhex(
            '526172211a0700cf907300000d00000000000000f0507400802700000000000000'
            '000003000000000000215014300700a481000074776f2e6d6b7604b07b00000700')
        target = second.with_name('box.rar')
        target.write_bytes(archive[:5])
        subtitle = target.with_suffix('.srt')
        if watched and change == 'archive':
            # Write through an alias outside the watched directory.
            external = tmp_path / 'external.rar'
            os.link(target, external)
            target = external
    else:
        if change == 'link':
            target = tmp_path / 'external'
            competitor.symlink_to(target, target_is_directory=True)
        target.mkdir()
    subtitle.write_bytes(b'sub')
    original = rename_transaction._publish

    def mutate(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if str(path) == str(first):
            if change.endswith('archive'):
                if change == 'late_archive':
                    alias = tmp_path / 'later.rar'
                    os.link(target, alias)
                    alias.write_bytes(archive)
                else:
                    target.write_bytes(archive)
            else:
                target.rmdir()
                target.write_bytes(b'competitor')
        return result

    monkeypatch.setattr(rename_transaction, '_publish', mutate)
    rename('s1e1', 's1e2')
    one, two = [Path(row['location']) for row in _db_rows()]
    assert not first.exists() and not second.exists()
    assert one.read_bytes() == b'one.mkv' and two.read_bytes() == b'two.mkv'
    if change.endswith('archive'):
        assert target.read_bytes() == archive
        assert not subtitle.exists() and two.with_suffix('.srt').read_bytes() == b'sub'
    else:
        assert competitor.read_bytes() == b'competitor'
        assert subtitle.exists() and subtitle.read_bytes() == b'sub'
        assert not two.with_suffix('.en.srt').exists()


@pytest.mark.parametrize('watched', [False, True])
def test_classification_guard(library, monkeypatch, tmp_path, watched):
    source = library(1, 'two.mkv')
    subtitle = source.with_suffix('.en.srt')
    subtitle.write_bytes(b'sub')
    target = tmp_path / 'external'
    target.mkdir()
    source.with_suffix('.en.mkv').symlink_to(target, target_is_directory=True)
    devices = {source.stat().st_dev} if watched else set()
    monkeypatch.setattr(rename_events, '_local_devices', lambda: devices)
    scan = PostProcessor.list_associated_files

    def mutate(self, path, **kwargs):
        files = scan(self, path, **kwargs)
        target.rmdir()
        target.write_bytes(b'competitor')
        return files

    monkeypatch.setattr(PostProcessor, 'list_associated_files', mutate)
    rename('s1e1')
    assert target.read_bytes() == b'competitor'
    assert _db_rows()[0]['location'] == str(source)
    assert source.read_bytes() == b'two.mkv' and subtitle.read_bytes() == b'sub'


def test_outside_root_location_vetoed_without_500(library, tmp_path):
    outside = tmp_path / 'outside.mkv'
    outside.write_bytes(b'outside')
    library(1, 'inside.mkv')
    db.DBConnection().action('UPDATE tv_episodes SET location = ? WHERE episode = 1', [str(outside)])
    rename('s1e1')
    assert outside.read_bytes() == b'outside'
    assert _db_rows()[0]['location'] == str(outside)


@pytest.mark.parametrize('fault', ['subtitle', 'drift', 'error'])
def test_apply_moves_invalidates_all_touched_directories(tmp_path, monkeypatch, fault):

    index = AssociationIndex()
    monkeypatch.setattr(index, '_allowed', frozenset({'subs'}))
    moves = []
    for name in ('one', 'two', 'three'):
        root = tmp_path / name
        root.mkdir()
        source = root / 'episode.mkv'
        source.touch()
        index._directory(str(root))
        destination = root / 'renamed.mkv'
        source.rename(destination)
        moves.append((str(source), str(destination)))
        if fault == 'subtitle':
            subtitle = root / 'Subs' / 'episode.srt'
            subtitle.parent.mkdir()
            old = root / 'episode.srt'
            old.touch()
            old.rename(subtitle)
            moves.append((str(old), str(subtitle)))
        elif fault == 'drift':
            (root / 'unexpected.nfo').touch()

    def unavailable(path):
        raise OSError('unavailable')

    if fault == 'error':
        monkeypatch.setattr(os, 'listdir', unavailable)
    index.apply_moves(moves)
    # Every cached root encounters the fault, regardless of set iteration order.
    assert not index._directories


@pytest.mark.parametrize('boundary', ['move', 'listing'])
def test_late_subtitle_during_reconciliation(library, monkeypatch, boundary):
    first = library(1, 'first.mkv')
    second = library(2, 'second.mkv')
    subtitle = second.with_suffix('.en.srt')
    devices = {first.stat().st_dev} if boundary == 'move' else set()
    monkeypatch.setattr(rename_events, '_local_devices', lambda: devices)
    original = rename_transaction._retire if boundary == 'move' else os.listdir
    injected = []

    def inject(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if not injected and not first.exists() and str(path) in (str(first), str(first.parent)):
            subtitle.write_bytes(b'late')
            injected.append(True)
        return result

    if boundary == 'move':
        monkeypatch.setattr(rename_transaction, '_retire', inject)
    else:
        monkeypatch.setattr(os, 'listdir', inject)
    rename('s1e1', 's1e2')
    assert injected and not first.exists() and not second.exists()
    assert not subtitle.exists()
    assert Path(_db_rows()[1]['location']).with_suffix('.en.srt').read_bytes() == b'late'


@pytest.mark.parametrize('fault', ['unsupported', 'watch', 'read', 'raise', 'unexpected'])
def test_watch_lifetime(tmp_path, local_events, monkeypatch, fault):
    index = AssociationIndex()
    roots = [tmp_path / name for name in ('one', 'two')]
    for root in roots:
        root.mkdir()
        (root / 'ep.mkv').touch()

    def fail(*args):
        raise OSError('injected')

    with pytest.raises(RuntimeError, match='abort'):
        with index.rename_session():
            events = index._events
            assert events is not None
            fd = events.fd
            assert fd is not None
            if fault == 'unsupported':
                events.devices.clear()
            if fault == 'watch':
                monkeypatch.setattr(events, '_add', fail)
            for root in roots:
                index._directory(str(root))
            if fault in ('watch', 'unsupported'):
                assert events.fd is None
            else:
                assert len(events.watches) == 2
                moves = []
                for root in roots:
                    src = root / 'ep.mkv'
                    dst = root / 'new.mkv'
                    src.rename(dst)
                    moves.append((str(src), str(dst)))
                if fault == 'unexpected':
                    (roots[1] / 'late.srt').touch()
                if fault == 'read':
                    monkeypatch.setattr(os, 'read', fail)
                index.apply_moves(moves)
                if fault == 'raise':
                    assert len(index._directories) == 2
                else:
                    assert not index._directories
            raise RuntimeError('abort')
    with pytest.raises(OSError):
        os.fstat(fd)
    assert not index._directories


@pytest.mark.parametrize('fault', ['overflow', 'missing', 'partial', 'cookie', 'name', 'watch', 'extra'])
def test_reject_bad_move_stream(tmp_path, local_events, monkeypatch, fault):
    src = str(tmp_path / 'a')
    dst = str(tmp_path / 'b')
    with AssociationIndex().rename_session() as index:
        index._directory(str(tmp_path))
        events = index._events
        assert events is not None
        wd = events.watches[str(tmp_path)]
        header = rename_events._EVENT
        start = header.pack(wd, 0x40, 1, 16) + b'a'.ljust(16, b'\0')
        end = header.pack(wd + (fault == 'watch'), 0x80, 1 + (fault == 'cookie'), 16)
        end += (b'c' if fault == 'name' else b'b').ljust(16, b'\0')
        chunks = [start, end]
        if fault == 'overflow':
            chunks.append(header.pack(-1, 0x4000, 0, 0))
        elif fault == 'missing':
            chunks.pop()
        elif fault == 'partial':
            chunks[-1] = end[:-1]
        elif fault == 'extra':
            chunks.append(start)

        def read_events(fd, size):
            if chunks:
                return chunks.pop(0)
            raise BlockingIOError

        monkeypatch.setattr(os, 'read', read_events)
        assert not events.matches([(src, dst)])


@pytest.mark.parametrize('fault', ['budget', 'failure'])
def test_archive_watch_fallback(tmp_path, local_events, monkeypatch, fault):
    source = tmp_path / 'ep.mkv'
    source.touch()
    archive = tmp_path / 'box.rar'
    archive.write_bytes(b'incomplete')
    with AssociationIndex().rename_session() as index:
        index._directory(str(tmp_path))
        events = index._events
        fd = events.fd
        assert fd is not None
        if fault == 'budget':
            events.file_watches = 4096
        else:
            monkeypatch.setattr(events, '_add', lambda *args: -1)
        index.lookup(str(source), 'ep', False)
        assert events.fd is None
        with pytest.raises(OSError):
            os.fstat(fd)
        archive.write_bytes(b'changed')
        index.refresh_if_stale()
        assert not index._directories


def test_drain_before_reuse_even_with_unchanged_stamp(tmp_path, local_events, monkeypatch):
    from medusa import season_discovery

    source = tmp_path / 'ep.mkv'
    source.touch()
    dest = tmp_path / 'new.mkv'
    root = str(tmp_path)
    with AssociationIndex().rename_session() as index:
        directory = index._directory(root)
        source.rename(dest)
        index.apply_moves([(str(source), str(dest))])
        assert index._directories[root] is directory
        late = tmp_path / 'new.srt'
        late.write_bytes(b'late')
        stamp = season_discovery._stamp
        monkeypatch.setattr(season_discovery, '_stamp', lambda path: directory.stamp if path == root else stamp(path))
        index.refresh_if_stale()
        assert not index._directories
        assert str(late) in index.lookup(str(dest), 'new', False)[0]
