# coding=utf-8
"""Exercise startup repair on an upgraded library, including legacy duplicates."""
from medusa import db
from medusa.databases.main_db import MainSanityCheck

from tests.apiv2.test_series_organize_season_folders import organize_env  # noqa: F401


def test_episode_lookup_index(organize_env):  # noqa: F811
    con = db.DBConnection()
    raw = con.connection
    insert = 'INSERT INTO tv_episodes(indexer, showid, season, episode, location) VALUES (?, ?, ?, ?, ?)'
    with raw:
        raw.executemany(insert, [(1, 101, 1, 7, '/a'), (1, 101, 1, 7, b'/b'), (None, 101, 1, 7, '/c')])
        raw.executemany(insert, ((999, 101, 1, n, '') for n in range(2000)))
    query = ('SELECT episode_id, location FROM tv_episodes WHERE indexer = ? AND showid = ? '
             'AND season = ? AND episode = ? ORDER BY episode_id')
    args = (1, 101, 1, 7)
    before = con.select(query, args)
    assert len(before) == 2
    repair = MainSanityCheck(con).fix_missing_table_indexes
    repair()
    version = raw.execute('PRAGMA schema_version').fetchone()['schema_version']
    repair()
    assert raw.execute('PRAGMA schema_version').fetchone()['schema_version'] == version
    assert con.select(query, args) == before
    page = 'SELECT * FROM tv_episodes WHERE indexer = ? AND showid = ? ORDER BY episode_id LIMIT 900'
    plan = con.select('EXPLAIN QUERY PLAN ' + page, args[:2])
    assert any('idx_episode_series' in row['detail'] for row in plan), plan
    assert not any('TEMP B-TREE' in row['detail'] for row in plan), plan
    plan = con.select('EXPLAIN QUERY PLAN ' + query, args)
    assert any('idx_episode_lookup' in row['detail'] and 'episode=?' in row['detail'] for row in plan), plan
    with raw:
        raw.execute(insert, (1, 101, 1, 7, '/d'))
    assert len(con.select(query, args)) == 3
