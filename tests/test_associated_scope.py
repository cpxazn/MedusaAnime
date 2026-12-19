# coding=utf-8
"""Regression tests for associated-file discovery scope.

Probe: real recursive discovery for ``E1.mkv`` returned ``E10.mkv``,
``Season 02/E1.mkv`` and ``E1.en.srt``. Replacement could then delete those
matches and organization could move them, even though the other episodes have
their own database rows. Only recognized sidecar extensions with an exact stem
boundary may be associated; media files are explicitly excluded.
"""
import os
from types import SimpleNamespace

from medusa import app, notifiers
from medusa.post_processor import PostProcessor

from mock.mock import Mock

import pytest


# (relative path, content) for the release directory being processed.
RELEASE_FILES = {
    'E1.mkv': b'episode 01 video',
    # legitimate companions: metadata, thumbnail, multilingual and forced subtitles
    'E1.nfo': b'episode 01 metadata',
    'E1-poster.jpg': b'episode 01 poster',
    'E1.en.srt': b'1\n00:00:01,000 --> 00:00:02,000\nhello\n',
    'E1.pt-BR.srt': b'1\n00:00:01,000 --> 00:00:02,000\nol\xe1\n',
    'E1.en.forced.srt': b'1\n00:00:01,000 --> 00:00:02,000\nforced\n',
    'E1.eng.ssa': b'[SCRIPT] SSA\n',
    'subs/E1.de.srt': b'1\n00:00:01,000 --> 00:00:02,000\nhallo\n',
    # other episodes must never qualify, in the same directory or in a subfolder
    'E10.mkv': b'episode 10 video',
    'E10.en.srt': b'episode 10 subtitle',
    'E10-poster.jpg': b'episode 10 poster',
    'E100.mkv': b'episode 100 video',
    'E100.en.srt': b'episode 100 subtitle',
    'E1.5.nfo': b'episode 1.5 metadata',
    'Season 02/E1.mkv': b'season 02 episode 01 video',
    'E1 - E2.en.srt': b'other release',
    'E1.extra.nfo': b'other episode',
    'Season 02/E1.en.srt': b'unrelated subtitle',
    'Season 02/E1.nfo': b'season 02 episode 01 metadata',
    'Season 02/E1-poster.jpg': b'season 02 episode 01 poster',
    # unrecognized extensions are not sidecars
    'E1.txt': b'release notes',
    'E1.sfv': b'crc listing',
    'RARBG.txt': b'release info',
}

ASSOCIATED = {
    'E1.nfo', 'E1-poster.jpg', 'E1.en.srt', 'E1.pt-BR.srt', 'E1.en.forced.srt',
    'E1.eng.ssa',
}
OUTSIDE_EPISODES = {
    'E10.mkv', 'E10.en.srt', 'E10-poster.jpg', 'E100.mkv', 'E100.en.srt',
    'E1.5.nfo', 'Season 02/E1.mkv', 'Season 02/E1.nfo', 'Season 02/E1-poster.jpg',
    'E1 - E2.en.srt', 'E1.extra.nfo', 'Season 02/E1.en.srt', 'E1.txt', 'E1.sfv', 'RARBG.txt',
}


@pytest.fixture
def release(tmp_path):
    """Build a flat release directory plus an outside tree linked in by a directory symlink."""
    root = tmp_path / 'Lib'
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'E1.nfo').write_bytes(b'outside metadata')
    (outside / 'E1.mkv').write_bytes(b'outside video')

    paths = {}
    for rel, content in RELEASE_FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        paths[rel] = path

    (outside / 'E1.fr.srt').write_bytes(b'not ours')
    link = root / 'Subtitles'
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError):
        pass

    paths['outside/E1.nfo'] = outside / 'E1.nfo'
    paths['outside/E1.mkv'] = outside / 'E1.mkv'
    return SimpleNamespace(root=root, episode=paths['E1.mkv'], paths=paths)


def found_relatives(found, root):
    return {os.path.relpath(path, str(root)).replace(os.sep, '/') for path in found}


def test_scope_with_subfolders(release):
    """Only recognized sidecars of the exact episode stem are discovered."""
    processor = PostProcessor(str(release.episode))

    found = processor.list_associated_files(str(release.episode), subfolders=True)

    assert found_relatives(found, release.root) == ASSOCIATED | {'subs/E1.de.srt'}


def test_scope_without_subfolders(release):
    """Without subfolders only the source directory is searched."""
    processor = PostProcessor(str(release.episode))

    found = processor.list_associated_files(str(release.episode))

    assert found_relatives(found, release.root) == ASSOCIATED


