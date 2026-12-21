# coding=utf-8
"""Resolve anime library identity separately from title suggestions."""
from __future__ import unicode_literals

import logging
import re
import unicodedata
from difflib import SequenceMatcher
from functools import cached_property
from typing import List, Optional, Tuple

from medusa import scene_exceptions
from medusa.clients.anime import AnimeSeries
from medusa.indexers.config import INDEXER_TVDBV2
from medusa.logger.adapters.style import BraceAdapter
from medusa.scene_exceptions import get_all_scene_exceptions
from medusa.show.recommendations.recommended import cached_aid_to_tvdb, positive_id
from medusa.tv.series import Series, SeriesIdentifier

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

_GENERIC_TOKENS = frozenset(('a', 'an', 'and', 'black', 'of', 'the', 'to'))


def title_tokens(title):
    """Normalize case and punctuation without losing Unicode word boundaries."""
    return tuple(re.findall(r'[^\W_]+', unicodedata.normalize('NFC', title or '').casefold()))


def anime_titles(anime):
    """Return the catalogue's titles and aliases, not generated abbreviations."""
    return (anime.title_english, anime.title_romanji, anime.title_japanese,
            anime.display_title, *(anime.title_synonyms or ()))


def external_id_conflicts(anime):
    """Return external ID fields the source page left ambiguous."""
    return tuple(getattr(anime, 'external_id_conflicts', ()) or ())


def mapped_tvdb_id(anime):
    """Use a catalogue TVDB ID or existing AniDB cross-reference."""
    tvdb_id = positive_id(anime.tvdb_id)
    if tvdb_id is not None:
        return tvdb_id
    anidb_id = positive_id(anime.anidb_id)
    if anidb_id and 'anidb_id' not in external_id_conflicts(anime):
        try:
            return positive_id(cached_aid_to_tvdb(anidb_id))
        except Exception as error:
            log.debug('AniDB mapping failed for ID {aid}: {error}', aid=anidb_id, error=error)
            return None
    return None


def find_owned_tvdb_series(tvdb_id):
    """Find a library series by its TVDB identity, including non-anime entries."""
    return Series.find_by_identifier(SeriesIdentifier(INDEXER_TVDBV2, int(tvdb_id)))


class AnimeMatcher:
    """Find confirmed library entries or separately rank possible suggestions."""

    _library_cache = None

    @cached_property
    def _title_index(self):
        """Reuse normalized positions, not Series instances or ownership decisions."""
        shows = Series.find_series(predicate=lambda s: s.is_anime)
        library = tuple((id(show), getattr(show, 'indexer', None),
                         getattr(show, 'series_id', getattr(show, 'indexerid', None)),
                         show.title, show.name) for show in shows)
        # Scene refreshes publish their revision under this same reentrant lock.
        with scene_exceptions.exceptions_cache_lock:
            revision = (library, scene_exceptions.exceptions_cache_revision)
            cached = self._library_cache
            if cached and cached[0] == revision:
                _, mutable_aliases, index = cached
                if all(tuple(alias.title for alias in aliases) == titles for aliases, titles in mutable_aliases):
                    return shows, index

            index = {}
            mutable_aliases = []
            for position, show in enumerate(shows):
                aliases = get_all_scene_exceptions(show).get(-1, ())
                titles = tuple(alias.title for alias in aliases)
                # Native TitleExceptions are immutable. Other alias objects may
                # be edited in place without a scene cache refresh.
                if any(not isinstance(alias, scene_exceptions.TitleException) for alias in aliases):
                    mutable_aliases.append((aliases, titles))
                for name in {*library[position][-2:], *titles}:
                    tokens = title_tokens(name)
                    if tokens:
                        index.setdefault(tokens, set()).add(position)
            AnimeMatcher._library_cache = (revision, mutable_aliases, index)
            return shows, index

    def exact_title_matches(self, anime: AnimeSeries) -> List[Series]:
        """Keep library order and count each show once, even with multiple matching aliases."""
        titles = {tokens for title in anime_titles(anime) if (tokens := title_tokens(title))}
        if not titles:
            return []
        shows, index = self._title_index
        candidates = set().union(*(index.get(title, ()) for title in titles))
        ordered = (shows[position] for position in sorted(candidates))
        return [show for show in ordered
                if not anime.year or not show.start_year or anime.year == show.start_year]

    def match_anime_to_show(self, anime: AnimeSeries) -> Optional[Series]:
        """Match by ID, or absent an ID, by a unique exact title or series alias."""
        tvdb_id = mapped_tvdb_id(anime)
        if tvdb_id:
            # An ID that is not owned is not a reason to fall back to a title.
            return find_owned_tvdb_series(tvdb_id)
        if external_id_conflicts(anime):
            # Ambiguous cross-references need review, never title inference.
            return None
        matches = self.exact_title_matches(anime)
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _score_tokens(left, right):
        """Score pre-tokenized exact titles, whole-token prefixes and close spellings."""
        if not left or not right:
            return 0.0
        if left == right:
            return 1.0
        short, long = sorted((left, right), key=len)
        if long[:len(short)] == short and set(short) - _GENERIC_TOKENS:
            return 0.85
        shared = (set(left) & set(right)) - _GENERIC_TOKENS
        if shared:
            ratio = SequenceMatcher(None, ' '.join(left), ' '.join(right), autojunk=False).ratio()
            if ratio >= 0.90:
                return ratio
        return 0.0

    @classmethod
    def _suggestion_score(cls, first, second):
        """Score exact titles, whole-token prefixes and close token-aware spellings."""
        return cls._score_tokens(title_tokens(first), title_tokens(second))

    def find_similar_shows(self, anime: AnimeSeries, limit: int = 10) -> List[Tuple[Series, float]]:
        """Rank suggestions only; the score never establishes library identity."""
        candidate_tokens = list({tokens for title in anime_titles(anime) if (tokens := title_tokens(title))})
        if not candidate_tokens:
            return []
        matches = []
        for show in Series.find_series(predicate=lambda s: s.is_anime):
            show_tokens = title_tokens(show.title)
            if not show_tokens:
                continue
            score = max(self._score_tokens(tokens, show_tokens) for tokens in candidate_tokens)
            if score:
                matches.append((show, score))
        return sorted(matches, key=lambda match: -match[1])[:limit]


def match_anime_to_show(anime: AnimeSeries) -> Optional[Series]:
    """Return a confirmed library match, never a fuzzy suggestion."""
    return AnimeMatcher().match_anime_to_show(anime)


def find_similar_anime(anime: AnimeSeries, limit: int = 10) -> List[Tuple[Series, float]]:
    """Return ranked library suggestions for an anime."""
    return AnimeMatcher().find_similar_shows(anime, limit)
