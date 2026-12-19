# coding=utf-8
"""Regression tests for POST /api/v2/series/{slug}/operation ORGANIZE_SEASON_FOLDERS."""
from __future__ import unicode_literals

import errno
import json
import os
import shutil
from pathlib import Path

from medusa import app, db, ws
from medusa.common import DOWNLOADED, Quality
from medusa.databases import cache_db, main_db
from medusa.indexers.config import INDEXER_TVDBV2
from medusa.metadata import plex as plex_metadata
from medusa.tv.episode import Episode
from medusa.tv.series import Series

import pytest


@pytest.fixture
def organize_env(tmp_path, monkeypatch):
    """Set up real disposable SQLite databases, show directory, and WS capture."""
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    show_root = tmp_path / 'shows' / 'Example Show'
    show_root.mkdir(parents=True)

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
    monkeypatch.setattr(app, 'NAMING_PATTERN', '%SN - %Sx%0E - %EN')
    monkeypatch.setattr(app, 'NAMING_MULTI_EP', 1)
    monkeypatch.setattr(app, 'NAMING_ANIME_PATTERN', '%SN - %AB - %EN')
    monkeypatch.setattr(app, 'NAMING_ANIME_MULTI_EP', 1)
    monkeypatch.setattr(app, 'NAMING_ABD_PATTERN', '%SN - %AD - %EN')
    monkeypatch.setattr(app, 'NAMING_SPORTS_PATTERN', '%SN - %AD - %EN')
    monkeypatch.setattr(app, 'NAMING_FORCE_FOLDERS', False)
    monkeypatch.setattr(app, 'metadata_provider_dict', {})
    monkeypatch.setattr(db, 'db_cons', {})
    monkeypatch.setattr(db, 'db_locks', {})

    db.upgradeDatabase(db.DBConnection(), main_db.InitialSchema)
    db.upgradeDatabase(db.DBConnection('cache.db'), cache_db.InitialSchema)

    series = Series(INDEXER_TVDBV2, 101, quality=Quality.HDTV, season_folders=0, enabled_subtitles=0)
    series.name = 'Example Show'
    series.start_year = 2024
    series._location = str(show_root)
    series.season_folders = 0
    series.save_to_db()

    monkeypatch.setattr(app, 'showList', [series])

    ws_events = []
    original_message = ws.Message

    class RecordingMessage(original_message):
        def push(self):
            ws_events.append((self.event, self.data))

    monkeypatch.setattr(ws, 'Message', RecordingMessage)

    yield {
        'tmp_path': tmp_path,
        'data_dir': data_dir,
        'show_root': show_root,
        'series': series,
        'ws_events': ws_events,
    }

    for conn in list(db.db_cons.values()):
        try:
            conn.close()
        except Exception:
            pass


def _insert_episode(series, season, episode, location, name=None, size=None):
    """Persist an episode row in SQLite using the real Episode model."""
    ep = Episode(series, season, episode)
    ep.name = name or 'Episode {0}'.format(episode)
    ep.status = DOWNLOADED
    ep.quality = Quality.HDTV
    ep._location = str(location)
    if size is not None:
        ep.file_size = size
    elif location and os.path.isfile(location):
        ep.file_size = os.path.getsize(location)
    ep.save_to_db()
    return ep


def _db_rows(indexer=INDEXER_TVDBV2, showid=101):
    con = db.DBConnection()
    return con.select(
        'SELECT episode_id, indexer, showid, season, episode, location, file_size '
        'FROM tv_episodes WHERE indexer = ? AND showid = ? '
        'ORDER BY season ASC, episode ASC',
        [indexer, showid],
    )


def _show_flatten_folders(indexer=INDEXER_TVDBV2, showid=101):
    con = db.DBConnection()
    row = con.selectOne(
        'SELECT flatten_folders FROM tv_shows WHERE indexer = ? AND indexer_id = ?',
        [indexer, showid],
    )
    return int(row['flatten_folders'])


async def _post_organize(http_client, create_url, slug='tvdb101'):
    response = await http_client.fetch(
        create_url('/series/{0}/operation'.format(slug)),
        method='POST',
        body=json.dumps({'type': 'ORGANIZE_SEASON_FOLDERS'}),
        headers={'Content-Type': 'application/json'},
        raise_error=False,
    )
    return response.code, json.loads(response.body)


