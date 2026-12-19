# coding=utf-8
"""Deluge and SABnzbd status lookups must separate unknown from confirmed absence."""
from __future__ import unicode_literals

import json
from types import SimpleNamespace

from medusa.clients.nzb import sab
from medusa.clients.torrent import deluge
from medusa.helper.exceptions import DownloadClientConnectionException
from medusa.schedulers import download_handler as module

from mock import Mock

import pytest

from requests.exceptions import ConnectionError, Timeout

HASH = 'a' * 40
RESOURCE = 'Show.S01E01.mkv'
NZO_ID = 'SABnzbd_nzo_show_s01e01'


@pytest.fixture
def handler(monkeypatch):
    """Exercise the real download handler against a mocked history database."""
    database = Mock()
    database.select.return_value = []
    monkeypatch.setattr(module.db, 'DBConnection', Mock(return_value=database))
    monkeypatch.setattr(module.ws, 'Message', Mock())
    for key, value in {
        'USE_TORRENTS': True, 'TORRENT_METHOD': 'deluge', 'USE_NZBS': True,
        'NZB_METHOD': 'sabnzbd', 'TORRENT_SEED_ACTION': 'pause', 'TORRENT_SEED_RATIO': 2,
        'TORRENT_VERIFY_CERT': False, 'PROCESS_METHOD': 'copy',
        'USE_SPECIFIC_PROCESS_METHOD': False, 'USE_FAILED_DOWNLOADS': True,
        'DELETE_FAILED': False, 'POSTPONE_IF_SYNC_FILES': False, 'POSTPONE_IF_NO_SUBS': False,
        'TV_DOWNLOAD_DIR': '', 'showList': [],
    }.items():
        monkeypatch.setattr(module.app, key, value)
    queue = Mock()
    monkeypatch.setattr(module.app, 'post_processor_queue_scheduler', SimpleNamespace(action=queue))
    return SimpleNamespace(worker=module.DownloadHandler(), db=database, queue=queue)


def torrent_row(**overrides):
    """Return a torrent history row."""
    row = {
        'info_hash': HASH, 'resource': RESOURCE, 'client_status': 0,
        'provider': 'Test Provider', 'part_of_batch': False,
        'indexer_id': 1, 'showid': 42, 'season': 1, 'episode': 1,
    }
    row.update(overrides)
    return row


def nzb_row(**overrides):
    """Return an NZB history row."""
    row = {
        'info_hash': NZO_ID, 'resource': RESOURCE, 'client_status': 0,
        'provider': 'Test Provider', 'part_of_batch': False,
        'indexer_id': 1, 'showid': 42, 'season': 1, 'episode': 1,
    }
    row.update(overrides)
    return row


def deluge_record(**overrides):
    """Return a complete Deluge torrent status payload."""
    record = {
        'hash': HASH,
        'name': RESOURCE,
        'progress': 50.0,
        'state': 'Downloading',
        'ratio': 0.5,
        'stop_ratio': 2.0,
        'is_seed': False,
        'is_finished': False,
        'paused': False,
        'files': [{'index': 0, 'path': RESOURCE, 'offset': 0, 'size': 100}],
        'download_location': '/downloads',
    }
    record.update(overrides)
    return record


@pytest.fixture
def deluge_env(monkeypatch, requests_mock):
    """Exercise the real Deluge Web JSON-RPC parser with mocked transport."""
    monkeypatch.setattr(deluge.app, 'TORRENT_VERIFY_CERT', False)
    state = SimpleNamespace(
        response={'result': deluge_record(), 'error': None},
        status_code=200,
        raw=None,
        exc=None,
        methods=[],
        fail_stage=None,
        version_error=None,
    )

    def respond(request, context):
        body = json.loads(request.text)
        method = body['method']
        state.methods.append(method)
        if method == state.fail_stage:
            return json.dumps({'id': body['id'], 'result': None, 'error': {'code': 1}})
        if method == 'web.connected' and state.fail_stage in ('web.get_hosts', 'web.connect'):
            return json.dumps({'id': body['id'], 'result': False, 'error': None})
        if method == 'web.get_hosts':
            return json.dumps({'id': body['id'], 'result': [['daemon']], 'error': None})
        if method == 'auth.login':
            result = True
        elif method == 'web.connected':
            result = True
        elif method == 'daemon.get_version':
            if state.version_error == 'timeout':
                raise Timeout('version unavailable')
            if state.version_error:
                return json.dumps({'id': body['id'], 'result': None, 'error': state.version_error})
            result = '2.2.0'
        elif method == 'daemon.info':
            result = '1.3.15'
        elif method in ('core.add_torrent_magnet', 'core.add_torrent_file'):
            result = HASH
        elif method.strip() == 'core.set_torrent_options':
            result = True
        elif method == 'core.get_torrent_status':
            if state.exc is not None:
                raise state.exc
            context.status_code = state.status_code
            if state.raw is not None:
                return state.raw
            payload = dict(state.response)
            payload['id'] = body['id']
            return json.dumps(payload)
        else:
            raise AssertionError('Unexpected Deluge RPC: {0}'.format(method))
        return json.dumps({'id': body['id'], 'result': result, 'error': None})

    requests_mock.post('http://deluge.test/json', text=respond)
    client = deluge.DelugeAPI(host='http://deluge.test/', password='test-password')
    yield SimpleNamespace(client=client, state=state)
    client.session.close()


