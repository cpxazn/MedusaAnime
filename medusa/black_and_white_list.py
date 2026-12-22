# coding=utf-8
# Author: Dennis Lutter <lad1337@gmail.com>
#

#
# This file is part of Medusa.
#
# Medusa is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Medusa is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Medusa. If not, see <http://www.gnu.org/licenses/>.
"""Black and White List module."""

from __future__ import unicode_literals

import logging
from builtins import object

from medusa import db


logger = logging.getLogger(__name__)

_UNSET = object()


def normalize_release_group_name(name):
    """Return a usable release group name, or None for missing placeholders."""
    if name is None:
        return None
    value = str(name).strip() if not isinstance(name, str) else name.strip()
    if not value or value.lower() == 'none':
        return None
    return value


def check_release_group(release_group, whitelist=None, blacklist=None):
    """Evaluate a release group with the same normalized rules as is_valid().

    Matching is case-insensitive. Missing release groups and the literal
    placeholder ``None`` are treated as unknown, and when a whitelist or
    blacklist is configured they are rejected. Overlap between whitelist and
    blacklist rejects the group because the blacklist check must also pass.
    """
    whitelist = list(whitelist or [])
    blacklist = list(blacklist or [])
    normalized = normalize_release_group_name(release_group)
    known = normalized is not None
    has_lists = bool(whitelist or blacklist)

    result = {
        'allowed': True,
        'known': known,
        'whitelisted': None,
        'blacklisted': False,
        'reasons': [],
        'normalized': normalized.lower() if known else None,
    }

    if not has_lists:
        return result

    if not known:
        result.update({'allowed': False, 'reasons': ['missing_release_group']})
        return result

    lowered = normalized.lower()
    reasons = []

    if whitelist:
        normalized_whitelist = [
            item.lower() for item in (normalize_release_group_name(value) for value in whitelist)
            if item is not None
        ]
        result['whitelisted'] = lowered in normalized_whitelist
        if not result['whitelisted']:
            reasons.append('not_whitelisted')

    if blacklist:
        normalized_blacklist = [
            item.lower() for item in (normalize_release_group_name(value) for value in blacklist)
            if item is not None
        ]
        result['blacklisted'] = lowered in normalized_blacklist
        if result['blacklisted']:
            reasons.append('blacklisted')
    else:
        result['blacklisted'] = False

    result['reasons'] = reasons
    result['allowed'] = not reasons
    return result


class BlackAndWhiteList(object):
    """Black and White List."""

    def __init__(self, series_obj):
        """Init method.

        :param series_obj:
        :type series_obj: Series
        """
        if not series_obj.indexerid:
            raise BlackWhitelistNoShowIDError()
        self.series_obj = series_obj
        self.blacklist = []
        self.whitelist = []
        self.load()

    def load(self):
        """Build black and whitelist."""
        logger.debug('Building black and white list for {id}', id=self.series_obj.name)
        self.blacklist = self._load_list('blacklist')
        self.whitelist = self._load_list('whitelist')

    def _publish_keywords(self, blacklist, whitelist):
        """Publish keyword memory only after the surrounding DB commit."""
        if blacklist is not _UNSET:
            self.blacklist = list(blacklist)
            logger.debug('Blacklist set to: {blacklist}', blacklist=self.blacklist)
        if whitelist is not _UNSET:
            self.whitelist = list(whitelist)
            logger.debug('Whitelist set to: {whitelist}', whitelist=self.whitelist)

    def replace_keywords(self, blacklist=_UNSET, whitelist=_UNSET, extra_queries=None):
        """Replace black and/or whitelist keywords transactionally.

        All DELETE/INSERT queries, plus any extra_queries (for example an
        'UPDATE [tv_shows] ...' touching related columns), run through one
        mass_action call, so they commit or roll back as a single SQLite
        transaction. The in-memory keyword lists are only updated after the
        transaction commits cleanly; if mass_action raises, self.blacklist
        and self.whitelist remain untouched.

        :param blacklist: complete list of keywords to set, or _UNSET to keep current
        :param whitelist: complete list of keywords to set, or _UNSET to keep current
        :param extra_queries: optional list of (query, args) tuples committed in the same transaction
        """
        querylist = []
        for table, values in (('blacklist', blacklist), ('whitelist', whitelist)):
            if values is _UNSET:
                continue
            querylist.append(
                ('DELETE FROM [{table}] WHERE show_id = ? AND indexer_id = ?'.format(table=table),
                 [self.series_obj.series_id, self.series_obj.indexer])
            )
            for value in values:
                querylist.append((
                    ('INSERT INTO [{table}] (show_id, keyword, indexer_id) '
                     'VALUES (?, ?, ?)').format(table=table),
                    [self.series_obj.series_id, value, self.series_obj.indexer]
                ))
        if extra_queries:
            querylist.extend(extra_queries)

        main_db_con = db.DBConnection()
        if querylist:
            main_db_con.mass_action(querylist)
        main_db_con.after_commit(self._publish_keywords, blacklist, whitelist)

    def set_black_keywords(self, values):
        """Set blacklist to new value.

        :param values: Complete list of keywords to be set as blacklist
        """
        self.replace_keywords(blacklist=values)

    def set_white_keywords(self, values):
        """Set whitelist to new values.

        :param values: Complete list of keywords to be set as whitelist
        """
        self.replace_keywords(whitelist=values)

    def _load_list(self, table):
        """Fetch keywords for current show.

        :param table: Table to fetch list of keywords from

        :return: keywords in list
        """
        main_db_con = db.DBConnection()
        sql_results = main_db_con.select(
            'SELECT keyword '
            'FROM [{table}] '
            'WHERE show_id = ? AND indexer_id = ?'.format(table=table),
            [self.series_obj.series_id, self.series_obj.indexer]
        )

        groups = [result['keyword']
                  for result in sql_results
                  ] if sql_results else []

        if groups:
            logger.debug('BWL: {id} loaded keywords from {table}: {groups}',
                         id=self.series_obj.series_id, table=table, groups=groups)

        return groups

    def is_valid(self, result):
        """Check if result is valid according to white/blacklist for current show.

        :param result: Result to analyse
        :return: False if result is not allowed in white/blacklist, True if it is
        """
        if not (self.whitelist or self.blacklist):
            logger.debug(u'No Whitelist and Blacklist defined, check passed.')
            return True

        evaluation = check_release_group(
            getattr(result, 'release_group', None), self.whitelist, self.blacklist
        )
        logger.debug(
            'Whitelist check: %s. Blacklist check: %s',
            'Passed' if evaluation['whitelisted'] is not False else 'Failed',
            'Passed' if not evaluation['blacklisted'] else 'Failed',
        )
        return evaluation['allowed']


class BlackWhitelistNoShowIDError(Exception):
    """No show_id was given."""
