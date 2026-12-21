# coding=utf-8
"""Regression tests for episode notifications after database commits."""
from __future__ import unicode_literals

import json
import os
import shutil
import threading
from pathlib import Path

from medusa import app, db, post_processor, ws
from medusa.common import DOWNLOADED, Quality, SKIPPED, SNATCHED, UNAIRED, WANTED
from medusa.helper.exceptions import EpisodePostProcessingFailedException
from medusa.post_processor import PostProcessor
from medusa.search import core
from medusa.server.api.v2 import internal, search
from medusa.tv.episode import Episode, RelativeNumber
from medusa.tv.series import Series

from mock.mock import Mock

import pytest


@pytest.fixture
def recorded_events(monkeypatch):
    """Record completed database writes and pushed WebSocket notifications in order."""
    events = []
    database = Mock()

    def commit(queries):
        events.append(('commit', len(queries)))
        return [[] for _ in queries]

    database.mass_action.side_effect = commit
    database.upsert.side_effect = lambda *args: events.append(('commit', 1))
    monkeypatch.setattr(db, 'DBConnection', Mock(return_value=database))

    def message(event, payload):
        return Mock(push=lambda: events.append((event, payload)))

    monkeypatch.setattr(ws, 'Message', message)
    return events, database


def make_episode(show_slug, season, episode_number, status=SKIPPED):
    """Provide episode data while exercising the real status-update method."""
    episode = Mock()
    episode.series.name = 'Example Show'
    episode.season = season
    episode.episode = episode_number
    episode.location = ''
    episode.slug = 's{0:02d}e{1:02d}'.format(season, episode_number)
    episode.status = status
    episode.lock = threading.RLock()
    episode.manually_searched = False
    episode.get_sql.return_value = ['UPDATE tv_episodes SET status = ?', [status]]
    episode.to_json.side_effect = lambda: {
        'series': show_slug, 'season': season, 'episode': episode_number, 'status': episode.status
    }
    episode.mass_update_episode_status.side_effect = lambda new_status: Episode.mass_update_episode_status(episode, new_status)
    return episode


def test_preparing_status_batch_does_not_emit_before_commit(recorded_events):
    """Preparing an SQL statement alone must not advertise a persisted episode."""
    episode = make_episode('tvdb123', 1, 1)

    assert episode.mass_update_episode_status(WANTED)

    assert episode.status == WANTED
    assert recorded_events[0] == []


@pytest.mark.parametrize('write_fails', [False, True, 'uncommitted'])
def test_snatch_emits_all_episodes_only_after_commit(monkeypatch, recorded_events, write_fails):
    """A multi-episode snatch becomes visible only after its whole batch is saved."""
    events, database = recorded_events
    monkeypatch.setattr(app, 'ALLOW_HIGH_PRIORITY', False)
    monkeypatch.setattr(app, 'NZB_METHOD', 'blackhole')
    monkeypatch.setattr(app, 'USE_FAILED_DOWNLOADS', False)
    monkeypatch.setattr(app, 'USE_TRAKT', False)
    monkeypatch.setattr(core, '_download_result', Mock(return_value=True))
    monkeypatch.setattr(core, 'is_first_best_match', Mock(return_value=False))
    monkeypatch.setattr(core.history, 'log_snatch', Mock())
    monkeypatch.setattr(core.ui.notifications, 'message', Mock())
    monkeypatch.setattr(core.notifiers, 'notify_snatch', Mock())
    result = Mock()
    result.episodes = [make_episode('tvdb123', 1, 1), make_episode('tvdb123', 1, 2)]
    result.proper_tags = []
    result.result_type = 'nzb'
    result.manually_searched = True
    if write_fails == 'uncommitted':
        database.mass_action.side_effect = lambda queries: []
        core.snatch_result(result)
        assert events == []
    elif write_fails:
        database.mass_action.side_effect = OSError('write failed')
        with pytest.raises(OSError):
            core.snatch_result(result)
        assert events == []
    else:
        assert core.snatch_result(result) is True
        assert [event for event, _ in events] == ['commit', 'episodeUpdated', 'episodeUpdated']
        assert [payload['episode'] for _, payload in events[1:]] == [1, 2]
        assert all(payload['status'] == SNATCHED for _, payload in events[1:])


