# coding=utf-8
"""SQLite schema for isolated Series tests."""


def create_series_table(connection):
    """Support Series load/save and deliberately allow duplicate identities."""
    columns = (
        'show_name location network genre classification runtime quality airs status flatten_folders '
        'paused startyear air_by_date lang subtitles notify_list imdb_id last_update_indexer dvdorder '
        'rls_require_words rls_ignore_words sports anime scene default_ep_status plot airdate_offset '
        'templates rls_ignore_exclude rls_require_exclude show_lists'
    ).split()
    connection.execute(
        'CREATE TABLE tv_shows (show_id INTEGER PRIMARY KEY, indexer NUMERIC, indexer_id NUMERIC, '
        + ', '.join(column + " DEFAULT ''" for column in columns)
        + ', anime_release_group_fallback_groups TEXT, anime_release_group_fallback_days NUMERIC, '
        'anime_release_group_last_switch TEXT)')
