# coding=utf-8
"""Tests for ext.ttl_cache."""
from __future__ import unicode_literals

import gc
import time
import weakref
from types import SimpleNamespace

from medusa.clients.torrent.qbittorrent import QBittorrentAPI

import pytest

import ttl_cache


class CacheValue(object):
    """Simple object that supports weak references in cache tests."""


@pytest.fixture
def cache_clock(monkeypatch):
    """Control cache time without sleeping."""
    now = [0.0]
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    return now


def test_large_cache_does_not_scan_on_every_call(cache_clock):
    """Both new keys and cache hits avoid repeated full-cache sweeps."""
    class CountingCache(dict):
        scans = 0

        def items(self):
            self.scans += 1
            return super().items()

    @ttl_cache(21600.0)
    def cached(value):
        return value

    # Count actual cache traversals instead of asserting machine-dependent timings.
    cells = dict(zip(cached.__code__.co_freevars, cached.__closure__))
    entries = CountingCache()
    cells['_tmp'].cell_contents = entries

    for value in range(2700):
        assert cached(value) == value
    assert entries.scans <= 1

    for value in range(2700):
        assert cached(value) == value
    assert entries.scans <= 1

    # Permit one more sweep after a minute, not one per subsequent cache hit.
    cache_clock[0] = 60.0
    for value in range(2700):
        assert cached(value) == value
    assert entries.scans == 2


def test_periodic_sweep_evicts_expired_values_on_cache_hit(cache_clock):
    """Hitting a live key still releases unused expired values periodically."""
    @ttl_cache(10.0)
    def cached(value):
        return CacheValue()

    cache_clock[0] = 1.0
    first_ref = weakref.ref(cached('expired'))
    cache_clock[0] = 6.0
    live_value = cached('live')
    cache_clock[0] = 11.0
    assert cached('live') is live_value
    gc.collect()
    assert first_ref() is None


@pytest.mark.parametrize('ignore_error', [False, True])
def test_expired_key_refreshes_between_sweeps(cache_clock, ignore_error):
    """Per-key expiry and stale-on-error behavior do not wait for the next sweep."""
    calls = []

    @ttl_cache(10.0, ignore_error=ignore_error)
    def cached(value):
        calls.append(value)
        if value == 'target' and calls.count(value) > 1:
            raise RuntimeError('refresh failed')
        return CacheValue()

    cached('first')
    cache_clock[0] = 5.0
    value_ref = weakref.ref(cached('target'))
    cache_clock[0] = 10.0
    cached('trigger-sweep')
    cache_clock[0] = 16.0
    for _ in range(2):
        if ignore_error:
            assert cached('target') is value_ref()
        else:
            with pytest.raises(RuntimeError):
                cached('target')
    assert calls.count('target') == 3
    gc.collect()
    assert (value_ref() is not None) == ignore_error


@pytest.mark.parametrize('ttl', [0.0, -1.0])
def test_nonpositive_ttl_never_reuses_values(cache_clock, ttl):
    """Zero and negative TTLs refresh and evict even when time has not advanced."""
    calls = []

    @ttl_cache(ttl)
    def cached(value):
        calls.append(value)
        return CacheValue()

    first_ref = weakref.ref(cached('first'))
    cached('first')
    second_ref = weakref.ref(cached('second'))
    cached('third')
    assert calls == ['first', 'first', 'second', 'third']
    gc.collect()
    assert first_ref() is None
    assert second_ref() is None


def test_identical_calls_within_ttl_execute_once():
    calls = []

    @ttl_cache(60.0)
    def cached(value):
        calls.append(value)
        return value

    assert cached(1) == 1
    assert cached(1) == 1
    assert calls == [1]


def test_call_after_expiration_recalculates():
    calls = []

    @ttl_cache(0.05)
    def cached(value):
        calls.append(value)
        return value

    assert cached(1) == 1
    time.sleep(0.1)
    assert cached(1) == 1
    assert calls == [1, 1]


def test_expired_cached_values_are_evicted():
    @ttl_cache(0.05)
    def cached():
        return CacheValue()

    first_ref = weakref.ref(cached())
    time.sleep(0.1)
    cached()
    gc.collect()
    assert first_ref() is None


def test_instance_argument_can_be_garbage_collected_after_expiration():
    calls = [0]

    class CachedClient(object):
        @ttl_cache(0.05)
        def fetch(self):
            calls[0] += 1
            return CacheValue()

    client = CachedClient()
    client_ref = weakref.ref(client)
    client.fetch()
    del client
    gc.collect()
    assert client_ref() is not None

    time.sleep(0.1)
    CachedClient().fetch()
    gc.collect()
    assert client_ref() is None


