# coding=utf-8
"""Test anime release numbering with scene aliases, XEM and indexer fallbacks."""
from __future__ import unicode_literals

import guessit

from medusa.name_parser.parser import NameParser

import pytest


@pytest.mark.parametrize('p', [
    {
        'name': u'[HorribleSubs] Cardcaptor Sakura Clear Card - 08 [720p].mkv',
        'indexer_id': 1,
        'indexer': 70668,
        'indexer_ep_season': 4,
        'indexer_ep_episodes': 8,
        'indexer_incorrect_absolute_ep_season': 1,
        'indexer_incorrect_absolute_ep_episodes': 8,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', 2),
            ('medusa.scene_numbering.get_abs_number', 78),
            ('medusa.helpers.get_all_episodes_from_absolute_number', (4, [8]))
        ],
        'series_info':{
            'name': u'Cardcaptor Sakura',
            'is_scene': True
        },
        'expected': ([8], [4], [78]),
    },
    {
        'name': u'[BakedFish].Cardcaptor.Sakura:.Clear.Card-hen.-.08.[720p][AAC]',
        'indexer_id': 1,
        'indexer': 70668,
        'indexer_ep_season': 4,
        'indexer_ep_episodes': 8,
        'indexer_incorrect_absolute_ep_season': 1,
        'indexer_incorrect_absolute_ep_episodes': 8,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', 2),
            ('medusa.scene_numbering.get_abs_number', 78),
            ('medusa.helpers.get_all_episodes_from_absolute_number', (4, [8]))
        ],
        'series_info': {
            'name': u'Cardcaptor Sakura',
            'is_scene': True
        },
        'expected': ([8], [4], [78]),
    },
    {
        'name': u'(Hi10).Cardcaptor.Sakura.-.08.(BD.1080p).(deanzel).(DualA).(4410B9A7)',
        'indexer_id': 1,
        'indexer': 70668,
        'indexer_ep_season': 4,
        'indexer_ep_episodes': 8,
        'indexer_incorrect_absolute_ep_season': 1,
        'indexer_incorrect_absolute_ep_episodes': 8,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', None),
            ('medusa.scene_numbering.get_abs_number', 8),
            ('medusa.helpers.get_all_episodes_from_absolute_number', (1, [8]))
        ],
        'series_info': {
            'name': u'Cardcaptor Sakura',
            'is_scene': True
        },
        'expected': ([8], [1], [8]),
    },
    # Jojo last episode of tvdb season 1. episode 26.
    {
        'name': u"JoJo's.Bizarre.Adventure.(2012).EP.26.The.Ascendant.One.(BD.AVC.1080p.FLAC.AC3).[Dual.Audio].[ACD1301E]",
        'indexer_id': 1,
        'indexer': 262954,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', None),
            ('medusa.scene_numbering.get_abs_number', 26),
            ('medusa.helpers.get_all_episodes_from_absolute_number', (1, [26]))
        ],
        'series_info': {
            'name': u"JoJo's.Bizarre.Adventure.(2012)",
            'is_scene': True
        },
        'expected': ([26], [1], [26]),
    },
    # Jojo last episode of tvdb season 1. episode 26.
    {
        'name': u"[HorribleSubs].JoJo's.Bizarre.Adventure.-.Stardust.Crusaders.Egypt.Arc.-.26.[1080p]",
        'indexer_id': 1,
        'indexer': 262954,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', 3),
            ('medusa.scene_numbering.get_abs_number', 52),
            ('medusa.helpers.get_all_episodes_from_absolute_number', (2, [26]))
        ],
        'series_info': {
            'name': u"JoJo's Bizarre Adventure",
            'is_scene': True
        },
        'expected': ([26], [2], [52]),
    },
    # Jojo last episode of tvdb season 1. episode 26.
    {
        'name': u"[HorribleSubs].JoJo's.Bizarre.Adventure.-.Diamond.is.Unbreakable.-.26.[1080p]",
        'indexer_id': 1,
        'indexer': 262954,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', 4),
            ('medusa.scene_numbering.get_abs_number', 100),
            ('medusa.helpers.get_all_episodes_from_absolute_number', (3, [26]))
        ],
        'series_info': {
            'name': u"JoJo's Bizarre Adventure",
            'is_scene': True
        },
        'expected': ([26], [3], [100]),
    },
    # Ajin season 2, ep 13 using a S0xE0x format.
    {
        'name': u'[Ajin2.com].Ajin.Season.2.Episode.13.[End].[720p].[Subbed]',
        'indexer_id': 1,
        'indexer': 300835,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', None),
            ('medusa.scene_numbering.get_numbering', (2, 13)),
            ('medusa.scene_numbering.get_abs_number', 26),
        ],
        'series_info': {
            'name': 'Ajin',
            'is_scene': True
        },
        'expected': ([13], [2], [26]),
    },
    # Ajin season 2, ep 13 using a S0xE0x format.
    {
        'name': u'[DragsterPS].AJIN.Demi-Human.S02E13.[1080p].[Multi-Audio].[Multi-Subs].[B2041D7E]',
        'indexer_id': 1,
        'indexer': 300835,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', None),
            ('medusa.scene_numbering.get_numbering', (2, 13)),
            ('medusa.scene_numbering.get_abs_number', 26),
        ],
        'series_info': {
            'name': 'Ajin',
            'is_scene': True
        },
        'expected': ([13], [2], [26]),
    },
    # Anime show, no scene names, no scene numbering.
    {
        'name': u'[Chotab].Dragon.Ball.Super.-.002.(BD.Hi10P.1080p).-.To.the.Promised.Resort!.Vegeta.Goes.on.a.Family.Trip!.[3814D4D3]',
        'indexer_id': 1,
        'indexer': 295068,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', None),
            ('medusa.scene_numbering.get_abs_number', 2),
            ('medusa.helpers.get_all_episodes_from_absolute_number', (1, [2]))
        ],
        'series_info': {
            'name': 'Dragon Ball Super',
            'is_scene': False
        },
        'expected': ([2], [1], [2]),
    },
    # Anime show, season scene name with one alias, with scene numbering. Using the season scene name.
    {
        'name': u"[HorribleSubs] JoJo's Bizarre Adventure - Stardust Crusaders - 12 [1080p].mkv",
        'indexer_id': 1,
        'indexer': 262954,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', 2),
            ('medusa.scene_numbering.get_abs_number', 38),
            ('medusa.helpers.get_all_episodes_from_absolute_number', (2, [12])),
        ],
        'series_info': {
            'name': u"JoJo's Bizarre Adventure",
            'is_scene': True
        },
        'expected': ([12], [2], [38]),
    },
    {
        'name': u"[HorribleSubs] JoJo's Bizarre Adventure - Stardust Crusaders - 12 [1080p].mkv",
        'indexer_id': 1,
        'indexer': 262954,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', 2),
            ('medusa.scene_numbering.get_abs_number', 38),
            ('medusa.helpers.get_all_episodes_from_absolute_number', (2, [12])),
        ],
        'series_info': {
            'name': u"JoJo's Bizarre Adventure",
            'is_scene': False
        },
        'expected': ([12], [2], [38]),
    },
    # Anime show, season scene name with two aliases because it's parsing the full path inc the show folder,
    # with scene numbering. Using the season scene name.
    {
        'name': r"JoJo's Bizarre Adventure (2012)\Season 02\[HorribleSubs] JoJo's Bizarre Adventure - Stardust Crusaders - 12 [1080p].mkv",
        'indexer_id': 1,
        'indexer': 262954,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', 2),
            ('medusa.scene_numbering.get_numbering', (2, 12)),
            ('medusa.scene_numbering.get_abs_number', 38),
        ],
        'series_info': {
            'name': u"JoJo's Bizarre Adventure",
            'is_scene': True
        },
        'expected': ([12], [2], [38]),
    },
    # Anime show, released as pseudo-absolute by scene
    {
        'name': 'One.Piece.S01E43.iTALiAN.PDTV.x264-iDiB',
        'indexer_id': 1,
        'indexer': 81797,
        'mocks': [
            ('medusa.scene_exceptions.get_season_from_name', None),
            ('medusa.scene_numbering.get_numbering', (3, 13)),
            ('medusa.scene_numbering.get_abs_number', 43),
        ],
        'series_info': {
            'name': 'One Piece',
            'is_scene': True
        },
        'expected': ([13], [3], [43]),
    },

])
def test_anime_parsing(p, create_tvshow, monkeypatch_function_return):
    """Parse release names using the configured fallbacks when there is no manual override."""
    monkeypatch_function_return([('medusa.scene_numbering.get_custom_numbering', None)] + p['mocks'])

    parser = NameParser()
    guess = guessit.guessit(p['name'], dict(show_type='anime'))
    result = parser.to_parse_result(p['name'], guess)

    # confirm passed in show object indexer id matches result show object indexer id
    result.series = create_tvshow(name=p['series_info']['name'])
    result.series.scene = p['series_info']['is_scene']

    actual = parser._parse_anime(result)

    expected = p['expected']

    assert expected == actual


