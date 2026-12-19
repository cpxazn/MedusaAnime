# coding=utf-8
"""SEARCH-05 regression tests: duplicate manual snatches join, conflict, or time out.

A manual pick must never poll forever on an item the queue discarded, must not
submit the same release twice while identical work is pending or running, and
must report a conflicting release instead of silently dropping the request.
"""
from __future__ import unicode_literals

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from medusa import app
from medusa.search import queue as queue_module
from medusa.search.queue import (
    SNATCH_OUTCOME_CONFLICT,
    SNATCH_OUTCOME_SUCCESS,
    SNATCH_OUTCOME_TIMEOUT,
    SnatchQueue,
    SnatchQueueItem,
    queue_manual_snatch,
)
from medusa.server.web.home.handler import Home

from mock.mock import Mock

import pytest


class PickHandler:
    """Minimal stand-in for the web dispatcher used by pickManualSearch."""

    def _genericMessage(self, subject, message):  # noqa: N802 - matches the dispatcher API
        return json.dumps({'status': 'error', 'message': message})


def build_show(indexer=1, series_id=123):
    show = Mock()
    show.indexer = indexer
    show.indexerid = series_id
    show.series_id = series_id
    show.name = 'Example Show'
    show.to_json.return_value = {'indexer': indexer, 'id': series_id}
    return show


def build_episode(show, season=1, number=1):
    episode = Mock()
    episode.series = show
    episode.season = season
    episode.episode = number
    episode.to_json.return_value = {'season': season, 'episode': number}
    return episode


def build_result(show, episodes, name, provider_name='nyaatorrent'):
    provider = Mock()
    provider.name = provider_name
    provider.get_id.return_value = provider_name

    result = Mock()
    result.series = show
    result.episodes = episodes
    result.name = name
    result.url = 'http://provider.test/{}'.format(name)
    result.provider = provider
    result.seeders = -1
    result.leechers = -1
    result.size = 1024
    result.search_type = None
    result.to_json.return_value = {'name': name}
    return result


def make_item(env, name, episode=None, provider_name='nyaatorrent'):
    """Build a snatch queue item for the environment's series."""
    result = build_result(env.show, [episode or env.episode], name, provider_name)
    return SnatchQueueItem(result.series, result.episodes, result)


