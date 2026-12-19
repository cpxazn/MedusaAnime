# coding=utf-8
"""SEARCH-06 regression tests: proper selection must keep the source indexer.

Two library shows can share a numeric id across indexers. Proper dedup and the
history lookup that suppresses an already-snatched proper both have to carry
the indexer, otherwise one indexer's history hides another indexer's proper.
"""
from __future__ import unicode_literals

import datetime
import sqlite3
from types import SimpleNamespace

from medusa import app, db
from medusa.common import DOWNLOADED, SNATCHED
from medusa.search import queue as queue_module
from medusa.search.queue import ProperSearchQueueItem

from mock.mock import Mock

import pytest


def make_series(indexer, indexerid, quality):
    """Build a parsed series with the season/episode structure the scheduler expects."""
    episode = Mock()
    series = Mock()
    series.indexer = indexer
    series.indexerid = indexerid
    series.name = 'Example Show'
    series.is_anime = False
    series.episodes = {1: {1: episode}}
    return series


def make_parse_result(indexer, indexerid, quality):
    """Build the NameParser result the proper scheduler maps onto a result."""
    parse_result = Mock()
    parse_result.proper_tags = ['PROPER']
    parse_result.season_number = 1
    parse_result.episode_numbers = [1]
    parse_result.series_name = 'Example Show'
    parse_result.original_name = 'Example Show'
    parse_result.release_group = None
    parse_result.version = -1
    parse_result.quality = quality
    parse_result.video_codec = None
    parse_result.guess = {}
    parse_result.series = make_series(indexer, indexerid, quality)
    return parse_result


def make_proper(name, indexer, indexerid, quality, provider_name='nyaatorrent'):
    """Build a proper result as returned by a proper provider."""
    proper = Mock()
    proper.name = name
    proper.date = datetime.datetime.now()
    proper.indexer = indexer
    proper.indexerid = indexerid
    proper.quality = quality
    proper.provider = SimpleNamespace(name=provider_name)
    proper.series = make_series(indexer, indexerid, quality)
    proper.update_search_result = Mock()
    return proper


@pytest.fixture
def temp_db(monkeypatch, tmp_path):
    """A disposable SQLite database served through a real DBConnection subclass.

    Replacing db.DBConnection with a plain lambda breaks the class-level
    DBConnection._dict_factory lookup inside medusa.db, so the replacement has
    to be a subclass that inherits the row/text factories. The absolute temp
    file path keeps the connection out of app.DATA_DIR.
    """
    path = tmp_path / 'search06.db'
    connection = sqlite3.connect(str(path))
    connection.execute(
        'CREATE TABLE history ('
        'action INTEGER, date INTEGER, indexer_id INTEGER, showid INTEGER, '
        'season INTEGER, episode INTEGER, quality INTEGER, resource TEXT, '
        'proper_tags TEXT)'
    )
    connection.execute(
        'CREATE TABLE tv_episodes ('
        'indexer INTEGER, showid INTEGER, season INTEGER, episode INTEGER, '
        'status INTEGER, airdate INTEGER, quality INTEGER, release_name TEXT)'
    )
    connection.commit()

    original = db.DBConnection

    class TempDBConnection(original):
        """Production DBConnection bound to the disposable file above."""

        def __init__(self, *args, **kwargs):
            kwargs['filename'] = str(path)
            original.__init__(self, *args, **kwargs)

    # queue_module.db is the same module object as db; one patch covers both callers.
    monkeypatch.setattr(queue_module.db, 'DBConnection', TempDBConnection)

    yield connection

    connection.close()
    db.db_cons.pop(str(path), None)
    db.db_locks.pop(str(path), None)


@pytest.fixture
def proper_env(monkeypatch, temp_db):
    """Run ProperSearchQueueItem._get_proper_results with providers and the DB replaced."""
    quality = 4
    monkeypatch.setattr(app, 'FREEZE_DOWNLOADED', False)
    monkeypatch.setattr(app, 'POSTPONE_IF_NO_SUBS', False)
    monkeypatch.setattr(app, 'PROPERS_SEARCH_DAYS', 2)

    # The same numeric show id exists as DOWNLOADED on two different indexers.
    airdate = datetime.datetime.today().toordinal()
    for indexer in (1, 2):
        temp_db.execute(
            'INSERT INTO tv_episodes (indexer, showid, season, episode, status, airdate, quality, release_name) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (indexer, 123, 1, 1, DOWNLOADED, airdate, quality, None),
        )
    temp_db.commit()

    parse_results = {}

    class FakeNameParser:
        def parse(self, name):
            return parse_results[name]

    monkeypatch.setattr(queue_module, 'NameParser', FakeNameParser)
    monkeypatch.setattr(queue_module, 'filter_results', lambda result, *args, **kwargs: [result])
    monkeypatch.setattr(queue_module, 'pick_result', lambda results: results[0])

    providers = []
    monkeypatch.setattr(queue_module, 'enabled_providers', lambda *_args: providers)

    def build_proper(name, indexer, indexerid):
        parse_results[name] = make_parse_result(indexer, indexerid, quality)
        return make_proper(name, indexer, indexerid, quality)

    return SimpleNamespace(
        quality=quality, build_proper=build_proper,
        parse_results=parse_results, providers=providers)