@pytest.mark.parametrize('write_fails', [False, True, 'uncommitted'])
def test_manual_status_batch_emits_each_show_after_commit(monkeypatch, recorded_events, write_fails):
    """Cross-show status changes emit only saved episodes after the shared transaction."""
    events, database = recorded_events
    first = make_episode('tvdb123', 1, 1)
    rejected = make_episode('tvdb123', 1, 2, UNAIRED)
    second = make_episode('tvdb124', 1, 1)
    series = {123: first.series, 124: second.series}
    monkeypatch.setattr(Series, 'find_by_identifier', Mock(side_effect=lambda identifier: series[identifier.id]))
    monkeypatch.setattr(Episode, 'find_by_series_and_episode', Mock(side_effect=lambda show, number: (
        second if show is second.series else first if number.episode == 1 else rejected
    )))
    handler = Mock()
    handler.request.body = json.dumps({
        'status': WANTED,
        'shows': [
            {'slug': 'tvdb123', 'episodes': ['s01e01', 's01e02']},
            {'slug': 'tvdb124', 'episodes': ['s01e01']}
        ]
    })
    if write_fails == 'uncommitted':
        database.mass_action.side_effect = lambda queries: []
        internal.InternalHandler.resource_update_episode_status(handler)
        assert events == []
    elif write_fails:
        database.mass_action.side_effect = OSError('write failed')
        with pytest.raises(OSError):
            internal.InternalHandler.resource_update_episode_status(handler)
        assert events == []
    else:
        internal.InternalHandler.resource_update_episode_status(handler)
        assert [event for event, _ in events] == ['commit', 'episodeUpdated', 'episodeUpdated']
        assert {payload['series'] for _, payload in events[1:]} == {'tvdb123', 'tvdb124'}
        assert all(payload['status'] == WANTED for _, payload in events[1:])
        handler._ok.assert_called_once_with(data={'count': 2})
    for show in series.values():
        assert show.invalidate_prev_airdate.call_count == (0 if write_fails else 1)


@pytest.mark.parametrize('write_fails', [False, True, 'uncommitted'])
def test_backlog_status_updates_follow_each_segment_commit(monkeypatch, recorded_events, write_fails):
    """A queued backlog segment must publish statuses after its own write succeeds."""
    events, database = recorded_events
    first = make_episode('tvdb123', 1, 1)
    second = make_episode('tvdb123', 2, 1)
    monkeypatch.setattr(Series, 'find_by_identifier', Mock(return_value=first.series))
    monkeypatch.setattr(search, 'BacklogQueueItem', Mock())
    monkeypatch.setattr(app, 'forced_search_queue_scheduler', Mock())
    handler = Mock()
    handler._get_episode_segments.return_value = {1: [first], 2: [second]}
    episode_numbers = [RelativeNumber(1, 1), RelativeNumber(2, 1)]
    if write_fails == 'uncommitted':
        database.mass_action.side_effect = lambda queries: []
        search.SearchHandler._search_backlog(handler, 'tvdb123', episode_numbers)
        assert events == []
    elif write_fails:
        database.mass_action.side_effect = OSError('write failed')
        with pytest.raises(OSError):
            search.SearchHandler._search_backlog(handler, 'tvdb123', episode_numbers)
        assert events == []
        app.forced_search_queue_scheduler.action.add_item.assert_not_called()
    else:
        search.SearchHandler._search_backlog(handler, 'tvdb123', episode_numbers)
        assert [event for event, _ in events] == ['commit', 'episodeUpdated', 'commit', 'episodeUpdated']
        assert [events[index][1]['season'] for index in (1, 3)] == [1, 2]


@pytest.mark.parametrize('write_fails', [False, True])
def test_single_episode_save_keeps_postcommit_notification(recorded_events, write_fails):
    """The existing individual-save path emits only after a successful database write."""
    events, database = recorded_events
    episode = make_episode('tvdb123', 1, 1)
    episode.subtitles = []
    if write_fails:
        database.mass_action.side_effect = OSError('write failed')
        with pytest.raises(OSError):
            Episode.save_to_db(episode)
        assert events == []
    else:
        Episode.save_to_db(episode)
        assert [event for event, _ in events] == ['commit', 'episodeUpdated']
    assert episode.series.invalidate_prev_airdate.call_count == (0 if write_fails else 1)