def wait_until(predicate, timeout=2.0):
    """Poll a condition with a hard bound so tests can never hang."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


@pytest.fixture
def snatch_env(monkeypatch):
    """Real snatch queue with the download transport replaced by a counter."""
    submissions = []
    lock = threading.Lock()
    show = build_show()
    episode = build_episode(show)

    def transport(result):
        with lock:
            submissions.append(result.name)
        time.sleep(0.05)
        return True

    monkeypatch.setattr(queue_module, 'snatch_result', transport)
    monkeypatch.setattr(queue_module, 'SNATCH_COMPLETION_TIMEOUT', 2.0)
    monkeypatch.setattr(queue_module, 'ws', SimpleNamespace(Message=lambda *args, **kwargs: Mock()))
    monkeypatch.setattr(app, 'CPU_PRESET', 'DISABLED')

    snatch_queue = SnatchQueue()
    monkeypatch.setattr(app, 'manual_snatch_scheduler', SimpleNamespace(action=snatch_queue))

    env = SimpleNamespace(queue=snatch_queue, show=show, episode=episode, submissions=submissions)
    yield env

    current = snatch_queue.current_item
    if current is not None and current.is_alive():
        current.join(2)


@pytest.fixture
def drained_queue(snatch_env):
    """Run the snatch queue like the scheduler does, in a background thread."""
    stop = threading.Event()

    def drain():
        while not stop.is_set():
            snatch_env.queue.run()
            stop.wait(0.005)

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    yield snatch_env
    stop.set()
    thread.join(2)


# --- queue admission --------------------------------------------------------

def test_reserve_item_admits_once_and_joins_identical_release(snatch_env):
    """An identical pending release joins instead of duplicating work."""
    first = make_item(snatch_env, 'Example.Show.S01E01.720p')
    identical = make_item(snatch_env, 'Example.Show.S01E01.720p')

    assert snatch_env.queue.reserve_item(first) == ('queued', first, [])
    status, active, conflicts = snatch_env.queue.reserve_item(identical)

    assert (status, active, conflicts) == ('already_queued', first, [])
    assert snatch_env.queue.queue == [first]


def test_reserve_item_reports_conflicting_release_without_queueing_it(snatch_env):
    """A different release for the same episodes is a conflict, not a duplicate."""
    first = make_item(snatch_env, 'Example.Show.S01E01.720p')
    other = make_item(snatch_env, 'Example.Show.S01E01.1080p')

    snatch_env.queue.reserve_item(first)
    status, active, conflicts = snatch_env.queue.reserve_item(other)

    assert status == 'conflict'
    assert active is first
    assert 'name' in conflicts
    assert snatch_env.queue.queue == [first]


def test_reserve_item_of_other_episodes_is_independent(snatch_env):
    """Different episodes are never joined or conflicted."""
    first = make_item(snatch_env, 'Example.Show.S01E01.720p')
    second = make_item(snatch_env, 'Example.Show.S01E02.720p',
                       episode=build_episode(snatch_env.show, 1, 2))

    assert snatch_env.queue.reserve_item(first)[0] == 'queued'
    assert snatch_env.queue.reserve_item(second)[0] == 'queued'
    assert snatch_env.queue.queue == [first, second]


def test_add_item_rejects_duplicates_and_conflicts(snatch_env):
    """The queue keeps rejecting non-identical admissions for reserved episodes."""
    first = make_item(snatch_env, 'Example.Show.S01E01.720p')

    assert snatch_env.queue.add_item(first) is True
    assert snatch_env.queue.add_item(make_item(snatch_env, 'Example.Show.S01E01.720p')) is False
    assert snatch_env.queue.add_item(make_item(snatch_env, 'Example.Show.S01E01.1080p')) is False
    assert snatch_env.queue.queue == [first]


def test_concurrent_picks_of_the_same_release_submit_exactly_one_release(drained_queue):
    """Racing picks join one job, proven by a single call into the transport."""
    env = drained_queue
    workers = 6
    barrier = threading.Barrier(workers)

    def pick(_):
        barrier.wait(timeout=5)
        return queue_manual_snatch(make_item(env, 'Example.Show.S01E01.720p'))[0]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(pick, range(workers)))

    assert len(env.submissions) == 1
    assert outcomes == [SNATCH_OUTCOME_SUCCESS] * workers


def test_running_snatch_blocks_a_resubmission_of_the_same_release(drained_queue):
    """Work moved out of the pending list still reserves its episodes."""
    env = drained_queue
    item = make_item(env, 'Example.Show.S01E01.720p')

    assert env.queue.reserve_item(item)[0] == 'queued'
    assert wait_until(lambda: env.queue.current_item is item and bool(env.submissions))
    assert env.queue.queue == []

    status, active, _ = env.queue.reserve_item(make_item(env, 'Example.Show.S01E01.720p'))
    assert (status, active) == ('already_running', item)


@pytest.mark.parametrize('outcome', [True, False])
def test_finished_snatch_allows_a_retry(snatch_env, monkeypatch, outcome):
    """A completed snatch releases its episodes so a new pick can run."""
    env = snatch_env
    monkeypatch.setattr(queue_module, 'snatch_result', lambda result: outcome)

    first = make_item(env, 'Example.Show.S01E01.720p')
    first.run()
    assert first.success is outcome
    env.queue.current_item = first

    status, active, conflicts = env.queue.reserve_item(make_item(env, 'Example.Show.S01E01.720p'))

    assert (status, conflicts) == ('queued', [])
    assert active is not first


def test_conflicting_release_is_reported_without_submission_or_waiting(snatch_env):
    """A conflicting pick returns immediately and never touches the transport."""
    env = snatch_env
    pending = make_item(env, 'Example.Show.S01E01.720p')
    env.queue.reserve_item(pending)

    started = time.monotonic()
    result, active = queue_manual_snatch(make_item(env, 'Example.Show.S01E01.1080p'))
    elapsed = time.monotonic() - started

    assert result == SNATCH_OUTCOME_CONFLICT
    assert active is pending
    assert env.submissions == []
    assert elapsed < 0.5


def test_queue_lock_is_free_while_a_pick_waits(snatch_env, monkeypatch):
    """Waiting for a snatch must not hold the queue lock."""
    env = snatch_env
    monkeypatch.setattr(queue_module, 'SNATCH_COMPLETION_TIMEOUT', 0.3)
    env.queue.reserve_item(make_item(env, 'Example.Show.S01E01.720p'))

    results = []

    def waiter():
        results.append(queue_manual_snatch(make_item(env, 'Example.Show.S01E01.720p'))[0])

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    time.sleep(0.05)

    started = time.monotonic()
    admitted = env.queue.add_item(make_item(env, 'Example.Show.S01E02.720p',
                                            episode=build_episode(env.show, 1, 2)))
    elapsed = time.monotonic() - started

    assert admitted is True
    assert elapsed < 0.2

    thread.join(2)
    assert results == [SNATCH_OUTCOME_TIMEOUT]


# --- legacy web handler -----------------------------------------------------

@pytest.fixture
def web_env(snatch_env, monkeypatch):
    """Drive Home.pickManualSearch with cached results and a stubbed transport."""
    cached_result = {
        'url': 'http://provider.test/download',
        'quality': 3,
        'name': 'Example.Show.S01E01.720p',
        'indexer': 1,
        'indexerid': 123,
        'season': 1,
    }
    provider_obj = Mock()
    provider_obj.get_result.return_value = build_result(
        snatch_env.show, [snatch_env.episode], cached_result['name'])

    cache = Mock()
    cache.load_from_row.return_value = cached_result
    monkeypatch.setattr('medusa.server.web.home.handler.Cache', Mock(return_value=cache))
    monkeypatch.setattr('medusa.server.web.home.handler.providers.get_provider_class',
                        Mock(return_value=provider_obj))
    monkeypatch.setattr('medusa.server.web.home.handler.Show.find_by_id',
                        Mock(return_value=snatch_env.show))
    updated = Mock()
    monkeypatch.setattr('medusa.server.web.home.handler.update_finished_search_queue_item', updated)

    # The legacy pick polled with time.sleep(); replace the handler's time module so
    # any polling call is recorded (and no other time API is silently used).
    sleeps = []
    monkeypatch.setattr('medusa.server.web.home.handler.time', SimpleNamespace(sleep=sleeps.append))

    return SimpleNamespace(
        cached_result=cached_result, provider_obj=provider_obj, updated=updated, sleeps=sleeps,
        show=snatch_env.show, episode=snatch_env.episode, queue_env=snatch_env)


def pick(env, release_name='Example.Show.S01E01.720p'):
    """Run one manual pick through the legacy handler."""
    env.provider_obj.get_result.return_value = build_result(
        env.show, [env.episode], release_name)
    return json.loads(Home.pickManualSearch(PickHandler(), provider='nyaatorrent', identifier='row-1'))


def run_bounded(action, timeout=3):
    """Run action in a worker thread and return its payload, never hanging."""
    payloads = []
    errors = []

    def worker():
        try:
            payloads.append(action())
        except Exception as error:  # noqa: BLE001 - surfaced through the assertion below
            errors.append(error)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), 'pickManualSearch did not return within {0}s'.format(timeout)
    assert errors == []
    assert len(payloads) == 1
    return payloads[0]


def test_pick_manual_search_returns_success_without_polling(web_env, drained_queue):
    """A successful pick reports success and updates the searched segment."""
    payload = pick(web_env)

    assert payload == {'result': 'success'}
    assert len(drained_queue.submissions) == 1
    assert web_env.updated.call_count == 1
    assert web_env.sleeps == []


def test_pick_manual_search_joins_identical_pending_release(web_env, snatch_env):
    """A second pick of a pending release waits for that job instead of its own."""
    pending = make_item(snatch_env, 'Example.Show.S01E01.720p')
    snatch_env.queue.reserve_item(pending)
    never = threading.Event()

    def finish_later():
        never.wait(0.05)
        pending.success = True
        pending.completion_event.set()

    threading.Thread(target=finish_later, daemon=True).start()

    payload = pick(web_env)

    assert payload == {'result': 'success'}
    assert snatch_env.submissions == []
    assert web_env.updated.call_args[0][0] is pending
    assert web_env.sleeps == []


def test_pick_manual_search_conflicts_on_other_release(web_env, snatch_env):
    """A second release for the same episodes is refused instead of dropped."""
    snatch_env.queue.reserve_item(make_item(snatch_env, 'Example.Show.S01E01.720p'))

    started = time.monotonic()
    payload = pick(web_env, release_name='Example.Show.S01E01.1080p')
    elapsed = time.monotonic() - started

    assert payload['result'] == 'conflict'
    assert payload['message']
    assert elapsed < 0.5
    assert snatch_env.submissions == []
    assert web_env.updated.call_count == 0
    assert web_env.sleeps == []


def test_pick_manual_search_wait_is_bounded(web_env, snatch_env, monkeypatch):
    """A pick whose job never runs must return, not spin on a discarded item."""
    monkeypatch.setattr(queue_module, 'SNATCH_COMPLETION_TIMEOUT', 0.2)
    snatch_env.queue.reserve_item(make_item(snatch_env, 'Example.Show.S01E01.720p'))

    assert run_bounded(lambda: pick(web_env)) == {'result': 'failure'}
    assert snatch_env.submissions == []
    assert web_env.sleeps == []


@pytest.mark.parametrize('reverse', [False, True])
def test_pack_and_single_episode_conflict(snatch_env, reverse):
    env = snatch_env
    episodes = [env.episode, build_episode(env.show, number=2)]
    pack = SnatchQueueItem(env.show, episodes, build_result(env.show, episodes, 'pack'))
    single = make_item(env, 'single')
    first, second = (pack, single) if reverse else (single, pack)
    assert env.queue.reserve_item(first)[0] == 'queued'
    status, active, fields = env.queue.reserve_item(second)
    assert status == 'conflict' and active is first and 'segment' in fields
    assert env.queue.queue == [first]


def test_redirect_preserves_admitted_release(snatch_env):
    env = snatch_env
    first = make_item(env, 'original')
    env.queue.reserve_item(first)
    env.queue.current_item = env.queue.queue.pop()
    first.search_result.url = 'https://redirect.invalid/file'
    status, active, _ = env.queue.reserve_item(make_item(env, 'original'))
    assert status == 'already_running' and active is first