def test_parse_anime_preserves_scene_season_for_absolute_release(create_tvshow, monkeypatch):
    """Preserve explicit scene_season when resolving anime absolute releases."""
    parser = NameParser()
    series = create_tvshow(name='AnimeShow')
    series.scene = False

    custom_calls = []
    abs_calls = []

    monkeypatch.setattr(
        'medusa.scene_numbering.get_custom_numbering',
        lambda s, ep, season: custom_calls.append((ep, season)) or None,
    )
    monkeypatch.setattr(
        'medusa.scene_numbering.get_abs_number',
        lambda s, ep, season: abs_calls.append((ep, season)) or (13 if (season, ep) == (2, 1) else None),
    )
    monkeypatch.setattr(
        'medusa.helpers.get_all_episodes_from_absolute_number',
        lambda s, abs_list: (2, [1]) if abs_list == [13] else (1, abs_list),
    )

    name = '/media/AnimeShow (2022)/Season 02/[SubsPlease] AnimeShow S2 - 01 (720p).mkv'
    guess = guessit.guessit(name, dict(show_type='anime'))
    result = parser.to_parse_result(name, guess)
    result.series = series

    actual = parser._parse_anime(result)

    assert actual == ([1], [2], [13])
    assert custom_calls == [(1, 2)]
    assert abs_calls == [(1, 2)]


