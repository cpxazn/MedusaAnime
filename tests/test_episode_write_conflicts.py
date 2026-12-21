"""Episode persistence against real concurrent writes and API renames."""
import sqlite3

from medusa import app, db, post_processor
from medusa.common import Quality
from medusa.tv.episode import Episode

import pytest

from tests.apiv2.test_series_organize_season_folders import _insert_episode, organize_env  # noqa: F401
from tests.test_perf_rename_discovery import library, rename  # noqa: F401


def detached(show):
    show.episodes[1].pop(1, None)
    return show.get_episode(1, 1, should_cache=False)


@pytest.mark.parametrize('queued', [False, True])
def test_metadata_after_rename(library, organize_env, monkeypatch, queued):  # noqa: F811
    show = organize_env['series']
    source = library(1, 'source.mkv')
    _insert_episode(show, 1, 2, source)
    ep = detached(show)
    cached = show.get_episode(1, 1)
    assert ep is not cached
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'pair')
    con = db.DBConnection()
    ep.name = 'Edited'
    if queued:
        query = ep.get_sql()
    rename('s1e1')
    target = source.with_name('pair.mkv')
    assert target.read_bytes() == b'source.mkv' and not source.exists()
    with sqlite3.connect(con.path) as writer:
        writer.execute('UPDATE tv_episodes SET watched=1, quality=42')
    if queued:
        con.mass_action([query])
    else:
        ep.save_to_db()
    rows = con.select('SELECT * FROM tv_episodes ORDER BY episode')
    assert len(rows) == 2 and rows[0]['name'] == 'Edited'
    assert [row['location'] for row in rows] == [str(target)] * 2
    assert all(row['watched'] and row['quality'] == 42 for row in rows)
    assert cached.location == str(target) and not ep.dirty
    assert cached.name == 'Edited'
    if not queued:
        event, payload = organize_env['ws_events'][-1]
        assert event == 'episodeUpdated' and payload['file']['location'] == str(target)
        assert payload['watched'] and payload['quality'] == 42


@pytest.mark.parametrize('queued', [False, True])
def test_conflicting_replacement(library, organize_env, queued):  # noqa: F811
    source = library(1, 'source.mkv')
    library(2, 'two.mkv')
    show = organize_env['series']
    ep = detached(show)
    other = show.get_episode(1, 2)
    replacement = source.with_name('manual.mkv')
    replacement.write_bytes(b'manual')
    ep.location = str(replacement)
    other.name = 'Pending'
    con = db.DBConnection()
    if queued:
        batch = [other.get_sql(), ep.get_sql()]
    con.action("UPDATE tv_episodes SET location='new.mkv' WHERE episode=1")
    events = len(organize_env['ws_events'])
    with pytest.raises(db.StaleRecordError):
        if queued:
            con.mass_action(batch)
        else:
            ep.save_to_db()
    assert con.selectOne('SELECT location FROM tv_episodes WHERE episode=1')['location'] == 'new.mkv'
    assert con.selectOne('SELECT name FROM tv_episodes WHERE episode=2')['name'] != 'Pending'
    assert ep.dirty and other.dirty and len(organize_env['ws_events']) == events
    fresh = detached(show)
    fresh.location = str(replacement)
    fresh.save_to_db()
    row = con.selectOne('SELECT location, file_size FROM tv_episodes WHERE episode=1')
    assert row['location'] == str(replacement) and row['file_size'] == len(b'manual')


def test_queued_retry_preserves_later_edits(library, organize_env):  # noqa: F811
    library(1, 'one.mkv')
    ep = organize_env['series'].get_episode(1, 1)
    ep.name = 'First'
    con = db.DBConnection()
    query = ep.get_sql()
    con.action('CREATE TEMP TRIGGER reject BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(IGNORE); END')
    with pytest.raises(db.StaleRecordError):
        con.mass_action([query])
    assert ep.dirty
    con.action('DROP TRIGGER reject')
    ep.name = 'Second'
    con.mass_action([query])
    assert ep.dirty and con.selectOne('SELECT name FROM tv_episodes')['name'] == 'First'
    ep.save_to_db()
    assert not ep.dirty and con.selectOne('SELECT name FROM tv_episodes')['name'] == 'Second'