@pytest.mark.parametrize('url', ['magnet:?xt=urn:btih:' + HASH, 'https://example.test/file.torrent'])
def test_version_timeout_blocks_submission_until_retry(deluge_env, monkeypatch, url):
    client, state = deluge_env.client, deluge_env.state
    monkeypatch.setattr(deluge.app, 'TORRENT_PATH', '/stage')
    monkeypatch.setattr(deluge.app, 'TORRENT_LABEL', '')
    monkeypatch.setattr(deluge.app, 'TORRENT_PAUSED', False)
    result = SimpleNamespace(url=url, hash=HASH, content=b'test', name=RESOURCE, priority=0,
                             provider=SimpleNamespace(seed_ratio=None), series=SimpleNamespace(is_anime=False),
                             client_id='old')
    state.version_error = 'timeout'
    assert not client._get_auth()
    assert state.methods[-1] == 'daemon.get_version'
    assert client.send_torrent(result) is False
    assert result.client_id is None
    assert not any(method.startswith('core.add_') for method in state.methods)
    state.version_error = None
    assert client._get_auth()
    assert client.send_torrent(result) == HASH
    assert sum(method.startswith('core.add_') for method in state.methods) == 1


@pytest.mark.parametrize('error', [{'code': -32601}, {'code': 2, 'message': 'Unknown method'}])
def test_legacy_version_negotiation(deluge_env, error):
    client, state = deluge_env.client, deluge_env.state
    state.version_error = error
    assert client._get_auth()
    assert state.methods[-2:] == ['daemon.get_version', 'daemon.info']
    assert client.version == (1, 3)


def sab_queue(slots=None, total=None, **overrides):
    """Return a realistic SABnzbd queue response payload."""
    slots = [] if slots is None else list(slots)
    total = len(slots) if total is None else total
    queue = {
        'noofslots_total': total,
        'noofslots': total,
        'limit': 100,
        'start': 0,
        'slots': slots,
    }
    queue.update(overrides)
    return {'queue': queue}


def sab_history(slots=None, total=None, **overrides):
    """Return a realistic SABnzbd history response payload."""
    slots = [] if slots is None else list(slots)
    total = len(slots) if total is None else total
    history = {'noofslots': total, 'slots': slots}
    history.update(overrides)
    return {'history': history}


def queue_slot(nzo_id=NZO_ID, status='Downloading', **overrides):
    """Return a realistic SABnzbd queue slot."""
    slot = {
        'nzo_id': nzo_id, 'status': status, 'filename': RESOURCE,
        'percentage': '50', 'index': 0, 'cat': 'tv',
    }
    slot.update(overrides)
    return slot


def history_slot(nzo_id=NZO_ID, status='Completed', **overrides):
    """Return a realistic SABnzbd history slot."""
    slot = {
        'nzo_id': nzo_id, 'status': status, 'name': 'Show.S01E01',
        'nzb_name': 'Show.S01E01.nzb', 'storage': '/downloads/Show.S01E01',
        'percentage': '100', 'category': 'tv', 'bytes': 100,
    }
    slot.update(overrides)
    return slot