def test_parse_anime_continuous_absolute_in_season_folder_falls_back(create_tvshow, monkeypatch):
    """Continuous absolute numbers in a Season NN folder fall back to the raw absolute number."""
    parser = NameParser()
    series = create_tvshow(name='My Hero Academia')
    series.scene = False

    monkeypatch.setattr('medusa.scene_numbering.get_custom_numbering', lambda s, ep, season: None)
    monkeypatch.setattr('medusa.scene_numbering.get_abs_number', lambda s, ep, season: None)
    monkeypatch.setattr(
        'medusa.helpers.get_all_episodes_from_absolute_number',
        lambda s, abs_list: (8, [1]) if abs_list == [160] else (None, []),
    )

    name = '/media/Boku no Hero Academia (2016)/Season 08/[SubsPlease] Boku no Hero Academia - 160 (1080p).mkv'
    guess = guessit.guessit(name, dict(show_type='anime'))
    result = parser.to_parse_result(name, guess)
    result.series = series

    actual = parser._parse_anime(result)

    assert actual == ([1], [8], [160])


def test_parse_anime_two_digit_continuous_absolute_in_season_folder(create_tvshow, monkeypatch):
    """Two-digit continuous absolute numbers in Season 02+ resolve via absolute lookup when SxxEyy is missing."""
    parser = NameParser()
    series = create_tvshow(name='Kaiju No. 8')
    series.scene = False

    monkeypatch.setattr('medusa.scene_numbering.get_custom_numbering', lambda s, ep, season: None)
    monkeypatch.setattr('medusa.scene_numbering.get_abs_number', lambda s, ep, season: None)
    monkeypatch.setattr('medusa.scene_numbering.get_numbering', lambda s, ep, season, check_custom=True: (season, ep))
    monkeypatch.setattr(
        'medusa.helpers.get_all_episodes_from_absolute_number',
        lambda s, abs_list: (2, [1]) if abs_list == [13] else (None, []),
    )

    name = '/media/Kaijuu 8-gou (2024)/Season 02/[SubsPlease] Kaijuu 8-gou - 13 (720p) [FF3750BB].mkv'
    guess = guessit.guessit(name, dict(show_type='anime'))
    result = parser.to_parse_result(name, guess)
    result.series = series

    assert result.ab_episode_numbers == []
    assert parser._parse_anime(result) == ([1], [2], [13])


def test_parse_anime_preserves_valid_seasonal_episode_in_season_folder(create_tvshow, monkeypatch):
    """Do not reinterpret a valid seasonal episode (e.g. S02E13 exists on indexer) as absolute."""
    parser = NameParser()
    series = create_tvshow(name='Uzaki-chan Wants to Hang Out!')
    series.scene = False

    monkeypatch.setattr('medusa.scene_numbering.get_custom_numbering', lambda s, ep, season: None)
    monkeypatch.setattr(
        'medusa.scene_numbering.get_abs_number',
        lambda s, ep, season: 25 if (season, ep) == (2, 13) else None,
    )
    monkeypatch.setattr('medusa.scene_numbering.get_numbering', lambda s, ep, season, check_custom=True: (season, ep))
    monkeypatch.setattr(
        'medusa.helpers.get_all_episodes_from_absolute_number',
        lambda s, abs_list: (2, [1]) if abs_list == [13] else (None, []),
    )

    name = '/media/Uzaki-chan/Season 02/[Anime Time] Uzaki-chan Wants to Hang Out! Double - 13.mkv'
    guess = guessit.guessit(name, dict(show_type='anime'))
    result = parser.to_parse_result(name, guess)
    result.series = series

    assert parser._parse_anime(result) == ([13], [2], [25])


def test_parse_anime_explicit_sxxeyy_tag_not_remapped_to_absolute(create_tvshow, monkeypatch):
    """Explicit S02E13 in the basename is never reinterpreted as an absolute number."""
    parser = NameParser()
    series = create_tvshow(name='Kaiju No. 8')
    series.scene = False

    monkeypatch.setattr('medusa.scene_numbering.get_custom_numbering', lambda s, ep, season: None)
    monkeypatch.setattr('medusa.scene_numbering.get_abs_number', lambda s, ep, season: None)
    monkeypatch.setattr('medusa.scene_numbering.get_numbering', lambda s, ep, season, check_custom=True: (season, ep))
    monkeypatch.setattr(
        'medusa.helpers.get_all_episodes_from_absolute_number',
        lambda s, abs_list: (2, [1]) if abs_list == [13] else (None, []),
    )

    name = '/media/Kaijuu 8-gou (2024)/Season 02/[Group] Kaijuu 8-gou - S02E13 (720p).mkv'
    guess = guessit.guessit(name, dict(show_type='anime'))
    result = parser.to_parse_result(name, guess)
    result.series = series

    assert parser._parse_anime(result) == ([13], [2], [])