# ---------------------------------------------------------------------------
# 1. Legitimate multi-episode file (same season) & sidecars
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_legitimate_multi_episode_same_season_moves_together(http_client, create_url, organize_env):
    show_root = organize_env['show_root']
    series = organize_env['series']

    video = show_root / 'Example.Show.S01E01E02.mkv'
    video.write_bytes(b'multi-ep-video-bytes')
    srt = show_root / 'Example.Show.S01E01E02.srt'
    srt.write_bytes(b'srt-bytes')
    subs_dir = show_root / 'Subs'
    subs_dir.mkdir()
    sub_en = subs_dir / 'Example.Show.S01E01E02.en.srt'
    sub_en.write_bytes(b'en-srt-bytes')

    _insert_episode(series, 1, 1, video)
    _insert_episode(series, 1, 2, video)

    code, body = await _post_organize(http_client, create_url)

    assert code == 200
    assert body['seasonFoldersEnabled'] is True
    assert body['errors'] == []
    assert body['metadataErrors'] == []
    assert body['unmappedLeftovers'] == []

    dest_video = show_root / 'Season 01' / 'Example.Show.S01E01E02.mkv'
    dest_srt = show_root / 'Season 01' / 'Example.Show.S01E01E02.srt'
    dest_sub_en = show_root / 'Season 01' / 'Example.Show.S01E01E02.en.srt'

    assert dest_video.read_bytes() == b'multi-ep-video-bytes'
    assert dest_srt.read_bytes() == b'srt-bytes'
    assert dest_sub_en.read_bytes() == b'en-srt-bytes'
    assert not video.exists()
    assert not srt.exists()
    assert not sub_en.exists()

    rows = _db_rows()
    assert [(r['season'], r['episode'], r['location']) for r in rows] == [
        (1, 1, str(dest_video)),
        (1, 2, str(dest_video)),
    ]
    assert _show_flatten_folders() == 0
    assert body['moved'] == [
        {'episode': 's01e01', 'from': str(video), 'to': str(dest_video)},
    ]


# ---------------------------------------------------------------------------
# 2. Ambiguous cross-season ownership must fail closed
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
@pytest.mark.parametrize('already_in_season_two', [False, True])
async def test_ambiguous_cross_season_ownership_rejected_without_changes(
    http_client, create_url, organize_env, already_in_season_two,
):
    show_root = organize_env['show_root']
    series = organize_env['series']

    if already_in_season_two:
        s2_dir = show_root / 'Season 02'
        s2_dir.mkdir()
        shared = s2_dir / 'Example.Show.S02E01.mkv'
    else:
        shared = show_root / 'Example.Show.S02E01.mkv'
    shared.write_bytes(b'season-2-bytes')

    other = show_root / 'Example.Show.S01E02.mkv'
    other.write_bytes(b'season-1-ep2-bytes')

    _insert_episode(series, 1, 1, shared)
    _insert_episode(series, 2, 1, shared)
    _insert_episode(series, 1, 2, other)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert body['errors']
    assert 'cross-season' in body['error'].lower() or 'cross-season' in str(body['errors']).lower()
    # Whole-plan preflight prevents moving even the unrelated S01E02
    assert shared.read_bytes() == b'season-2-bytes'
    assert other.read_bytes() == b'season-1-ep2-bytes'
    assert [(r['season'], r['episode'], r['location']) for r in _db_rows()] == [
        (1, 1, str(shared)),
        (1, 2, str(other)),
        (2, 1, str(shared)),
    ]
    assert _show_flatten_folders() == 1


# ---------------------------------------------------------------------------
# 3. Cross-series ownership conflict
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_cross_series_owner_conflict_rejected(http_client, create_url, organize_env):
    show_root = organize_env['show_root']
    series = organize_env['series']

    other_series = Series(INDEXER_TVDBV2, 202)
    other_series.name = 'Other Show'
    other_series._location = str(organize_env['tmp_path'] / 'shows' / 'Other Show')
    other_series.save_to_db()
    app.showList.append(other_series)

    ep_file = show_root / 'Example.Show.S01E01.mkv'
    ep_file.write_bytes(b'shared-across-series')

    _insert_episode(series, 1, 1, ep_file)
    _insert_episode(other_series, 1, 1, ep_file)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert ep_file.read_bytes() == b'shared-across-series'
    assert not (show_root / 'Season 01').exists()
    assert _db_rows(showid=101)[0]['location'] == str(ep_file)
    assert _db_rows(showid=202)[0]['location'] == str(ep_file)
    assert _show_flatten_folders(showid=101) == 1


