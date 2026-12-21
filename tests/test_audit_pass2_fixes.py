# coding=utf-8
"""Regression tests for MedusaAnime backend audit pass 2 fixes."""
from __future__ import unicode_literals

import threading
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from medusa import app
from medusa.clients.anime import AnimeSeries
from medusa.clients.livechart import LiveChartClient
from medusa.clients.myanimelist import MyAnimeListClient
from medusa.helpers.anime_matcher import AnimeMatcher
from medusa.process_tv import ProcessResult
from medusa.search import manual as search_manual
from medusa.season_organizer import _scan_unmapped_leftovers
from medusa.server.api.v2.myanimelist_auth import MyAnimeListAuthHandler
from medusa.server.api.v2.series_release import SeriesReleaseHandler
from medusa.session.hooks import _redact_post_body

import pytest


def _make_mal_auth_handler(path='/api/v2/auth/myanimelist/callback', protocol='http',
                           host='medusa.local:8081', headers=None, args=None):
    handler = object.__new__(MyAnimeListAuthHandler)
    handler.request = SimpleNamespace(
        path=path,
        protocol=protocol,
        host=host,
        headers=headers or {},
        method='GET',
    )
    args = args or {}
    handler.get_argument = lambda name, default=None: args.get(name, default)
    handler.api_response = lambda status, stream=None, content_type=None: {
        'status': status,
        'body': stream,
        'content_type': content_type,
    }
    handler._unauthorized = lambda msg: {'status': 401, 'message': msg}
    return handler


def test_mal_auth_requires_auth_except_callbacks(monkeypatch):
    monkeypatch.setattr(app, 'API_KEY', 'secret-key')
    monkeypatch.setattr(app, 'WEB_USERNAME', 'admin')
    monkeypatch.setattr(app, 'WEB_PASSWORD', 'pass')

    for protected in ('/api/v2/auth/myanimelist/start', '/api/v2/auth/myanimelist/status'):
        handler = _make_mal_auth_handler(path=protected)
        res = handler._check_authentication()
        assert res is not None and res['status'] == 401

    for callback in ('/api/v2/auth/myanimelist/callback', '/api/v2/auth/myanimelist/complete'):
        handler = _make_mal_auth_handler(path=callback)
        assert handler._check_authentication() is None


def test_mal_auth_escapes_html_and_blocks_open_redirect(monkeypatch):
    monkeypatch.setattr(app, 'MAL_OAUTH_STATE', 'expected-state')
    monkeypatch.setattr(app, 'MAL_OAUTH_CODE_VERIFIER', 'verifier')
    monkeypatch.setattr(app, 'MAL_OAUTH_REDIRECT_URI', 'http://medusa.local/callback')
    monkeypatch.setattr(app, 'MAL_OAUTH_NEXT_PATH', '//evil.example/steal')
    monkeypatch.setattr(app, 'MAL_OAUTH_STARTED_AT', int(time.time()))

    xss = '<script>alert(1)</script>'
    handler = _make_mal_auth_handler(args={'error': 'access_denied', 'message': xss})
    resp = handler._complete_oauth()
    assert xss not in resp['body']
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in resp['body']
    assert app.MAL_OAUTH_STATE is None  # cleared on error

    assert MyAnimeListAuthHandler._sanitize_next_path('//evil.com') is None
    assert MyAnimeListAuthHandler._sanitize_next_path('/\\evil.com') is None
    assert MyAnimeListAuthHandler._sanitize_next_path('/ok\r\nheader') is None
    assert MyAnimeListAuthHandler._sanitize_next_path('/home?tab=anime') == '/home?tab=anime'

    redir = handler._redirect_html('/home?a="</script><script>alert(2)</script>', 'Title <b>1</b>')
    assert '</script><script>alert(2)' not in redir['body']
    assert 'Title &lt;b&gt;1&lt;/b&gt;' in redir['body']


