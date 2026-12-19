# coding=utf-8
"""Regression tests for lazy episode pagination."""
from __future__ import unicode_literals

import json

from medusa.tv.series import Series

import pytest


class _FakeEpisode(object):
    """Episode stand-in that records each serialization call."""

    def __init__(self, identifier, air_date, title='', season=1):
        self.identifier = identifier
        self.air_date = air_date
        self.title = title
        self.season = season
        self.serialize_calls = []

    def to_json(self, detailed=True):
        self.serialize_calls.append(detailed)
        data = {
            'identifier': self.identifier,
            'airDate': self.air_date,
            'title': self.title,
        }
        if detailed:
            data['related'] = [{'identifier': '{0}-related'.format(self.identifier)}]
            data['file'] = {
                'location': '/media/Example/{0}.mkv'.format(self.identifier),
                'properPath': '/media/Example/{0}.proper.mkv'.format(self.identifier),
            }
        return data


class _FakeSeries(object):
    """Series stand-in exposing the episode list used by the GET handler."""

    def __init__(self, episodes):
        self.episodes = episodes
        self.seasons_seen = []

    def get_all_episodes(self, season=None):
        self.seasons_seen.append(season)
        if season is None:
            return list(self.episodes)
        return [episode for episode in self.episodes if episode.season == season]


@pytest.fixture
def pagination_env(monkeypatch):
    episodes = [
        _FakeEpisode('e5', '2024-01-02', title='Delta'),
        _FakeEpisode('e1', '2024-01-01', title='Echo'),
        _FakeEpisode('e3', '2024-01-02', title='Charlie'),
        _FakeEpisode('e2', None, title='Bravo'),
        _FakeEpisode('e4', '2024-01-03', title='Alpha'),
    ]
    series = _FakeSeries(episodes)
    monkeypatch.setattr(Series, 'find_by_identifier', lambda identifier, predicate=None: series)
    return series, episodes


def _serialization_deltas(episodes):
    return {episode.identifier: len(episode.serialize_calls) for episode in episodes}


def _deltas_since(episodes, before):
    return {
        episode.identifier: len(episode.serialize_calls) - before[episode.identifier]
        for episode in episodes
    }


@pytest.mark.gen_test
@pytest.mark.parametrize('sort_arg, expected_order', [
    (None, ['e2', 'e1', 'e5', 'e3', 'e4']),
    ('airDate', ['e2', 'e1', 'e5', 'e3', 'e4']),
    ('-airDate', ['e4', 'e5', 'e3', 'e1', 'e2']),
])
async def test_episode_pages_serialize_only_returned_rows_and_keep_boundaries(
        pagination_env, http_client, create_url, auth_headers, sort_arg, expected_order):
    """Default/airDate sorting must be lazy and stable across ties and missing dates."""
    series, episodes = pagination_env
    for page in (1, 2, 3):
        before = _serialization_deltas(episodes)
        params = {'limit': 2, 'page': page, 'detailed': 'true'}
        if sort_arg is not None:
            params['sort'] = sort_arg
        response = await http_client.fetch(
            create_url('/series/tvdb123/episodes', **params), **auth_headers
        )
        payload = json.loads(response.body)
        expected_page = expected_order[(page - 1) * 2:page * 2]

        assert response.code == 200
        assert response.headers['X-Pagination-Count'] == '5'
        assert [item['identifier'] for item in payload] == expected_page
        assert all(item['related'] for item in payload)
        assert all(item['file']['properPath'] for item in payload)
        assert _deltas_since(episodes, before) == {
            identifier: (1 if identifier in expected_page else 0)
            for identifier in _serialization_deltas(episodes)
        }
    assert series.seasons_seen == [None, None, None]


@pytest.mark.gen_test
async def test_explicit_serialized_sort_and_season_filter_still_work(
        pagination_env, http_client, create_url, auth_headers):
    """Sorting by a JSON-only field and season filtering keep their existing behavior."""
    series, episodes = pagination_env
    for episode in episodes:
        episode.season = 2

    response = await http_client.fetch(
        create_url('/series/tvdb123/episodes', sort='title', limit=2, page=2, season=2),
        **auth_headers
    )
    payload = json.loads(response.body)

    assert response.code == 200
    assert series.seasons_seen == [2]
    assert response.headers['X-Pagination-Count'] == '5'
    assert [item['identifier'] for item in payload] == ['e3', 'e5']