# ---------------------------------------------------------------------------
# 4. Existing targets and competing sources (including sidecars)
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_existing_destination_file_never_overwritten(http_client, create_url, organize_env):
    show_root = organize_env['show_root']
    series = organize_env['series']

    source = show_root / 'Example.Show.S01E01.mkv'
    source.write_bytes(b'source-bytes')
    source_srt = show_root / 'Example.Show.S01E01.srt'
    source_srt.write_bytes(b'source-srt')

    season_dir = show_root / 'Season 01'
    season_dir.mkdir()
    existing_target = season_dir / 'Example.Show.S01E01.mkv'
    existing_target.write_bytes(b'existing-target-bytes')

    _insert_episode(series, 1, 1, source)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert source.read_bytes() == b'source-bytes'
    assert source_srt.read_bytes() == b'source-srt'
    assert existing_target.read_bytes() == b'existing-target-bytes'
    assert _db_rows()[0]['location'] == str(source)


@pytest.mark.gen_test
async def test_existing_sidecar_destination_never_overwritten(http_client, create_url, organize_env):
    show_root = organize_env['show_root']
    series = organize_env['series']

    source = show_root / 'Example.Show.S01E01.mkv'
    source.write_bytes(b'source-bytes')
    source_srt = show_root / 'Example.Show.S01E01.srt'
    source_srt.write_bytes(b'source-srt')

    season_dir = show_root / 'Season 01'
    season_dir.mkdir()
    existing_srt = season_dir / 'Example.Show.S01E01.srt'
    existing_srt.write_bytes(b'existing-sub-bytes')

    _insert_episode(series, 1, 1, source)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert source.read_bytes() == b'source-bytes'
    assert source_srt.read_bytes() == b'source-srt'
    assert existing_srt.read_bytes() == b'existing-sub-bytes'
    assert not (season_dir / 'Example.Show.S01E01.mkv').exists()


@pytest.mark.gen_test
async def test_competing_sources_and_sidecar_collisions_rejected(http_client, create_url, organize_env):
    show_root = organize_env['show_root']
    series = organize_env['series']

    # Two episodes in different subdirs with identical filename -> same Season 01 target
    sub_a = show_root / 'batch_a'
    sub_b = show_root / 'batch_b'
    sub_a.mkdir()
    sub_b.mkdir()
    ep1 = sub_a / 'Episode.mkv'
    ep2 = sub_b / 'Episode.mkv'
    ep1.write_bytes(b'ep1-bytes')
    ep2.write_bytes(b'ep2-bytes')

    _insert_episode(series, 1, 1, ep1)
    _insert_episode(series, 1, 2, ep2)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert ep1.read_bytes() == b'ep1-bytes'
    assert ep2.read_bytes() == b'ep2-bytes'
    assert not (show_root / 'Season 01').exists()


@pytest.mark.gen_test
async def test_duplicate_sidecar_basenames_across_root_and_subs_rejected(http_client, create_url, organize_env):
    show_root = organize_env['show_root']
    series = organize_env['series']

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    srt_root = show_root / 'Example.Show.S01E01.srt'
    srt_root.write_bytes(b'root-srt')
    subs = show_root / 'Subs'
    subs.mkdir()
    srt_sub = subs / 'Example.Show.S01E01.srt'
    srt_sub.write_bytes(b'sub-srt')

    _insert_episode(series, 1, 1, ep1)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert ep1.read_bytes() == b'ep1-bytes'
    assert srt_root.read_bytes() == b'root-srt'
    assert srt_sub.read_bytes() == b'sub-srt'


# ---------------------------------------------------------------------------
# 5. Symlink escape protections
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_symlink_season_dir_escape_rejected(http_client, create_url, organize_env):
    if os.name == 'nt':
        pytest.skip('Symlink test requires POSIX')

    show_root = organize_env['show_root']
    outside = organize_env['tmp_path'] / 'outside'
    outside.mkdir()
    series = organize_env['series']

    (show_root / 'Season 01').symlink_to(outside)
    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    _insert_episode(series, 1, 1, ep1)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert ep1.read_bytes() == b'ep1-bytes'
    assert list(outside.iterdir()) == []


@pytest.mark.gen_test
async def test_symlink_source_escape_rejected(http_client, create_url, organize_env):
    if os.name == 'nt':
        pytest.skip('Symlink test requires POSIX')

    show_root = organize_env['show_root']
    outside_file = organize_env['tmp_path'] / 'secret.mkv'
    outside_file.write_bytes(b'outside-secret')
    series = organize_env['series']

    ep_link = show_root / 'Example.Show.S01E01.mkv'
    ep_link.symlink_to(outside_file)
    _insert_episode(series, 1, 1, ep_link)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert outside_file.read_bytes() == b'outside-secret'
    assert not (show_root / 'Season 01').exists()


