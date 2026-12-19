# coding=utf-8
"""Exercise season planning against real directories and disposable SQLite."""
import os
from collections import Counter

from medusa import app, db, helpers, season_organizer as organizer
from medusa.post_processor import PostProcessor

import pytest

import rarfile

from tests.apiv2 import test_series_organize_season_folders as api
from tests.apiv2.test_series_organize_season_folders import _db_rows, _insert_episode

organize_env = api.organize_env


@pytest.mark.parametrize('pairs,noise', [(2, 0), (8, 0), (16, 0), (8, 128)])
def test_shared_directory_work(organize_env, monkeypatch, pairs, noise):
    """Count actual planning work up to transaction entry, not publication or cleanup."""
    root, series = organize_env['show_root'], organize_env['series']
    expected = {}
    for number in range(1, pairs + 1):
        media = root / 'E{0}.mkv'.format(number)
        media.write_bytes(media.name.encode())
        subtitle = media.with_suffix('.en.forced.srt')
        subtitle.write_bytes(subtitle.name.encode())
        expected[media.name] = media.read_bytes()
        expected[subtitle.name] = subtitle.read_bytes()
        _insert_episode(series, 1, number, media)
    unrelated = [root / 'other{0}.nfo'.format(i) for i in range(noise)]
    for path in unrelated:
        path.write_bytes(b'other')

    counts = Counter()
    connection = db.DBConnection().connection
    connection.set_trace_callback(lambda sql: counts.update(['sql']))

    def observe(original, key):
        def counted(*args, **kwargs):
            counts[key] += 1
            return original(*args, **kwargs)
        return counted

    transaction = organizer._OrganizeTransaction
    planning = {}

    def start_transaction(*args):
        planning.update(counts)
        return transaction(*args)

    monkeypatch.setattr(organizer, '_OrganizeTransaction', start_transaction)
    monkeypatch.setattr(os, 'scandir', observe(os.scandir, 'scans'))
    monkeypatch.setattr(helpers, 'has_media_extension', observe(helpers.has_media_extension, 'extensions'))
    monkeypatch.setattr(rarfile, 'is_rarfile', observe(rarfile.is_rarfile, 'probes'))
    monkeypatch.setattr(PostProcessor, '_stem_matches_media', staticmethod(observe(
        PostProcessor._stem_matches_media, 'candidates')))
    try:
        result = organizer.organize_season_folders(series)
    finally:
        connection.set_trace_callback(None)
    print(pairs, noise, planning)
    season = root / 'Season 01'
    assert result['errors'] == [] and len(result['moved']) == pairs
    assert result['unmappedLeftovers'] == sorted(map(str, unrelated))
    assert {item.name: item.read_bytes() for item in season.iterdir()} == expected
    assert [row['location'] for row in _db_rows()] == [
        str(season / 'E{0}.mkv'.format(i)) for i in range(1, pairs + 1)]
    assert all(path.read_bytes() == b'other' for path in unrelated)
    assert 0 < planning['scans'] <= 2
    assert 0 < planning['sql'] <= 4
    assert 0 < planning['probes'] <= 2 * pairs + noise
    assert 0 < planning['extensions'] <= 4 * pairs + noise
    assert 0 < planning['candidates'] <= 2 * pairs


@pytest.mark.parametrize('change', ['media', 'subtitle', 'replace', 'archive', 'owner'])
def test_detectable_drift_precedes_staging(organize_env, monkeypatch, change):
    """A stale association must never reach publication, even for the first unit."""
    root, series = organize_env['show_root'], organize_env['series']
    media = root / 'E1.mkv'
    media.write_bytes(b'video')
    subs = root / 'Subs'
    subs.mkdir()
    subtitle = subs / 'E1.en.srt'
    subtitle.write_bytes(b'sub')
    archive = root / 'release.rar'
    archive.write_bytes(b'initial')
    _insert_episode(series, 1, 1, media)
    discover = PostProcessor.list_associated_files
    changed = []

    def race(*args, **kwargs):
        paths = discover(*args, **kwargs)
        if not changed:
            assert paths == [str(subtitle)]
            changed.append(True)
            if change == 'media':
                (root / 'E1.en.mkv').write_bytes(b'competitor')
            elif change == 'subtitle':
                (subs / 'E1.fr.srt').write_bytes(b'new')
            elif change == 'replace':
                subtitle.write_bytes(b'replacement')
            elif change == 'archive':
                archive.write_bytes(b'changed archive')
            else:
                _other_owner(str(root) + '/./Season 01/E1.en.srt')
        return paths

    monkeypatch.setattr(PostProcessor, 'list_associated_files', race)
    monkeypatch.setattr(organizer, '_OrganizeTransaction', lambda *args: pytest.fail('stale plan staged'))
    with pytest.raises(organizer.OrganizeConflictError):
        organizer.organize_season_folders(series)
    assert changed and not series.season_folders
    assert media.read_bytes() == b'video' and not (root / 'Season 01').exists()
    assert subtitle.read_bytes() == (b'replacement' if change == 'replace' else b'sub')
    assert _db_rows()[0]['location'] == str(media)


