# coding=utf-8
"""Regression tests for series release search/diagnosis behavior.

Covers SEARCH-02 (read-only cache/status reads vs explicit search admission),
SEARCH-03 (explicit episode status classification) and POLICY-02 (diagnosis
matching BlackAndWhiteList enforcement, including quality checks).
"""
from __future__ import unicode_literals

import json
import sqlite3
from types import SimpleNamespace

from medusa import app
from medusa.black_and_white_list import BlackAndWhiteList
from medusa.common import (
    ARCHIVED,
    DOWNLOADED,
    FAILED,
    IGNORED,
    INVALID,
    Quality,
    SKIPPED,
    SNATCHED,
    SNATCHED_BEST,
    SNATCHED_PROPER,
    SUBTITLED,
    UNAIRED,
    UNSET,
    WANTED,
)
from medusa.helper.exceptions import EpisodeNotFoundException, MultipleEpisodesInDatabaseException
from medusa.indexers.exceptions import IndexerError
from medusa.search import manual
from medusa.tv.series import Series

import pytest


class _CacheDB(object):
    """Minimal DBConnection stand-in backed by an in-memory SQLite database."""

    def __init__(self, connection):
        self.connection = connection

    def select(self, query, args=None):
        cursor = self.connection.cursor()
        if args is None:
            cursor.execute(query)
        else:
            cursor.execute(query, args)
        return [dict(row) for row in cursor.fetchall()]


class _Provider(object):
    name = 'Test Provider'
    provider_type = 'torrent'
    minseed = -1
    minleech = -1

    def get_id(self):
        return 'test_provider'

    def image_name(self):
        return 'missing.png'


class _CacheFixture(object):
    def __init__(self):
        self.connection = sqlite3.connect(':memory:', check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(
            'CREATE TABLE test_provider ('
            'name TEXT, season INTEGER, episodes TEXT, indexer INTEGER, indexerid INTEGER, '
            'url TEXT, proper_tags TEXT, quality INTEGER, release_group TEXT, version INTEGER, '
            'seeders INTEGER, leechers INTEGER, size INTEGER, time INTEGER, pubdate TEXT, '
            'date_added INTEGER)'
        )

    def add(self, release_group='Foo', quality=Quality.FULLHDWEBDL, season=1, episode=1,
            indexer=1, indexerid=123, name='Release'):
        self.connection.execute(
            'INSERT INTO test_provider (name, season, episodes, indexer, indexerid, url, '
            'proper_tags, quality, release_group, version, seeders, leechers, size, time, '
            'pubdate, date_added) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (name, season, '|{0}|'.format(episode), indexer, indexerid,
             'https://example.invalid/release', '', quality, release_group, 1, 1, 0, 100,
             100, '', 0)
        )
        self.connection.commit()

    def close(self):
        self.connection.close()


class _ShowWords(object):
    preferred_words = []
    undesired_words = []
    ignored_words = []
    required_words = []


class _Episode(object):
    def __init__(self, series, season=1, episode=1, status=WANTED, quality=Quality.FULLHDWEBDL):
        self.series = series
        self.season = season
        self.episode = episode
        self.status = status
        self.quality = quality

    def pretty_name(self):
        return 'Test Show S{0:02d}E{1:02d}'.format(self.season, self.episode)

    def to_json(self, **kwargs):
        return {'season': self.season, 'episode': self.episode}


class _FakeSeries(object):
    def __init__(self, status=WANTED, quality=Quality.FULLHDWEBDL,
                 series_quality=Quality.FULLHDWEBDL, whitelist=None, blacklist=None):
        self.name = 'Test Show'
        self.is_anime = True
        self.indexer = 1
        self.series_id = 123
        self.indexerid = 123
        self.identifier = 'tvdb123'
        self.quality = series_quality
        self.whitelist = list(whitelist or [])
        self.blacklist = list(blacklist or [])
        self.anime_release_group_fallback_groups = []
        self.anime_release_group_fallback_days = 0
        self.anime_release_group_last_switch = None
        self.episode = _Episode(self, status=status, quality=quality)

    @property
    def current_qualities(self):
        return Quality.split_quality(self.quality)

    def get_episode(self, season, episode):
        if season == 1 and episode == 1:
            return self.episode
        return None

    def show_words(self):
        return _ShowWords()

    def to_json(self, **kwargs):
        return {'id': {'tvdb': self.series_id}}