def test_mal_auth_forwarded_headers_require_reverse_proxy_setting(monkeypatch):
    handler = _make_mal_auth_handler(
        protocol='http',
        host='internal:8081',
        headers={'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'evil.example'},
    )
    monkeypatch.setattr(app, 'WEB_ROOT', '')
    monkeypatch.setattr(app, 'HANDLE_REVERSE_PROXY', False)
    assert handler._callback_url() == 'http://internal:8081/api/v2/auth/myanimelist/callback'

    monkeypatch.setattr(app, 'HANDLE_REVERSE_PROXY', True)
    assert handler._callback_url() == 'https://evil.example/api/v2/auth/myanimelist/callback'

    handler_bad = _make_mal_auth_handler(
        protocol='http',
        host='internal:8081',
        headers={'X-Forwarded-Proto': 'javascript', 'X-Forwarded-Host': 'evil.example/path'},
    )
    assert handler_bad._callback_url() == 'http://internal:8081/api/v2/auth/myanimelist/callback'
    handler_ipv6 = _make_mal_auth_handler(
        protocol='http',
        host='[::1]:8081',
        headers={'X-Forwarded-Host': '[::1]:8443'},
    )
    assert handler_ipv6._callback_url() == 'http://[::1]:8443/api/v2/auth/myanimelist/callback'


def test_redact_post_body_masks_oauth_and_api_secrets():
    body = (
        'grant_type=authorization_code&client_id=abc&client_secret=supersecret'
        '&code=authcode123&code_verifier=pkce999&refresh_token=ref888'
        '&access_token=acc777&api_key=k666'
    )
    redacted = _redact_post_body(body, 'application/x-www-form-urlencoded')
    for secret in ('supersecret', 'authcode123', 'pkce999', 'ref888', 'acc777', 'k666'):
        assert secret not in redacted
    assert 'grant_type=authorization_code' in redacted
    assert 'client_id=abc' in redacted


@pytest.mark.parametrize('month,expected_season,expected_next_year,expected_next_season', [
    (1, 'WINTER', 2026, 'SPRING'),
    (3, 'WINTER', 2026, 'SPRING'),
    (4, 'SPRING', 2026, 'SUMMER'),
    (7, 'SUMMER', 2026, 'FALL'),
    (10, 'FALL', 2027, 'WINTER'),
    (12, 'FALL', 2027, 'WINTER'),
])
def test_mal_get_upcoming_season_rollover(monkeypatch, month, expected_season,
                                          expected_next_year, expected_next_season):
    calls = []
    client = MyAnimeListClient()
    lc = LiveChartClient()
    assert lc._month_to_season(month) == expected_season

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, month, 21)

    monkeypatch.setattr('datetime.datetime', FakeDatetime)
    monkeypatch.setattr(client, 'get_seasonal', lambda y, s, source_sort=None: calls.append((y, s)) or [])
    client.get_upcoming(limit=5)
    assert calls == [(2026, expected_season), (expected_next_year, expected_next_season)]


def test_mal_and_livechart_search_url_encodes_query(monkeypatch):
    mal = MyAnimeListClient()
    mal.use_official_api = False
    captured = []
    monkeypatch.setattr(mal, '_get', lambda url: captured.append(url) or None)
    mal.search('Re:Zero & More #1+2')
    assert captured == ['https://myanimelist.net/anime.php?q=Re%3AZero+%26+More+%231%2B2']

    lc = LiveChartClient()
    lc_captured = []
    monkeypatch.setattr(lc, '_get', lambda url: lc_captured.append(url) or None)
    lc.search('Re:Zero & More #1+2')
    assert lc_captured == ['https://www.livechart.me/search?q=Re%3AZero+%26+More+%231%2B2']


def test_mal_refresh_token_skips_duplicate_refresh_under_lock(monkeypatch):
    monkeypatch.setattr(app, 'MAL_CLIENT_ID', 'cid')
    monkeypatch.setattr(app, 'MAL_CLIENT_SECRET', 'csec')
    monkeypatch.setattr(app, 'MAL_ACCESS_TOKEN', 'old-token')
    monkeypatch.setattr(app, 'MAL_REFRESH_TOKEN', 'old-refresh')
    monkeypatch.setattr(app, 'instance', None)

    posts = []
    barrier = threading.Barrier(2)

    def fake_token_payload(cls, payload):
        posts.append(payload['refresh_token'])
        time.sleep(0.05)
        return {'access_token': 'new-token', 'refresh_token': 'new-refresh'}

    monkeypatch.setattr(MyAnimeListClient, '_token_payload', classmethod(fake_token_payload))

    results = []

    def worker():
        client = MyAnimeListClient()
        barrier.wait()
        results.append(client._refresh_access_token(failed_token='old-token'))

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results == [True, True]
    assert len(posts) == 1
    assert app.MAL_ACCESS_TOKEN == 'new-token'
    assert app.MAL_REFRESH_TOKEN == 'new-refresh'


def test_series_release_parse_episode_request_rejects_bad_payloads():
    def call(body):
        handler = object.__new__(SeriesReleaseHandler)
        handler.request = SimpleNamespace(body=body)
        handler._bad_request = lambda msg: ('BAD', msg)
        return handler._parse_episode_request()

    assert call(b'') == (1, 1, None)
    assert call(b'{"season": 0, "episode": 2}') == (0, 2, None)
    assert call(b'{invalid')[2][0] == 'BAD'
    assert call(b'[]')[2][0] == 'BAD'
    assert call(b'{"season": true}')[2][0] == 'BAD'
    assert call(b'{"season": -1}')[2][0] == 'BAD'
    assert call(b'{"episode": "abc"}')[2][0] == 'BAD'


def test_manual_get_episode_allows_season_zero(monkeypatch):
    fake_ep = object()
    fake_show = MagicMock()
    fake_show.get_episode.return_value = fake_ep
    monkeypatch.setattr(search_manual.Show, 'find_by_id', lambda shows, indexer, sid: fake_show)
    assert search_manual.get_episode(123, season=0, episode=1, indexer=1) is fake_ep
    fake_show.get_episode.assert_called_once_with(0, 1)