@pytest.fixture
def postprocessor_factory(monkeypatch, create_file, create_dir):
    """Run real postprocessing completion while isolating parsing and external services."""
    source = create_file('downloads/Example.S01E01E02.mkv', size=1024)
    destination = create_dir('shows/Example')
    for setting in ('FFMPEG_CHECK_STREAMS', 'USE_SUBTITLES', 'CREATE_MISSING_SHOW_DIRS',
                    'RENAME_EPISODES', 'USE_TORRENTS'):
        monkeypatch.setattr(app, setting, False)
    monkeypatch.setattr(post_processor, 'FfMpeg', Mock())
    monkeypatch.setattr(post_processor, 'verify_freespace', Mock(return_value=True))
    monkeypatch.setattr(post_processor.helpers, 'is_file_locked', Mock(return_value=False))
    monkeypatch.setattr(post_processor.naming, 'determine_release_name', Mock(return_value=None))
    monkeypatch.setattr(post_processor.history, 'log_download', Mock())
    monkeypatch.setattr(post_processor, 'notifiers', Mock())

    def create(episode_count):
        episodes = [make_episode('tvdb123', 1, number, SNATCHED) for number in range(1, episode_count + 1)]
        series = episodes[0].series
        series._location = destination
        series.validate_location = destination
        series.is_anime = False
        for episode in episodes:
            episode.series = series
            episode.quality = Quality.SDTV
            episode.location = ''
            episode.proper_path.return_value = 'Example.S01E01E02'

            def episode_json(episode=episode):
                return {
                    'series': 'tvdb123', 'season': episode.season, 'episode': episode.episode,
                    'status': episode.status,
                    'file': {'location': episode.location, 'size': os.path.getsize(episode.location)}
                }

            episode.to_json.side_effect = episode_json
        episodes[0].related_episodes = episodes[1:]
        processor = PostProcessor(source, process_method='copy', is_priority=True)
        monkeypatch.setattr(processor, '_find_info', Mock(return_value=(
            series, 1, list(range(1, episode_count + 1)), Quality.SDTV, -1
        )))
        monkeypatch.setattr(processor, '_get_ep_obj', Mock(return_value=episodes[0]))
        monkeypatch.setattr(processor, '_priority_from_history', Mock())
        monkeypatch.setattr(processor, '_delete', Mock())
        monkeypatch.setattr(processor, '_run_extra_scripts', Mock())
        monkeypatch.setattr(processor, 'post_process_action', Mock(side_effect=lambda *args: shutil.copyfile(
            source, os.path.join(destination, processor.file_name)
        )))
        return processor, episodes

    return create


@pytest.mark.parametrize('episode_count, change_during_commit', [(1, False), (2, False), (2, True)])
def test_postprocessing_notifies_each_downloaded_episode_after_commit(
        recorded_events, postprocessor_factory, episode_count, change_during_commit):
    """Single and multi-episode completion publish the final status and destination file."""
    events, database = recorded_events
    processor, episodes = postprocessor_factory(episode_count)
    if change_during_commit:
        commit = database.mass_action.side_effect

        def commit_then_update(queries):
            result = commit(queries)
            for episode in episodes:
                episode.status = WANTED
            return result

        database.mass_action.side_effect = commit_then_update

    assert processor.process() is True

    assert [event for event, _ in events] == ['commit'] + ['episodeUpdated'] * episode_count
    assert events[0][1] == episode_count
    assert [payload['episode'] for _, payload in events[1:]] == list(range(1, episode_count + 1))
    for (_, payload), episode in zip(events[1:], episodes):
        assert payload['status'] == DOWNLOADED
        assert payload['file'] == {'location': episode.location, 'size': 1024}
        assert payload['file']['location'] != processor.file_path


