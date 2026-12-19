# coding=utf-8
"""Regression tests for cycle-scoped qBittorrent snapshots in DownloadHandler.

A download-handler cycle shares exactly one full torrents/info snapshot for
non-authoritative reads. Every postprocess enqueue, history retirement and
seed mutation is preceded by a hash-scoped fresh confirmation of that single
hash. Absence, malformed rows, untrusted filtered responses or configuration
drift never authorise a destructive decision, and one confirmation never
authorises a different row.
"""
from __future__ import unicode_literals

from types import SimpleNamespace

from medusa import providers
from medusa.clients.torrent.qbittorrent import QBittorrentAPI
from medusa.helper.exceptions import DownloadClientConnectionException
from medusa.schedulers import download_handler as module

from mock import Mock

import pytest

from requests_mock.response import create_response

HOST = 'http://localhost/'
LOGIN_URL = HOST + 'api/v2/auth/login'
VERSION_URL = HOST + 'api/v2/app/webapiVersion'
INFO_URL = HOST + 'api/v2/torrents/info'
V1_INFO_URL = HOST + 'json/torrents'
CONTENTS_URL = HOST + 'api/v2/torrents/contents'
ADD_URL = HOST + 'api/v2/torrents/add'
DELETE_URL = HOST + 'api/v2/torrents/delete'
HASH = 'a' * 40

DOWNLOADING = module.ClientStatusEnum.DOWNLOADING.value
COMPLETED_POSTPROCESSED = (
    module.ClientStatusEnum.COMPLETED.value | module.ClientStatusEnum.POSTPROCESSED.value)
SEEDACTION = module.ClientStatusEnum.SEEDACTION.value
REMOVED = module.ClientStatusEnum.REMOVED.value


def _hash(index):
    return '{0:040x}'.format(index)


def torrent(**overrides):
    record = {
        'hash': HASH,
        'state': 'uploading',
        'ratio': 1.0,
        'progress': 1.0,
        'downloaded': 100,
        'size': 100,
        'save_path': '/downloads',
        'content_path': '/downloads/Show.S01E01',
    }
    record.update(overrides)
    return record


def downloading_torrent(info_hash):
    return torrent(hash=info_hash, state='downloading', ratio=0, progress=0.5)


def seed_torrent(info_hash, ratio=3.0):
    return torrent(hash=info_hash, state='uploading', ratio=ratio, progress=1.0)


@pytest.fixture
def qbit(requests_mock):
    requests_mock.post(LOGIN_URL, text='Ok.', status_code=200)
    requests_mock.get(VERSION_URL, text='2.15.1')
    return QBittorrentAPI(host=HOST)


