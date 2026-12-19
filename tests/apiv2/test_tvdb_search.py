# coding=utf-8
"""Regression tests for internal/searchIndexersForShowName (P2 MCP-01).

A TVDB failure must never be indistinguishable from "no matches":
- legacy positional tuples stay byte-compatible for existing consumers,
- an opt-in ``responseVersion=2`` maps fields by name (overview is *not* the
  sanitized title; the existing-show association is preserved),
- per-indexer init/search failures survive in ``failedIndexers`` with an
  explicit ``partialFailure`` flag,
- error text is sanitized before it reaches the wire.
"""

import json
from types import SimpleNamespace

from medusa.indexers.base import BaseIndexer
from medusa.indexers.exceptions import IndexerException
from medusa.server.api.v2 import internal

import pytest

TVDB_URL_PREFIX = 'https://www.thetvdb.com/dereferrer/series/'
SHOW_MATCH = {
    'id': 12345,
    'seriesname': 'Sample Show',
    'firstaired': '2019-04-06',
    'network': 'Fox',
    'overview': 'A sample overview.',
}
V2_PARAMS = {'responseVersion': '2'}


class FakeIndexerClient:
    """Stand-in for an initialized indexer API object."""

    def __init__(self, name, shows, search_error=None):
        """Store canned search behavior."""
        self.name = name
        self._shows = shows
        self._search_error = search_error

    def __getitem__(self, term):
        """Return canned results, or raise the configured search failure."""
        if self._search_error:
            raise self._search_error
        return list(self._shows)


class FakeIndexer:
    """Stand-in for one indexerApi() registry entry."""

    def __init__(self, name, shows=None, init_error=None, search_error=None):
        """Store canned init/search behavior for this indexer."""
        self.name = name
        self.api_params = {}
        self.config = {'show_url': TVDB_URL_PREFIX}
        self._init_error = init_error
        self._shows = shows or []
        self._search_error = search_error

    def indexer(self, **kwargs):
        """Simulate indexer initialization success or failure."""
        if self._init_error:
            raise self._init_error
        return FakeIndexerClient(self.name, self._shows, self._search_error)


class FakeIndexerApi:
    """Stand-in for medusa.indexers.api.indexerApi."""

    def __init__(self, indexers):
        """Register fake indexers by id."""
        self.indexers = dict((indexer_id, fake.name) for indexer_id, fake in indexers.items())
        self.config = {'langabbv_to_id': {'en': 7}}
        self._indexers = indexers

    def __call__(self, indexer_id=None):
        """Return the registry for no id, otherwise the specific indexer."""
        if not indexer_id:
            return self
        return self._indexers[indexer_id]


def associated_show():
    """A library show associated with the TVDB result id via externals."""
    return SimpleNamespace(externals={'tvdb_id': 12345}, indexer_name='tvdb', series_id=12345)


@pytest.fixture
def install_indexers(monkeypatch):
    """Route the endpoint through fakes for exactly the configured indexers."""
    def install(indexers, show_list=()):
        """Install fake indexers and a fake library listing."""
        monkeypatch.setattr(internal, 'indexerApi', FakeIndexerApi(indexers))
        monkeypatch.setattr(internal.app, 'showList', list(show_list), raising=False)
    return install


@pytest.fixture
def search(http_client, create_url, auth_headers):
    """Issue a searchIndexersForShowName request; return (status, parsed body)."""
    async def do_search(extra_params=None, indexer_id='1'):
        """Build the query string and fetch the endpoint."""
        params = {'query': 'SampleShow', 'indexerId': indexer_id, 'language': 'en'}
        params.update(extra_params or {})
        response = await http_client.fetch(
            create_url('/internal/searchIndexersForShowName', **params),
            raise_error=False, **auth_headers)
        return response.code, json.loads(response.body.decode('utf-8'))
    return do_search


# ------------------------------------------------------------- legacy wire --