@pytest.mark.parametrize('failure', ['exception', 'uncommitted', 'failed_statement', 'transfer'])
def test_postprocessing_does_not_publish_unsaved_downloads(recorded_events, postprocessor_factory, failure):
    """Failed file processing or database persistence must not advertise downloaded episodes."""
    events, database = recorded_events
    processor, _ = postprocessor_factory(2)
    if failure == 'exception':
        database.mass_action.side_effect = OSError('write failed')
        with pytest.raises(OSError):
            processor.process()
    elif failure == 'uncommitted':
        database.mass_action.side_effect = lambda queries: []
        processor.process()
    elif failure == 'failed_statement':
        database.mass_action.side_effect = lambda queries: [None] * len(queries)
        processor.process()
    else:
        processor.post_process_action.side_effect = OSError('copy failed')
        with pytest.raises(EpisodePostProcessingFailedException):
            processor.process()
        database.mass_action.assert_not_called()

    assert events == []


@pytest.fixture
def replacement(postprocessor_factory, recorded_events, monkeypatch):
    """Use real file operations for an upgrade of a shared episode path."""
    processor, episodes = postprocessor_factory(2)
    for name in ('_delete', 'post_process_action'):
        monkeypatch.setattr(processor, name, getattr(PostProcessor, name).__get__(processor))
    monkeypatch.setattr(app, 'MOVE_ASSOCIATED_FILES', True)
    monkeypatch.setattr(app, 'SUBTITLES_DIR', '')
    monkeypatch.setattr(app, 'SYS_ENCODING', 'utf-8')
    monkeypatch.setattr(app, 'ALLOWED_EXTENSIONS', ['srt', '.srt'])
    episodes[0].series.indexer = 1
    episodes[0].series.series_id = 123
    recorded_events[1].select.return_value = [
        dict(indexer=1, showid=123, season=1, episode=number) for number in (1, 2)
    ]
    old = Path(episodes[0].series._location) / processor.file_name
    old.write_bytes(b'original')
    old.with_suffix('.en.srt').write_bytes(b'old subs')
    source = Path(processor.file_path)
    source.with_suffix('.en.srt').write_bytes(b'new subs')
    for episode in episodes:
        episode.location = str(old)
    return processor, episodes, old, source


@pytest.mark.parametrize('failure', ['locked', 'directory', 'no_space', 'short', 'db', 'no_commit', 'publish'])
def test_upgrade_preserves_library_on_failure(replacement, recorded_events, monkeypatch, failure):
    """Both old media and incoming files must remain recoverable."""
    processor, episodes, old, source = replacement
    events, database = recorded_events
    if failure == 'locked':
        post_processor.helpers.is_file_locked.return_value = True
    elif failure == 'directory':
        monkeypatch.setattr(post_processor.helpers, 'make_dirs', lambda path: False)
    elif failure == 'no_space':
        def full(src, dst):
            Path(dst).write_bytes(b'partial')
            raise OSError(28, 'disk full')
        monkeypatch.setattr(post_processor.helpers, 'copy_file', full)
    elif failure == 'short':
        monkeypatch.setattr(post_processor.helpers, 'copy_file', lambda src, dst: Path(dst).write_bytes(b'x'))
    elif failure == 'db':
        processor.process_method = 'move'
        database.mass_action.side_effect = OSError('db failed')
    elif failure == 'no_commit':
        database.mass_action.side_effect = lambda *a, **kw: []
    else:
        replace = os.replace

        def fail_sidecar(src, dst):
            if str(dst).endswith('.en.srt'):
                raise PermissionError('publish failed')
            replace(src, dst)
        monkeypatch.setattr(os, 'replace', fail_sidecar)
    try:
        assert processor.process() is False
    except (EpisodePostProcessingFailedException, OSError):
        pass
    assert old.read_bytes() == b'original'
    assert old.with_suffix('.en.srt').read_bytes() == b'old subs'
    assert source.stat().st_size == 1024
    assert source.with_suffix('.en.srt').read_bytes() == b'new subs'
    assert all(ep.status == SNATCHED and ep.location == str(old) for ep in episodes)
    assert not events
    post_processor.history.log_download.assert_not_called()