@pytest.fixture
def handler_env(tmp_path, monkeypatch):
    """Real DownloadHandler with a disposable SQLite history table."""
    monkeypatch.setattr(module.db, 'db_cons', {})
    monkeypatch.setattr(module.db, 'db_locks', {})
    monkeypatch.setattr(module.app, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(module.db.DBConnection, 'path', property(lambda self: str(tmp_path / 'history.db')))
    monkeypatch.setattr(module.ws, 'Message', Mock())
    for key, value in {
        'USE_TORRENTS': True, 'TORRENT_METHOD': 'qbittorrent', 'USE_NZBS': False,
        'TORRENT_SEED_ACTION': 'remove', 'TORRENT_SEED_RATIO': 2,
        'TORRENT_PATH': '', 'TORRENT_LABEL': '', 'TORRENT_LABEL_ANIME': '',
        'PROCESS_METHOD': 'copy', 'USE_SPECIFIC_PROCESS_METHOD': False,
        'USE_FAILED_DOWNLOADS': True, 'DELETE_FAILED': False,
        'POSTPONE_IF_SYNC_FILES': False, 'POSTPONE_IF_NO_SUBS': False,
        'TV_DOWNLOAD_DIR': '', 'showList': [],
    }.items():
        monkeypatch.setattr(module.app, key, value)
    queue = Mock()
    monkeypatch.setattr(module.app, 'post_processor_queue_scheduler', SimpleNamespace(action=queue))
    worker = module.DownloadHandler()
    worker.main_db_con.action(
        'CREATE TABLE history (info_hash TEXT, provider_type TEXT, client_status INTEGER, '
        'part_of_batch INTEGER, resource TEXT, provider TEXT, indexer_id INTEGER, showid INTEGER, '
        'season INTEGER, episode INTEGER)'
    )
    yield SimpleNamespace(worker=worker, queue=queue, db=worker.main_db_con)
    worker.main_db_con.connection.close()


def insert_history(connection, info_hash, status=DOWNLOADING, resource='Show.S01E01', provider_type='torrent'):
    connection.action(
        'INSERT INTO history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        [info_hash, provider_type, status, 0, resource, 'Test Provider', 1, 42, 1, 2],
    )


def history_statuses(connection):
    return {row['info_hash']: row['client_status'] for row in connection.select('SELECT * FROM history')}


class QbitServer:
    """Programmable torrents/info responder: full snapshots vs hash-scoped queries."""

    def __init__(self, full=None, targeted=None):
        self.fulls = list(full) if full else [{'json': []}]
        self.targeted = dict(targeted or {})
        self.full_count = 0
        self.targeted_queries = []
        self.enabled = True

    def respond(self, request):
        if not self.enabled or request.url.split('?')[0] not in (INFO_URL, V1_INFO_URL):
            return None
        hashes = request.qs.get('hashes', [None])[0]
        if hashes is not None:
            self.targeted_queries.append(hashes)
            entry = self.targeted.get(hashes, {'json': []})
        else:
            entry = self.fulls[min(self.full_count, len(self.fulls) - 1)]
            self.full_count += 1
        entry = entry(request) if callable(entry) else entry
        return create_response(request, **entry)

    def register(self, requests_mock):
        requests_mock.add_matcher(self.respond)
        return self


def full_info_requests(requests_mock):
    return [
        request for request in requests_mock.request_history
        if request.method == 'GET' and request.url.split('?')[0] == INFO_URL
        and 'hashes' not in (request.qs or {})
    ]


class CountingList(list):
    def __init__(self, values, counter):
        super(CountingList, self).__init__(values)
        self.counter = counter

    def __iter__(self):
        """Record how many snapshot entries were walked."""
        self.counter[0] += len(self)
        return super(CountingList, self).__iter__()


@pytest.fixture
def as_torrent_client(monkeypatch, qbit):
    monkeypatch.setattr(module.torrent, 'get_client_class', lambda method: (lambda: qbit))
    monkeypatch.setattr(providers, 'get_provider_class', Mock(return_value=SimpleNamespace(ratio=2)))
    return qbit


# ---------------------------------------------------------------------------
# cycle cost: one full snapshot, hash-scoped targeted reads, no rebuilds
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('row_count,torrent_count', [(1, 1), (6, 1), (1, 6), (6, 6)])
def test_run_shares_one_full_snapshot_across_rows_and_torrents(
        requests_mock, qbit, handler_env, as_torrent_client, row_count, torrent_count):
    """One complete snapshot is shared by every phase of a cycle, with no targeted reads."""
    records = []
    for index in range(row_count):
        info_hash = _hash(index + 1)
        insert_history(handler_env.db, info_hash)
        records.append(downloading_torrent(info_hash))
    for index in range(torrent_count):
        records.append(downloading_torrent(_hash(index + 101)))
    server = QbitServer(full=[{'json': records}]).register(requests_mock)

    handler_env.worker.run()

    assert server.full_count == 1
    assert server.targeted_queries == []
    assert len(full_info_requests(requests_mock)) == 1


@pytest.mark.parametrize('seed_count', [4, 8])
def test_seed_removals_use_one_full_snapshot_plus_targeted_confirmations(
        requests_mock, qbit, handler_env, as_torrent_client, seed_count):
    """1 downloading + N seed removals: one full GET, one hash-scoped GET per mutation."""
    download_hash = _hash(1)
    insert_history(handler_env.db, download_hash)
    records = [downloading_torrent(download_hash)]
    seed_hashes = []
    targeted = {}
    for index in range(seed_count):
        seed_hash = _hash(index + 50)
        seed_hashes.append(seed_hash)
        insert_history(handler_env.db, seed_hash, status=COMPLETED_POSTPROCESSED)
        record = seed_torrent(seed_hash)
        records.append(record)
        targeted[seed_hash] = {'json': [record]}
    server = QbitServer(full=[{'json': records}], targeted=targeted).register(requests_mock)
    requests_mock.post(DELETE_URL, text='', status_code=200)

    handler_env.worker.run()

    assert server.full_count == 1
    assert sorted(server.targeted_queries) == sorted(seed_hashes)
    confirmed = set()
    for request in requests_mock.request_history:
        if request.method == 'GET' and 'hashes' in (request.qs or {}):
            assert request.qs['hashes'][0] in seed_hashes
            confirmed.add(request.qs['hashes'][0])
        elif request.method == 'POST' and request.url == DELETE_URL:
            deleted = dict(pair.split('=', 1) for pair in request.text.split('&'))['hashes']
            assert deleted in confirmed, 'removal happened before its own fresh confirmation'
            confirmed.discard(deleted)
    statuses = history_statuses(handler_env.db)
    for seed_hash in seed_hashes:
        assert statuses[seed_hash] == SEEDACTION
    assert statuses[download_hash] == DOWNLOADING


def test_seed_action_requires_fresh_confirmation_of_current_ratio(
        requests_mock, qbit, handler_env, monkeypatch):
    """A snapshot ratio never authorizes a destructive seed action."""
    monkeypatch.setattr(providers, 'get_provider_class', Mock(return_value=SimpleNamespace(ratio=2)))
    row_hash = _hash(5)
    insert_history(handler_env.db, row_hash, status=COMPLETED_POSTPROCESSED)
    QbitServer(
        full=[{'json': [seed_torrent(row_hash, ratio=3.0)]}],
        targeted={row_hash: {'json': [seed_torrent(row_hash, ratio=0.5)]}},
    ).register(requests_mock)
    remove = Mock()
    pause = Mock()
    monkeypatch.setattr(qbit, 'remove_torrent', remove)
    monkeypatch.setattr(qbit, 'pause_torrent', pause)

    handler_env.worker._check_torrent_ratio(qbit)

    remove.assert_not_called()
    pause.assert_not_called()
    assert history_statuses(handler_env.db)[row_hash] == COMPLETED_POSTPROCESSED


def test_fresh_confirmation_authorizes_exactly_one_removal(requests_mock, qbit, handler_env, monkeypatch):
    """A confirmed fresh ratio performs one action without rebuilding the snapshot."""
    monkeypatch.setattr(providers, 'get_provider_class', Mock(return_value=SimpleNamespace(ratio=2)))
    row_hash = _hash(10)
    insert_history(handler_env.db, row_hash, status=COMPLETED_POSTPROCESSED)
    server = QbitServer(
        full=[{'json': [seed_torrent(row_hash)]}],
        targeted={row_hash: {'json': [seed_torrent(row_hash)]}},
    ).register(requests_mock)
    requests_mock.post(DELETE_URL, text='', status_code=200)

    handler_env.worker._check_torrent_ratio(qbit)

    assert server.full_count == 1
    assert server.targeted_queries == [row_hash]
    deletes = [
        request for request in requests_mock.request_history
        if request.method == 'POST' and request.url == DELETE_URL
    ]
    assert len(deletes) == 1
    assert history_statuses(handler_env.db)[row_hash] == SEEDACTION


# ---------------------------------------------------------------------------
# enqueue freshness
# ---------------------------------------------------------------------------

def test_resumed_download_never_enqueues_despite_completed_history(
        requests_mock, qbit, handler_env, as_torrent_client):
    """Update completed -> downloading: a fresh confirmation blocks the enqueue."""
    row_hash = _hash(4)
    insert_history(handler_env.db, row_hash, status=128)
    server = QbitServer(
        full=[{'json': [torrent(hash=row_hash)]}],
        targeted={row_hash: {'json': [downloading_torrent(row_hash)]}},
    ).register(requests_mock)

    handler_env.worker.run()

    handler_env.queue.add_item.assert_not_called()
    assert server.targeted_queries == [row_hash]
    assert history_statuses(handler_env.db)[row_hash] == 128


def test_enqueue_uses_fresh_hash_scoped_confirmation(requests_mock, qbit, handler_env, as_torrent_client):
    """The happy enqueue path survives its own fresh per-hash confirmation."""
    row_hash = _hash(23)
    insert_history(handler_env.db, row_hash, status=128)
    server = QbitServer(
        full=[{'json': [torrent(hash=row_hash)]}],
        targeted={row_hash: {'json': [torrent(hash=row_hash)]}},
    ).register(requests_mock)

    handler_env.worker.run()

    assert handler_env.queue.add_item.call_count == 1
    assert server.targeted_queries == [row_hash]
    assert server.full_count == 1


# ---------------------------------------------------------------------------
# retirement freshness: one confirmation never authorises other rows
# ---------------------------------------------------------------------------

def test_reappearing_torrent_is_not_retired(requests_mock, qbit, handler_env):
    """Two snapshot misses: the row its own confirmation finds present stays alive."""
    hash_a, hash_b = _hash(31), _hash(32)
    insert_history(handler_env.db, hash_a)
    insert_history(handler_env.db, hash_b)
    server = QbitServer(
        full=[{'json': []}],
        targeted={hash_b: {'json': [downloading_torrent(hash_b)]}},
    ).register(requests_mock)

    handler_env.worker._clean(qbit)

    statuses = history_statuses(handler_env.db)
    assert statuses[hash_a] & REMOVED
    assert statuses[hash_b] == DOWNLOADING
    assert sorted(server.targeted_queries) == sorted([hash_a, hash_b])


def test_unknown_confirmation_does_not_retire_that_row(requests_mock, qbit, handler_env):
    """A present row needs no confirmation; an unknown confirmation never retires."""
    hash_a, hash_b = _hash(33), _hash(34)
    insert_history(handler_env.db, hash_a)
    insert_history(handler_env.db, hash_b)
    server = QbitServer(
        full=[{'json': [downloading_torrent(hash_a)]}],
        targeted={hash_b: {'status_code': 500}},
    ).register(requests_mock)

    handler_env.worker._clean(qbit)

    statuses = history_statuses(handler_env.db)
    assert statuses[hash_a] == DOWNLOADING
    assert statuses[hash_b] == DOWNLOADING
    assert server.targeted_queries == [hash_b]


@pytest.mark.parametrize('fallback_retires', [False, True])
def test_untrusted_filtered_confirmation_falls_back_to_full_snapshot(
        requests_mock, qbit, handler_env, fallback_retires):
    """Unrelated rows in a hash-scoped response prove nothing.

    Only a fresh complete snapshot without the hash may retire history.
    """
    row_hash = _hash(35)
    other = downloading_torrent(_hash(99))
    insert_history(handler_env.db, row_hash)
    fallback = {'json': [other]} if fallback_retires else {'status_code': 500}
    QbitServer(
        full=[{'json': []}, fallback],
        targeted={row_hash: {'json': [other]}},
    ).register(requests_mock)

    handler_env.worker._clean(qbit)

    status = history_statuses(handler_env.db)[row_hash]
    assert status == (DOWNLOADING | REMOVED if fallback_retires else DOWNLOADING)


def test_confirmed_absence_is_confirmed_per_row(requests_mock, qbit, handler_env):
    """Each retired row gets its own fresh hash-scoped absence confirmation."""
    hash_a, hash_b = _hash(21), _hash(22)
    insert_history(handler_env.db, hash_a)
    insert_history(handler_env.db, hash_b)
    server = QbitServer(full=[{'json': []}]).register(requests_mock)

    handler_env.worker._clean(qbit)

    assert sorted(server.targeted_queries) == sorted([hash_a, hash_b])
    for status in history_statuses(handler_env.db).values():
        assert status & REMOVED


# ---------------------------------------------------------------------------
# snapshot/confirmation payload validation
# ---------------------------------------------------------------------------

def test_duplicate_case_insensitive_identities_are_unknown(requests_mock, qbit, handler_env):
    """Rows that collide case-insensitively are rejected before the snapshot is used."""
    row_hash = _hash(36)
    insert_history(handler_env.db, row_hash)
    full_server = QbitServer(full=[{'json': [
        downloading_torrent(row_hash), downloading_torrent(row_hash.upper()),
    ]}]).register(requests_mock)
    with pytest.raises(DownloadClientConnectionException):
        qbit.get_status(row_hash)

    handler_env.worker._clean(qbit)
    assert history_statuses(handler_env.db)[row_hash] == DOWNLOADING

    full_server.enabled = False
    QbitServer(
        full=[{'json': []}],
        targeted={row_hash: {'json': [
            downloading_torrent(row_hash), downloading_torrent(row_hash),
        ]}},
    ).register(requests_mock)
    handler_env.worker._clean(qbit)
    assert history_statuses(handler_env.db)[row_hash] == DOWNLOADING


def test_hash_only_confirmation_record_is_unknown(requests_mock, qbit, handler_env):
    """A confirmation row carrying only a hash is incomplete data, never absence."""
    row_hash = _hash(37)
    insert_history(handler_env.db, row_hash)
    QbitServer(
        full=[{'json': []}],
        targeted={row_hash: {'json': [{'hash': row_hash}]}},
    ).register(requests_mock)

    handler_env.worker._clean(qbit)

    assert history_statuses(handler_env.db)[row_hash] == DOWNLOADING


def test_valid_fixture_torrents_still_resolve(requests_mock, qbit):
    """Rejecting junk must not reject valid real-world fixture shapes."""
    QbitServer(full=[{'json': [torrent(hash=HASH.upper())]}]).register(requests_mock)
    status = qbit.get_status(HASH)
    assert status is not None
    assert status.resource == 'Show.S01E01'


# ---------------------------------------------------------------------------
# request-local reads
# ---------------------------------------------------------------------------

def test_interleaved_shared_response_call_does_not_empty_snapshot_lookup(requests_mock, qbit):
    """Status lookup uses its own response, not the shared self.response field."""
    calls = []

    def snapshot_match(request):
        if request.url.split('?')[0] != INFO_URL:
            return None
        calls.append(request)
        if len(calls) == 1:
            # An interleaved empty filtered GET plus a response-setting client
            # call clobber the shared response field while the full GET is open.
            assert qbit._get_torrents(filter='seeding') == []
            qbit._torrent_contents(HASH)
            return create_response(request, json=[torrent()])
        return create_response(request, json=[])

    requests_mock.add_matcher(snapshot_match)
    requests_mock.post(CONTENTS_URL, json=[])

    status = qbit.get_status(HASH)

    assert status is not None
    assert status.resource == 'Show.S01E01'
    assert qbit.response.json() == []


# ---------------------------------------------------------------------------
# configuration drift
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('drift_point', ['full', 'targeted'])
def test_configuration_drift_during_read_abandons_cycle(
        requests_mock, qbit, handler_env, monkeypatch, caplog, drift_point):
    """Host changes during reads abandon decisions; the old host never retires."""
    monkeypatch.setattr(module.app, 'TORRENT_PASSWORD', 'sup3r-s3cr3t')
    row_hash = _hash(13)
    insert_history(handler_env.db, row_hash)

    def drift_then(response):
        def respond(request, context=None):
            qbit.host = 'http://other/'
            return response
        return respond

    if drift_point == 'full':
        server = QbitServer(full=[drift_then({'json': []})]).register(requests_mock)
    else:
        server = QbitServer(
            full=[{'json': []}],
            targeted={row_hash: drift_then({'json': []})},
        ).register(requests_mock)

    handler_env.worker._clean(qbit)

    assert history_statuses(handler_env.db)[row_hash] == DOWNLOADING
    assert len(server.targeted_queries) == (0 if drift_point == 'full' else 1)
    assert 'sup3r-s3cr3t' not in caplog.text


def test_switching_hosts_does_not_reuse_snapshot_from_previous_host(requests_mock, qbit, handler_env):
    """A stale snapshot is never reused: decisions move to the newly configured host."""
    row_hash = _hash(8)
    insert_history(handler_env.db, row_hash)
    QbitServer(full=[{'json': []}]).register(requests_mock)
    assert qbit.get_status(row_hash) is None

    qbit.host = 'http://other/'
    other_info = 'http://other/api/v2/torrents/info'
    requests_mock.get(other_info, json=[downloading_torrent(row_hash)])

    handler_env.worker._clean(qbit)

    assert history_statuses(handler_env.db)[row_hash] == DOWNLOADING
    assert len([
        request for request in requests_mock.request_history
        if request.method == 'GET' and request.url.startswith(other_info)
    ]) == 1


# ---------------------------------------------------------------------------
# no indefinite client cache; other clients stay fresh
# ---------------------------------------------------------------------------

def test_status_reads_are_never_cached_on_the_client(requests_mock, qbit):
    """Two direct status reads issue two fresh requests; the client stores nothing."""
    QbitServer(full=[{'json': [torrent()]}, {'json': []}]).register(requests_mock)
    assert qbit.get_status(HASH) is not None
    assert qbit.get_status(HASH) is None
    assert len(full_info_requests(requests_mock)) == 2
    assert not hasattr(qbit, '_torrents_cache')


def test_status_lookup_does_not_rescan_torrent_list_per_history_row(
        handler_env, monkeypatch, qbit):
    """The snapshot is indexed by hash once per cycle, not scanned per lookup."""
    counter = [0]
    records = [downloading_torrent(_hash(index + 1)) for index in range(25)]
    snapshot = CountingList(records, counter)
    monkeypatch.setattr(qbit, '_get_torrents', lambda **kwargs: snapshot)

    counts = []
    for row_count in (1, 10):
        handler_env.db.action('DELETE FROM history')
        for index in range(row_count):
            insert_history(handler_env.db, _hash(index + 1))
        counter[0] = 0
        handler_env.worker._update_status(qbit)
        counts.append(counter[0])

    assert counts[0] == counts[1]
    assert counts[1] == len(records)


def test_non_snapshot_clients_keep_fresh_reads_every_call(handler_env):
    """SAB-like clients are never served from handler-side caching."""
    class OfflineClient:
        name = 'offline'
        host = 'http://nzb/'

        def __init__(self):
            self.reads = []

        def get_status(self, info_hash):
            self.reads.append(info_hash)
            return None

    client = OfflineClient()
    insert_history(handler_env.db, 'hash-1', provider_type='nzb')
    insert_history(handler_env.db, 'hash-2', provider_type='nzb')

    handler_env.worker._update_status(client)
    assert client.reads == ['hash-1', 'hash-2']

    handler_env.worker._clean(client)
    assert client.reads == ['hash-1', 'hash-2', 'hash-1', 'hash-2']
    for status in history_statuses(handler_env.db).values():
        assert status & REMOVED


def test_cycle_snapshot_never_leaks(requests_mock, qbit, handler_env, as_torrent_client):
    """Handler drops every snapshot reference when the cycle ends."""
    row_hash = _hash(40)
    insert_history(handler_env.db, row_hash)
    QbitServer(full=[{'json': [downloading_torrent(row_hash)]}]).register(requests_mock)

    handler_env.worker.run()

    assert handler_env.worker._status_snapshot is None
    assert handler_env.worker._status_snapshot_client is None
    assert handler_env.worker._status_cycle_active is False
    assert not any(name.startswith('_torrents_') for name in vars(qbit))


# ---------------------------------------------------------------------------
# submission, legacy API and cycle isolation
# ---------------------------------------------------------------------------

def test_add_success_after_failed_status_read(requests_mock, qbit):
    """A failed (unknown) status read never blocks or pollutes the submission path."""
    requests_mock.get(INFO_URL, status_code=500)
    requests_mock.post(ADD_URL, text='Ok.', status_code=200)
    with pytest.raises(DownloadClientConnectionException):
        qbit.get_status(HASH)

    result = SimpleNamespace(url='magnet:?xt=urn:btih:' + 'a' * 40, series=SimpleNamespace(is_anime=False))
    assert qbit._add_torrent_uri(result) is True

    adds = [
        request for request in requests_mock.request_history
        if request.method == 'POST' and request.url == ADD_URL
    ]
    assert len(adds) == 1
    assert len([r for r in requests_mock.request_history
                if r.method == 'GET' and 'torrents/info' in r.url]) == 1


def test_submitted_torrent_is_visible_without_client_instance_cache(
        requests_mock, qbit, handler_env):
    """Without an instance cache the next cycle naturally observes the submission."""
    row_hash = _hash(7)
    insert_history(handler_env.db, row_hash)
    server = QbitServer(full=[{'json': []}, {'json': [downloading_torrent(row_hash)]}])
    server.register(requests_mock)
    requests_mock.post(ADD_URL, text='Ok.', status_code=200)

    assert qbit.get_status(row_hash) is None
    result = SimpleNamespace(url='magnet:?xt=urn:btih:' + row_hash, series=SimpleNamespace(is_anime=False))
    assert qbit._add_torrent_uri(result) is True
    handler_env.worker._clean(qbit)

    assert server.full_count == 2
    assert server.targeted_queries == []
    assert history_statuses(handler_env.db)[row_hash] == DOWNLOADING


@pytest.mark.parametrize('present', [True, False])
def test_legacy_api_confirms_with_fresh_full_reads(requests_mock, qbit, handler_env, present):
    """API v1 has no hashes filter: confirmation falls back to a fresh full read."""
    qbit.api = (1, 17, 0)
    row_hash = _hash(19)
    insert_history(handler_env.db, row_hash)
    body = [downloading_torrent(row_hash)] if present else []
    requests_mock.get(V1_INFO_URL, json=body)

    handler_env.worker._clean(qbit)

    v1_requests = [
        request for request in requests_mock.request_history
        if request.method == 'GET' and request.url.split('?')[0] == V1_INFO_URL
    ]
    # A present row is never retired, so only the absent case pays for the
    # fresh full-read confirmation fallback.
    assert len(v1_requests) == (1 if present else 2)
    assert all('hashes' not in (request.qs or {}) for request in v1_requests)
    status = history_statuses(handler_env.db)[row_hash]
    assert status == (DOWNLOADING if present else DOWNLOADING | REMOVED)


@pytest.mark.parametrize('setting', ['TORRENT_HOST', 'TORRENT_USERNAME', 'TORRENT_PASSWORD'])
def test_failed_first_snapshot_cannot_rebind_to_changed_settings(
        requests_mock, qbit, handler_env, monkeypatch, setting):
    """The client still points at the old account after a live settings edit."""
    hashes = [_hash(41), _hash(42)]
    for info_hash in hashes:
        insert_history(handler_env.db, info_hash)
    monkeypatch.setattr(module.app, setting, getattr(qbit, setting.split('_', 1)[1].lower()))

    def change_account(request):
        monkeypatch.setattr(module.app, setting, 'http://other/' if setting == 'TORRENT_HOST' else 'changed')
        return {'json': []}

    server = QbitServer(full=[change_account, {'json': []}]).register(requests_mock)
    handler_env.worker._clean(qbit)

    assert history_statuses(handler_env.db) == dict.fromkeys(hashes, DOWNLOADING)
    assert server.full_count == 1
    assert server.targeted_queries == []


@pytest.mark.parametrize('switch', ['none', 'app', 'instance'])
def test_account_switch_between_lookup_and_confirmation(
        requests_mock, qbit, handler_env, monkeypatch, switch):
    """Interleave an edit after the real lookup, before the handler confirms the miss."""
    insert_history(handler_env.db, HASH)
    server = QbitServer().register(requests_mock)
    monkeypatch.setattr(module.app, 'TORRENT_HOST', HOST)
    other_info = 'http://other/api/v2/torrents/info'
    other = requests_mock.get(other_info, json=[])
    lookup = handler_env.worker._get_client_status

    def lookup_then_switch(client, info_hash):
        status = lookup(client, info_hash)
        if switch == 'app':
            monkeypatch.setattr(module.app, 'TORRENT_HOST', 'http://other/')
        elif switch == 'instance':
            monkeypatch.setattr(client, 'host', 'http://other/')
        return status

    monkeypatch.setattr(handler_env.worker, '_get_client_status', lookup_then_switch)
    handler_env.worker._clean(qbit)

    assert server.full_count == 1
    assert history_statuses(handler_env.db)[HASH] == (DOWNLOADING | REMOVED if switch == 'none' else DOWNLOADING)
    assert server.targeted_queries == ([HASH] if switch == 'none' else [])
    assert not other.called


@pytest.mark.parametrize('stage', ['login', 'version', 'stable'])
def test_setup_pins_account_before_authentication(requests_mock, handler_env, monkeypatch, stage):
    insert_history(handler_env.db, HASH)
    monkeypatch.setattr(module.app, 'TORRENT_HOST', HOST)
    monkeypatch.setattr(module.torrent, 'get_client_class', lambda method: lambda: QBittorrentAPI(host=HOST))

    def respond(phase, text):
        def callback(request, context):
            if stage == phase:
                monkeypatch.setattr(module.app, 'TORRENT_HOST', 'http://other/')
            return text
        return callback

    login = requests_mock.post(LOGIN_URL, text=respond('login', 'Ok.'))
    version = requests_mock.get(VERSION_URL, text=respond('version', '2.15.1'))
    server = QbitServer().register(requests_mock)
    handler_env.worker.run()
    assert login.called and version.called
    assert server.full_count == (1 if stage == 'stable' else 0)
    assert history_statuses(handler_env.db)[HASH] == (DOWNLOADING | REMOVED if stage == 'stable' else DOWNLOADING)


@pytest.mark.parametrize('change', ['method', 'disabled', 'blank', 'spaces', 'full_blank', 'stable'])
def test_seed_requires_active_selection_and_valid_states(
        requests_mock, handler_env, as_torrent_client, monkeypatch, change):
    insert_history(handler_env.db, HASH, COMPLETED_POSTPROCESSED)
    seed = seed_torrent(HASH)
    other = seed_torrent(_hash(7))
    full = [seed]
    if change == 'full_blank':
        full.append(dict(other, state=''))

    def confirm(request):
        if change == 'method':
            monkeypatch.setattr(module.app, 'TORRENT_METHOD', 'transmission')
        elif change == 'disabled':
            monkeypatch.setattr(module.app, 'USE_TORRENTS', False)
        elif change in ('blank', 'spaces'):
            other['state'] = '' if change == 'blank' else '   '
        return {'json': [seed, other]}

    server = QbitServer(full=[{'json': full}], targeted={HASH: confirm}).register(requests_mock)
    delete = requests_mock.post(DELETE_URL, text='')
    handler_env.worker._check_torrent_ratio(as_torrent_client)
    assert delete.call_count == int(change == 'stable')
    assert server.targeted_queries == ([] if change == 'full_blank' else [HASH])
    assert history_statuses(handler_env.db)[HASH] == (SEEDACTION if change == 'stable' else COMPLETED_POSTPROCESSED)


@pytest.mark.parametrize('disable', [False, 'action', 'provider', 'global'])
def test_seed_policy_still_enabled_after_confirmation(
        requests_mock, as_torrent_client, handler_env, monkeypatch, disable):
    insert_history(handler_env.db, HASH, COMPLETED_POSTPROCESSED)
    record = seed_torrent(HASH)

    provider = providers.get_provider_class('test')
    if disable == 'global':
        monkeypatch.setattr(provider, 'ratio', -1)
        monkeypatch.setattr(module.app, 'TORRENT_SEED_RATIO', 2)

    def confirm(request):
        if disable == 'action':
            monkeypatch.setattr(module.app, 'TORRENT_SEED_ACTION', '')
        elif disable == 'provider':
            monkeypatch.setattr(provider, 'ratio', 10)
        elif disable == 'global':
            monkeypatch.setattr(module.app, 'TORRENT_SEED_RATIO', 10)
        return {'json': [record]}

    server = QbitServer(full=[{'json': [record]}], targeted={HASH: confirm}).register(requests_mock)
    delete = requests_mock.post(DELETE_URL, text='')
    handler_env.worker._check_torrent_ratio(as_torrent_client)

    assert server.targeted_queries == [HASH]
    assert (delete.call_count, history_statuses(handler_env.db)[HASH]) == (
        (0, COMPLETED_POSTPROCESSED) if disable else (1, SEEDACTION))


@pytest.mark.parametrize('duplicate', [False, True])
def test_exact_seed_match_does_not_hide_contradictory_filtered_rows(
        requests_mock, as_torrent_client, handler_env, duplicate):
    insert_history(handler_env.db, HASH, COMPLETED_POSTPROCESSED)
    record = seed_torrent(HASH)
    rows = [record]
    if duplicate:
        rows.extend([downloading_torrent('b' * 40), seed_torrent('B' * 40)])
    server = QbitServer(full=[{'json': [record]}], targeted={HASH: {'json': rows}}).register(requests_mock)
    delete = requests_mock.post(DELETE_URL, text='')

    handler_env.worker._check_torrent_ratio(as_torrent_client)

    assert server.targeted_queries == [HASH]
    assert (delete.call_count, history_statuses(handler_env.db)[HASH]) == (
        (0, COMPLETED_POSTPROCESSED) if duplicate else (1, SEEDACTION))


@pytest.mark.parametrize('stage', ['full', 'fallback', 'filtered'])
@pytest.mark.parametrize('valid', [True, False])
def test_unrelated_rows_must_be_trustworthy_before_retirement(
        requests_mock, qbit, handler_env, stage, valid):
    insert_history(handler_env.db, HASH)
    other = downloading_torrent('b' * 40)
    rows = [other] if valid else [{'hash': other['hash']}]
    filtered = [other]
    if stage == 'filtered' and not valid:
        filtered.append(seed_torrent(other['hash'].upper()))
    server = QbitServer(
        full=[{'json': rows if stage == 'full' else []}, {'json': rows if stage == 'fallback' else []}],
        targeted={HASH: {'json': [] if stage == 'full' else filtered}},
    ).register(requests_mock)

    handler_env.worker._clean(qbit)

    assert history_statuses(handler_env.db)[HASH] == (DOWNLOADING | REMOVED if valid else DOWNLOADING)
    assert server.targeted_queries == ([] if stage == 'full' and not valid else [HASH])
    assert server.full_count == (2 if stage == 'fallback' or (stage == 'filtered' and valid) else 1)


@pytest.mark.parametrize('row_count', [1, 4, 8])
def test_snapshot_outage_is_bounded_and_retries_next_cycle(
        requests_mock, handler_env, as_torrent_client, row_count):
    hashes = [_hash(index + 1) for index in range(row_count)]
    for info_hash in hashes:
        insert_history(handler_env.db, info_hash)
    outage = QbitServer(full=[{'status_code': 503}]).register(requests_mock)
    handler_env.worker.run()

    assert history_statuses(handler_env.db) == dict.fromkeys(hashes, DOWNLOADING)
    handler_env.queue.add_item.assert_not_called()
    assert outage.targeted_queries == []
    outage.enabled = False
    recovered = QbitServer().register(requests_mock)
    handler_env.worker.run()

    assert recovered.full_count == 1
    assert sorted(recovered.targeted_queries) == hashes
    assert history_statuses(handler_env.db) == dict.fromkeys(hashes, DOWNLOADING | REMOVED)
    assert outage.full_count == 1
