"""Series episode listing: group from the filtered database snapshot."""
from types import SimpleNamespace

from medusa import db
from medusa.databases.main_db import MainSanityCheck

from tests.apiv2.test_series_organize_season_folders import _insert_episode, organize_env  # noqa: F401


def test_related_scope_and_order(organize_env):  # noqa: F811
    show = organize_env['series']
    for season, number, path in [(1, 5, 'a'), (1, 2, 'a'), (1, 3, 'a'), (2, 6, 'a'), (1, 4, ''), (1, 1, 'b')]:
        _insert_episode(show, season, number, path)
    db.DBConnection().action('INSERT INTO tv_episodes(indexer, showid, season, episode, location) VALUES (?,?,?,?,?)',
                             [999, show.series_id, 1, 1, 'a'])
    episodes = show.get_all_episodes()
    assert [e.episode for e in episodes] == [1, 2, 3, 4, 5, 6]
    assert [[r.episode for r in e.related_episodes] for e in episodes] == [[], [3, 5], [2, 5], [], [2, 3], []]
    assert show.get_all_episodes(season=1, has_location=True) == [episodes[i] for i in (0, 1, 2, 4)]
    episodes[1]._location = 'unsaved'
    assert show.get_all_episodes()[1] is episodes[1]
    assert episodes[1].location == 'unsaved' and not episodes[1].related_episodes
    assert episodes[2].related_episodes == [episodes[4]]


