# coding=utf-8

"""Scene exceptions module."""

from __future__ import unicode_literals

import logging
from collections import namedtuple
from collections.abc import Mapping

from medusa import db
from medusa.logger.adapters.style import BraceAdapter
from medusa.scene_exceptions import get_season_scene_exceptions

logger = BraceAdapter(logging.getLogger(__name__))
logger.logger.addHandler(logging.NullHandler())

SearchTemplate = namedtuple('Template', 'id, template, title, series, season, enabled, default, season_search')

_TRUE_STRINGS = frozenset(('true', 'yes', 'on', '1'))
_FALSE_STRINGS = frozenset(('false', 'no', 'off', '0', ''))


def _coerce_bool_int(value, default=0):
    """Coerce API/template boolean fields to 0/1 for database storage."""
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'replace')
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_STRINGS:
            return 1
        if normalized in _FALSE_STRINGS:
            return 0
        try:
            return int(normalized)
        except ValueError:
            return default
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class SearchTemplates(object):
    """Search template manager for a show."""

    def __init__(self, show_obj=None):
        """Initialize a search template object."""
        self.show_obj = show_obj
        self.templates = []
        self.search_separator = ' '
        self.main_db_con = db.DBConnection()

    def _after_commit(self, callback, *args):
        """Use the real DB transaction hook, with legacy test-double fallback."""
        after_commit = getattr(self.main_db_con, 'after_commit', None)
        if callable(after_commit):
            after_commit(callback, *args)
        else:
            callback(*args)

    def _publish_templates(self, templates):
        self.templates = list(templates)

    def generate(self, aliases=None, publish=True):
        """
        Generate a list of search templates.

        Load existing search templates from main.db search_templates.
        Add default search templates from scene_exceptions when needed.
        ``aliases`` lets an alias transaction generate patterns without
        reading the old cache before that transaction commits.
        """
        assert self.show_obj, 'You need to configure a show object before generating exceptions.'

        if aliases is None:
            aliases = self.show_obj.aliases
        if aliases:
            alias_items = [(exception.season, exception.title) for exception in aliases]
            scene_exceptions = [
                {'season': season, 'title': title} for season, title in alias_items
            ]
        else:
            scene_exceptions = self.main_db_con.select(
                'SELECT season, title '
                'FROM scene_exceptions '
                'WHERE indexer = ? AND series_id = ? AND title IS NOT ?',
                [self.show_obj.indexer, self.show_obj.series_id, self.show_obj.name]
            ) or []
            alias_items = [(exception['season'], exception['title']) for exception in scene_exceptions]

        show_name = {'season': -1, 'title': self.show_obj.name}

        for exception in [show_name] + scene_exceptions:
            self._generate_episode_search_pattern(exception, alias_items=alias_items)
            self._generate_season_search_pattern(exception)

        templates = self.read_from_db(publish=False)
        if publish:
            self._publish_templates(templates)
        return templates

    def _clean(self):
        """Clean up templates when there is no scene exception for it anymore."""
        # Get the default title search string for Episode and Season
        self.main_db_con.action("""
            DELETE from search_templates
            WHERE indexer = ?
            AND series_id = ?
            AND `default` = 1
            AND title not in (select title from scene_exceptions where indexer = ? and series_id = ?)
            AND title != ?
        """, [
            self.show_obj.indexer, self.show_obj.series_id,
            self.show_obj.indexer, self.show_obj.series_id,
            self.show_obj.name,
        ])

    def _generate_episode_search_pattern(self, exception, alias_items=None):
        """Insert default search template into db."""
        template = self._get_episode_search_strings(
            exception['title'], exception['season'], alias_items=alias_items
        )

        new_values = {
            'template': template,
            'title': exception['title'],
            'indexer': self.show_obj.indexer,
            'series_id': self.show_obj.series_id,
            'season': exception['season'],
            '`default`': 1,
            'season_search': 0
        }
        control_values = {
            'indexer': self.show_obj.indexer,
            'series_id': self.show_obj.series_id,
            'title': exception['title'],
            'season': exception['season'],
            '`default`': 1,
            '`season_search`': 0
        }

        logger.debug(
            'Generating default search template for show {show}, creating template {template}, title {title}, season {season}',
            {'show': self.show_obj.name, 'template': template, 'title': exception['title'], 'season': exception['season']}
        )

        # use a custom update/insert method to get the data into the DB
        self.main_db_con.upsert('search_templates', new_values, control_values)

    def _generate_season_search_pattern(self, exception):
        """Add the default search template to db."""
        template = self._get_season_search_strings(exception['title'])

        new_values = {
            'template': template,
            'title': exception['title'],
            'indexer': self.show_obj.indexer,
            'series_id': self.show_obj.series_id,
            'season': exception['season'],
            '`default`': 1,
            'season_search': 1
        }
        control_values = {
            'template': template,
            'indexer': self.show_obj.indexer,
            'series_id': self.show_obj.series_id,
            'title': exception['title'],
            'season': exception['season'],
            '`default`': 1,
            '`season_search`': 1
        }

        # use a custom update/insert method to get the data into the DB
        self.main_db_con.upsert('search_templates', new_values, control_values)

    def save(self, template):
        """Validate template and save to db."""
        template_default = _coerce_bool_int(template.get('default', 0))
        season_search = _coerce_bool_int(template.get('seasonSearch', 0))
        if template.get('id') is not None:
            new_values = {
                'template': template['template'],
                'title': template['title'],
                'season': template['season'],
                '`default`': template_default,
                'enabled': template['enabled'],
                'season_search': season_search
            }
            control_values = {
                'indexer': self.show_obj.indexer,
                'series_id': self.show_obj.series_id,
                'search_template_id': template['id'],
            }
        else:
            new_values = {
                'enabled': template['enabled'],
            }
            control_values = {
                'indexer': self.show_obj.indexer,
                'series_id': self.show_obj.series_id,
                'title': template['title'],
                'season': template['season'],
                '`default`': template_default,
                'season_search': season_search,
                'template': template['template'],
            }

        # use a custom update/insert method to get the data into the DB
        self.main_db_con.upsert('search_templates', new_values, control_values)

    def read_from_db(self, clean=True, publish=True):
        """Read templates, optionally cleaning and publishing the memory list."""
        if clean:
            self._clean()

        templates_list = []
        templates = self.main_db_con.select(
            'SELECT * '
            'FROM search_templates '
            'WHERE indexer=? AND series_id=?',
            [self.show_obj.indexer, self.show_obj.series_id]
        ) or []

        for template in templates:
            search_template_id = template['search_template_id']
            search_template = template['template']
            title = template['title']
            season = template['season']
            enabled = bool(template['enabled'])
            default = bool(template['default'])
            season_search = bool(template['season_search'])

            templates_list.append(SearchTemplate(
                id=search_template_id,
                template=search_template,
                title=title,
                series=self.show_obj,
                season=season,
                enabled=enabled,
                default=default,
                season_search=season_search
            ))

        if publish:
            self._publish_templates(templates_list)
        return templates_list

    def _create_air_by_date_search_string(self, title):
        """Create a search string used for series that are indexed by air date."""
        return '%SN' + self.search_separator + '%A-D'

    def _create_sports_search_string(self, title):
        """Create a search string used for sport series."""
        episode_string = '%SN' + self.search_separator
        episode_string += '%ADb'
        return episode_string.strip()

    def _create_anime_search_string(self, title, season, alias_items=None):
        """Create a search string used for as anime 'marked' shows."""
        episode_string = '%SN' + self.search_separator

        # If the show name is a season scene exception, we want to use the episode number
        if alias_items is None:
            alias_titles = [
                scene_exception.title
                for scene_exception in get_season_scene_exceptions(self.show_obj, season)
            ]
        else:
            alias_titles = [alias_title for alias_season, alias_title in alias_items if alias_season == season]
        if title in alias_titles:
            # This is apparently a season exception, let's use the episode instead of absolute
            ep = '%0XE'
        else:
            ep = '%XAB' if self.show_obj.is_scene else '%AB'

        episode_string += ep

        return episode_string.strip()

    def _create_default_search_string(self, title):
        """Create a default search string, used for standard type S01E01 tv series."""
        episode_string = '%SN' + self.search_separator

        episode_string += 'S%0XS' if self.show_obj.is_scene else 'S%0S'
        episode_string += 'E%0XE' if self.show_obj.is_scene else 'E%0E'

        return episode_string.strip()

    def _get_episode_search_strings(self, title, season=-1, alias_items=None):
        """Get episode search template string."""
        if self.show_obj.air_by_date:
            return self._create_air_by_date_search_string(title)
        elif self.show_obj.sports:
            return self._create_sports_search_string(title)
        elif self.show_obj.anime:
            return self._create_anime_search_string(title, season, alias_items=alias_items)
        else:
            return self._create_default_search_string(title)

    def _get_season_search_strings(self, title):
        """
        Get season search template string.

        Let's try to mimic a basic season search string, based on the chosen format.
        Note that this is aducated guess, as some providers can override the season search strings.
        We do not take this into account.

        :param title: Show's title.
        """
        episode_string = '%SN' + self.search_separator

        if self.show_obj.air_by_date or self.show_obj.sports:
            season_search_string = episode_string + '%A-D'
        elif self.show_obj.anime:
            season_search_string = episode_string + 'Season'
        else:
            season_search_string = episode_string + 'S%0S'

        return season_search_string

    def remove_custom(self):
        """Remove all custom templates for this show."""
        self.main_db_con.action("""
            DELETE from search_templates
            WHERE indexer = ?
            AND series_id = ?
            AND `default` = 0
        """, [
            self.show_obj.indexer, self.show_obj.series_id,
        ])

    @staticmethod
    def validate_templates(templates):
        """Validate the complete replacement before any existing rows are removed."""
        if not isinstance(templates, (list, tuple)):
            raise ValueError('Search templates must be a list.')
        normalized = []
        required = {'template', 'title', 'season', 'enabled'}
        for template in templates:
            if not isinstance(template, Mapping):
                raise ValueError('Each search template must be an object.')
            missing = required.difference(template)
            if missing:
                raise ValueError('Search template is missing: {0}'.format(', '.join(sorted(missing))))
            if not isinstance(template['template'], str) or not isinstance(template['title'], str):
                raise ValueError('Search template pattern and title must be strings.')
            raw_season = template['season']
            if isinstance(raw_season, bool):
                raise ValueError('Search template season must be an integer.')
            try:
                season = int(raw_season)
            except (TypeError, ValueError):
                raise ValueError('Search template season must be an integer.')
            if isinstance(raw_season, float) and raw_season != season:
                raise ValueError('Search template season must be an integer.')
            if isinstance(template.get('id'), (Mapping, list, tuple, set)):
                raise ValueError('Search template id must be scalar.')
            if isinstance(template['enabled'], (Mapping, list, tuple, set)):
                raise ValueError('Search template enabled must be scalar.')
            copied = dict(template)
            copied['season'] = season
            normalized.append(copied)
        return normalized

    def update(self, templates):
        """
        Update the search templates.

        Enable/Disable default templates.
        Add/Remote/Update custom templates.
        """
        templates = self.validate_templates(templates)
        new_templates = []
        self.remove_custom()
        for template in templates:
            is_default = bool(_coerce_bool_int(template.get('default', 0)))
            is_season_search = bool(_coerce_bool_int(template.get('seasonSearch', 0)))
            # Check if the scene exception still exists in db
            if is_default:
                find_scene_exception = self.main_db_con.select(
                    'SELECT season, title '
                    'FROM scene_exceptions '
                    'WHERE indexer = ? AND series_id = ? '
                    'AND title = ? AND season = ?',
                    [self.show_obj.indexer, self.show_obj.series_id, template['title'], template['season']]
                )
                if not find_scene_exception and template['title'] != self.show_obj.name:
                    continue

            # Save to db
            self.save(template)

            new_templates.append(SearchTemplate(
                id=template.get('id'),
                template=template['template'],
                title=template['title'],
                series=self.show_obj,
                season=template['season'],
                enabled=template['enabled'],
                default=is_default,
                season_search=is_season_search
            ))

        self._after_commit(self._publish_templates, new_templates)
        return new_templates

    def to_json(self):
        """Return in json format."""
        return [{
            'id': search_template.id,
            'title': search_template.title,
            'template': search_template.template,
            'season': search_template.season,
            'enabled': search_template.enabled,
            'default': search_template.default,
            'seasonSearch': search_template.season_search} for search_template in self.templates
        ]