class _FakeQueueItem(object):
    _counter = 0

    def __init__(self, show, segment, manual_search_type='episode'):
        type(self)._counter += 1
        self.identifier = 'item-{0}'.format(type(self)._counter)
        self.show = show
        self.segment = segment if isinstance(segment, list) else [segment]
        self.manual_search_type = manual_search_type
        self.success = None
        self.started = False
        self.running = False

    def is_alive(self):
        return self.running

    def finish_item(self, success=False):
        self.running = False
        self.started = True
        self.success = success


class _FakeSearchAction(object):
    def __init__(self):
        self.queue = []
        self.current_item = None
        self.added = []

    def add_item(self, item):
        self.added.append(item)
        self.queue.append(item)
        return item

    def get_all_ep_from_queue(self, series_obj):
        return [item for item in self.queue
                if getattr(item.show, 'series_id', None) == getattr(series_obj, 'series_id', None)
                and getattr(item.show, 'indexer', None) == getattr(series_obj, 'indexer', None)]

    def is_forced_search_in_progress(self):
        return self.current_item is not None


class _FakeTime(object):
    def __init__(self):
        self.current = 1000.0
        self.sleeps = []

    def time(self):
        return self.current

    def sleep(self, seconds):
        self.sleeps.append(seconds)


@pytest.fixture
def cache_env(monkeypatch):
    cache = _CacheFixture()
    provider = _Provider()
    fake_time = _FakeTime()
    monkeypatch.setattr(manual, 'enabled_providers', lambda search_type: [provider])
    monkeypatch.setattr(manual, 'db', SimpleNamespace(DBConnection=lambda filename=None: _CacheDB(cache.connection)))
    monkeypatch.setattr(manual, 'time', fake_time)
    yield cache, fake_time
    cache.close()


@pytest.fixture
def queue_env(monkeypatch):
    action = _FakeSearchAction()
    scheduler = SimpleNamespace(action=action)
    monkeypatch.setattr(app, 'CPU_PRESET', 'LOW')
    monkeypatch.setattr(app, 'forced_search_queue_scheduler', scheduler)
    monkeypatch.setattr(manual, 'ManualSearchQueueItem', _FakeQueueItem, raising=False)
    monkeypatch.setattr('medusa.search.queue.ManualSearchQueueItem', _FakeQueueItem)
    monkeypatch.setattr(manual, 'SEARCH_HISTORY', [], raising=False)
    monkeypatch.setattr(manual, '_search_state', {}, raising=False)
    return action


@pytest.fixture
def fake_series(monkeypatch):
    def create(**kwargs):
        series = _FakeSeries(**kwargs)
        monkeypatch.setattr(Series, 'find_by_identifier', classmethod(lambda cls, identifier: series))
        return series

    return create


async def _post(http_client, create_url, auth_headers, path, body):
    response = await http_client.fetch(
        create_url(path), method='POST', body=json.dumps(body),
        headers={'Content-Type': 'application/json'}, raise_error=False, **auth_headers
    )
    return response, json.loads(response.body)


# ---------------------------------------------------------------------------
# SEARCH-02: warm cache returns results without scheduling; polls do not re-enqueue
# ---------------------------------------------------------------------------

@pytest.mark.gen_test
async def test_release_search_warm_cache_returns_cached_without_scheduling(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    cache.add(release_group='Foo')
    fake_series(whitelist=['Foo'])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/search',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 200
    assert data['searchTriggered'] is False
    assert [(g['releaseGroup'], g['count']) for g in data['results']] == [('Foo', 1)]
    assert queue_env.added == []
    assert fake_time.sleeps == []


@pytest.mark.gen_test
async def test_release_search_cold_cache_admits_once_and_honors_completed_empty(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    fake_series(whitelist=['Foo'])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/search',
        {'season': 1, 'episode': 1}
    )
    assert response.code == 200
    assert data['searchTriggered'] is True
    assert len(queue_env.added) == 1

    # A repeated cold search while queued does not admit another item.
    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/search',
        {'season': 1, 'episode': 1}
    )
    assert data['searchTriggered'] is False
    assert data['searchState'] == 'queued'
    assert len(queue_env.added) == 1

    # After a completed-empty search, the endpoint stays terminal within the freshness window.
    item = queue_env.added[0]
    queue_env.queue.remove(item)
    item.finish_item(success=False)
    manual.SEARCH_HISTORY.append(item)
    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/search',
        {'season': 1, 'episode': 1}
    )
    assert data['searchTriggered'] is False
    assert data['searchState'] == 'completed_empty'
    assert data['results'] == []
    assert len(queue_env.added) == 1


