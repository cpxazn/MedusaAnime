# coding=utf-8
"""Tests for medusa.clients.myanimelist."""
from __future__ import unicode_literals

from unittest.mock import MagicMock

from medusa.clients.myanimelist import MyAnimeListClient

import pytest


def test_search_api_maps_enriched_fields():
    client = MyAnimeListClient.__new__(MyAnimeListClient)
    client.use_official_api = True
    client._api_get = MagicMock(return_value={
        'data': [
            {
                'node': {
                    'id': 42,
                    'title': 'Naruto',
                    'alternative_titles': {
                        'en': 'Naruto English',
                        'ja': 'ナルト',
                        'synonyms': ['NARUTO'],
                    },
                    'main_picture': {'large': 'https://example.test/naruto.jpg'},
                    'start_date': '2002-10-03',
                    'synopsis': 'A ninja story.',
                    'mean': 7.99,
                    'num_list_users': 1000,
                    'media_type': 'tv',
                    'status': 'finished_airing',
                    'genres': [{'name': 'Action'}],
                    'num_episodes': 220,
                    'start_season': {'year': 2002, 'season': 'fall'},
                    'average_episode_duration': 1440,
                    'studios': [{'name': 'Pierrot'}],
                }
            }
        ]
    })

    results = client._search_api('naruto', limit=5)

    assert len(results) == 1
    anime = results[0]
    assert anime.anime_id == 42
    assert anime.mal_id == 42
    assert anime.title_english == 'Naruto English'
    assert anime.title_romanji == 'Naruto'
    assert anime.title_japanese == 'ナルト'
    assert anime.title_synonyms == ['NARUTO']
    assert anime.image_url == 'https://example.test/naruto.jpg'
    assert anime.year == 2002
    assert anime.season == 'FALL'
    assert anime.episodes == 220
    assert anime.episode_duration_minutes == 24
    assert anime.score == 7.99
    assert anime.num_list_users == 1000
    assert anime.anime_type == 'TV'
    assert anime.status == 'finished'
    assert anime.genres == ['Action']
    assert anime.studios == ['Pierrot']

    _, kwargs = client._api_get.call_args
    assert kwargs['params']['limit'] == 5
    assert 'alternative_titles' in kwargs['params']['fields']


def test_search_api_returns_none_when_official_api_disabled():
    client = MyAnimeListClient.__new__(MyAnimeListClient)
    client.use_official_api = False

    assert client._search_api('naruto') is None


def test_search_api_stops_at_the_requested_result_limit():
    client = MyAnimeListClient.__new__(MyAnimeListClient)
    client.use_official_api = True

    def page(url, params):
        offset = params['offset']
        count = 100
        return {
            'data': [
                {'node': {'id': offset + index + 1, 'title': 'Show {0}'.format(offset + index + 1)}}
                for index in range(count)
            ],
            'paging': {
                'next': 'https://api.myanimelist.net/v2/anime?offset=100&limit=100'
            } if offset == 0 else {},
        }

    client._api_get = MagicMock(side_effect=page)
    results = client._search_api('naruto', limit=150)

    assert len(results) == 150
    assert client._api_get.call_count == 2
    assert [call.kwargs['params']['offset'] for call in client._api_get.call_args_list] == [0, 100]
    assert all(call.kwargs['params']['limit'] == 100 for call in client._api_get.call_args_list)


def test_search_api_page_cap_prevents_duplicate_result_paging():
    client = MyAnimeListClient.__new__(MyAnimeListClient)
    client.use_official_api = True

    def page(url, params):
        offset = params['offset']
        return {
            'data': [{'node': {'id': 1, 'title': 'Duplicate'}} for _ in range(100)],
            'paging': {'next': 'https://api.myanimelist.net/v2/anime?offset={0}&limit=100'.format(offset + 100)},
        }

    client._api_get = MagicMock(side_effect=page)
    with pytest.raises(RuntimeError, match='Incomplete MyAnimeList list'):
        client._search_api('naruto', limit=150)

    assert client._api_get.call_count == 2


def test_search_api_budget_returns_bounded_partial_catalog_with_unique_progress():
    client = MyAnimeListClient.__new__(MyAnimeListClient)
    client.use_official_api = True
    page_sizes = [99, 100]

    def page(url, params):
        offset = params['offset']
        size = page_sizes.pop(0)
        ids = range(offset + 1, offset + size + 1)
        next_offset = offset + size
        return {
            'data': [{'node': {'id': anime_id, 'title': 'Show {0}'.format(anime_id)}}
                     for anime_id in ids],
            'paging': {
                'next': 'https://api.myanimelist.net/v2/anime?offset={0}&limit=100'.format(next_offset)
            },
        }

    client._api_get = MagicMock(side_effect=page)
    results = client._search_api('naruto', limit=200)

    assert len(results) == 199
    assert client._api_get.call_count == 2
    assert [call.kwargs['params']['offset'] for call in client._api_get.call_args_list] == [0, 99]