@pytest.fixture
def sab_env(monkeypatch, requests_mock):
    """Exercise the real SABnzbd API parser with mocked transport."""
    monkeypatch.setattr(sab, 'session', sab.MedusaSession())
    monkeypatch.setattr(sab.app, 'SAB_HOST', 'https://sab.example/')
    monkeypatch.setattr(sab.app, 'SAB_APIKEY', 'test-key')
    monkeypatch.setattr(sab.app, 'SAB_USERNAME', '')
    monkeypatch.setattr(sab.app, 'SAB_PASSWORD', '')

    state = SimpleNamespace(
        queue={'json': sab_queue()},
        history={'json': sab_history()},
        modes=[],
    )

    def respond(request, context):
        mode = request.qs.get('mode', [''])[0]
        state.modes.append(mode)
        spec = state.queue if mode == 'queue' else state.history if mode == 'history' else None
        if spec is None:
            raise AssertionError('Unexpected SABnzbd API mode: {0}'.format(mode))
        context.status_code = spec.get('status_code', 200)
        if spec.get('exc') is not None:
            raise spec['exc']
        if 'text' in spec:
            return spec['text']
        return json.dumps(spec['json'])

    requests_mock.get('https://sab.example/api', text=respond)
    yield SimpleNamespace(state=state)
    sab.session.close()


@pytest.mark.parametrize('failure', [
    'http-401', 'http-500', 'connection-error', 'timeout', 'invalid-json',
    'rpc-error', 'missing-result', 'null-result', 'non-dict-result', 'string-error',
])
def test_deluge_failed_status_lookup_is_unknown_and_keeps_history(handler, deluge_env, failure):
    """Deluge transport, RPC and malformed responses must not look like a removed torrent."""
    handler.db.select.return_value = [torrent_row()]
    if failure == 'http-401':
        deluge_env.state.status_code = 401
    elif failure == 'http-500':
        deluge_env.state.status_code = 500
    elif failure == 'connection-error':
        deluge_env.state.exc = ConnectionError('offline')
    elif failure == 'timeout':
        deluge_env.state.exc = Timeout('slow')
    elif failure == 'invalid-json':
        deluge_env.state.raw = '<html>login</html>'
    elif failure == 'rpc-error':
        deluge_env.state.response = {'result': None, 'error': {'message': 'RPC failed'}}
    elif failure == 'missing-result':
        deluge_env.state.response = {'error': None}
    elif failure == 'null-result':
        deluge_env.state.response = {'result': None, 'error': None}
    elif failure == 'non-dict-result':
        deluge_env.state.response = {'result': 'not-a-dict', 'error': None}
    elif failure == 'string-error':
        deluge_env.state.response = {'result': deluge_record(), 'error': 'RPC failed'}

    with pytest.raises(DownloadClientConnectionException):
        deluge_env.client.get_status(HASH)

    handler.worker._clean(deluge_env.client)
    handler.db.action.assert_not_called()


@pytest.mark.parametrize('record', [
    {'state': 'Downloading'},
    deluge_record(state=None),
    deluge_record(paused='no'),
    deluge_record(is_finished=None),
    deluge_record(ratio='0.5'),
    deluge_record(ratio=float('nan')),
    deluge_record(stop_ratio=float('inf')),
    deluge_record(progress=-1),
    deluge_record(progress=101),
    deluge_record(progress='50'),
    deluge_record(name=''),
    deluge_record(name=None),
    deluge_record(download_location=123),
])
def test_deluge_malformed_or_partial_torrent_is_unknown_and_keeps_history(handler, deluge_env, record):
    """Partial or malformed Deluge status records must not retire history."""
    handler.db.select.return_value = [torrent_row()]
    deluge_env.state.response = {'result': record, 'error': None}

    with pytest.raises(DownloadClientConnectionException):
        deluge_env.client.get_status(HASH)

    handler.worker._clean(deluge_env.client)
    handler.db.action.assert_not_called()


def test_deluge_failed_lookup_preserves_history_then_recovers(handler, deluge_env):
    """A transient Deluge failure leaves history eligible and later updates apply."""
    row = torrent_row()
    handler.db.select.return_value = [row]
    deluge_env.state.status_code = 500

    handler.worker._clean(deluge_env.client)
    handler.worker._update_status(deluge_env.client)
    handler.db.action.assert_not_called()

    deluge_env.state.status_code = 200
    deluge_env.state.response = {'result': deluge_record(state='Downloading', progress=50.0), 'error': None}
    handler.worker._update_status(deluge_env.client)
    handler.db.action.assert_called_once_with(
        'UPDATE history set client_status = ? WHERE info_hash = ? AND resource = ?',
        [module.ClientStatusEnum.DOWNLOADING.value, HASH, RESOURCE])