def test_provider_cache_false_is_pure_read_on_cold_cache(cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    series = fake_series()

    result = manual.get_provider_cache_results(
        series, show_all_results=False, perform_search=False,
        season=1, episode=1, manual_search_type='episode'
    )

    assert result['found_items'] == []
    assert queue_env.added == []
    assert fake_time.sleeps == []


def test_provider_cache_perform_search_does_not_bypass_warm_cache(cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    cache.add(release_group='Foo')
    series = fake_series()

    result = manual.get_provider_cache_results(
        series, show_all_results=False, perform_search=True,
        season=1, episode=1, manual_search_type='episode'
    )

    assert [item['release_group'] for item in result['found_items']] == ['Foo']
    assert queue_env.added == []
    assert fake_time.sleeps == []


@pytest.mark.gen_test
async def test_diagnose_cold_cache_admits_once_and_reports_terminal_empty(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    fake_series(whitelist=['Foo'])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 200
    assert data['diagnosis']['code'] == 'search_in_progress'
    assert data['searchTriggered'] is True
    assert data['availableGroups'] == []
    assert len(queue_env.added) == 1
    assert fake_time.sleeps == []

    item = queue_env.added[0]

    # Polling while queued must not add another search.
    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )
    assert data['diagnosis']['code'] == 'search_in_progress'
    assert len(queue_env.added) == 1

    # Polling while running must not add another search either.
    queue_env.queue.remove(item)
    queue_env.current_item = item
    item.started = True
    item.running = True
    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )
    assert data['diagnosis']['code'] == 'search_in_progress'
    assert len(queue_env.added) == 1

    # Completed search with an empty cache is terminal until the freshness window expires.
    queue_env.current_item = None
    item.finish_item(success=False)
    manual.SEARCH_HISTORY.append(item)

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )
    assert response.code == 200
    assert data['diagnosis']['code'] == 'no_releases_found'
    assert data['searchTriggered'] is False
    assert data['availableGroups'] == []
    assert data['episode']['searchAppropriate'] is True
    assert len(queue_env.added) == 1

    # Repeated status read immediately after the completed-empty search still does no work.
    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )
    assert data['diagnosis']['code'] == 'no_releases_found'
    assert data['searchTriggered'] is False
    assert len(queue_env.added) == 1

    # After the freshness window a new explicit diagnosis may start one fresh search.
    fake_time.current += getattr(manual, 'COMPLETED_EMPTY_TTL', 60) + 1
    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )
    assert data['diagnosis']['code'] == 'search_in_progress'
    assert data['searchTriggered'] is True
    assert len(queue_env.added) == 2


# ---------------------------------------------------------------------------
# SEARCH-03: explicit episode states, never numeric >= DOWNLOADED
# ---------------------------------------------------------------------------

STATUS_CASES = [
    (DOWNLOADED, 'downloaded', 'file_present', True, False, False, False, False, False, 'already_downloaded'),
    (SUBTITLED, 'subtitled', 'file_present', True, False, False, False, False, False, 'already_downloaded'),
    (ARCHIVED, 'archived', 'archived', False, False, False, False, False, False, 'episode_archived'),
    (SNATCHED, 'snatched', 'snatched', False, False, True, False, False, False, 'episode_snatched'),
    (SNATCHED_PROPER, 'snatched_proper', 'snatched', False, False, True, False, False, False, 'episode_snatched'),
    (SNATCHED_BEST, 'snatched_best', 'snatched', False, False, True, False, False, False, 'episode_snatched'),
    (WANTED, 'wanted', 'missing', False, True, False, False, False, True, None),
    (UNSET, 'unset', 'missing', False, True, False, False, False, True, None),
    (INVALID, 'invalid', 'missing', False, True, False, False, False, True, None),
    (UNAIRED, 'unaired', 'missing', False, True, False, False, False, False, 'episode_unaired'),
    (SKIPPED, 'skipped', 'excluded', False, False, False, True, False, False, 'episode_skipped'),
    (IGNORED, 'ignored', 'excluded', False, False, False, True, False, False, 'episode_ignored'),
    (FAILED, 'failed', 'failed', False, False, False, False, True, True, None),
]