# ---------------------------------------------------------------------------
# 6. Mid-operation failure, compensation, cross-device, concurrent writers
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_mid_operation_disk_failure_rolls_back_earlier_published_files(
    http_client, create_url, organize_env, monkeypatch,
):
    from medusa import season_organizer

    show_root = organize_env['show_root']
    series = organize_env['series']

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    ep1_srt = show_root / 'Example.Show.S01E01.srt'
    ep1_srt.write_bytes(b'ep1-srt')
    ep2 = show_root / 'Example.Show.S01E02.mkv'
    ep2.write_bytes(b'ep2-bytes')

    _insert_episode(series, 1, 1, ep1)
    _insert_episode(series, 1, 2, ep2)

    real_link = season_organizer.os.link
    calls = []

    def fail_on_third_link(src, dst, **kwargs):
        calls.append((src, dst))
        if len(calls) == 3:
            raise OSError(errno.ENOSPC, 'No space left on device')
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(season_organizer.os, 'link', fail_on_third_link)

    code, body = await _post_organize(http_client, create_url)

    assert code == 500
    assert body['moved'] == []
    assert ep1.read_bytes() == b'ep1-bytes'
    assert ep1_srt.read_bytes() == b'ep1-srt'
    assert ep2.read_bytes() == b'ep2-bytes'
    assert not (show_root / 'Season 01').exists()
    assert [(r['episode'], r['location']) for r in _db_rows()] == [
        (1, str(ep1)),
        (2, str(ep2)),
    ]
    assert _show_flatten_folders() == 1


@pytest.mark.gen_test
async def test_cross_device_fallback_moves_safely(http_client, create_url, organize_env, monkeypatch):
    from medusa import season_organizer

    show_root = organize_env['show_root']
    series = organize_env['series']

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'cross-device-bytes')
    _insert_episode(series, 1, 1, ep1)

    real_link = season_organizer.os.link

    def exdev_for_source(src, dst, **kwargs):
        if Path(src) == ep1:
            raise OSError(errno.EXDEV, 'Invalid cross-device link')
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(season_organizer.os, 'link', exdev_for_source)

    code, body = await _post_organize(http_client, create_url)

    assert code == 200
    dest = show_root / 'Season 01' / 'Example.Show.S01E01.mkv'
    assert dest.read_bytes() == b'cross-device-bytes'
    assert not ep1.exists()
    assert _db_rows()[0]['location'] == str(dest)
    assert not [p for p in (show_root / 'Season 01').iterdir() if p.name.startswith('.medusa-organize-')]


@pytest.mark.gen_test
async def test_concurrent_target_creation_during_publish_preserves_competing_bytes(
    http_client, create_url, organize_env, monkeypatch,
):
    from medusa import season_organizer

    show_root = organize_env['show_root']
    series = organize_env['series']

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    ep2 = show_root / 'Example.Show.S01E02.mkv'
    ep2.write_bytes(b'ep2-bytes')
    _insert_episode(series, 1, 1, ep1)
    _insert_episode(series, 1, 2, ep2)

    real_link = season_organizer.os.link
    competing_dst = show_root / 'Season 01' / 'Example.Show.S01E02.mkv'

    def race_before_ep2(src, dst, **kwargs):
        if Path(dst) == competing_dst:
            competing_dst.write_bytes(b'competing-writer-bytes')
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(season_organizer.os, 'link', race_before_ep2)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert competing_dst.read_bytes() == b'competing-writer-bytes'
    assert not (show_root / 'Season 01' / 'Example.Show.S01E01.mkv').exists()
    assert ep1.read_bytes() == b'ep1-bytes'
    assert ep2.read_bytes() == b'ep2-bytes'
    assert _db_rows()[0]['location'] == str(ep1)