@pytest.mark.parametrize('method', ['move', 'copy', 'hardlink'])
def test_upgrade_publishes_before_retiring_sources(replacement, recorded_events, method):
    """A verified move must not consume input until SQL succeeds."""
    processor, episodes, old, source = replacement
    processor.process_method = method
    events, database = recorded_events
    commit = database.mass_action.side_effect

    def committing(queries, **kwargs):
        assert old.read_bytes() == source.read_bytes()
        assert old.with_suffix('.en.srt').read_bytes() == b'new subs'
        return commit(queries)

    database.mass_action.side_effect = committing
    assert processor.process() is True
    assert source.exists() == (method != 'move')
    assert old.stat().st_size == 1024
    assert all(ep.status == DOWNLOADED for ep in episodes)
    assert len(list(old.parent.iterdir())) == 2
    assert events[0] == ('commit', 2)


def test_upgrade_backup_survives_interruption(tmp_path):
    """Stop after publication but before SQL, without normal context unwinding."""
    from medusa.episode_replacement import Replacement

    original = tmp_path / 'episode.mkv'
    original.write_bytes(b'old')
    source = tmp_path / 'source.mkv'
    source.write_bytes(b'new')
    upgrade = Replacement([str(original)])
    upgrade.stage(str(source), str(original), shutil.copyfile, 'move')
    upgrade.publish()
    backups = list(tmp_path.glob('.medusa-upgrade-*/episode.mkv.bak'))
    assert len(backups) == 1 and backups[0].read_bytes() == b'old'
    assert original.read_bytes() == source.read_bytes() == b'new'
    upgrade.__exit__(None, None, None)
    assert original.read_bytes() == b'old'


def test_upgrade_new_name_rolls_back_and_retries(replacement, recorded_events, monkeypatch):
    """No retired old path or leftover new media after a failed name change."""
    processor, episodes, old, source = replacement
    monkeypatch.setattr(app, 'RENAME_EPISODES', True)
    episodes[0].proper_path.return_value = 'renamed'
    new = old.with_name('renamed.mkv')
    _, database = recorded_events
    database.mass_action.side_effect = lambda *args, **kwargs: []
    assert processor.process() is False
    assert not new.exists() and not new.with_suffix('.en.srt').exists()
    assert old.read_bytes() == b'original'
    database.mass_action.side_effect = lambda queries, **kwargs: [[] for _ in queries]
    assert processor.process() is True
    assert new.read_bytes() == source.read_bytes()
    assert not old.exists()
    assert all(ep.location == str(new) for ep in episodes)


@pytest.mark.parametrize('existing', [False, True])
def test_upgrade_rollback_respects_new_writer(tmp_path, existing):
    from medusa.episode_replacement import Replacement

    target = tmp_path / 'episode.mkv'
    if existing:
        target.write_bytes(b'original')
    source = tmp_path / 'download.mkv'
    source.write_bytes(b'upgrade')
    with Replacement([str(target)] if existing else []) as upgrade:
        upgrade.stage(str(source), str(target), shutil.copyfile, 'copy')
        upgrade.publish()
        target.write_bytes(b'unrelated later update')
    assert target.read_bytes() == b'unrelated later update'
    if existing:
        assert next(tmp_path.glob('.medusa-upgrade-*/episode.mkv.bak')).read_bytes() == b'original'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX mode bits')
@pytest.mark.parametrize('method', ['copy', 'move', 'hardlink', 'keeplink'])
def test_upgrade_modes(replacement, recorded_events, method):
    processor, _, old, source = replacement
    old.parent.chmod(0o775)
    source.chmod(0o644)
    processor.process_method = method
    recorded_events[1].mass_action.side_effect = lambda queries, **kwargs: [[] for _ in queries]
    assert processor.process()
    expected = 0o644 if method in ('hardlink', 'keeplink') else 0o664
    assert old.stat().st_mode & 0o777 == expected
    if source.exists():
        assert source.stat().st_mode & 0o777 == 0o644


def test_upgrade_rejects_partial_ownership(replacement, recorded_events):
    processor, episodes, old, source = replacement
    episodes[0].related_episodes = []
    with pytest.raises(EpisodePostProcessingFailedException, match='ownership'):
        processor.process()
    assert old.read_bytes() == b'original'
    assert source.exists()
    recorded_events[1].mass_action.assert_not_called()