@pytest.mark.gen_test
@pytest.mark.parametrize(
    'status, state, category, downloaded, missing, snatched, excluded, failed, appropriate, diagnosis_code',
    STATUS_CASES
)
async def test_diagnose_classifies_every_episode_status(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series,
        status, state, category, downloaded, missing, snatched, excluded, failed,
        appropriate, diagnosis_code):
    cache, fake_time = cache_env
    fake_series(status=status, whitelist=['Foo'])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 200
    episode = data['episode']
    assert episode['downloaded'] is downloaded
    assert episode['state'] == state
    assert episode['stateCategory'] == category
    assert episode['filePresent'] is (category == 'file_present')
    assert episode['missing'] is missing
    assert episode['snatched'] is snatched
    assert episode['excluded'] is excluded
    assert episode['failed'] is failed
    assert episode['searchAppropriate'] is appropriate

    if appropriate:
        assert data['diagnosis']['code'] == 'search_in_progress'
        assert data['searchTriggered'] is True
        assert len(queue_env.added) == 1
    else:
        assert data['diagnosis']['code'] == diagnosis_code
        assert data['searchTriggered'] is False
        assert data['availableGroups'] == []
        assert queue_env.added == []
    assert fake_time.sleeps == []


@pytest.mark.gen_test
async def test_release_search_does_not_treat_failed_or_skipped_as_downloaded(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    fake_series(status=SKIPPED, whitelist=['Foo'])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/search',
        {'season': 1, 'episode': 1}
    )
    assert response.code == 200
    assert data['episode']['downloaded'] is False
    assert data['episode']['searchAppropriate'] is False
    assert data['searchTriggered'] is False
    assert queue_env.added == []

    # FAILED is searchable and must not short-circuit as already downloaded.
    fake_series(status=FAILED, whitelist=['Foo'])
    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/search',
        {'season': 1, 'episode': 1}
    )
    assert response.code == 200
    assert data['episode']['downloaded'] is False
    assert data['episode']['searchAppropriate'] is True
    assert data['searchTriggered'] is True
    assert len(queue_env.added) == 1
    assert fake_time.sleeps == []


# ---------------------------------------------------------------------------
# POLICY-02: diagnosis parity with BlackAndWhiteList
# ---------------------------------------------------------------------------

def test_shared_evaluator_matches_black_and_white_list_case_insensitively():
    from medusa.black_and_white_list import check_release_group

    bwl = BlackAndWhiteList.__new__(BlackAndWhiteList)
    bwl.whitelist = ['Foo']
    bwl.blacklist = ['Foo', 'Bar']
    result = SimpleNamespace(release_group='foo')

    assert bwl.is_valid(result) is False
    assert check_release_group('foo', bwl.whitelist, bwl.blacklist)['allowed'] is False
    assert check_release_group('foo', bwl.whitelist, bwl.blacklist)['reasons'] == ['blacklisted']
    assert check_release_group('None', bwl.whitelist, bwl.blacklist)['reasons'] == ['missing_release_group']
    assert check_release_group(None, bwl.whitelist, bwl.blacklist)['reasons'] == ['missing_release_group']