@pytest.mark.gen_test
async def test_concurrent_db_change_and_competing_dst_replacement_preserved(
    http_client, create_url, organize_env, monkeypatch,
):
    from medusa import season_organizer

    show_root = organize_env['show_root']
    series = organize_env['series']

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    _insert_episode(series, 1, 1, ep1)

    dst = show_root / 'Season 01' / 'Example.Show.S01E01.mkv'
    original_commit = season_organizer.commit_episode_changes

    def mutate_before_commit(connection, queries, shows, **kwargs):
        # Competing writer replaces published dst AND updates DB row concurrently
        tmp = dst.parent / 'concurrent.tmp'
        tmp.write_bytes(b'newer-competing-upgrade')
        os.replace(tmp, dst)
        connection.action(
            'UPDATE tv_episodes SET location = ? WHERE indexer = ? AND showid = ? AND season = 1 AND episode = 1',
            [str(show_root / 'Season 01' / 'Elsewhere.mkv'), series.indexer, series.series_id],
        )
        return original_commit(connection, queries, shows, **kwargs)

    monkeypatch.setattr(season_organizer, 'commit_episode_changes', mutate_before_commit)

    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    # Both competing destination bytes and original source remain intact!
    assert dst.read_bytes() == b'newer-competing-upgrade'
    assert ep1.read_bytes() == b'ep1-bytes'
    assert _db_rows()[0]['location'] == str(show_root / 'Season 01' / 'Elsewhere.mkv')


@pytest.mark.gen_test
async def test_concurrent_source_replacement_after_commit_is_not_retired(
    http_client, create_url, organize_env, monkeypatch,
):
    from medusa import season_organizer

    show_root = organize_env['show_root']
    series = organize_env['series']

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'original-bytes')
    _insert_episode(series, 1, 1, ep1)

    original_commit = season_organizer.commit_episode_changes

    def replace_source_right_after_commit(connection, queries, shows, **kwargs):
        result = original_commit(connection, queries, shows, **kwargs)
        tmp = show_root / 'source.new.tmp'
        tmp.write_bytes(b'new-writer-source-bytes')
        os.replace(tmp, ep1)
        return result

    monkeypatch.setattr(season_organizer, 'commit_episode_changes', replace_source_right_after_commit)

    code, body = await _post_organize(http_client, create_url)

    assert code == 200
    dest = show_root / 'Season 01' / 'Example.Show.S01E01.mkv'
    assert dest.read_bytes() == b'original-bytes'
    # Competing writer's new source file was NOT deleted during retirement
    assert ep1.read_bytes() == b'new-writer-source-bytes'
    assert _db_rows()[0]['location'] == str(dest)


# ---------------------------------------------------------------------------
# 7. Post-commit .plexmatch refresh & metadata failure reporting
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_plexmatch_refreshed_after_commit_when_enabled(
    http_client, create_url, organize_env, monkeypatch,
):
    show_root = organize_env['show_root']
    series = organize_env['series']

    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    monkeypatch.setattr(app, 'metadata_provider_dict', {'Plex': provider})

    ep1 = show_root / 'Example.Show.S01E01E02.mkv'
    ep1.write_bytes(b'ep1-bytes')
    sp1 = show_root / 'Example.Show.S00E01.mkv'
    sp1.write_bytes(b'sp1-bytes')

    _insert_episode(series, 1, 1, ep1)
    _insert_episode(series, 1, 2, ep1)
    _insert_episode(series, 0, 1, sp1)

    code, body = await _post_organize(http_client, create_url)

    assert code == 200
    assert body['metadataErrors'] == []

    plexmatch_path = show_root / '.plexmatch'
    assert plexmatch_path.is_file()
    lines = plexmatch_path.read_text(encoding='utf-8').splitlines()
    assert 'ep: s01e01: Season 01/Example.Show.S01E01E02.mkv' in lines
    assert 'ep: s01e02: Season 01/Example.Show.S01E01E02.mkv' in lines
    assert 'sp: 01: Season 00/Example.Show.S00E01.mkv' in lines
    for rel in (
        'Season 01/Example.Show.S01E01E02.mkv',
        'Season 00/Example.Show.S00E01.mkv',
    ):
        assert (show_root / rel).is_file()


@pytest.mark.gen_test
async def test_plexmatch_refreshed_for_existing_mappings_even_when_provider_disabled(
    http_client, create_url, organize_env, monkeypatch,
):
    show_root = organize_env['show_root']
    series = organize_env['series']

    provider = plex_metadata.PlexMetadata(show_metadata=False, episode_metadata=False)
    monkeypatch.setattr(app, 'metadata_provider_dict', {'Plex': provider})

    plexmatch_path = show_root / '.plexmatch'
    plexmatch_path.write_text(
        'Title: Example Show\nep: s01e01: Example.Show.S01E01.mkv\n',
        encoding='utf-8',
    )

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    ep2 = show_root / 'Example.Show.S01E02.mkv'
    ep2.write_bytes(b'ep2-bytes')
    _insert_episode(series, 1, 1, ep1)
    _insert_episode(series, 1, 2, ep2)

    code, body = await _post_organize(http_client, create_url)

    assert code == 200
    assert body['metadataErrors'] == []
    lines = plexmatch_path.read_text(encoding='utf-8').splitlines()
    assert 'ep: s01e01: Season 01/Example.Show.S01E01.mkv' in lines
    # Unmapped episode is not added while provider is disabled
    assert not any(line.startswith('ep: s01e02:') for line in lines)