def test_manual_search_state_prunes_expired(monkeypatch):
    now = time.time()
    search_manual._search_state.clear()
    for i in range(search_manual._MAX_SEARCH_STATE_ENTRIES + 20):
        search_manual._search_state[('k', i)] = {'completed_at': now - 1000, 'empty': True}
    search_manual._search_state[('fresh', 1)] = {'completed_at': now, 'empty': True}
    search_manual._prune_search_state(now=now)
    assert ('fresh', 1) in search_manual._search_state
    assert len(search_manual._search_state) == 1
    search_manual._search_state.clear()


def test_season_organizer_leftovers_skip_medusa_recovery(tmp_path):
    show_dir = tmp_path / 'Show (2026)'
    recovery = show_dir / '.medusa-recovery'
    recovery.mkdir(parents=True)
    (recovery / 'capture-abc').write_bytes(b'data')
    orphan = show_dir / 'stray.txt'
    orphan.write_bytes(b'stray')

    leftovers = _scan_unmapped_leftovers(str(show_dir), [])
    assert leftovers == [str(orphan)]


def test_process_result_episodes_not_shared_default():
    a = ProcessResult('/tmp/a')
    b = ProcessResult('/tmp/b')
    a.episodes.append('ep1')
    assert b.episodes == []


def test_anime_matcher_find_similar_shows_dedupes_and_scores(monkeypatch):
    s1 = SimpleNamespace(is_anime=True, title="Frieren: Beyond Journey's End")
    s2 = SimpleNamespace(is_anime=True, title='Completely Different')
    monkeypatch.setattr('medusa.helpers.anime_matcher.Series.find_series', lambda predicate=None: [s1, s2])
    anime = AnimeSeries(
        anime_id=1,
        source='myanimelist',
        title_english="Frieren: Beyond Journey's End",
        title_romanji="Frieren: Beyond Journey's End",
    )
    matches = AnimeMatcher().find_similar_shows(anime)
    assert len(matches) == 1 and matches[0][0] is s1 and matches[0][1] == 1.0


def test_alias_handler_validation_and_seasontemplate():
    from medusa.server.api.v2.alias import AliasHandler

    # Invalid JSON and non-dict JSON return 400 instead of 500
    for body in (b'{bad', b'[]'):
        for method in ('post', 'put'):
            handler = object.__new__(AliasHandler)
            handler.request = SimpleNamespace(body=body)
            handler._parse = lambda v: 1
            handler._bad_request = lambda msg: (400, msg)
            res = getattr(handler, method)(1 if method == 'put' else None)
            assert res[0] == 400

    # PUT rejects non-local type
    handler = object.__new__(AliasHandler)
    handler.request = SimpleNamespace(body=b'{"id": 1, "series": "tvdb123", "name": "Foo", "type": "scene"}')
    handler._parse = lambda v: 1
    handler._bad_request = lambda msg: (400, msg)
    assert handler.put(1)[0] == 400


def test_alias_get_uses_seasontemplate_arg(monkeypatch):
    from medusa.server.api.v2.alias import AliasHandler

    queried_args = []
    executed = []

    class FakeDB:
        def select(self, sql, params):
            executed.append((sql, params))
            return []

    monkeypatch.setattr('medusa.server.api.v2.alias.db.DBConnection', lambda: FakeDB())
    handler = object.__new__(AliasHandler)
    handler.get_query_argument = lambda name, default=None: (
        queried_args.append(name) or ('tpl-season' if name == 'seasontemplate' else default)
    )
    handler._paginate = lambda data, sort=None: {'data': data}
    handler._ok = lambda data: data
    handler.get(None, None)
    assert 'seasontemplate' in queried_args
    assert executed and 'season_search_template = ?' in executed[0][0]
    assert executed[0][1] == ['tpl-season']


def test_main_sanity_check_creates_episode_abs_index():
    import sqlite3
    from medusa.databases.main_db import MainSanityCheck

    con = sqlite3.connect(':memory:')
    con.execute('CREATE TABLE tv_episodes (episode_id INTEGER PRIMARY KEY, indexer INTEGER, showid INTEGER, '
                'season INTEGER, episode INTEGER, status INTEGER, quality INTEGER, airdate INTEGER, '
                'absolute_number INTEGER)')
    con.execute('CREATE TABLE xem_refresh (indexer INTEGER, indexer_id INTEGER)')

    class FakeConn:
        def action(self, sql, args=None):
            return con.execute(sql, args or ())

        def select(self, sql, args=None):
            return con.execute(sql, args or ()).fetchall()

    checker = object.__new__(MainSanityCheck)
    checker.connection = FakeConn()
    checker.fix_missing_table_indexes()
    indexes = {row[1] for row in con.execute("PRAGMA index_list('tv_episodes')").fetchall()}
    assert 'idx_episode_abs' in indexes
    con.close()
