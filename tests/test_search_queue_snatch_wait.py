# coding=utf-8
"""Regression tests for snatch completion waiting in search queue items."""
from __future__ import unicode_literals

import threading
import time
from types import SimpleNamespace

from medusa.search import queue
from medusa.search.queue import (
    BacklogQueueItem,
    DailySearchQueueItem,
    FailedQueueItem,
    SnatchQueue,
    SnatchQueueItem,
)

from mock.mock import Mock

import pytest


CALLERS = ['daily', 'backlog', 'failed']


def _make_result(index, name):
    show = Mock()
    show.indexerid = 100 + index
    show.name = 'Show {0}'.format(index)
    show.paused = False
    show.to_json.return_value = {'indexerid': show.indexerid}

    episode = Mock()
    episode.pretty_name.return_value = 'Episode {0}'.format(index)
    episode.to_json.return_value = {'episode': index}

    result = Mock()
    result.series = show
    result.episodes = [episode]
    result.name = name
    result.seeders = -1
    result.leechers = -1
    result.size = 1024
    result.search_type = None
    result.to_json.return_value = {'name': name}
    return result


def _make_caller(kind, results, monkeypatch, snatch_queue):
    monkeypatch.setattr(queue.app, 'CPU_PRESET', 'DISABLED')
    monkeypatch.setattr(queue.app, 'manual_snatch_scheduler', SimpleNamespace(action=snatch_queue))
    monkeypatch.setattr(queue.ws, 'Message', lambda *args, **kwargs: Mock())
    monkeypatch.setattr(threading.current_thread(), 'name', threading.current_thread().name)

    if kind == 'daily':
        monkeypatch.setattr(queue, 'search_for_needed_episodes', lambda *args, **kwargs: results)
        return DailySearchQueueItem(0, force=True)

    monkeypatch.setattr(queue, 'search_providers', lambda *args, **kwargs: results)
    if kind == 'backlog':
        return BacklogQueueItem(results[0].series, results[0].episodes)

    monkeypatch.setattr(queue.failed_history, 'mark_failed', lambda ep: None)
    monkeypatch.setattr(queue.failed_history, 'find_release', lambda ep: (None, None))
    monkeypatch.setattr(queue.failed_history, 'log_failed', lambda *args, **kwargs: None)
    monkeypatch.setattr(queue.failed_history, 'revert_episode', lambda ep: None)
    return FailedQueueItem(results[0].series, results[0].episodes)


@pytest.fixture
def drain_factory():
    """Run a real SnatchQueue like Medusa's scheduler does, in a background thread."""
    started = []

    def start(snatch_queue):
        stop = threading.Event()

        def drain():
            while not stop.is_set():
                snatch_queue.run()
                stop.wait(0.005)

        thread = threading.Thread(target=drain, daemon=True)
        thread.start()
        started.append((stop, thread))
        return stop, thread

    yield start

    for stop, thread in started:
        stop.set()
        thread.join(2)


def test_snatch_queue_item_signals_completion_event(monkeypatch):
    """Ensure SnatchQueueItem signals completion on normal and early finish."""
    monkeypatch.setattr(queue, 'snatch_result', lambda result: True)
    monkeypatch.setattr(queue.ws, 'Message', lambda *args, **kwargs: Mock())
    monkeypatch.setattr(queue.app, 'CPU_PRESET', 'DISABLED')
    monkeypatch.setattr(threading.current_thread(), 'name', threading.current_thread().name)
    result = _make_result(1, 'Example.Show.S01E01')
    item = SnatchQueueItem(result.series, result.episodes, result)

    completion_event = getattr(item, 'completion_event', None)
    assert completion_event is not None
    assert completion_event.is_set() is False
    item.run()
    assert completion_event.is_set() is True
    assert item.success is True

    early = SnatchQueueItem(result.series, result.episodes, result)
    early.finish()
    assert early.completion_event.is_set() is True


@pytest.mark.parametrize('kind', CALLERS)
def test_delayed_snatch_success_is_awaited(kind, monkeypatch, drain_factory):
    """A caller must wait for a snatch that succeeds after a delay."""
    completed = []

    def snatch(result):
        time.sleep(0.15)
        completed.append(result.name)
        return True

    monkeypatch.setattr(queue, 'snatch_result', snatch)
    monkeypatch.setattr(queue, 'SNATCH_COMPLETION_TIMEOUT', 2.0, raising=False)
    results = [_make_result(1, '{0}-delayed-success'.format(kind))]
    snatch_queue = SnatchQueue()
    item = _make_caller(kind, results, monkeypatch, snatch_queue)
    drain_factory(snatch_queue)

    item.run()

    assert completed == [results[0].name]
    assert item.success is True


@pytest.mark.parametrize('kind', CALLERS)
def test_immediate_snatch_failure_is_awaited(kind, monkeypatch, drain_factory):
    """A failed snatch must be observed before the caller finishes, not skipped."""
    completed = []

    def snatch(result):
        time.sleep(0.15)
        completed.append(result.name)
        return False

    monkeypatch.setattr(queue, 'snatch_result', snatch)
    monkeypatch.setattr(queue, 'SNATCH_COMPLETION_TIMEOUT', 2.0, raising=False)
    results = [_make_result(1, '{0}-immediate-failure'.format(kind))]
    snatch_queue = SnatchQueue()
    item = _make_caller(kind, results, monkeypatch, snatch_queue)
    drain_factory(snatch_queue)

    item.run()
    completed_at_return = list(completed)

    assert completed_at_return == [results[0].name]
    assert item.success is False