@pytest.mark.gen_test
async def test_plexmatch_failure_reported_separately_without_rolling_back_commit(
    http_client, create_url, organize_env, monkeypatch,
):
    show_root = organize_env['show_root']
    series = organize_env['series']

    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    monkeypatch.setattr(provider, 'create_episode_metadata', lambda ep: False)
    monkeypatch.setattr(app, 'metadata_provider_dict', {'Plex': provider})

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    _insert_episode(series, 1, 1, ep1)
    code, body = await _post_organize(http_client, create_url)

    assert code == 200
    dest = show_root / 'Season 01' / 'Example.Show.S01E01.mkv'
    assert dest.read_bytes() == b'ep1-bytes'
    assert not ep1.exists()
    assert _db_rows()[0]['location'] == str(dest)
    assert body['errors'] == []
    assert len(body['metadataErrors']) == 1
    assert body['metadataErrors'][0]['episode'] == 's01e01'
    assert body['metadataErrors'][0]['provider'] == 'Plex'


# ---------------------------------------------------------------------------
# 8. Unmapped leftovers & repeat runs
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_unmapped_leftovers_reported_separately_and_repeat_run_is_idempotent(
    http_client, create_url, organize_env, monkeypatch,
):
    show_root = organize_env['show_root']
    series = organize_env['series']

    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    monkeypatch.setattr(app, 'metadata_provider_dict', {'Plex': provider})

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    ep1_srt = show_root / 'Example.Show.S01E01.srt'
    ep1_srt.write_bytes(b'ep1-srt')

    # Unmapped leftovers + show metadata that must not be flagged as leftover
    unmapped_mkv = show_root / 'Example.Show.Special.Unmapped.mkv'
    unmapped_mkv.write_bytes(b'unmapped-video')
    orphan_srt = show_root / 'orphan.srt'
    orphan_srt.write_bytes(b'orphan-sub')
    tvshow_nfo = show_root / 'tvshow.nfo'
    tvshow_nfo.write_text('<tvshow/>', encoding='utf-8')

    _insert_episode(series, 1, 1, ep1)

    code1, body1 = await _post_organize(http_client, create_url)
    assert code1 == 200
    dest = show_root / 'Season 01' / 'Example.Show.S01E01.mkv'
    dest_srt = show_root / 'Season 01' / 'Example.Show.S01E01.srt'
    assert body1['moved'] == [{'episode': 's01e01', 'from': str(ep1), 'to': str(dest)}]
    assert body1['errors'] == []
    assert body1['metadataErrors'] == []
    assert sorted(body1['unmappedLeftovers']) == sorted([str(orphan_srt), str(unmapped_mkv)])
    assert dest.read_bytes() == b'ep1-bytes'
    assert dest_srt.read_bytes() == b'ep1-srt'
    assert unmapped_mkv.read_bytes() == b'unmapped-video'
    assert orphan_srt.read_bytes() == b'orphan-sub'

    # Repeat run: no-op, idempotent, same leftovers reported, .plexmatch preserved
    code2, body2 = await _post_organize(http_client, create_url)
    assert code2 == 200
    assert body2['seasonFoldersEnabled'] is True
    assert body2['moved'] == []
    assert body2['errors'] == []
    assert body2['metadataErrors'] == []
    assert sorted(body2['unmappedLeftovers']) == sorted([str(orphan_srt), str(unmapped_mkv)])
    assert 'ep: s01e01: Season 01/Example.Show.S01E01.mkv' in (show_root / '.plexmatch').read_text(encoding='utf-8').splitlines()