@pytest.mark.parametrize('subfolders', [False, True])
def test_subtitles_only_scope(release, subfolders):
    """The 'subtitles only' option keeps subtitles and drops the other companions."""
    processor = PostProcessor(str(release.episode))

    found = processor.list_associated_files(str(release.episode), subfolders=subfolders,
                                            subtitles_only=True)

    expected = {'E1.en.srt', 'E1.pt-BR.srt', 'E1.en.forced.srt', 'E1.eng.ssa'}
    if subfolders:
        expected.add('subs/E1.de.srt')
    assert found_relatives(found, release.root) == expected


def test_legitimate_language_and_forced_subtitles_preserved(release):
    """Multilingual, regional and forced subtitle sidecars must still be recognized."""
    processor = PostProcessor(str(release.episode))

    found = set(processor.list_associated_files(str(release.episode), subtitles_only=True))

    for rel in ('E1.en.srt', 'E1.pt-BR.srt', 'E1.en.forced.srt', 'E1.eng.ssa'):
        assert str(release.root / rel) in found


def test_configured_subtitle_folder(release, monkeypatch):
    monkeypatch.setattr(app, 'SUBTITLES_DIR', 'Captions')
    extra = release.root / 'Captions' / 'E1.fr.srt'
    extra.parent.mkdir()
    extra.touch()
    processor = PostProcessor(str(release.episode))
    assert str(extra) in processor.list_associated_files(str(release.episode), subfolders=True)


def test_symlinked_directory_cannot_escape(release):
    """A symlinked directory outside the release must never be scanned or deleted."""
    processor = PostProcessor(str(release.episode))

    found = processor.list_associated_files(str(release.episode), subfolders=True)
    if not (release.root / 'Subtitles').is_symlink():
        pytest.skip('Cannot create directory links')
    assert all('/Subtitles/' not in path.replace(os.sep, '/') for path in found)
    assert release.paths['outside/E1.nfo'].read_bytes() == b'outside metadata'
    assert release.paths['outside/E1.mkv'].read_bytes() == b'outside video'


def test_replacement_delete_preserves_other_episodes(release, monkeypatch):
    """``_delete(associated_files=True)`` removes sidecars, never sibling episodes."""
    monkeypatch.setattr(notifiers.synoindex_notifier, 'deleteFile', lambda filename: None)
    processor = PostProcessor(str(release.episode))

    processor._delete(str(release.episode), associated_files=True)

    gone = {'E1.mkv'} | ASSOCIATED | {'subs/E1.de.srt'}
    for rel in RELEASE_FILES:
        path = release.paths[rel]
        if rel in gone:
            assert not path.exists(), rel
        else:
            assert path.read_bytes() == RELEASE_FILES[rel], rel
    assert release.paths['outside/E1.nfo'].read_bytes() == b'outside metadata'
    assert release.paths['outside/E1.mkv'].read_bytes() == b'outside video'


def test_organize_move_only_moves_sidecars(release, tmp_path, monkeypatch):
    """Post-processing move (organize) relocates only the episode and its sidecars."""
    monkeypatch.setattr(app, 'MOVE_ASSOCIATED_FILES', 0)
    monkeypatch.setattr(app, 'NFO_RENAME', False)
    monkeypatch.setattr(app, 'POSTPONE_IF_NO_SUBS', False)
    monkeypatch.setattr(app, 'SUBTITLES_DIR', '')
    monkeypatch.setattr(app, 'SYS_ENCODING', 'utf-8')
    dest = tmp_path / 'Library' / 'Season 01'
    dest.mkdir(parents=True)
    processor = PostProcessor(str(release.episode), process_method='move')

    processor.post_process_action(str(release.episode), str(dest), 'Show S01E01',
                                  associated_files=True, subtitles=True)

    moved_bytes = {path.read_bytes() for path in dest.rglob('*') if path.is_file()}
    expected_bytes = {RELEASE_FILES[rel] for rel in ASSOCIATED | {'subs/E1.de.srt', 'E1.mkv'}}
    assert moved_bytes == expected_bytes
    assert len(list(dest.rglob('*'))) == len(expected_bytes)
    for rel in OUTSIDE_EPISODES:
        assert release.paths[rel].read_bytes() == RELEASE_FILES[rel], rel
    if (release.root / 'Subtitles').exists():
        assert (release.root / 'Subtitles').is_symlink()