def test_deluge_confirmed_absence_retires_only_on_successful_empty_result(handler, deluge_env):
    """Only a successful empty Deluge result confirms absence and retires history."""
    row = torrent_row(client_status=128)
    handler.db.select.return_value = [row]
    deluge_env.state.status_code = 500

    handler.worker._clean(deluge_env.client)
    handler.db.action.assert_not_called()

    deluge_env.state.status_code = 200
    deluge_env.state.response = {'result': {}, 'error': None}
    assert deluge_env.client.get_status(HASH) is False
    handler.worker._clean(deluge_env.client)
    handler.db.action.assert_called_once_with(
        'UPDATE history set client_status = ? WHERE info_hash = ? AND resource = ?',
        [row['client_status'] | module.ClientStatusEnum.REMOVED.value, HASH, RESOURCE])


QUEUE_FAILURES = [
    pytest.param({'status_code': 401, 'text': 'Unauthorized'}, id='http-401'),
    pytest.param({'status_code': 500, 'text': 'Server Error'}, id='http-500'),
    pytest.param({'exc': ConnectionError('offline')}, id='connection-error'),
    pytest.param({'exc': Timeout('slow')}, id='timeout'),
    pytest.param({'text': '<html>login</html>'}, id='invalid-json'),
    pytest.param({'json': {'error': 'API Key Incorrect'}}, id='api-key-invalid'),
    pytest.param({'json': {'error': 'API Key Required'}}, id='api-key-missing'),
    pytest.param({'json': {}}, id='empty-response'),
    pytest.param({'json': {'queue': 'not-a-dict'}}, id='queue-not-dict'),
    pytest.param({'json': {'queue': {}}}, id='queue-missing-slots'),
    pytest.param({'json': {'queue': {'slots': {}}}}, id='slots-not-list'),
    pytest.param({'json': {'queue': {'slots': [{'status': 'Downloading'}]}}}, id='slot-missing-nzo-id'),
    pytest.param({'json': {'queue': {'slots': [{'nzo_id': NZO_ID}]}}}, id='slot-missing-status'),
    pytest.param({'json': {'queue': {'slots': [{'nzo_id': NZO_ID, 'status': 1}]}}}, id='slot-invalid-status'),
    pytest.param({'json': {'queue': {'slots': [{'nzo_id': ''}]}}}, id='slot-empty-nzo-id'),
    pytest.param({'json': {'queue': {'slots': [None]}}}, id='slot-not-dict'),
    pytest.param({'json': sab_queue([queue_slot(percentage='not-a-number')])}, id='slot-invalid-percentage'),
    pytest.param({'json': sab_queue(total=2)}, id='paginated-total'),
    pytest.param({'json': sab_queue(start=100, noofslots_total=0, noofslots=0)}, id='partial-start'),
    pytest.param({'json': sab_queue(noofslots_total='2')}, id='malformed-total'),
]


@pytest.mark.parametrize('spec', QUEUE_FAILURES)
def test_sab_queue_lookup_failure_is_unknown_and_keeps_history(handler, sab_env, spec):
    """Failed, malformed or partial SABnzbd queue reads must not look like absence."""
    handler.db.select.return_value = [nzb_row()]
    sab_env.state.queue = spec
    sab_env.state.history = {'json': sab_history()}

    with pytest.raises(DownloadClientConnectionException):
        sab.get_status(NZO_ID)

    handler.worker._clean(sab)
    handler.db.action.assert_not_called()


