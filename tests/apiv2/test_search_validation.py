# coding=utf-8
"""Test episode selection validation at the search API boundary."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from medusa.common import WANTED
from medusa.helper.exceptions import MultipleEpisodesInDatabaseException
from medusa.server.api.v2 import search

import pytest


@pytest.fixture
def search_dependencies(monkeypatch):
    """Keep queue and database mutations observable without starting real searches."""
    episode = Mock(season=1)
    episode.mass_update_episode_status.return_value = ['UPDATE episode SET status = ?', [WANTED]]
    series = Mock()
    series.name = 'Example Show'
    series.get_all_episodes.return_value = [episode]
    lookup_series = Mock(return_value=series)
    lookup_episode = Mock(return_value=episode)
    monkeypatch.setattr(search.Series, 'find_by_identifier', lookup_series)
    monkeypatch.setattr(search.Episode, 'find_by_series_and_episode', lookup_episode)
    database = Mock()
    database.return_value.mass_action.return_value = [Mock(name='update_cursor')]
    monkeypatch.setattr(search.db, 'DBConnection', database)
    message = Mock()
    monkeypatch.setattr(search.ws, 'Message', message)
    queues = {}
    for kind, name in [('backlog', 'BacklogQueueItem'), ('manual', 'ManualSearchQueueItem'),
                       ('failed', 'FailedQueueItem')]:
        queues[kind] = Mock()
        monkeypatch.setattr(search, name, queues[kind])
    schedulers = {}
    for name in ('forced_search_queue_scheduler', 'backlog_search_scheduler', 'search_queue_scheduler'):
        schedulers[name] = Mock()
        monkeypatch.setattr(search.app, name, schedulers[name])
    return SimpleNamespace(
        episode=episode, series=series, lookup_series=lookup_series, lookup_episode=lookup_episode,
        database=database, message=message, queues=queues, schedulers=schedulers,
    )


def assert_no_search_work(dependencies):
    """Rejected requests must not mutate episode state or start any type of search."""
    dependencies.lookup_series.assert_not_called()
    dependencies.lookup_episode.assert_not_called()
    dependencies.database.assert_not_called()
    dependencies.episode.mass_update_episode_status.assert_not_called()
    dependencies.message.assert_not_called()
    for queue in dependencies.queues.values():
        queue.assert_not_called()
    for scheduler in dependencies.schedulers.values():
        assert scheduler.mock_calls == []


@pytest.mark.gen_test
@pytest.mark.parametrize('kind', ['backlog', 'manual', 'failed'])
@pytest.mark.parametrize('episodes', [[None], ['s01e01', None]])
async def test_null_episode_rejects_whole_request(
        search_dependencies, http_client, create_url, auth_headers, kind, episodes):
    """The reported payload and mixed lists receive 400 before any side effects."""
    response = await http_client.fetch(
        create_url('/search/' + kind), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'episodes': episodes, 'options': {}}),
        raise_error=False, **auth_headers
    )

    assert response.code == 400
    assert 'episodes[{0}]'.format(episodes.index(None)) in json.loads(response.body)['error']
    assert_no_search_work(search_dependencies)


@pytest.mark.gen_test
@pytest.mark.parametrize('episodes', [
    None, 's01e01', {'s01e01': True}, 12, [12], [False], [{}], [[]], [''],
    ['not-an-episode'], ['s01e01-extra'], ['2023-02-29'],
])
async def test_invalid_episode_selections(
        search_dependencies, http_client, create_url, auth_headers, episodes):
    """Reject wrong container types and invalid identifiers without broadening a search."""
    response = await http_client.fetch(
        create_url('/search/backlog'), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'episodes': episodes}),
        raise_error=False, **auth_headers
    )

    assert response.code == 400
    assert 'episodes' in json.loads(response.body)['error']
    assert_no_search_work(search_dependencies)


@pytest.mark.gen_test
@pytest.mark.parametrize('body', ['null', '[]', '42', '"text"', '{'])
async def test_invalid_json_body(search_dependencies, http_client, create_url, auth_headers, body):
    """A malformed body must not crash or accidentally request a full backlog search."""
    response = await http_client.fetch(
        create_url('/search/backlog'), method='PUT', body=body, raise_error=False, **auth_headers
    )
    assert response.code == 400
    assert 'JSON object' in json.loads(response.body)['error']
    assert_no_search_work(search_dependencies)


@pytest.mark.gen_test
@pytest.mark.parametrize('kind', ['backlog', 'manual', 'failed'])
@pytest.mark.parametrize('slug', ['s01e02', 'S00E00', 'e123', '2024-02-29'])
async def test_valid_episode_selection(
        search_dependencies, http_client, create_url, auth_headers, kind, slug):
    """Preserve relative, special, absolute and air-date episode selection."""
    dependencies = search_dependencies
    response = await http_client.fetch(
        create_url('/search/' + kind), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'episodes': [slug]}), **auth_headers
    )

    assert response.code == 202
    dependencies.lookup_episode.assert_called_once_with(
        dependencies.series, search.EpisodeNumber.from_slug(slug), db_only=True
    )
    kwargs = {'manual_search_type': 'episode'} if kind == 'manual' else {}
    dependencies.queues[kind].assert_called_once_with(dependencies.series, [dependencies.episode], **kwargs)
    dependencies.schedulers['forced_search_queue_scheduler'].action.add_item.assert_called_once_with(
        dependencies.queues[kind].return_value
    )
    if kind == 'backlog':
        dependencies.episode.mass_update_episode_status.assert_called_once_with(WANTED)
        dependencies.database.return_value.mass_action.assert_called_once()
    else:
        dependencies.database.assert_not_called()


@pytest.mark.gen_test
@pytest.mark.parametrize('kind', ['backlog', 'manual', 'failed'])
async def test_valid_but_missing_episode(search_dependencies, http_client, create_url, auth_headers, kind):
    """A valid identifier that is not in the library retains the 404 response."""
    search_dependencies.lookup_episode.return_value = None
    response = await http_client.fetch(
        create_url('/search/' + kind), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'episodes': ['s01e02']}),
        raise_error=False, **auth_headers
    )
    assert response.code == 404
    search_dependencies.database.assert_not_called()
    search_dependencies.schedulers['forced_search_queue_scheduler'].action.add_item.assert_not_called()


@pytest.mark.gen_test
@pytest.mark.parametrize('kind', ['backlog', 'manual', 'failed'])
async def test_ambiguous_episode_is_reported_without_selecting_a_row(
        search_dependencies, http_client, create_url, auth_headers, kind):
    """Duplicate database identities never become an arbitrary search target."""
    search_dependencies.lookup_episode.side_effect = MultipleEpisodesInDatabaseException('duplicate')
    response = await http_client.fetch(
        create_url('/search/' + kind, admission=1), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'episodes': ['s01e02']}),
        raise_error=False, **auth_headers
    )

    assert response.code == 404
    payload = json.loads(response.body)
    assert payload['admission']['unresolved'] == [
        {'selector': 's01e02', 'reason': 'ambiguous'}
    ]
    assert payload['admission']['queued'] == []
    search_dependencies.schedulers['forced_search_queue_scheduler'].action.add_item.assert_not_called()
    search_dependencies.database.assert_not_called()


@pytest.mark.gen_test
async def test_mixed_missing_and_ambiguous_selectors_keep_valid_work(
        search_dependencies, http_client, create_url, auth_headers):
    """One valid episode is queued while each unresolved selector is explained."""
    dependencies = search_dependencies

    def lookup_episode(series, number, db_only=False):
        assert db_only is True
        if number.episode == 1:
            return dependencies.episode
        if number.episode == 2:
            raise MultipleEpisodesInDatabaseException('duplicate')
        return None

    dependencies.lookup_episode.side_effect = lookup_episode
    dependencies.schedulers['forced_search_queue_scheduler'].action.add_item.return_value = 'queued'
    response = await http_client.fetch(
        create_url('/search/manual', admission=1), method='PUT',
        body=json.dumps({
            'showSlug': 'tvmaze538',
            'episodes': ['s01e01', 's01e02', 's01e03'],
        }),
        raise_error=False, **auth_headers
    )

    assert response.code == 202
    admission = json.loads(response.body)['admission']
    assert len(admission['queued']) == 1
    assert admission['unresolved'] == [
        {'selector': 's01e02', 'reason': 'ambiguous'},
        {'selector': 's01e03', 'reason': 'not_found'},
    ]
    dependencies.schedulers['forced_search_queue_scheduler'].action.add_item.assert_called_once()


@pytest.mark.gen_test
async def test_backlog_specials_season_selects_only_specials(
        search_dependencies, http_client, create_url, auth_headers):
    """A valid s00 selector expands to specials, never to a show-wide backlog."""
    dependencies = search_dependencies
    dependencies.episode.season = 0
    dependencies.episode.episode = 1
    response = await http_client.fetch(
        create_url('/search/backlog'), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'season': ['s00']}), **auth_headers
    )

    assert response.code == 202
    dependencies.series.get_all_episodes.assert_called_once_with(0)
    dependencies.queues['backlog'].assert_called_once_with(dependencies.series, [dependencies.episode])
    dependencies.schedulers['backlog_search_scheduler'].action.search_backlog.assert_not_called()


@pytest.mark.gen_test
@pytest.mark.parametrize('selection', [
    {'episodes': ['s01e02']},
    {'season': ['s01']},
    {'episodes': ['s01e02'], 'options': {'paused': True}},
])
async def test_backlog_selection_requires_show(search_dependencies, http_client, create_url, auth_headers, selection):
    """A targeted request without a show must not start or pause the library backlog."""
    response = await http_client.fetch(
        create_url('/search/backlog'), method='PUT', body=json.dumps(selection), raise_error=False, **auth_headers
    )
    assert response.code == 400
    assert 'show' in json.loads(response.body)['error']
    assert_no_search_work(search_dependencies)


@pytest.mark.gen_test
@pytest.mark.parametrize('selection', [{}, {'episodes': []}])
async def test_show_backlog_without_episode_selection(
        search_dependencies, http_client, create_url, auth_headers, selection):
    """Preserve the existing show-wide backlog request when no episodes are selected."""
    response = await http_client.fetch(
        create_url('/search/backlog'), method='PUT',
        body=json.dumps(dict(showSlug='tvmaze538', **selection)), **auth_headers
    )
    assert response.code == 202
    search_dependencies.schedulers['backlog_search_scheduler'].action.search_backlog.assert_called_once_with(
        [search_dependencies.series]
    )


@pytest.mark.gen_test
@pytest.mark.parametrize('body', ['', '{}', '{"options":{"paused":true}}'])
async def test_full_backlog_controls(search_dependencies, http_client, create_url, auth_headers, body):
    """Keep bodyless, full backlog and pause requests working."""
    response = await http_client.fetch(
        create_url('/search/backlog'), method='PUT', body=body, **auth_headers
    )
    assert response.code == 202
    if 'paused' in body:
        search_dependencies.schedulers['search_queue_scheduler'].action.pause_backlog.assert_called_once_with()
    else:
        search_dependencies.schedulers['backlog_search_scheduler'].forceRun.assert_called_once_with()


@pytest.mark.gen_test
@pytest.mark.parametrize('kind', ['backlog', 'manual'])
async def test_season_search_without_episodes(search_dependencies, http_client, create_url, auth_headers, kind):
    """Episode validation must leave season-only searches working."""
    response = await http_client.fetch(
        create_url('/search/' + kind), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'season': ['s01']}), **auth_headers
    )
    assert response.code == 202
    search_dependencies.queues[kind].assert_called_once()
    search_dependencies.schedulers['forced_search_queue_scheduler'].action.add_item.assert_called_once()


@pytest.mark.gen_test
@pytest.mark.parametrize('season', [
    0, 1, None, False, 's01', ['x02'], ['s01e01'], [None], [True], ['s01', 2], ['s01', None],
])
async def test_invalid_season_selection_rejects_before_any_work(
        search_dependencies, http_client, create_url, auth_headers, season):
    """Only a list of complete season slugs can select a targeted backlog."""
    response = await http_client.fetch(
        create_url('/search/backlog'), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'season': season}),
        raise_error=False, **auth_headers
    )

    assert response.code == 400
    assert 'season' in json.loads(response.body)['error']
    assert_no_search_work(search_dependencies)


@pytest.mark.gen_test
async def test_empty_season_list_preserves_show_wide_backlog(
        search_dependencies, http_client, create_url, auth_headers):
    response = await http_client.fetch(
        create_url('/search/backlog'), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'season': []}), **auth_headers
    )

    assert response.code == 202
    search_dependencies.schedulers['backlog_search_scheduler'].action.search_backlog.assert_called_once_with(
        [search_dependencies.series]
    )


@pytest.mark.gen_test
async def test_manual_admission_reports_partial_and_duplicate_outcomes(
        search_dependencies, http_client, create_url, auth_headers):
    dependencies = search_dependencies

    def lookup_episode(series, number, db_only=False):
        assert db_only is True
        return dependencies.episode if number.episode == 1 else None
    dependencies.lookup_episode.side_effect = lookup_episode
    dependencies.schedulers['forced_search_queue_scheduler'].action.add_item.side_effect = [
        'queued', 'already_queued',
    ]

    first = await http_client.fetch(
        create_url('/search/manual', admission=1), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'episodes': ['s01e01', 's01e02']}),
        raise_error=False, **auth_headers
    )
    second = await http_client.fetch(
        create_url('/search/manual', admission=1), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'episodes': ['s01e01']}),
        raise_error=False, **auth_headers
    )

    assert first.code == 202
    first_payload = json.loads(first.body)
    assert len(first_payload['admission']['queued']) == 1
    assert first_payload['admission']['unresolved'] == [
        {'selector': 's01e02', 'reason': 'not_found'}
    ]
    assert second.code == 202
    assert len(json.loads(second.body)['admission']['already_queued']) == 1


@pytest.mark.gen_test
async def test_backlog_merge_admission_preserves_requested_episodes(
        search_dependencies, http_client, create_url, auth_headers, monkeypatch):
    """A merged request reports only the episodes it actually submitted."""
    from medusa.search.queue import BacklogQueueItem, ForcedSearchQueue

    dependencies = search_dependencies
    episodes = {}
    for number in (1, 2, 3):
        episode = Mock(season=1, episode=number, identifier='s01e{0:02d}'.format(number))
        episode.to_json.return_value = {'season': 1, 'episode': number}
        episode.mass_update_episode_status.return_value = ['UPDATE episode SET status = ?', [WANTED]]
        episodes[number] = episode
    dependencies.series.to_json.return_value = {}
    dependencies.lookup_episode.side_effect = lambda series, number, db_only=False: episodes[number.episode]
    queue = ForcedSearchQueue()
    monkeypatch.setattr(search, 'BacklogQueueItem', BacklogQueueItem)
    monkeypatch.setattr(
        search.app, 'forced_search_queue_scheduler', SimpleNamespace(action=queue))

    first = await http_client.fetch(
        create_url('/search/backlog', admission=1), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'episodes': ['s01e01', 's01e02']}),
        **auth_headers
    )
    second = await http_client.fetch(
        create_url('/search/backlog', admission=1), method='PUT',
        body=json.dumps({'showSlug': 'tvmaze538', 'episodes': ['s01e02', 's01e03']}),
        **auth_headers
    )

    assert first.code == 202
    assert second.code == 202
    admission = json.loads(second.body)['admission']
    assert admission['already_queued'][0]['episodes'] == ['s01e02']
    assert admission['queued'][0]['episodes'] == ['s01e03']
    assert [episode.episode for episode in queue.queue[0].segment] == [1, 2, 3]


def test_episode_selection_deduplicates_without_equality_calls(monkeypatch):
    """Repeated and overlapping selectors produce one segment per resolved row."""
    class NoEqualityEpisode(object):
        def __init__(self, season, number):
            self.season = season
            self.episode = number

        def __eq__(self, other):
            raise AssertionError('Episode equality must not be used for selection')

    episode = NoEqualityEpisode(1, 1)
    relative = search.EpisodeNumber.from_slug('s01e01')
    absolute = search.EpisodeNumber.from_slug('e1')
    lookup = Mock(side_effect=lambda series, number, **kwargs: episode)
    monkeypatch.setattr(search.Episode, 'find_by_series_and_episode', lookup)

    segments = search.SearchHandler._get_episode_segments(
        Mock(), [relative, relative, absolute]
    )

    assert lookup.call_count == 2
    assert segments[1] == [episode]


def test_episode_selection_is_linear_for_unique_selectors(monkeypatch):
    class NoEqualityEpisode(object):
        def __init__(self, number):
            self.season = 1
            self.episode = number

        def __eq__(self, other):
            raise AssertionError('Episode equality must not be used for selection')

    episodes = {number: NoEqualityEpisode(number) for number in range(1, 101)}
    numbers = [search.EpisodeNumber.from_slug('s01e{0:02d}'.format(number)) for number in episodes]
    lookup = Mock(side_effect=lambda series, number, **kwargs: episodes[number.episode])
    monkeypatch.setattr(search.Episode, 'find_by_series_and_episode', lookup)

    segments = search.SearchHandler._get_episode_segments(Mock(), numbers)

    assert lookup.call_count == 100
    assert len(segments[1]) == 100