@pytest.mark.parametrize('kind', CALLERS)
def test_rejected_snatch_submission_does_not_wait(kind, monkeypatch):
    """A snatch item rejected by the queue must fail fast without waiting."""
    called = []
    monkeypatch.setattr(queue, 'snatch_result', lambda result: called.append(result.name) or True)
    monkeypatch.setattr(queue, 'SNATCH_COMPLETION_TIMEOUT', 5.0, raising=False)
    results = [_make_result(1, '{0}-rejected'.format(kind))]
    snatch_queue = SnatchQueue()
    existing = SnatchQueueItem(results[0].series, results[0].episodes, results[0])
    snatch_queue.add_item(existing)
    item = _make_caller(kind, results, monkeypatch, snatch_queue)

    started = time.monotonic()
    item.run()
    elapsed = time.monotonic() - started

    assert item.success is False
    assert called == []
    assert snatch_queue.queue == [existing]
    assert elapsed < 1.0


@pytest.mark.parametrize('kind', CALLERS)
def test_snatch_timeout_is_bounded_and_reports_failure(kind, monkeypatch):
    """An accepted snatch that never finishes must hit a bounded timeout."""
    called = []
    monkeypatch.setattr(queue, 'snatch_result', lambda result: called.append(result.name) or True)
    monkeypatch.setattr(queue, 'SNATCH_COMPLETION_TIMEOUT', 0.2, raising=False)
    results = [_make_result(1, '{0}-timeout'.format(kind))]
    snatch_queue = SnatchQueue()
    item = _make_caller(kind, results, monkeypatch, snatch_queue)

    started = time.monotonic()
    item.run()
    elapsed = time.monotonic() - started

    assert called == []
    assert item.success is False
    assert elapsed >= 0.15
    assert elapsed < 2.0


@pytest.mark.parametrize('kind', CALLERS)
def test_mixed_batch_preserves_successful_snatch(kind, monkeypatch, drain_factory):
    """A failed result must not mask a successful result in the same batch."""
    completed = []
    lock = threading.Lock()

    def snatch(result):
        time.sleep(0.1)
        succeeded = not result.name.endswith('-fail')
        with lock:
            completed.append((result.name, succeeded))
        return succeeded

    monkeypatch.setattr(queue, 'snatch_result', snatch)
    monkeypatch.setattr(queue, 'SNATCH_COMPLETION_TIMEOUT', 2.0, raising=False)
    results = [
        _make_result(1, '{0}-fail'.format(kind)),
        _make_result(2, '{0}-ok'.format(kind)),
    ]
    snatch_queue = SnatchQueue()
    item = _make_caller(kind, results, monkeypatch, snatch_queue)
    drain_factory(snatch_queue)

    item.run()

    assert completed == [
        (results[0].name, False),
        (results[1].name, True),
    ]
    assert item.success is True


@pytest.mark.parametrize('kind', CALLERS)
def test_all_failed_batch_reports_failure(kind, monkeypatch, drain_factory):
    """A batch with no successful snatch reports failure after trying every result."""
    completed = []

    def snatch(result):
        time.sleep(0.05)
        completed.append(result.name)
        return False

    monkeypatch.setattr(queue, 'snatch_result', snatch)
    monkeypatch.setattr(queue, 'SNATCH_COMPLETION_TIMEOUT', 2.0)
    results = [
        _make_result(1, '{0}-fail-one'.format(kind)),
        _make_result(2, '{0}-fail-two'.format(kind)),
    ]
    snatch_queue = SnatchQueue()
    item = _make_caller(kind, results, monkeypatch, snatch_queue)
    drain_factory(snatch_queue)

    item.run()

    assert completed == [results[0].name, results[1].name]
    assert item.success is False


@pytest.mark.parametrize('kind', CALLERS)
def test_stopped_snatch_aborts_without_waiting_for_timeout(kind, monkeypatch):
    """A snatch item stopped before completion must wake callers immediately."""
    called = []

    class StoppingSnatchQueue(SnatchQueue):
        def __init__(self):
            super(StoppingSnatchQueue, self).__init__()
            self.items = []

        def add_item(self, item):
            accepted = super(StoppingSnatchQueue, self).add_item(item)
            self.items.append(item)
            item.stop.set()
            return accepted

    monkeypatch.setattr(queue, 'snatch_result', lambda result: called.append(result.name) or True)
    monkeypatch.setattr(queue, 'SNATCH_COMPLETION_TIMEOUT', 5.0)
    results = [_make_result(1, '{0}-stopped'.format(kind))]
    snatch_queue = StoppingSnatchQueue()
    item = _make_caller(kind, results, monkeypatch, snatch_queue)

    started = time.monotonic()
    item.run()
    elapsed = time.monotonic() - started

    assert called == []
    assert item.success is False
    assert elapsed < 1.0
    assert len(snatch_queue.items) == 1
    assert snatch_queue.items[0].completion_event.is_set() is True
    assert snatch_queue.items[0].success is False
