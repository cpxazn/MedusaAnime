# coding=utf-8
"""Regression tests for P1 ID-02: a partial TVDB fallback must not look conclusive.

_search_tvdb_candidates used to discard TVDB timeouts and search errors, so a
single surviving exact candidate from one alias could auto-win, or a fully
failed fallback could fall through to title-only ownership inference. An
incomplete fallback must instead route to review/retry without queue admission,
while complete lookups and authoritative IDs keep their existing behavior.
"""
from __future__ import unicode_literals

from types import SimpleNamespace
from unittest.mock import MagicMock

from medusa import app
from medusa.clients.anime import AnimeSeries
from medusa.helpers.anime_matcher import AnimeMatcher
from medusa.indexers.config import INDEXER_TVDBV2
from medusa.server.api.v2 import anime as anime_api
from medusa.server.api.v2.anime import AnimeHandler

import pytest

TITLE = 'Naruto'
SYNONYM = 'Naruto Gaiden'


def _anime(**kwargs):
    defaults = dict(anime_id=1, source='livechart', title_english=TITLE,
                    title_synonyms=[SYNONYM], year=2002)
    defaults.update(kwargs)
    return AnimeSeries(**defaults)


def _candidate(name, tvdb_id=666, firstaired='2002-01-01'):
    return {'id': str(tvdb_id), 'seriesname': name, 'firstaired': firstaired}


@pytest.fixture
def backend(monkeypatch):
    """In-process backend for _add_anime_item with a controllable TVDB search."""
    queue = SimpleNamespace(queue=[], current_item=None)
    queue.addShow = MagicMock(return_value=SimpleNamespace(to_json={'queued': True}))
    monkeypatch.setattr(app, 'show_queue_scheduler', SimpleNamespace(action=queue))

    tvdb = MagicMock()
    tvdb.search.side_effect = lambda title: []
    indexer_api = MagicMock()
    indexer_api.api_params = {}
    indexer_api.indexer.return_value = tvdb
    monkeypatch.setattr(anime_api, 'indexerApi', lambda indexer: indexer_api)

    exact = MagicMock(return_value=[])
    monkeypatch.setattr(AnimeMatcher, 'exact_title_matches', exact)
    monkeypatch.setattr(anime_api, 'find_owned_tvdb_series', lambda tvdb_id: None)
    monkeypatch.setattr(anime_api, 'find_similar_anime', lambda anime, limit=5: [])

    return SimpleNamespace(queue=queue, tvdb=tvdb, indexer_api=indexer_api, exact=exact)


def _add(anime_obj):
    handler = AnimeHandler.__new__(AnimeHandler)
    handler._get_client = lambda source: SimpleNamespace(get_details=lambda anime_id: anime_obj)
    return handler._add_anime_item({'anime_id': anime_obj.anime_id, 'root_dir': '/anime'})


def test_partial_fallback_single_survivor_needs_review(backend):
    # One alias search succeeds with one exact candidate, another alias times out.
    def search(title):
        if title == TITLE:
            return [_candidate(TITLE)]
        raise TimeoutError('TVDB request timed out')
    backend.tvdb.search.side_effect = search

    result = _add(_anime())

    assert result['status'] == 422
    assert result['action'] == 'needs_review'
    assert result['outcome'] == 'needs_review'
    assert 'incomplete' in result['error'].lower()
    assert [candidate['tvdbId'] for candidate in result['candidates']] == [666]
    assert TITLE in result['tvdbLookup']['searchedTitles']
    assert SYNONYM in result['tvdbLookup']['failedTitles']
    backend.queue.addShow.assert_not_called()
    backend.exact.assert_not_called()


def test_all_alias_searches_failed_needs_review(backend):
    backend.tvdb.search.side_effect = TimeoutError('TVDB request timed out')

    result = _add(_anime())

    assert result['status'] == 422
    assert result['action'] == 'needs_review'
    assert 'incomplete' in result['error'].lower()
    assert 'candidates' not in result
    backend.queue.addShow.assert_not_called()
    backend.exact.assert_not_called()


def test_tvdb_init_failure_needs_review(backend, monkeypatch):
    def boom(indexer):
        raise RuntimeError('TVDB API key missing')
    monkeypatch.setattr(anime_api, 'indexerApi', boom)

    result = _add(_anime())

    assert result['status'] == 422
    assert result['action'] == 'needs_review'
    assert 'incomplete' in result['error'].lower()
    assert result['tvdbLookup']['initFailed'] is True
    assert 'TVDB API key missing' in result['tvdbLookup']['initError']
    backend.queue.addShow.assert_not_called()
    backend.exact.assert_not_called()


def test_complete_single_candidate_still_auto_adds(backend):
    def search(title):
        return [_candidate(TITLE)] if title == TITLE else []
    backend.tvdb.search.side_effect = search

    result = _add(_anime())

    assert result['status'] == 201
    assert result['action'] == 'added'
    assert result['outcome'] == 'queued'
    args = backend.queue.addShow.call_args[0]
    assert args[0] == INDEXER_TVDBV2
    assert args[1] == 666
    assert backend.tvdb.search.call_count == 2


def test_complete_empty_fallback_still_uses_title_path(backend):
    # All searches genuinely return zero results: title-only fallback stays as-is.
    result = _add(_anime())

    assert result['status'] == 400
    assert result['action'] == 'mapping_failed'
    assert backend.tvdb.search.call_count == 2
    assert backend.exact.called


def test_authoritative_id_unaffected_by_fallback(backend):
    result = _add(_anime(tvdb_id=666))

    assert result['status'] == 201
    assert result['action'] == 'added'
    assert backend.queue.addShow.call_args[0][1] == 666
    assert backend.indexer_api.indexer.call_count == 0
    backend.exact.assert_not_called()