def test_warm_grouping_cost(organize_env):  # noqa: F811
    show = organize_env['series']
    con = db.DBConnection()
    MainSanityCheck(con).fix_missing_table_indexes()
    raw = con.connection
    show.episodes[1] = {}
    for size in (100, 500):
        rows = []
        for n in range(len(show.episodes[1]), size):
            location = 'pair-{0}'.format(n // 2)
            rows.append((show.indexer, show.series_id, 1, n, location))
            show.episodes[1][n] = SimpleNamespace(season=1, episode=n, location=location)
        with raw:
            raw.executemany('INSERT INTO tv_episodes(indexer, showid, season, episode, location) VALUES (?,?,?,?,?)', rows)
        queries, ticks = [], []
        raw.set_trace_callback(queries.append)
        raw.set_progress_handler(lambda: ticks.append(1), 100)
        try:
            episodes = show.get_all_episodes()
        finally:
            raw.set_trace_callback(None)
            raw.set_progress_handler(None, 0)
        print(size, len(queries), len(ticks) * 100)
        assert len(episodes) == size
        assert all(e.related_episodes == [episodes[e.episode ^ 1]] for e in episodes)
        assert len(queries) == 1
        assert len(ticks) * 100 < size * 60


def test_queue_skips_inconsistent_shared_file(organize_env):  # noqa: F811
    from medusa.queues.show_queue import QueueItemRename

    show = organize_env['series']
    root = organize_env['show_root']
    shared = root / 'shared.mkv'
    shared.write_bytes(b'pair')
    other = root / 'single.mkv'
    other.write_bytes(b'single')
    for n in (1, 2, 3):
        _insert_episode(show, 1, n, shared if n < 3 else other)
    cached = show.get_episode(1, 2)
    cached._location = ''
    QueueItemRename(show).run()
    rows = db.DBConnection().select('SELECT location FROM tv_episodes ORDER BY episode')
    assert [row['location'] for row in rows[:2]] == [str(shared)] * 2
    assert shared.read_bytes() == b'pair'
    assert cached.location == ''
    assert not other.exists()
    assert (root / rows[2]['location']).read_bytes() == b'single'

    cached._location = str(shared)
    QueueItemRename(show).run()
    rows = db.DBConnection().select('SELECT location FROM tv_episodes ORDER BY episode')
    assert rows[0]['location'] == rows[1]['location']
    assert '1x01x02' in rows[0]['location']
    assert (root / rows[0]['location']).read_bytes() == b'pair'
    assert not shared.exists()


def test_preview_during_queue_cannot_split_pair(organize_env, monkeypatch):  # noqa: F811
    from medusa.queues.show_queue import QueueItemRename
    from medusa.server.api.v2.series_operation import SeriesOperationHandler
    from medusa.tv.episode import Episode

    show = organize_env['series']
    root = organize_env['show_root']
    first, shared = root / 'first.mkv', root / 'shared.mkv'
    first.write_bytes(b'first')
    shared.write_bytes(b'pair')
    for number in (1, 2, 3):
        _insert_episode(show, 1, number, first if number == 1 else shared)
    original = Episode.rename
    previews = []

    def rename(episode, **kwargs):
        original(episode, **kwargs)
        if episode.episode == 1:
            show.get_episode(1, 3)._location = ''
            handler = object.__new__(SeriesOperationHandler)
            monkeypatch.setattr(handler, 'request', SimpleNamespace(body='{"type":"TEST_RENAME"}'), raising=False)
            monkeypatch.setattr(handler, '_ok', lambda data: data)
            previews.append(handler.post('tvdb101'))

    monkeypatch.setattr(Episode, 'rename', rename)
    QueueItemRename(show).run()
    rows = db.DBConnection().select('SELECT location FROM tv_episodes ORDER BY episode')
    assert not first.exists() and (root / rows[0]['location']).read_bytes() == b'first'
    assert [row['location'] for row in rows[1:]] == [str(shared)] * 2
    assert shared.read_bytes() == b'pair'
    assert len(previews) == 1 and len(previews[0]) == 1


def test_preview_during_formatting_cannot_change_pair_name(organize_env, monkeypatch):  # noqa: F811
    from medusa.queues.show_queue import QueueItemRename
    from medusa.server.api.v2.series_operation import SeriesOperationHandler
    from medusa.tv.episode import Episode

    show = organize_env['series']
    root = organize_env['show_root']
    shared = root / 'pair.mkv'
    shared.write_bytes(b'pair')
    for number in (1, 2):
        _insert_episode(show, 1, number, shared)
    original = Episode.proper_path
    previews = []

    def format_during_preview(episode):
        # Restore both owners before the post-discovery guard runs.
        sibling = show.get_episode(1, 2)
        sibling._location = ''
        handler = object.__new__(SeriesOperationHandler)
        monkeypatch.setattr(handler, 'request', SimpleNamespace(body='{"type":"TEST_RENAME"}'), raising=False)
        monkeypatch.setattr(handler, '_ok', lambda data: data)
        previews.append(handler.post('tvdb101'))
        path = original(episode)
        sibling._location = str(shared)
        show.get_all_episodes(has_location=True, for_rename=True)
        return path

    monkeypatch.setattr(Episode, 'proper_path', format_during_preview)
    QueueItemRename(show).run()
    rows = db.DBConnection().select('SELECT location FROM tv_episodes ORDER BY episode')
    assert len(previews) == 1 and not previews[0]
    assert len(rows) == 2 and rows[0]['location'] == rows[1]['location']
    assert '1x01x02' in rows[0]['location']
    assert (root / rows[0]['location']).read_bytes() == b'pair'


def test_preview_between_listing_and_queue_grouping(organize_env, monkeypatch):  # noqa: F811
    from medusa.queues.show_queue import QueueItemRename
    from medusa.server.api.v2.series_operation import SeriesOperationHandler

    show = organize_env['series']
    root = organize_env['show_root']
    pair = root / 'duo.mkv'
    pair.write_bytes(b'duo')
    pair.with_suffix('.srt').write_bytes(b'sub')
    for n in (1, 2):
        _insert_episode(show, 1, n, pair)
    single = root / 'single.mkv'
    single.write_bytes(b'good')
    _insert_episode(show, 1, 3, single)
    handler = object.__new__(SeriesOperationHandler)
    monkeypatch.setattr(handler, 'request', SimpleNamespace(body='{"type":"TEST_RENAME"}'), raising=False)
    monkeypatch.setattr(handler, '_ok', lambda data: data)
    listing = show.get_all_episodes
    previews = []

    def after_listing(*args, **kwargs):
        result = listing(*args, **kwargs)
        monkeypatch.setattr(show, 'get_all_episodes', listing)
        show.get_episode(1, 2)._location = ''
        previews.append(handler.post('tvdb101'))
        assert not show.get_episode(1, 1).related_episodes
        return result

    monkeypatch.setattr(show, 'get_all_episodes', after_listing)
    QueueItemRename(show).run()
    rows = db.DBConnection().select('SELECT location FROM tv_episodes ORDER BY episode')
    assert len(previews) == 1
    assert [row['location'] for row in rows[:2]] == [str(pair)] * 2
    assert pair.read_bytes() == b'duo' and pair.with_suffix('.srt').read_bytes() == b'sub'
    assert not single.exists() and (root / rows[2]['location']).read_bytes() == b'good'


def test_queue_snapshot_and_guard_use_same_owners(organize_env, monkeypatch):  # noqa: F811
    from medusa.queues.show_queue import QueueItemRename
    from medusa.server.api.v2.series_operation import SeriesOperationHandler
    from medusa.tv.episode import Episode

    show = organize_env['series']
    root = organize_env['show_root']
    shared = root / 'pair.mkv'
    shared.write_bytes(b'pair')
    shared.with_suffix('.srt').write_bytes(b'sub')
    for n in (1, 2):
        _insert_episode(show, 1, n, shared)
    handler = object.__new__(SeriesOperationHandler)
    monkeypatch.setattr(handler, 'request', SimpleNamespace(body='{"type":"TEST_RENAME"}'), raising=False)
    monkeypatch.setattr(handler, '_ok', lambda data: data)
    original = Episode.rename
    events = []

    def race(ep, *, guard, **kwargs):
        sibling = show.get_episode(1, 2)
        sibling._location = ''
        SeriesOperationHandler.post(handler, 'tvdb101')
        assert not ep.related_episodes
        events.append('preview')

        def restore(*args, **kw):
            sibling._location = str(shared)
            SeriesOperationHandler.post(handler, 'tvdb101')
            assert ep.related_episodes == [sibling]
            events.append('restored')
            return guard(*args, **kw)

        return original(ep, guard=restore, **kwargs)

    monkeypatch.setattr(Episode, 'rename', race)
    QueueItemRename(show).run()
    rows = db.DBConnection().select('SELECT location FROM tv_episodes ORDER BY episode')
    assert events == ['preview']  # reject the incomplete live group before the guard
    assert rows[0]['location'] == rows[1]['location'] == str(shared)
    path = shared
    assert path.read_bytes() == b'pair' and path.with_suffix('.srt').read_bytes() == b'sub'


def test_queue_retains_planned_owners_during_move(organize_env, monkeypatch):  # noqa: F811
    from medusa import helpers
    from medusa.queues.show_queue import QueueItemRename

    show = organize_env['series']
    root = organize_env['show_root']
    shared = root / 'pair.mkv'
    shared.write_bytes(b'pair')
    for n in (1, 2):
        _insert_episode(show, 1, n, shared)
    original = helpers.rename_ep_file

    def move(*args, **kwargs):
        result = original(*args, **kwargs)
        show.get_episode(1, 1).related_episodes = []
        return result

    monkeypatch.setattr(helpers, 'rename_ep_file', move)
    QueueItemRename(show).run()
    rows = db.DBConnection().select('SELECT location FROM tv_episodes ORDER BY episode')
    assert not shared.exists()
    assert rows[0]['location'] == rows[1]['location']
    assert (root / rows[0]['location']).read_bytes() == b'pair'


def test_queue_allows_three_episode_group_when_query_unsorted(organize_env):  # noqa: F811
    from medusa.queues.show_queue import QueueItemRename

    show = organize_env['series']
    root = organize_env['show_root']
    shared = root / 'trio.mkv'
    shared.write_bytes(b'trio')
    for n in (3, 2, 1):
        _insert_episode(show, 1, n, shared)
    QueueItemRename(show).run()
    rows = db.DBConnection().select('SELECT location FROM tv_episodes ORDER BY episode')
    assert not shared.exists()
    assert len({row['location'] for row in rows}) == 1
    assert '1x01x02x03' in rows[0]['location']
    assert (root / rows[0]['location']).read_bytes() == b'trio'