@pytest.mark.gen_test
async def test_legacy_positional_contract_unchanged(install_indexers, search):
    """Slot 7 stays a sanitized title and slot 8 an association for legacy consumers."""
    install_indexers({1: FakeIndexer('TVDB', shows=[SHOW_MATCH])})

    status, body = await search()

    assert status == 200
    assert body['results'] == [[
        'TVDB', 1, TVDB_URL_PREFIX, 12345, 'Sample Show', '2019-04-06', 'Fox', 'Sample Show', False]]
    assert 'A sample overview.' not in json.dumps(body)
    assert 'failedIndexers' not in body


@pytest.mark.gen_test
async def test_legacy_reports_existing_association(install_indexers, search):
    """The existing-show association remains in legacy slot 8."""
    install_indexers({1: FakeIndexer('TVDB', shows=[SHOW_MATCH])}, show_list=[associated_show()])

    status, body = await search()

    assert status == 200
    assert body['results'][0][8] == ['tvdb', 12345]


@pytest.mark.gen_test
async def test_legacy_reports_failed_indexers_on_init_failure(install_indexers, search):
    """An initialization failure keeps structured failure info, never silently []."""
    install_indexers({1: FakeIndexer('TVDB', init_error=IndexerException('TVDB unavailable'))})

    status, body = await search()

    assert status == 200
    assert body['results'] == []
    assert len(body['failedIndexers']) == 1
    failure = body['failedIndexers'][0]
    assert failure['indexerId'] == 1
    assert failure['indexerName'] == 'TVDB'
    assert 'initialization failed' in failure['error']


@pytest.mark.gen_test
async def test_legacy_reports_failed_indexers_on_search_failure(install_indexers, search):
    """A search-phase exception is reported even though init succeeded."""
    install_indexers({1: FakeIndexer('TVDB', shows=[SHOW_MATCH],
                                     search_error=IndexerException('search failed'))})

    status, body = await search()

    assert status == 200
    assert body['results'] == []
    assert 'search failed' in body['failedIndexers'][0]['error']


@pytest.mark.gen_test
async def test_legacy_error_text_redacts_credentials(install_indexers, search):
    """Credential-like values in indexer exceptions must not reach the wire."""
    install_indexers({1: FakeIndexer(
        'TVDB', init_error=IndexerException('rejected: apikey=SECRETVALUE123 token=ABCDEF'))})

    status, body = await search()

    assert status == 200
    assert 'SECRETVALUE123' not in json.dumps(body)
    assert 'ABCDEF' not in json.dumps(body)
    assert 'initialization failed' in body['failedIndexers'][0]['error']


# ---------------------------------------------------------------- routing --

@pytest.mark.gen_test
async def test_unknown_response_version_rejected(install_indexers, search):
    """A typo'd responseVersion must fail loudly, not silently downgrade."""
    install_indexers({1: FakeIndexer('TVDB', shows=[SHOW_MATCH])})

    status, body = await search(extra_params={'responseVersion': '3'})

    assert status == 400
    assert 'responseVersion' in body['error']


# --------------------------------------------------------- versioned wire --

@pytest.mark.gen_test
async def test_v2_maps_fields_by_name(install_indexers, search):
    """responseVersion=2 returns named fields with a real overview and url."""
    install_indexers({1: FakeIndexer('TVDB', shows=[SHOW_MATCH])})

    status, body = await search(extra_params=V2_PARAMS)

    assert status == 200
    assert body['responseVersion'] == 2
    assert body['results'] == [{
        'indexer': 'TVDB',
        'indexerId': 1,
        'url': TVDB_URL_PREFIX + '12345',
        'id': 12345,
        'seriesName': 'Sample Show',
        'firstAired': '2019-04-06',
        'network': 'Fox',
        'overview': 'A sample overview.',
        'sanitizedTitle': 'Sample Show',
        'existingShow': None,
    }]
    assert body['failedIndexers'] == []
    assert body['partialFailure'] is False


@pytest.mark.gen_test
async def test_v2_existing_association_named(install_indexers, search):
    """The existing-show association survives as a named structure."""
    install_indexers({1: FakeIndexer('TVDB', shows=[SHOW_MATCH])}, show_list=[associated_show()])

    status, body = await search(extra_params=V2_PARAMS)

    assert status == 200
    assert body['results'][0]['existingShow'] == {'indexerName': 'tvdb', 'seriesId': 12345}