@pytest.mark.gen_test
async def test_missing_source_file_reported_in_errors_without_blocking_valid_moves(
    http_client, create_url, organize_env,
):
    show_root = organize_env['show_root']
    series = organize_env['series']

    missing = show_root / 'Missing.S01E01.mkv'
    ep2 = show_root / 'Example.Show.S01E02.mkv'
    ep2.write_bytes(b'ep2-bytes')

    _insert_episode(series, 1, 1, missing)
    _insert_episode(series, 1, 2, ep2)

    code, body = await _post_organize(http_client, create_url)

    assert code == 200
    dest2 = show_root / 'Season 01' / 'Example.Show.S01E02.mkv'
    assert body['moved'] == [{'episode': 's01e02', 'from': str(ep2), 'to': str(dest2)}]
    assert len(body['errors']) == 1
    assert body['errors'][0]['episode'] == 's01e01'
    assert 'File not found' in body['errors'][0]['error']
    assert dest2.read_bytes() == b'ep2-bytes'


@pytest.mark.gen_test
async def test_already_in_place_destination_collision_rejected_without_ws_event(
    http_client, create_url, organize_env,
):
    show_root = organize_env['show_root']
    series = organize_env['series']
    ws_events = organize_env['ws_events']

    season_dir = show_root / 'Season 01'
    season_dir.mkdir()
    in_place = season_dir / 'Example.Show.Episode.mkv'
    in_place.write_bytes(b'in-place-ep2')
    flat_ep1 = show_root / 'Example.Show.Episode.mkv'
    flat_ep1.write_bytes(b'flat-ep1')

    _insert_episode(series, 1, 2, in_place)
    _insert_episode(series, 1, 1, flat_ep1)
    ws_events.clear()
    code, body = await _post_organize(http_client, create_url)

    assert code == 409
    assert body['moved'] == []
    assert in_place.read_bytes() == b'in-place-ep2'
    assert flat_ep1.read_bytes() == b'flat-ep1'
    assert _show_flatten_folders() == 1
    assert ws_events == []


@pytest.mark.gen_test
async def test_cross_device_partial_copy_failure_cleans_staging_and_rolls_back(
    http_client, create_url, organize_env, monkeypatch,
):
    show_root = organize_env['show_root']
    series = organize_env['series']
    ws_events = organize_env['ws_events']

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    ep2 = show_root / 'Example.Show.S01E02.mkv'
    ep2.write_bytes(b'ep2-bytes')

    _insert_episode(series, 1, 1, ep1)
    _insert_episode(series, 1, 2, ep2)
    ws_events.clear()

    def exdev_link(src, dst, *, follow_symlinks=True):
        if os.path.basename(str(dst)) != 'incoming.part':
            raise OSError(errno.EXDEV, 'Invalid cross-device link', str(src), str(dst))
        return real_link(src, dst, follow_symlinks=follow_symlinks)

    real_link = os.link
    real_copy2 = shutil.copy2
    copy_calls = {'count': 0}

    def fail_second_copy2(src, dst, *args, **kwargs):
        copy_calls['count'] += 1
        if copy_calls['count'] == 2:
            with open(dst, 'wb') as handle:
                handle.write(b'partial')
            raise OSError(errno.ENOSPC, 'No space left on device', str(dst))
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, 'link', exdev_link)
    monkeypatch.setattr(shutil, 'copy2', fail_second_copy2)

    ws_events.clear()
    code, body = await _post_organize(http_client, create_url)

    assert code == 500
    assert body['moved'] == []
    assert ep1.read_bytes() == b'ep1-bytes'
    assert ep2.read_bytes() == b'ep2-bytes'
    assert not (show_root / 'Season 01').exists()
    assert _show_flatten_folders() == 1
    assert ws_events == []


@pytest.mark.gen_test
async def test_plexmatch_symlink_reported_in_metadata_errors_without_overwriting_target(
    http_client, create_url, organize_env, monkeypatch,
):
    tmp_path = organize_env['tmp_path']
    show_root = organize_env['show_root']
    series = organize_env['series']
    ws_events = organize_env['ws_events']

    outside_target = tmp_path / 'outside-plexmatch.txt'
    outside_target.write_text('do-not-overwrite\n', encoding='utf-8')
    plexmatch_link = show_root / '.plexmatch'
    plexmatch_link.symlink_to(outside_target)

    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    monkeypatch.setattr(app, 'metadata_provider_dict', {'Plex': provider})

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    _insert_episode(series, 1, 1, ep1)

    ws_events.clear()
    code, body = await _post_organize(http_client, create_url)

    assert code == 200
    dest = show_root / 'Season 01' / 'Example.Show.S01E01.mkv'
    assert dest.read_bytes() == b'ep1-bytes'
    assert not ep1.exists()
    assert _db_rows()[0]['location'] == str(dest)
    assert body['errors'] == []
    assert len(body['metadataErrors']) == 1
    assert body['metadataErrors'][0]['episode'] == 's01e01'
    assert body['metadataErrors'][0]['provider'] == 'Plex'
    assert plexmatch_link.is_symlink()
    assert outside_target.read_text(encoding='utf-8') == 'do-not-overwrite\n'
    assert len(ws_events) == 1
    assert ws_events[0][0] == 'showUpdated'


