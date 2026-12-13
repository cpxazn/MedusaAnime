# coding=utf-8
"""Tests for GuessIt expected_title / expected_group Medusa monkeypatch."""
from __future__ import unicode_literals

import pytest

from medusa import app
from medusa.name_parser import guessit_parser as sut


@pytest.fixture
def punctuated_shows(create_tvshow, monkeypatch):
    shows = [
        create_tvshow(indexerid=2, name='11.22.63'),
        create_tvshow(indexerid=9, name='R-15'),
        create_tvshow(indexerid=19, name='9-1-1'),
    ]
    monkeypatch.setattr(app, 'showList', shows)
    # Options include expected_title lists; clear so titles from this fixture apply.
    sut.guessit_cache.clear()
    return shows


@pytest.mark.parametrize('release_name,expected_title', [
    ('11.22.63.S01E06.720p', '11.22.63'),
    ('R-15.S03E04', 'R-15'),
    ('9-1-1.S01E01.720p.HDTV.x264-GROUP', '9-1-1'),
])
def test_expected_title_keeps_punctuation(punctuated_shows, release_name, expected_title):
    """GuessIt 4 must not space-collapse punctuated expected titles."""
    result = sut.guessit(release_name, cached=False)
    assert result.get('title') == expected_title


def test_expected_group_keeps_punctuation(punctuated_shows):
    """Numeric release groups like 20-40 must keep their hyphen."""
    result = sut.guessit(
        'Show.Name.Season.6.480p.HDTV.H264-20-40.WEB-DL',
        cached=False,
    )
    assert result.get('release_group') == '20-40'


def test_expected_title_with_year_folder_and_s2_does_not_crash(create_tvshow, monkeypatch):
    """Rebulk AppendTags must not mutate shared expected_title tag lists or crash removal."""
    shows = [create_tvshow(indexerid=29, name='Aharen-san wa Hakarenai')]
    monkeypatch.setattr(app, 'showList', shows)
    sut.guessit_cache.clear()

    flat_path = (
        '/media/Anime/Aharen-san wa Hakarenai (2022)/'
        '[SubsPlease] Aharen-san wa Hakarenai S2 - 01 (720p) [E513919D].mkv'
    )
    season_path = (
        '/media/Anime/Aharen-san wa Hakarenai (2022)/Season 02/'
        '[SubsPlease] Aharen-san wa Hakarenai S2 - 01 (720p) [E513919D].mkv'
    )

    for _ in range(3):
        flat_res = sut.guessit(flat_path, options={'show_type': 'anime'}, cached=False)
        season_res = sut.guessit(season_path, options={'show_type': 'anime'}, cached=False)

    assert flat_res.get('episode') == 1
    assert season_res.get('title') == 'Aharen-san wa Hakarenai'
    assert season_res.get('season') == 2
    assert season_res.get('episode') == 1
    assert season_res.get('absolute_episode') == 1


def test_append_tags_does_not_leak_across_calls(create_tvshow, monkeypatch):
    """Repeated parses with expected_title and a year folder must not accumulate tags."""
    from medusa.name_parser.rules import default_api

    path = '/media/Anime/Re-Zero (2016)/[SubsPlease] Re-Zero - 02 (720p).mkv'
    opts = {
        'type': 'episode',
        'implicit': True,
        'show_type': 'anime',
        'episode_prefer_number': True,
        'expected_title': ['Re-Zero'],
    }
    first = [list(m.tags) for m in default_api.rebulk.matches(path, opts).named('title')]
    second = [list(m.tags) for m in default_api.rebulk.matches(path, opts).named('title')]
    third = [list(m.tags) for m in default_api.rebulk.matches(path, opts).named('title')]
    assert first == second == third