@pytest.mark.parametrize('single', [False, True])
def test_upgrade_failure_not_a_bad_download(replacement, monkeypatch, single):
    from medusa import process_tv

    processor, _, old, source = replacement
    monkeypatch.setattr(post_processor.helpers, 'is_file_locked', lambda *args: True)
    monkeypatch.setattr(post_processor, 'PostProcessor', Mock(return_value=processor, DOESNT_EXIST=-1))
    result = process_tv.ProcessResult(str(source.parent), process_single_resource=single)
    result.process_failed = Mock()
    result.process_media(str(source.parent), [source.name], force=True)
    assert result.postpone_any and not result.succeeded
    result.process_failed.assert_not_called()
    assert source.exists() and old.read_bytes() == b'original'
    if not single:
        bad = source.with_name('bad.mkv')
        bad.touch()
        processor.installing = False
        monkeypatch.setattr(processor, 'process', Mock(side_effect=EpisodePostProcessingFailedException('bad file')))
        result.process_media(str(source.parent), [bad.name], force=True)
        result.process_failed.assert_not_called()


@pytest.mark.parametrize('conflict', ['replaced', 'removed'])
def test_upgrade_commit_conflict_retains_inputs(replacement, recorded_events, conflict):
    processor, _, old, source = replacement
    processor.process_method = 'move'

    def commit(queries, **kwargs):
        old.unlink()
        if conflict == 'replaced':
            old.write_bytes(b'other writer')
        return [[] for _ in queries]

    recorded_events[1].mass_action.side_effect = commit
    with pytest.raises(EpisodePostProcessingFailedException, match='changed'):
        processor.process()
    assert source.stat().st_size == 1024
    assert source.with_suffix('.en.srt').read_bytes() == b'new subs'
    if conflict == 'replaced':
        assert old.read_bytes() == b'other writer'
    assert next(old.parent.glob('.medusa-upgrade-*/' + old.name + '.bak')).read_bytes() == b'original'


@pytest.mark.parametrize('pending', [True, False])
def test_freeze_survives_history_and_explicit_upgrade(replacement, recorded_events, monkeypatch, pending):
    from medusa.common import SNATCHED_BEST

    monkeypatch.setattr(app, 'FREEZE_DOWNLOADED', True, raising=False)
    processor, episodes, old, source = replacement
    commit = recorded_events[1].mass_action.side_effect
    recorded_events[1].mass_action.side_effect = lambda queries, **kwargs: commit(queries)
    processor.is_priority = False
    processor.in_history = True
    processor.manually_searched = True
    processor.is_proper = True
    processor._find_info.return_value = (episodes[0].series, 1, [1, 2], Quality.FULLHDWEBDL, -1)
    for ep in episodes:
        ep.status = SNATCHED_BEST if pending else DOWNLOADED
        ep.quality = Quality.HDWEBDL
    with pytest.raises(EpisodePostProcessingFailedException, match='frozen'):
        processor.process()
    assert old.read_bytes() == b'original' and source.exists()
    recorded_events[1].mass_action.assert_not_called()
    processor.is_priority = True
    assert processor.process()
    assert old.read_bytes() == source.read_bytes()
    assert all(ep.status == DOWNLOADED and ep.quality == Quality.FULLHDWEBDL for ep in episodes)
    processor.is_priority = False
    with pytest.raises(EpisodePostProcessingFailedException, match='frozen'):
        processor.process()


def test_frozen_related_episode_preserves_pending_input(replacement, monkeypatch):
    from medusa import process_tv

    processor, episodes, old, source = replacement
    processor.is_priority = False
    episodes[0].location = ''
    monkeypatch.setattr(post_processor, 'PostProcessor', Mock(return_value=processor))
    result = process_tv.ProcessResult(str(source.parent), process_single_resource=False)
    result.process_failed = Mock()
    result.process_media(str(source.parent), [source.name], force=True)
    assert result.postpone_any and not result.succeeded
    result.process_failed.assert_not_called()
    assert source.exists() and old.read_bytes() == b'original'