@pytest.mark.gen_test
async def test_diagnose_reports_whitelist_blacklist_overlap(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    cache.add(release_group='Foo')
    cache.add(release_group='Bar')
    fake_series(whitelist=['Foo'], blacklist=['Foo'])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 200
    assert data['diagnosis']['code'] == 'whitelist_blacklist_overlap'
    assert data['diagnosis']['recommendation']['action'] == 'remove_from_blacklist'
    groups = {g['releaseGroup']: g for g in data['availableGroups']}
    assert groups['Foo']['allowed'] is False
    assert groups['Foo']['groupAllowed'] is False
    assert groups['Foo']['qualityAllowed'] is True
    assert 'blacklisted' in groups['Foo']['rejectionReasons']
    assert groups['Bar']['allowed'] is False
    assert groups['Bar']['rejectionReasons'] == ['not_whitelisted']


@pytest.mark.gen_test
async def test_diagnose_matches_groups_case_insensitively(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    cache.add(release_group='foo')
    cache.add(release_group='badgroup')
    fake_series(whitelist=['Foo'], blacklist=['BadGroup'])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 200
    assert data['diagnosis']['code'] == 'config_ok'
    groups = {g['releaseGroup']: g for g in data['availableGroups']}
    assert groups['foo']['allowed'] is True
    assert groups['badgroup']['allowed'] is False
    assert groups['badgroup']['rejectionReasons'] == ['not_whitelisted', 'blacklisted']


@pytest.mark.gen_test
async def test_diagnose_excludes_missing_group_placeholder_from_suggestions(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    cache.add(release_group=None)
    cache.add(release_group='None')
    cache.add(release_group='Bar')
    fake_series(whitelist=['Foo'])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 200
    assert data['diagnosis']['code'] == 'whitelist_group_not_found'
    assert data['diagnosis']['recommendation']['targetGroups'] == ['Bar']
    groups = {g['releaseGroup']: g for g in data['availableGroups']}
    assert groups['None']['knownReleaseGroup'] is False
    assert groups['None']['allowed'] is False
    assert groups['None']['rejectionReasons'] == ['missing_release_group']
    assert groups['None']['count'] == 2


@pytest.mark.gen_test
async def test_diagnose_missing_group_only_has_explicit_diagnosis(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    cache.add(release_group='None')
    fake_series(whitelist=[], blacklist=[])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 200
    assert data['diagnosis']['code'] == 'missing_release_group'
    assert data['diagnosis']['recommendation'] is None
    assert data['availableGroups'][0]['releaseGroup'] == 'None'
    assert data['availableGroups'][0]['knownReleaseGroup'] is False


@pytest.mark.gen_test
async def test_diagnose_distinguishes_quality_and_group_mismatches(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, fake_time = cache_env
    cache.add(release_group='Foo', quality=Quality.HDTV)
    fake_series(whitelist=['Foo'], series_quality=Quality.FULLHDWEBDL)

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 200
    assert data['diagnosis']['code'] == 'quality_not_allowed'
    group = data['availableGroups'][0]
    assert group['releaseGroup'] == 'Foo'
    assert group['groupAllowed'] is True
    assert group['qualityAllowed'] is False
    assert group['allowed'] is False
    assert group['rejectionReasons'] == ['quality_not_allowed']

    # A group mismatch with valid quality is diagnosed separately.
    cache.connection.execute('DELETE FROM test_provider')
    cache.connection.commit()
    cache.add(release_group='Bar', quality=Quality.FULLHDWEBDL)
    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 200
    assert data['diagnosis']['code'] == 'whitelist_group_not_found'
    assert data['diagnosis']['recommendation']['targetGroups'] == ['Bar']
    group = data['availableGroups'][0]
    assert group['releaseGroup'] == 'Bar'
    assert group['groupAllowed'] is False
    assert group['qualityAllowed'] is True
    assert group['allowed'] is False
    assert group['rejectionReasons'] == ['not_whitelisted']


# ---------------------------------------------------------------------------
# Review fixes: locking, completion timestamp, history filtering, race fallback
# ---------------------------------------------------------------------------

def test_start_manual_search_concurrent_admission_and_rejected_duplicate(
        monkeypatch, cache_env, fake_series):
    import threading
    from medusa.search.queue import ForcedSearchQueue, ManualSearchQueueItem

    series = fake_series(whitelist=['Foo'])
    ep = series.episode
    import time as real_time
    real_queue = ForcedSearchQueue()
    orig_add_item = real_queue.add_item

    def slow_add_item(item):
        real_time.sleep(0.02)
        return orig_add_item(item)

    monkeypatch.setattr(real_queue, 'add_item', slow_add_item)
    scheduler = SimpleNamespace(action=real_queue)
    monkeypatch.setattr(app, 'forced_search_queue_scheduler', scheduler)
    monkeypatch.setattr(manual, 'SEARCH_HISTORY', [], raising=False)
    monkeypatch.setattr(manual, '_search_state', {}, raising=False)

    barrier = threading.Barrier(4)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait(timeout=5)
        res = manual.start_manual_search(series, ep, 'episode')
        with lock:
            results.append(res)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    admitted = [r for r in results if r is not None]
    assert len(admitted) == 1
    assert len(real_queue.queue) == 1
    assert real_queue.queue[0] is admitted[0]

    # If an item is already in ForcedSearchQueue (added externally without _search_state),
    # ForcedSearchQueue.add_item skips duplicate segments: start_manual_search must not
    # return an unqueued item or overwrite _search_state with a phantom identifier.
    external = ManualSearchQueueItem(series, [ep], 'episode')
    external_queue = ForcedSearchQueue()
    external_queue.add_item(external)
    monkeypatch.setattr(app, 'forced_search_queue_scheduler', SimpleNamespace(action=external_queue))
    monkeypatch.setattr(manual, '_search_state', {}, raising=False)
    # Force inspect_search_state to think idle once via empty getter while real queue still rejects
    orig_get_all = external_queue.get_all_ep_from_queue
    monkeypatch.setattr(external_queue, 'get_all_ep_from_queue', lambda s: [])
    monkeypatch.setattr(manual, 'inspect_search_state',
                        lambda *a, **kw: {'state': 'idle', 'fresh': False})
    try:
        skipped = manual.start_manual_search(series, ep, 'episode')
        assert skipped is None
        assert len(external_queue.queue) == 1
        assert manual._search_state == {}
    finally:
        monkeypatch.setattr(external_queue, 'get_all_ep_from_queue', orig_get_all)


def test_delayed_inspection_uses_actual_completion_timestamp(monkeypatch, cache_env, fake_series):
    from medusa.search.queue import ManualSearchQueueItem

    _, fake_time = cache_env
    series = fake_series(whitelist=['Foo'])
    ep = series.episode
    monkeypatch.setattr(app, 'forced_search_queue_scheduler', SimpleNamespace(action=_FakeSearchAction()))
    monkeypatch.setattr(manual, 'SEARCH_HISTORY', [], raising=False)
    monkeypatch.setattr(manual, '_search_state', {}, raising=False)

    # Real ManualSearchQueueItem.run stamps completed_at before appending to SEARCH_HISTORY.
    real_item = ManualSearchQueueItem(series, [ep], 'episode')
    monkeypatch.setattr('medusa.search.queue.search_providers', lambda *a, **kw: [])
    monkeypatch.setattr('medusa.search.queue.ui.notifications.message', lambda *a, **kw: None)
    monkeypatch.setattr('medusa.search.queue.ws.Message', lambda *a, **kw: SimpleNamespace(push=lambda: None))
    monkeypatch.setattr('medusa.search.queue.SEARCH_HISTORY', manual.SEARCH_HISTORY)
    real_item.run()
    assert getattr(real_item, 'completed_at', None) is not None
    assert manual.SEARCH_HISTORY[-1] is real_item

    # Simulate an old finished ManualSearchQueueItem inspected hours later.
    stale_time = fake_time.current - (manual.COMPLETED_EMPTY_TTL + 120)
    real_item.completed_at = stale_time
    manual._search_state.clear()

    state = manual.inspect_search_state(series, 1, 1, now=fake_time.current)
    assert state['state'] == 'completed'
    assert state['completed_at'] == stale_time
    assert state['fresh'] is False


def test_non_manual_search_history_item_does_not_suppress_manual_search(
        cache_env, queue_env, fake_series):
    from medusa.search.queue import BacklogQueueItem

    _, fake_time = cache_env
    series = fake_series(whitelist=['Foo'])
    ep = series.episode

    backlog_item = BacklogQueueItem(series, [ep])
    backlog_item.success = False
    backlog_item.completed_at = fake_time.current - 5
    manual.SEARCH_HISTORY.append(backlog_item)

    state = manual.inspect_search_state(series, 1, 1, now=fake_time.current)
    assert state['state'] == 'idle'
    assert state['fresh'] is False

    admitted = manual.start_manual_search(series, ep, 'episode')
    assert admitted is not None
    assert len(queue_env.added) == 1


@pytest.mark.gen_test
async def test_diagnose_and_search_race_to_completed_empty_return_coherent_payload(
        http_client, create_url, auth_headers, monkeypatch, cache_env, queue_env, fake_series):
    fake_series(whitelist=['Foo'])

    # Simulate another thread finishing empty between inspect_search_state and start_manual_search.
    calls = {'count': 0}

    def fake_inspect(*args, **kwargs):
        calls['count'] += 1
        if calls['count'] == 1:
            return {'state': 'idle', 'fresh': False}
        return {'state': 'completed_empty', 'completed_at': 995.0, 'fresh': True}

    monkeypatch.setattr(manual, 'inspect_search_state', fake_inspect)
    monkeypatch.setattr(manual, 'start_manual_search', lambda *a, **kw: None)

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )
    assert response.code == 200
    assert data['diagnosis']['code'] == 'no_releases_found'
    assert data['searchTriggered'] is False
    assert data['searchState'] == 'completed_empty'

    calls['count'] = 0
    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/search',
        {'season': 1, 'episode': 1}
    )
    assert response.code == 200
    assert data['searchTriggered'] is False
    assert data['searchState'] == 'completed_empty'


@pytest.mark.gen_test
async def test_diagnose_matches_whitelist_and_counts_with_surrounding_whitespace(
        http_client, create_url, auth_headers, cache_env, queue_env, fake_series):
    cache, _ = cache_env
    cache.add(release_group='Foo')
    fake_series(whitelist=['  Foo  '])

    response, data = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/diagnose',
        {'season': 1, 'episode': 1}
    )
    assert response.code == 200
    assert data['diagnosis']['code'] == 'config_ok'
    assert '1 releases available' in data['diagnosis']['summary']


@pytest.mark.gen_test
@pytest.mark.parametrize('path', ['/series/tvdb123/release/search', '/series/tvdb123/release/diagnose'])
@pytest.mark.parametrize('value', [0.5, 1.9, '1.9', '1.0', '-0.5', True, None, {}, [], '+1', ' 1 ', '-0'])
async def test_release_rejects_fractional_and_non_integer_selectors(
        http_client, create_url, auth_headers, queue_env, fake_series, path, value):
    fake_series()
    response, _ = await _post(
        http_client, create_url, auth_headers, path, {'season': 1, 'episode': value}
    )

    assert response.code == 400
    assert queue_env.added == []


@pytest.mark.gen_test
async def test_release_accepts_integer_zero_and_numeric_strings(
        http_client, create_url, auth_headers, queue_env, fake_series, monkeypatch):
    from unittest.mock import Mock

    series = fake_series()
    lookup = Mock(return_value=None)
    monkeypatch.setattr(series, 'get_episode', lookup)

    response, _ = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/search',
        {'season': '0', 'episode': '0'}
    )

    assert response.code == 404
    lookup.assert_called_once_with(0, 0)
    assert queue_env.added == []


@pytest.mark.gen_test
@pytest.mark.parametrize('path', ['/series/tvdb123/release/search', '/series/tvdb123/release/diagnose'])
async def test_release_missing_and_ambiguous_rows_are_not_server_errors(
        http_client, create_url, auth_headers, queue_env, fake_series, monkeypatch, path):
    series = fake_series()

    def missing(season, episode):
        raise EpisodeNotFoundException('missing')

    monkeypatch.setattr(series, 'get_episode', missing)
    response, _ = await _post(
        http_client, create_url, auth_headers, path, {'season': 1, 'episode': 2}
    )
    assert response.code == 404

    def ambiguous(season, episode):
        raise MultipleEpisodesInDatabaseException('duplicate')

    monkeypatch.setattr(series, 'get_episode', ambiguous)
    response, _ = await _post(
        http_client, create_url, auth_headers, path, {'season': 1, 'episode': 2}
    )
    assert response.code == 409
    assert queue_env.added == []


@pytest.mark.gen_test
async def test_release_does_not_misclassify_upstream_lookup_failure(
        http_client, create_url, auth_headers, queue_env, fake_series, monkeypatch):
    series = fake_series()

    def upstream_error(season, episode):
        raise IndexerError('upstream unavailable')

    monkeypatch.setattr(series, 'get_episode', upstream_error)
    response, _ = await _post(
        http_client, create_url, auth_headers, '/series/tvdb123/release/search',
        {'season': 1, 'episode': 1}
    )

    assert response.code == 500
    assert queue_env.added == []