@pytest.mark.parametrize('queued', [False, True])
def test_same_field_conflict_preserves_pending_cache(library, organize_env, queued):  # noqa: F811
    library(1, 'source.mkv')
    show = organize_env['series']
    ep = detached(show)
    cached = show.get_episode(1, 1)
    cached.name = 'Local'
    ep.name = 'Remote'
    con = db.DBConnection()
    if queued:
        con.mass_action([ep.get_sql()])
    else:
        ep.save_to_db()
    assert cached.dirty and cached.name == 'Local'
    with pytest.raises(db.StaleRecordError):
        cached.save_to_db()
    assert con.selectOne('SELECT name FROM tv_episodes')['name'] == 'Remote'
    assert cached.dirty


def test_deleted_row_and_competing_insert(organize_env):  # noqa: F811
    show = organize_env['series']
    a, b = Episode(show, 1, 1), Episode(show, 1, 1)
    a.name, b.name = 'First', 'Second'
    queued = b.get_sql()
    a.save_to_db()
    con = db.DBConnection()
    with pytest.raises(db.StaleRecordError):
        con.mass_action([queued])
    assert b.dirty and con.selectOne('SELECT name FROM tv_episodes')['name'] == 'First'
    a.description = 'Edited'
    con.action('DELETE FROM tv_episodes')
    with pytest.raises(db.StaleRecordError):
        a.save_to_db()
    assert a.dirty and not con.select('SELECT * FROM tv_episodes')


def test_null_location_and_intentional_clear(library, organize_env):  # noqa: F811
    source = library(1, 'source.mkv')
    con = db.DBConnection()
    con.action('UPDATE tv_episodes SET location=NULL, watched=NULL, file_size=0')
    ep = detached(organize_env['series'])
    ep.watched = True
    ep.location = str(source)
    con.mass_action([ep.get_sql()])
    assert con.selectOne('SELECT location FROM tv_episodes')['location'] == str(source)
    ep.location = ''
    ep.save_to_db()
    row = con.selectOne('SELECT location, watched, file_size FROM tv_episodes')
    assert row == {'location': '', 'watched': 1, 'file_size': 0}


@pytest.mark.parametrize('queued', [False, True])
def test_equal_size_move_rejects_size_drift(library, organize_env, queued):  # noqa: F811
    source = library(1, 'source.mkv')
    target = source.with_name('manual.mkv')
    target.write_bytes(b'x' * source.stat().st_size)
    ep = detached(organize_env['series'])
    ep.location = str(target)
    if queued:
        query = ep.get_sql()
    con = db.DBConnection()
    con.action('UPDATE tv_episodes SET file_size=999')
    with pytest.raises(db.StaleRecordError):
        if queued:
            con.mass_action([query])
        else:
            ep.save_to_db()
    assert ep.dirty
    row = con.selectOne('SELECT location, file_size FROM tv_episodes')
    assert row == {'location': str(source), 'file_size': 999}


def test_equal_size_priority_replacement(library, organize_env, monkeypatch):  # noqa: F811
    target = library(1, 'Example.S01E01.mkv')
    ep = organize_env['series'].get_episode(1, 1)
    source = organize_env['tmp_path'] / target.name
    monkeypatch.setattr(app, 'RENAME_EPISODES', False)
    monkeypatch.setattr(app, 'MOVE_ASSOCIATED_FILES', False)
    monkeypatch.setattr(app, 'FREEZE_DOWNLOADED', True)
    monkeypatch.setattr(post_processor.helpers, 'is_file_locked', lambda *a: False)
    monkeypatch.setattr(Episode, 'proper_path', lambda self: target.stem)
    for data in (b'first', b'other'):
        source.write_bytes(data)
        processor = post_processor.PostProcessor(str(source), process_method='copy', is_priority=True)
        assert processor._replace(ep, Quality.HDTV, -1)
        assert target.read_bytes() == data and source.read_bytes() == data
        assert not ep.dirty
        row = db.DBConnection().selectOne('SELECT location, file_size FROM tv_episodes')
        assert row == {'location': str(target), 'file_size': len(data)}

    # A third equal-size publication must still check the database and roll back.
    con = db.DBConnection()
    con.action('UPDATE tv_episodes SET file_size=999')
    source.write_bytes(b'third')
    processor = post_processor.PostProcessor(str(source), process_method='copy', is_priority=True)
    with pytest.raises(db.StaleRecordError):
        processor._replace(ep, Quality.HDTV, -1)
    assert target.read_bytes() == b'other' and source.read_bytes() == b'third'
    assert con.selectOne('SELECT file_size FROM tv_episodes')['file_size'] == 999