def run_proper_search(proper_env, propers_by_provider):
    """Feed the given providers their propers and return the selected propers."""
    for propers in propers_by_provider:
        provider = Mock()
        provider.name = 'provider-{0}'.format(len(proper_env.providers))
        provider.find_propers = Mock(return_value=propers)
        proper_env.providers.append(provider)

    scheduler = ProperSearchQueueItem(force=False, processed_propers=[], ignore_processed_propers=True)
    return scheduler._get_proper_results(), scheduler


# --- dedup identity ---------------------------------------------------------

def test_the_same_episode_on_two_indexers_keeps_both_propers(proper_env):
    """Identical numeric ids on different indexers are distinct episodes."""
    first = proper_env.build_proper('Example.Show.S01E01.720p.PROPER', 1, 123)
    second = proper_env.build_proper('Example.Show.S01E01.1080p.PROPER', 2, 123)

    selected, _ = run_proper_search(proper_env, [[first], [second]])

    assert sorted((result.indexer, result.name) for result in selected) == [
        (1, 'Example.Show.S01E01.720p.PROPER'),
        (2, 'Example.Show.S01E01.1080p.PROPER'),
    ]


def test_an_identical_episode_selection_is_joined(proper_env):
    """The same episode on the same indexer is still selected only once."""
    first = proper_env.build_proper('Example.Show.S01E01.720p.PROPER', 1, 123)
    second = proper_env.build_proper('Example.Show.S01E01.1080p.PROPER', 1, 123)

    selected, _ = run_proper_search(proper_env, [[first], [second]])

    assert [result.name for result in selected] == ['Example.Show.S01E01.1080p.PROPER']


def test_a_release_shared_by_two_providers_is_still_selected_once(proper_env):
    """Provider level dedup by release name is unchanged."""
    provider_copy = proper_env.build_proper('Example.Show.S01E01.720p.PROPER', 1, 123)
    other_copy = proper_env.build_proper('Example.Show.S01E01.720p.PROPER', 1, 123)

    selected, _ = run_proper_search(proper_env, [[provider_copy], [other_copy]])

    assert len(selected) == 1


# --- history lookup ---------------------------------------------------------

@pytest.fixture
def history_db(monkeypatch, temp_db):
    """Expose the proper download check against a disposable history database."""
    monkeypatch.setattr(queue_module, 'snatch_result', Mock(return_value=True))
    yield temp_db


def log_history_row(history_db, indexer_id, resource, action=SNATCHED, proper_tags=''):
    """Insert one history row for the shared numeric show id."""
    history_db.execute(
        'INSERT INTO history (action, date, indexer_id, showid, season, episode, quality, '
        'resource, proper_tags) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (action, datetime.datetime.now().strftime('%Y%m%d%H%M%S'), indexer_id, 123, 1, 1, 4, resource, proper_tags),
    )
    history_db.commit()


def make_candidate(indexer, name='Example.Show.S01E01.720p.PROPER'):
    """Build a selected proper for the shared numeric show id."""
    candidate = Mock()
    candidate.name = name
    candidate.indexer = indexer
    candidate.indexerid = 123
    candidate.actual_season = 1
    candidate.actual_episodes = [1]
    candidate.quality = 4
    candidate.proper_tags = ['PROPER']
    return candidate


def download(candidate):
    """Run the real download check and return whether the proper was snatched."""
    scheduler = ProperSearchQueueItem(force=False, processed_propers=[], ignore_processed_propers=True)
    scheduler._download_propers([candidate])
    return queue_module.snatch_result.called


def test_history_of_another_indexer_does_not_suppress_the_proper(history_db):
    """A snatched release on indexer 1 must not hide the same episode on indexer 2."""
    log_history_row(history_db, 1, 'Example.Show.S01E01.720p.PROPER')

    assert download(make_candidate(indexer=2)) is True


def test_history_of_the_same_indexer_still_suppresses_the_proper(history_db):
    """The own indexer history keeps preventing a duplicate proper snatch."""
    log_history_row(history_db, 1, 'Example.Show.S01E01.720p.PROPER')

    assert download(make_candidate(indexer=1)) is False


def test_history_of_the_same_indexer_with_other_tags_still_snatches(history_db):
    """An unrelated release on the own indexer leaves the proper available."""
    log_history_row(history_db, 1, 'Example.Show.S01E01.720p.OTHER')

    assert download(make_candidate(indexer=1)) is True


def test_downloaded_history_of_another_indexer_does_not_suppress_the_proper(history_db):
    """Downloaded rows are scoped by indexer too, not only snatch rows."""
    log_history_row(history_db, 2, 'Example.Show.S01E01.720p.PROPER',
                    action=DOWNLOADED, proper_tags='PROPER|PROPER')

    assert download(make_candidate(indexer=1)) is True