@pytest.mark.gen_test
async def test_missing_show_dir_returns_400_even_with_create_missing_show_dirs(
    http_client, create_url, organize_env, monkeypatch,
):
    show_root = organize_env['show_root']
    ws_events = organize_env['ws_events']
    show_root.rmdir()

    monkeypatch.setattr(app, 'CREATE_MISSING_SHOW_DIRS', True)
    code, body = await _post_organize(http_client, create_url)

    assert code == 400
    assert 'missing' in body['error'].lower()
    assert ws_events == []


@pytest.mark.gen_test
@pytest.mark.parametrize('mode', ['hardlink', 'staged_link', 'staged_o_excl'])
async def test_rollback_preserves_competing_writer_on_post_create_dst_race(
    http_client, create_url, organize_env, monkeypatch, mode,
):
    from medusa import season_organizer

    show_root = organize_env['show_root']
    series = organize_env['series']
    ws_events = organize_env['ws_events']

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    ep2 = show_root / 'Example.Show.S01E02.mkv'
    ep2.write_bytes(b'ep2-bytes')
    _insert_episode(series, 1, 1, ep1)
    _insert_episode(series, 1, 2, ep2)

    dst1 = show_root / 'Season 01' / 'Example.Show.S01E01.mkv'
    dst2 = show_root / 'Season 01' / 'Example.Show.S01E02.mkv'

    real_link = season_organizer.os.link
    real_identity = season_organizer._identity
    raced = {'done': False}

    def fake_link(src, dst, **kwargs):
        src_p = Path(src)
        dst_p = Path(dst)
        if dst_p == dst2:
            raise OSError(errno.EACCES, 'Simulated publish failure on ep2')
        if mode in ('staged_link', 'staged_o_excl') and src_p == ep1:
            raise OSError(errno.EXDEV, 'Invalid cross-device link')
        if mode == 'staged_o_excl' and src_p.name == 'incoming.part':
            raise OSError(errno.EPERM, 'Hardlink disabled in destination')
        return real_link(src, dst, **kwargs)

    def fake_identity(target):
        if not raced['done'] and Path(target) == dst1 and dst1.exists():
            raced['done'] = True
            tmp = dst1.parent / 'competing-race.tmp'
            tmp.write_bytes(b'competing-writer-bytes')
            os.replace(tmp, dst1)
        return real_identity(target)

    monkeypatch.setattr(season_organizer.os, 'link', fake_link)
    monkeypatch.setattr(season_organizer, '_identity', fake_identity)

    ws_events.clear()
    code, body = await _post_organize(http_client, create_url)

    assert raced['done'] is True
    assert code == 409
    assert body['moved'] == []
    assert dst1.exists()
    assert dst1.read_bytes() == b'competing-writer-bytes'
    assert ep1.read_bytes() == b'ep1-bytes'
    assert ep2.read_bytes() == b'ep2-bytes'
    assert _db_rows()[0]['location'] == str(ep1)
    assert ws_events == []


@pytest.mark.gen_test
async def test_retire_sources_keeps_source_if_dst_becomes_symlink_after_commit(
    http_client, create_url, organize_env, monkeypatch,
):
    from medusa import season_organizer

    tmp_path = organize_env['tmp_path']
    show_root = organize_env['show_root']
    series = organize_env['series']

    ep1 = show_root / 'Example.Show.S01E01.mkv'
    ep1.write_bytes(b'ep1-bytes')
    _insert_episode(series, 1, 1, ep1)

    outside = tmp_path / 'outside-target.mkv'
    outside.write_bytes(b'outside-bytes')

    dst1 = show_root / 'Season 01' / 'Example.Show.S01E01.mkv'
    real_commit = season_organizer.commit_episode_changes

    def swap_dst_to_symlink_after_commit(connection, queries, shows, **kwargs):
        result = real_commit(connection, queries, shows, **kwargs)
        dst1.unlink()
        dst1.symlink_to(outside)
        return result

    monkeypatch.setattr(season_organizer, 'commit_episode_changes', swap_dst_to_symlink_after_commit)

    code, _ = await _post_organize(http_client, create_url)

    assert code == 200
    assert ep1.read_bytes() == b'ep1-bytes'
    assert dst1.is_symlink()