def test_successive_instances_do_not_grow_cache_indefinitely():
    calls = []

    class CachedClient(object):
        @ttl_cache(0.05)
        def fetch(self):
            calls.append(id(self))
            return CacheValue()

    client_refs = []
    for _ in range(200):
        client = CachedClient()
        client_refs.append(weakref.ref(client))
        client.fetch()
        del client

    time.sleep(0.1)
    CachedClient().fetch()
    gc.collect()
    assert all(client_ref() is None for client_ref in client_refs)


def test_ignore_error_reuses_expired_value_after_repeated_failures():
    """An expired value remains available across repeated refresh failures."""
    attempts = [0]

    @ttl_cache(0.05, ignore_error=True)
    def cached():
        attempts[0] += 1
        if attempts[0] == 1:
            return 'fresh'
        raise RuntimeError('refresh failed')

    assert cached() == 'fresh'
    time.sleep(0.1)
    assert cached() == 'fresh'
    assert attempts[0] == 2
    assert cached() == 'fresh'
    assert attempts[0] == 3


def test_expired_entry_not_retained_without_ignore_error():
    attempts = [0]

    @ttl_cache(0.05, ignore_error=False)
    def cached():
        attempts[0] += 1
        if attempts[0] == 1:
            return CacheValue()
        raise RuntimeError('refresh failed')

    value_ref = weakref.ref(cached())
    time.sleep(0.1)
    with pytest.raises(RuntimeError):
        cached()
    assert attempts[0] == 2
    with pytest.raises(RuntimeError):
        cached()
    assert attempts[0] == 3
    gc.collect()
    assert value_ref() is None


def test_typed_true_keeps_distinct_types():
    calls = []

    @ttl_cache(60.0, typed=True)
    def cached(value):
        calls.append(type(value))
        return value

    assert cached(1) == 1
    assert cached(1.0) == 1.0
    assert calls == [int, float]


def _torrent(info_hash='abcd' * 10, **extra):
    return dict(hash=info_hash, name='large-response', state='downloading', progress=0.5,
                save_path='/downloads', content_path='/downloads/large-response', ratio=0.0, **extra)


def test_qbittorrent_get_torrents_fetches_fresh_by_arguments():
    calls = []

    class FakeResponse(object):
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class TestQBittorrentAPI(QBittorrentAPI):
        def __init__(self):
            self.name = 'qBittorrent'
            self.host = 'http://localhost'
            self.username = None
            self.password = None
            self.url = self.host
            self.session = SimpleNamespace(cookies=None, request=self._session_request)
            self.verify = False
            self.api = (2, 14, 0)
            self.auth = True
            self.response = None

        def _session_request(self, method, url, params=None, **kwargs):
            calls.append(dict(params or {}))
            return FakeResponse([_torrent()])

    client = TestQBittorrentAPI()

    assert client._get_torrents() == [_torrent()]
    assert client._get_torrents(filter='downloading') == [_torrent()]
    assert client._get_torrents(category='tv') == [_torrent()]
    assert client._get_torrents(sort='added_on') == [_torrent()]
    assert calls == [
        {},
        {'filter': 'downloading'},
        {'category': 'tv'},
        {'sort': 'added_on'},
    ]

    assert client._get_torrents() == [_torrent()]
    assert len(calls) == 5 and calls[-1] == {}


def test_qbittorrent_temporary_instances_release_memory():
    client_refs = []
    response_refs = []

    class FakeResponse(object):
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class TestQBittorrentAPI(QBittorrentAPI):
        def __init__(self, host):
            self.name = 'qBittorrent'
            self.host = host
            self.username = None
            self.password = None
            self.url = self.host
            self.session = SimpleNamespace(cookies=None, request=self._session_request)
            self.verify = False
            self.api = (2, 14, 0)
            self.auth = True
            self.response = None

        def _session_request(self, method, url, params=None, **kwargs):
            sentinel = CacheValue()
            payload = [_torrent(format(i, '064x'), sentinel=sentinel) for i in range(500)]
            return FakeResponse(payload)

    for index in range(300):
        client = TestQBittorrentAPI(host='http://localhost-{0}'.format(index))
        client_refs.append(weakref.ref(client))
        response = client._get_torrents()
        response_refs.append(weakref.ref(response[0]['sentinel']))
        del client
        del response

    gc.collect()

    assert all(client_ref() is None for client_ref in client_refs)
    assert all(response_ref() is None for response_ref in response_refs)