def _other_owner(location):
    db.DBConnection().action(
        'INSERT INTO tv_episodes (indexer, showid, season, episode, location) VALUES (?, ?, ?, ?, ?)',
        [999, 101, 1, 1, location])


@pytest.mark.parametrize('claim', ['E1.mkv', 'E1.en.srt', 'Season 01/E1.mkv', 'Season 01/E1.en.srt'])
def test_normalized_other_owner(organize_env, claim):
    """A different indexer may own an alias even when the target does not yet exist."""
    root, series = organize_env['show_root'], organize_env['series']
    media, subtitle = root / 'E1.mkv', root / 'E1.en.srt'
    media.write_bytes(b'video')
    subtitle.write_bytes(b'sub')
    _insert_episode(series, 1, 1, media)
    alias = str(root) + '//other/../' + claim
    _other_owner(alias)
    with pytest.raises(organizer.OrganizeConflictError, match='Cross-series'):
        organizer.organize_season_folders(series)
    assert _db_rows(indexer=999)[0]['location'] == alias
    assert _db_rows()[0]['location'] == str(media)
    assert not (root / 'Season 01').exists()
    assert media.read_bytes() == b'video' and subtitle.read_bytes() == b'sub'


def test_index_matches_discovery_with_archives_and_competitors(tmp_path, monkeypatch):
    """Real probes, with archive decoding isolated at the external reader boundary."""
    monkeypatch.setattr(app, 'SUBTITLES_DIR', 'Captions')
    archive = tmp_path / 'Pack.bin'
    archive.write_bytes(rarfile.RAR_ID)
    names = ['E1.mkv', 'E1.nfo', 'E1.en.forced.srt', 'E1.en.mp4', 'E1-poster.jpg', 'E10.nfo',
             'Pack.fr.srt', 'Pack.jpg', 'Subs/E1.es.srt', 'CAPTIONS/E1.de.srt', 'Captions2/E1.it.srt',
             'Subtitles/E1.jpg', 'E2.mkv', 'E2.mp4', 'E2.en.srt', 'E3.mkv', 'Subs/E3.mkv', 'E3.srt']
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'data')
    opened = []

    class Reader:
        def __init__(self, path):
            opened.append(path)

        def namelist(self):
            return ['E1.mkv']

    monkeypatch.setattr(rarfile, 'RarFile', Reader)
    expected = ['E1.nfo', 'E1-poster.jpg', 'Pack.fr.srt', 'Pack.jpg', 'Subs/E1.es.srt', 'CAPTIONS/E1.de.srt']
    for index in (None, organizer.AssociationIndex()):
        opened.clear()
        for video in ('E1.mkv', 'E2.mkv', 'E3.mkv'):
            path = str(tmp_path / video)
            result = PostProcessor(path).list_associated_files(path, subfolders=True, index=index)
            assert set(result) == ({str(tmp_path / item) for item in expected} if video == 'E1.mkv' else set())
        if index:
            assert opened == [str(archive)]


def test_leftovers_observe_new_ambiguity_in_previously_scanned_directory(organize_env, monkeypatch):
    root, series = organize_env['show_root'], organize_env['series']
    first = root / 'E1.mkv'
    second = root / 'Season 01' / 'E2.mkv'
    second.parent.mkdir()
    for number, path in enumerate((first, second), 1):
        path.write_bytes(b'video')
        _insert_episode(series, number, number, path)
    sub = second.parent / 'E1.en.srt'
    sub.write_bytes(b'sub')
    refresh = organizer._refresh_plexmatch
    late = second.parent / 'E1.en.mkv'

    def after_commit(*args):
        assert _db_rows()[0]['location'] == str(second.parent / first.name)
        late.write_bytes(b'new owner')
        return refresh(*args)

    monkeypatch.setattr(organizer, '_refresh_plexmatch', after_commit)
    result = organizer.organize_season_folders(series)
    assert result['unmappedLeftovers'] == sorted([str(late), str(sub)])
    assert sub.read_bytes() == b'sub' and late.read_bytes() == b'new owner'
