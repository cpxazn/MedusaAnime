from __future__ import absolute_import, unicode_literals

import os
import re
from os import makedirs, path
import xml.etree.cElementTree as etree
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
import tempfile
import getpass
from appdirs import user_cache_dir
from simpleanidb.helper import download_file
from simpleanidb.models import Anime
from simpleanidb.exceptions import GeneralError

import requests

__version__ = '0.1.0'
__author__ = 'Dennis Lutter'

# Get this file directly from anidb batch import api
ANIME_TITLES_URL = 'http://anidb.net/api/anime-titles.xml.gz'

# Get this file from ScudLee's managed anidb lists
ANIME_LIST_URL = 'https://raw.githubusercontent.com/ScudLee/anime-lists/master/anime-list.xml'

# Url for the anidb http api
ANIDB_URL = 'http://api.anidb.net:9001/httpapi'

# Request list Types
REQUEST_CATEGORY_LIST = 'categorylist'
REQUEST_RANDOM_RECOMMENDATION = 'randomrecommendtion'
REQUEST_HOT = 'hotanime'


_MAX_ID_DIGITS = 9
_MAX_ID = 10 ** _MAX_ID_DIGITS - 1
_STABLE_READ_ATTEMPTS = 3


def _positive_aid(value):
    """Return value as a positive ASCII decimal ID, or None when invalid."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= _MAX_ID else None
    if isinstance(value, str):
        if re.fullmatch(r'[0-9]{1,%d}' % _MAX_ID_DIGITS, value):
            aid = int(value)
            return aid if aid > 0 else None
    return None


class Anidb(object):
    def __init__(self, session=None, cache_dir=None, auto_download=True, lang=None):  # pylint: disable=too-many-arguments
        self._init_cache(cache_dir)

        self.session = session or requests.Session()
        self.session.headers.setdefault('user-agent', 'simpleanidb/{0}.{1}.{2}'.format(*__version__))

        self.auto_download = auto_download
        self._xml = None
        self._xml_cache = {}
        self.lang = lang
        if not lang:
            self.lang = 'en'

    @staticmethod
    def _get_temp_dir():
        """Returns the system temp dir"""
        if hasattr(os, 'getuid'):
            uid = 'u{0}'.format(os.getuid())
            path = os.path.join(tempfile.gettempdir(), 'simpleanidb-{0}'.format(uid))
        else:
            # For Windows
            try:
                uid = getpass.getuser()
                path = os.path.join(tempfile.gettempdir(), 'simpleanidb-{0}'.format(uid))
            except ImportError:
                path = os.path.join(tempfile.gettempdir(), 'simpleanidb')

        # Create the directory
        if not os.path.exists(path):
            os.makedirs(path)

        return path

    def _xml_path(self, url):
        return os.path.join(self._cache_dir, url.split('/')[-1])

    @staticmethod
    def _file_signature(local_file):
        try:
            stat = os.stat(local_file)
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns)

    def _read_stable(self, local_file):
        """Parse local_file and return a signature bound to the file that was parsed."""
        xml = None
        for attempt in range(_STABLE_READ_ATTEMPTS):
            before = self._file_signature(local_file)
            try:
                xml = self._read_file(local_file)
            except (OSError, etree.ParseError, ET.ParseError):
                after = self._file_signature(local_file)
                if (attempt + 1 < _STABLE_READ_ATTEMPTS
                        and before is not None and after is not None and before != after):
                    continue
                raise
            after = self._file_signature(local_file)
            if before is not None and before == after:
                return before, xml
        # The file kept changing; never record this parse as matching the current file.
        return None, xml

    def _get_xml(self, url, attribute, force=False):
        """Return the parsed XML for url, reloading local replacements without refetching."""
        local_file = self._xml_path(url)
        # Publish signature and tree as one record. A delayed caller must never
        # assign an older tree to a separate shared attribute after a refresh.
        record = self._xml_cache.get(attribute)
        signature = self._file_signature(local_file)
        if not force and record is not None and signature is not None:
            if record[0] == signature:
                return record[1]
            record = self._read_stable(local_file)
        else:
            record = self._load_xml_with_signature(url, force=force)
        self._xml_cache[attribute] = record
        return record[1]

    def _load_xml_with_signature(self, url, force=False):
        local_file = self._xml_path(url)
        if self.auto_download:
            self.download_anime_list(local_file, url, force)
        return self._read_stable(local_file)

    def _load_xml(self, url, force=False):
        return self._load_xml_with_signature(url, force=force)[1]

    def _init_cache(self, cache_dir, refresh=False):
        if not cache_dir:
            self._cache_dir = user_cache_dir('simpleanidb', appauthor='simpleanidb')  # appauthor is requered on windows
            if not os.path.isdir(self._cache_dir):
                os.makedirs(self._cache_dir)
        else:
            if not path.exists(cache_dir):
                makedirs(cache_dir)

            self._cache_dir = cache_dir
        if not os.path.isdir(self._cache_dir):
            raise ValueError('{0} does not exist'.format(self._cache_dir))
        elif not os.access(self._cache_dir, os.W_OK):
            raise IOError('{0} is not writable'.format(self._cache_dir))

    def refresh(self):
        """Refresh the xml_lists."""
        self._get_xml(ANIME_LIST_URL, '_xml_list', force=True)
        self._get_xml(ANIME_TITLES_URL, '_xml_titles', force=True)

    def search(self, term=None, autoload=False, aid=None, tvdbid=None):
        anime_ids = []

        xml_titles = self._get_xml(ANIME_TITLES_URL, '_xml_titles')

        if term:
            for anime in xml_titles.findall('anime'):
                term = term.lower()
                for title in anime.findall('title'):
                    if term in title.text.lower():
                        aid = _positive_aid(anime.get('aid'))
                        if aid is not None:
                            anime_ids.append((aid, anime))
                        break

        elif aid is not None:
            aid = _positive_aid(aid)
            if aid is not None:
                anime = xml_titles.find(".//anime[@aid='{aid}']".format(aid=aid))
                if anime is not None:
                    anime_ids.append((aid, anime))

        elif tvdbid is not None:
            list_aids = self.tvdb_id_to_aid(tvdbid)
            for list_aid in list_aids:
                list_aid = _positive_aid(list_aid)
                if list_aid is not None:
                    anime = xml_titles.find(".//anime[@aid='{aid}']".format(aid=list_aid))
                    if anime is not None:
                        anime_ids.append((list_aid, anime))

        return [Anime(self, aid, autoload, xml_node) for aid, xml_node in anime_ids]

    def aid_to_tvdb_id(self, aid):
        """
        Tranlates an aid (anidb.info anime id) to tvdbid (thetvdb.com).
        :param aid: The aid in int or string
        :return: One tvdbid as string, or None.
        """
        aid = _positive_aid(aid)
        if aid is None:
            return None

        xml_list = self._get_xml(ANIME_LIST_URL, '_xml_list')

        anime = xml_list.find(".//anime[@anidbid='{aid}']".format(aid=aid))
        # A childless <anime> element is falsy for the ElementTree truthiness test,
        # so only an absent lookup result may discard the mapping.
        return anime.attrib.get('tvdbid') if anime is not None else None

    def tvdb_id_to_aid(self, tvdbid):
        """
        Tranlates a tvdbid to aid (anidb.info anime id)
        :param tvdbid: The tvdbid in int or string
        :return: A list of matched aid's, as one show on tvdb can be matched to multiple on anidb.info, due to season mappings.
        """
        tvdbid = _positive_aid(tvdbid)
        if tvdbid is None:
            return []

        xml_list = self._get_xml(ANIME_LIST_URL, '_xml_list')

        query = ".//anime[@tvdbid='{tvdbid}']".format(tvdbid=tvdbid)
        return [anime_xml.get('anidbid') for anime_xml in xml_list.findall(query)]

    def anime(self, aid):
        return Anime(self, aid)

    def _read_file(self, path):
        with open(path, 'rb') as file_handle:
            return etree.ElementTree(file=file_handle)

    def download_anime_list(self, anime_list_path, anidb_archive_url, force=False):
        if not force and os.path.exists(anime_list_path):
            modified_date = datetime.fromtimestamp(
                os.path.getmtime(anime_list_path))
            if modified_date + timedelta(1) > datetime.now():
                return False
        return download_file(anime_list_path, anidb_archive_url)

    def get_list(self, request_type):
        """Retrieve a lists of animes from anidb.info
        @param request_type: type of list, options are:
        REQUEST_CATEGORY_LIST, REQUEST_RANDOM_RECOMMENDATION, REQUEST_HOST

        @return: A list of Anime objects.
        """
        params = {
            'request': 'anime',
            'client': 'adbahttp',
            'clientver': 100,
            'protover': 1,
            'request': request_type
        }

        self._get_url(ANIDB_URL, params=params)

        anime_ids = []
        for anime in self._xml.findall('anime'):
            aid = _positive_aid(anime.get('id'))
            if aid is not None:
                anime_ids.append((aid, anime))

        return [Anime(self, aid, False, xml_node) for aid, xml_node in anime_ids]

    def _get_url(self, url, params=None):
        """Get the an anime or list of animes in XML, raise for status for an unexpected result"""
        if not params:
            params = {}

        r = self.session.get(url, params=params)

        r.raise_for_status()

        self._xml = ET.fromstring(r.content)
        if self._xml.tag == 'error':
            raise GeneralError(self._xml.text)

        return self._xml