@pytest.fixture
def organizer(release, create_tvshow, create_tvepisode, monkeypatch):
    """Wire the flat release as a series directory with rows for all three episodes."""
    show = create_tvshow(indexerid=123)
    show.location = str(release.root)
    episode = create_tvepisode(show, 1, 1, filepath=str(release.episode))
    episode.proper_path = lambda: 'E1 Renamed'
    e10 = create_tvepisode(show, 1, 10, filepath=str(release.paths['E10.mkv']))
    s02e1 = create_tvepisode(show, 2, 1, filepath=str(release.paths['Season 02/E1.mkv']))

    connection = Mock()
    connection.select.return_value = []
    connection.mass_action.return_value = [None]
    monkeypatch.setattr('medusa.tv.episode.db.DBConnection', lambda: connection)
    monkeypatch.setattr(app, 'metadata_provider_dict', {})
    monkeypatch.setattr(app, 'SUBTITLES_DIR', '')
    monkeypatch.setattr(app, 'SYS_ENCODING', 'utf-8')
    episode.connection = connection
    return episode, e10, s02e1, connection


def test_organizer_rename_preserves_other_episodes_and_updates_db(organizer, release):
    """Episode.rename moves only the named episode and commits only its new location."""
    episode, e10, s02e1, connection = organizer

    episode.rename()

    target = release.root / 'E1 Renamed.mkv'
    assert target.read_bytes() == b'episode 01 video'
    # sidecars followed the episode
    assert (release.root / 'E1 Renamed.nfo').read_bytes() == b'episode 01 metadata'
    assert (release.root / 'E1 Renamed-poster.jpg').read_bytes() == b'episode 01 poster'
    assert (release.root / 'E1 Renamed.en.srt').read_bytes() == \
        RELEASE_FILES['E1.en.srt']
    assert (release.root / 'E1 Renamed.pt-BR.srt').read_bytes() == \
        RELEASE_FILES['E1.pt-BR.srt']
    assert (release.root / 'E1 Renamed.en.forced.srt').read_bytes() == \
        RELEASE_FILES['E1.en.forced.srt']
    assert (release.root / 'E1 Renamed.eng.ssa').read_bytes() == RELEASE_FILES['E1.eng.ssa']
    assert (release.root / 'subs' / 'E1 Renamed.de.srt').read_bytes() == \
        RELEASE_FILES['subs/E1.de.srt']
    # other episodes keep their files and their database rows point at them still
    for rel in OUTSIDE_EPISODES:
        assert release.paths[rel].read_bytes() == RELEASE_FILES[rel], rel
    assert e10.location == str(release.paths['E10.mkv'])
    assert s02e1.location == str(release.paths['Season 02/E1.mkv'])

    assert episode.location == str(target)
    connection.mass_action.assert_called()
    committed = connection.mass_action.call_args[0][0]
    rows = repr(committed)
    assert 'E10' not in rows
    assert 'Season 02' not in rows

    committed_params = []
    for query in committed:
        if isinstance(query, (list, tuple)) and len(query) == 2 and isinstance(query[1], list):
            committed_params.extend(query[1])
    assert str(target) in committed_params


@pytest.mark.parametrize('other, companion', [('E1.OVA.mkv', 'E1.OVA.srt'), ('E1.mp4', 'E1.nfo'),
                                              ('E1.en.mkv', 'E1.en.forced.srt')])
def test_other_owner_prevents_sidecar_removal(release, other, companion, monkeypatch):
    monkeypatch.setattr(notifiers.synoindex_notifier, 'deleteFile', lambda filename: None)
    (release.root / other).write_bytes(b'other video')
    sidecar = release.root / companion
    sidecar.write_bytes(b'other data')
    PostProcessor(str(release.episode))._delete(str(release.episode), associated_files=True)
    assert sidecar.read_bytes() == b'other data'


def test_starting_link_does_not_own_external_subs(release):
    link = release.root / 'Subtitles'
    if not link.is_symlink():
        pytest.skip('Cannot create directory links')
    path = str(link / 'E1.mkv')
    assert not PostProcessor(path).list_associated_files(path, subfolders=True)


def test_absolute_subtitle_folder_is_not_a_video(organizer, release, tmp_path, monkeypatch):
    episode = organizer[0]
    episode.series.subtitles = True
    episode.formatted_filename = lambda: 'Renamed'
    directory = tmp_path / 'Captions'
    directory.mkdir()
    unrelated = tmp_path / 'Captions.srt'
    unrelated.write_bytes(b'other')
    monkeypatch.setattr(app, 'SUBTITLES_DIR', str(directory))
    episode.rename()
    assert unrelated.read_bytes() == b'other'