@pytest.mark.gen_test
async def test_v2_sparse_show_fields_tolerated(install_indexers, search):
    """Optional indexer fields degrade to documented placeholders, not errors."""
    install_indexers({1: FakeIndexer('TVDB', shows=[{'id': 999, 'seriesname': 'Bare Show'}])})

    status, body = await search(extra_params=V2_PARAMS)

    assert status == 200
    entry = body['results'][0]
    assert entry['firstAired'] == 'N/A'
    assert entry['network'] == 'N/A'
    assert entry['overview'] == ''
    assert entry['url'] == TVDB_URL_PREFIX + '999'
    assert entry['sanitizedTitle'] == 'Bare Show'


@pytest.mark.gen_test
async def test_v2_confirmed_empty_success(install_indexers, search):
    """Empty success is explicit: no results and no failures."""
    install_indexers({1: FakeIndexer('TVDB', shows=[])})

    status, body = await search(extra_params=V2_PARAMS)

    assert status == 200
    assert body['results'] == []
    assert body['failedIndexers'] == []
    assert body['partialFailure'] is False


@pytest.mark.gen_test
async def test_v2_init_failure_differs_from_empty_success(install_indexers, search):
    """Total failure keeps per-indexer structured, sanitized errors."""
    install_indexers({1: FakeIndexer(
        'TVDB', init_error=IndexerException('apikey=SECRETVALUE123 init failed'))})

    status, body = await search(extra_params=V2_PARAMS)

    assert status == 200
    assert body['results'] == []
    assert body['partialFailure'] is True
    assert body['failedIndexers'][0]['indexerId'] == 1
    assert 'initialization failed' in body['failedIndexers'][0]['error']
    assert 'SECRETVALUE123' not in json.dumps(body)


@pytest.mark.gen_test
async def test_v2_search_error_recorded(install_indexers, search):
    """Unexpected search-phase exceptions surface as sanitized failures."""
    install_indexers({1: FakeIndexer('TVDB', shows=[SHOW_MATCH],
                                     search_error=RuntimeError('unexpected 500'))})

    status, body = await search(extra_params=V2_PARAMS)

    assert status == 200
    assert body['partialFailure'] is True
    assert 'search failed' in body['failedIndexers'][0]['error']


@pytest.mark.gen_test
async def test_v2_partial_failure_mixed_indexers(install_indexers, search):
    """Partial failure: successful results plus the failed indexer, side by side."""
    install_indexers({
        1: FakeIndexer('TVDB', shows=[SHOW_MATCH]),
        2: FakeIndexer('Broken', init_error=IndexerException('gone')),
    })

    status, body = await search(extra_params=V2_PARAMS, indexer_id='0')

    assert status == 200
    assert [result['indexerId'] for result in body['results']] == [1]
    assert body['partialFailure'] is True
    assert [failure['indexerId'] for failure in body['failedIndexers']] == [2]


@pytest.mark.gen_test
async def test_real_indexer_empty_search(install_indexers, search, monkeypatch):
    """Use actual zero-hit exception conversion rather than returning an empty iterable."""
    client = SimpleNamespace(name='TVDB', search=lambda term: None)
    monkeypatch.setattr(FakeIndexerClient, '__getitem__', lambda self, term: BaseIndexer._get_series(client, term))
    install_indexers({1: FakeIndexer('TVDB')})
    status, body = await search(V2_PARAMS)
    assert status == 200
    assert body['results'] == body['failedIndexers'] == []
    assert body['partialFailure'] is False


@pytest.mark.gen_test
async def test_opaque_error(install_indexers, search, caplog):
    """Never copy upstream credentials into responses or handler log messages."""
    error = RuntimeError('Authorization: Bearer *** https://user:***@host/?access_token=dummy123')
    install_indexers({1: FakeIndexer('TVDB', search_error=error)})
    status, body = await search(V2_PARAMS)
    assert status == 200 and body['failedIndexers']
    assert 'dummy123' not in json.dumps(body) + caplog.text
