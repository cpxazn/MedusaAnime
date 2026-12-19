# coding=utf-8

from __future__ import unicode_literals

import logging
import traceback
from os.path import join

from dogpile.cache.api import NO_VALUE

from medusa import app
from medusa.cache import recommended_series_cache
from medusa.indexers.config import EXTERNAL_ANIDB
from medusa.logger.adapters.style import BraceAdapter
from medusa.show.recommendations.recommended import (
    ANIDB_RECOMMENDED_NAMESPACE,
    BasePopular,
    MissingTvdbMapping,
    RecommendedShow,
    cached_aid_to_tvdb,
    positive_id,
)

from simpleanidb import Anidb, REQUEST_HOT
from simpleanidb.exceptions import GeneralError


log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())


def create_key_from_anidb_series(namespace, fn, **kw):
    """Create a key made of indexer name and show ID."""
    def generate_key(*args, **kw):
        raw_aid = getattr(args[1], 'aid', None)
        show_id = positive_id(raw_aid)
        if show_id is None:
            show_id = 'invalid:{0}:{1!r}'.format(type(raw_aid).__name__, raw_aid)
        show_key = f'{namespace}_{show_id}'
        return show_key
    return generate_key


def _cacheable_recommended_show(show):
    """Only cache derived recommendations with valid AniDB/TVDB identities."""
    if show is None:
        return False
    ids = getattr(show, 'ids', None)
    if not isinstance(ids, dict):
        return False
    return (positive_id(ids.get('tvdb_id')) is not None
            and positive_id(ids.get('anidb_id')) is not None)


class AnidbPopular(BasePopular):  # pylint: disable=too-few-public-methods

    TITLE = 'Anidb Popular'
    CACHE_SUBFOLDER = __name__.split('.')[-1] if '.' in __name__ else __name__

    def __init__(self):
        """Class retrieves a specified recommended show list from Trakt.

        List of returned shows is mapped to a RecommendedShow object
        """
        super(AnidbPopular, self).__init__()
        self.cache_subfolder = AnidbPopular.CACHE_SUBFOLDER
        self.recommender = AnidbPopular.TITLE
        self.source = EXTERNAL_ANIDB
        self.base_url = 'https://anidb.net/perl-bin/animedb.pl?show=anime&aid={aid}'

    @recommended_series_cache.cache_on_arguments(
        namespace=ANIDB_RECOMMENDED_NAMESPACE,
        function_key_generator=create_key_from_anidb_series,
        should_cache_fn=_cacheable_recommended_show)
    def _cached_recommended_show(self, series):
        """Build the derived recommendation; only valid mappings are cached."""
        return self._build_recommended_show(series)

    def _build_recommended_show(self, series):
        anidb_id = positive_id(getattr(series, 'aid', None))
        if anidb_id is None:
            return None
        try:
            tvdb_id = cached_aid_to_tvdb(anidb_id)
        except Exception:
            log.warning("Couldn't map AniDB id {aid} to a TVDB id", aid=anidb_id)
            return None
        if tvdb_id is None:
            log.warning("Couldn't map AniDB id {aid} to a TVDB id", aid=anidb_id)
            return None

        rec_show = RecommendedShow(
            self,
            anidb_id,
            str(series.title),
            **{'rating': series.rating_permanent,
                'votes': series.count_permanent,
                'image_href': self.base_url.format(aid=anidb_id),
                'ids': {
                    'tvdb_id': tvdb_id,
                    'anidb_id': anidb_id
                },
                'is_anime': True,
                'subcat': 'hot'}
        )

        # Check cache or get and save image
        use_default = self.default_img_src if not series.picture.url else None
        rec_show.cache_image(series.picture.url, default=use_default)

        return rec_show

    def _create_recommended_show(self, series):
        """Return a cached recommendation unless it is a stale derived miss."""
        if positive_id(getattr(series, 'aid', None)) is None:
            return None
        key = create_key_from_anidb_series(ANIDB_RECOMMENDED_NAMESPACE, None)(self, series)
        cached = recommended_series_cache.get(key)
        if cached is not NO_VALUE:
            if _cacheable_recommended_show(cached):
                return cached
            recommended_series_cache.delete(key)
        rec_show = self._cached_recommended_show(series)
        return rec_show if _cacheable_recommended_show(rec_show) else None

    def fetch_popular_shows(self, list_type=REQUEST_HOT):
        """Get popular show information from IMDB."""
        series = []
        result = []

        try:
            series = Anidb(cache_dir=join(app.CACHE_DIR, 'simpleanidb')).get_list(list_type)
        except GeneralError as error:
            log.warning('Could not connect to AniDB service: {0}', error)

        for show in series:
            try:
                recommended_show = self._create_recommended_show(series=show)
                if recommended_show:
                    recommended_show.save_to_db()
                    result.append(recommended_show)
            except MissingTvdbMapping:
                log.info('Could not parse AniDB show {0}, missing tvdb mapping', show.title)
            except Exception:
                log.warning('Could not parse AniDB show, with exception: {0}', traceback.format_exc())

        return result