HISTORY_FAILURES = [
    pytest.param({'status_code': 401, 'text': 'Unauthorized'}, id='http-401'),
    pytest.param({'status_code': 500, 'text': 'Server Error'}, id='http-500'),
    pytest.param({'exc': ConnectionError('offline')}, id='connection-error'),
    pytest.param({'exc': Timeout('slow')}, id='timeout'),
    pytest.param({'text': '<html>login</html>'}, id='invalid-json'),
    pytest.param({'json': {'error': 'API Key Incorrect'}}, id='api-key-invalid'),
    pytest.param({'json': {'error': 'API Key Required'}}, id='api-key-missing'),
    pytest.param({'json': {}}, id='empty-response'),
    pytest.param({'json': {'history': 'not-a-dict'}}, id='history-not-dict'),
    pytest.param({'json': {'history': {}}}, id='history-missing-slots'),
    pytest.param({'json': {'history': {'slots': {}}}}, id='slots-not-list'),
    pytest.param({'json': {'history': {'slots': [{'status': 'Completed'}]}}}, id='slot-missing-nzo-id'),
    pytest.param({'json': {'history': {'slots': [{'nzo_id': NZO_ID}]}}}, id='slot-missing-status'),
    pytest.param({'json': {'history': {'slots': [{'nzo_id': NZO_ID, 'status': 1}]}}}, id='slot-invalid-status'),
    pytest.param({'json': {'history': {'slots': [{'nzo_id': ''}]}}}, id='slot-empty-nzo-id'),
    pytest.param({'json': {'history': {'slots': [None]}}}, id='slot-not-dict'),
    pytest.param({'json': sab_history([history_slot(status='Downloaded', percentage='not-a-number')])}, id='slot-invalid-percentage'),
    pytest.param({'json': sab_history(total=2)}, id='paginated-total'),
    pytest.param({'json': sab_history(start=100, noofslots=0)}, id='partial-start'),
    pytest.param({'json': sab_history(noofslots='2')}, id='malformed-total'),
]


@pytest.mark.parametrize('spec', HISTORY_FAILURES)
def test_sab_history_lookup_failure_is_unknown_and_keeps_history(handler, sab_env, spec):
    """Failed, malformed or partial SABnzbd history reads must not look like absence."""
    handler.db.select.return_value = [nzb_row()]
    sab_env.state.queue = {'json': sab_queue()}
    sab_env.state.history = spec

    with pytest.raises(DownloadClientConnectionException):
        sab.get_status(NZO_ID)

    handler.worker._clean(sab)
    handler.db.action.assert_not_called()


def test_sab_queue_takes_precedence_over_history(handler, sab_env):
    """A history hit cannot substitute for an unknown current queue."""
    sab_env.state.queue = {'json': sab_queue([queue_slot(status='Downloading')])}
    sab_env.state.history = {'status_code': 500, 'text': 'Server Error'}
    status = sab.get_status(NZO_ID)
    assert status and module.ClientStatusEnum.DOWNLOADING in status
    assert sab_env.state.modes == ['queue']

    sab_env.state.queue = {'status_code': 500, 'text': 'Server Error'}
    sab_env.state.history = {'json': sab_history([history_slot(status='Completed')])}
    handler.db.select.return_value = [nzb_row()]
    with pytest.raises(DownloadClientConnectionException):
        sab.get_status(NZO_ID)
    handler.worker._check_postprocess(sab)
    handler.queue.add_item.assert_not_called()
    sab_env.state.queue = {'json': sab_queue()}
    assert module.ClientStatusEnum.COMPLETED in sab.get_status(NZO_ID)


def test_sab_match_in_paginated_page_is_usable(sab_env):
    """A matching slot in a paginated response still reports its status."""
    sab_env.state.queue = {'json': sab_queue([queue_slot()], total=2)}
    sab_env.state.history = {'json': sab_history()}
    status = sab.get_status(NZO_ID)
    assert status and module.ClientStatusEnum.DOWNLOADING in status


def test_sab_failed_lookup_preserves_history_then_recovers(handler, sab_env):
    """Transient SABnzbd failures leave history eligible and later updates apply."""
    row = nzb_row()
    handler.db.select.return_value = [row]
    sab_env.state.queue = {'status_code': 500, 'text': 'Server Error'}
    sab_env.state.history = {'json': sab_history()}

    handler.worker._clean(sab)
    handler.worker._update_status(sab)
    handler.db.action.assert_not_called()

    sab_env.state.queue = {'json': sab_queue([queue_slot(status='Downloading')])}
    sab_env.state.history = {'json': sab_history()}
    handler.worker._update_status(sab)
    handler.db.action.assert_called_once_with(
        'UPDATE history set client_status = ? WHERE info_hash = ? AND resource = ?',
        [module.ClientStatusEnum.DOWNLOADING.value, NZO_ID, RESOURCE])


def test_sab_confirmed_absence_retires_only_on_complete_misses(handler, sab_env):
    """Only complete successful queue and history misses confirm absence."""
    row = nzb_row(client_status=128)
    handler.db.select.return_value = [row]

    sab_env.state.queue = {'json': sab_queue()}
    sab_env.state.history = {'status_code': 500, 'text': 'Server Error'}
    handler.worker._clean(sab)
    handler.db.action.assert_not_called()

    sab_env.state.queue = {'status_code': 500, 'text': 'Server Error'}
    sab_env.state.history = {'json': sab_history()}
    handler.worker._clean(sab)
    handler.db.action.assert_not_called()

    sab_env.state.queue = {'json': sab_queue()}
    sab_env.state.history = {'json': sab_history()}
    assert sab.get_status(NZO_ID) is False
    handler.worker._clean(sab)
    handler.db.action.assert_called_once_with(
        'UPDATE history set client_status = ? WHERE info_hash = ? AND resource = ?',
        [row['client_status'] | module.ClientStatusEnum.REMOVED.value, NZO_ID, RESOURCE])


@pytest.mark.parametrize('stage', ['auth.login', 'web.connected', 'web.get_hosts', 'web.connect', 'daemon.get_version'])
def test_deluge_failed_setup_blocks_empty_status(handler, deluge_env, stage):
    state = deluge_env.state
    state.fail_stage = stage
    state.response = {'result': {}, 'error': None}
    state.methods.clear()
    deluge_env.client._get_auth()
    assert stage in state.methods
    handler.db.select.return_value = [torrent_row()]
    handler.worker._clean(deluge_env.client)
    handler.db.action.assert_not_called()
    assert 'core.get_torrent_status' not in state.methods
    state.fail_stage = None
    assert deluge_env.client._get_auth()
    assert deluge_env.client.get_status(HASH) is False


@pytest.mark.parametrize('code,body', [
    (206, {'id': 72, 'error': None, 'result': {}}),
    (200, {'id': 73, 'error': None, 'result': {}}),
    (200, {'error': None, 'result': {}}),
    (200, {'id': 72, 'result': {}}),
    (200, {'id': 72, 'error': None, 'result': deluge_record(hash='b' * 40, is_finished=True)}),
])
def test_deluge_uncorrelated_status_is_unknown(handler, deluge_env, code, body):
    deluge_env.state.raw = json.dumps(body)
    deluge_env.state.status_code = code
    handler.db.select.return_value = [torrent_row()]
    with pytest.raises(DownloadClientConnectionException):
        deluge_env.client.get_status(HASH)
    handler.worker._clean(deluge_env.client)
    handler.db.action.assert_not_called()


@pytest.mark.parametrize('mode', ['queue', 'history'])
@pytest.mark.parametrize('code,section', [
    (206, {'slots': [], 'noofslots': 0}),
    (200, {'slots': [], 'noofslots': 0, 'error': 'unavailable'}),
    (200, {'slots': [], 'noofslots': 0, 'status': False}),
    (200, {'slots': []}),
    (200, {'slots': [queue_slot(str(i)) for i in range(100)]}),
    (200, {'slots': [queue_slot('other')], 'noofslots_total': 0, 'noofslots': 1}),
])
def test_sab_unconfirmed_misses_are_not_removed(handler, sab_env, mode, code, section):
    setattr(sab_env.state, mode, {'status_code': code, 'json': {mode: section}})
    handler.db.select.return_value = [nzb_row()]
    with pytest.raises(DownloadClientConnectionException):
        sab.get_status(NZO_ID)
    handler.worker._clean(sab)
    handler.db.action.assert_not_called()


def test_sab_new_download_after_empty_lookup(handler, sab_env):
    assert sab.get_status('previous') is False
    sab_env.state.queue = {'json': sab_queue([queue_slot()])}
    handler.db.select.return_value = [nzb_row()]
    handler.worker._clean(sab)
    handler.db.action.assert_not_called()
    assert sab_env.state.modes == ['queue', 'history', 'queue']


def test_sab_host_change_cannot_reuse_empty_snapshot(handler, sab_env, monkeypatch, requests_mock):
    assert sab.get_status('previous') is False
    monkeypatch.setattr(sab.app, 'SAB_HOST', 'https://other.example/')
    other = requests_mock.get('https://other.example/api', json=sab_queue([queue_slot()]))
    handler.db.select.return_value = [nzb_row()]
    handler.worker._clean(sab)
    assert other.called
    handler.db.action.assert_not_called()
