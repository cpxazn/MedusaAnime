# coding=utf-8

"""
NZB Client API for SABnzbd.

https://sabnzbd.org/
https://github.com/sabnzbd/sabnzbd
"""

from __future__ import unicode_literals

import datetime
import json
import logging
from os.path import basename, dirname

from medusa import app
from medusa.helper.common import sanitize_filename
from medusa.helper.exceptions import (
    DownloadClientConnectionException,
    DownloadClientSubmissionConnectionError,
    DownloadClientSubmissionTimeout,
)
from medusa.logger.adapters.style import BraceAdapter
from medusa.session.core import MedusaSession

from requests.compat import urljoin
from requests.exceptions import ConnectionError, RequestException, Timeout

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

session = MedusaSession()


def send_nzb(nzb):
    """
    Dispatch method for sending an nzb to sabnzbd using it's api.

    :param nzb: nzb SearchResult object
    :return: result of the communication with sabnzbd (True/False)
    """
    session.params.update({
        'output': 'json',
        'ma_username': app.SAB_USERNAME,
        'ma_password': app.SAB_PASSWORD,
        'apikey': app.SAB_APIKEY,
    })

    category = app.SAB_CATEGORY
    if nzb.series.is_anime:
        category = app.SAB_CATEGORY_ANIME

    # if it aired more than 7 days ago, override with the backlog category IDs
    for cur_ep in nzb.episodes:
        if datetime.date.today() - cur_ep.airdate > datetime.timedelta(days=7):
            category = app.SAB_CATEGORY_ANIME_BACKLOG if nzb.series.is_anime else app.SAB_CATEGORY_BACKLOG

    # set up a dict with the URL params in it
    params = {
        'cat': category,
    }

    if nzb.priority:
        params['priority'] = 2 if app.SAB_FORCED else 1

    try:
        if nzb.result_type == 'nzbdata' and nzb.extra_info:
            return send_nzb_post(params, nzb)
        else:
            return send_nzb_get(params, nzb)
    except Timeout:
        raise DownloadClientSubmissionTimeout(
            'SABnzbd submission timed out. Medusa could not confirm whether the download was accepted. '
            "Check SABnzbd's queue/history before retrying, as it may already have been accepted."
        )
    except ConnectionError:
        raise DownloadClientSubmissionConnectionError(
            'Could not communicate with SABnzbd. Check that it is running and that the configured host, port '
            'and connection settings are correct. '
            "Check SABnzbd's queue/history before retrying, since the download may have been accepted "
            'before the connection failed.'
        )


def send_nzb_get(params, nzb):
    """
    Sends an NZB to SABnzbd via the API using a get request.

    :param nzb: The NZBSearchResult object to send to SAB
    :return: result of the communication with sabnzbd (True/False)
    """

    log.info('Sending NZB to SABnzbd')

    params.update({'name': nzb.url, 'mode': 'addurl'})
    url = urljoin(app.SAB_HOST, 'api')

    data = session.get_json(url, params=params, verify=False)
    if not data:
        log.info('Error connecting to sab, no data returned')
    else:
        result, text = _check_sab_response(data)
        log.debug('Result text from SAB: {0}', text)
        del text
        if result:
            return data['nzo_ids'][0]

    return False


def send_nzb_post(params, nzb):
    """
    Sends an NZB to SABnzbd via the API.

    :param params: Prepared post parameters.
    :param nzb: The NZBSearchResult object to send to SAB
    :return: result of the communication with sabnzbd (True/False)
    """

    log.info('Sending NZB to SABnzbd using the post multipart/form data.')
    url = urljoin(app.SAB_HOST, 'api')
    params['mode'] = 'addfile'
    files = {
        'name': nzb.extra_info[0]
    }

    data = session.params
    data.update(params)
    data['nzbname'] = sanitize_filename(nzb.name)

    # Empty session.params, because else these are added to the url.
    session.params = {}

    data = session.get_json(url, method='POST', data=data, files=files, verify=False)
    if not data:
        log.info('Error connecting to sab, no data returned')
    else:
        result, text = _check_sab_response(data)
        log.debug('Result text from SAB: {0}', text)
        del text
        if result:
            return data['nzo_ids'][0]

    return False


def _check_sab_response(jdata):
    """
    Check response from SAB.

    :param jdata: Response from requests api call
    :return: a list of (Boolean, string) which is True if SAB is not reporting an error
    """
    error = jdata.get('error')

    if error == 'API Key Required':
        log.warning("Sabnzbd's API key is missing")
    elif error == 'API Key Incorrect':
        log.warning("Sabnzbd's API key is incorrect")
    elif error:
        log.error('Sabnzbd encountered an error: {0}', error)

    return not error, error or json.dumps(jdata)


def get_sab_access_method(host=None):
    """
    Find out how we should connect to SAB.

    :param host: hostname where SAB lives
    :return: (boolean, string) with True if method was successful
    """
    session.params.update({
        'output': 'json',
        'ma_username': app.SAB_USERNAME,
        'ma_password': app.SAB_PASSWORD,
        'apikey': app.SAB_APIKEY,
    })
    url = urljoin(host, 'api')
    data = session.get_json(url, params={'mode': 'auth'}, verify=False)
    if not data:
        log.info('Error connecting to sab, no data returned')
    else:
        return _check_sab_response(data)


def test_authentication(host=None, username=None, password=None, apikey=None):
    """
    Send a simple API request to SAB to determine if the given connection information is connect.

    :param host: The host where SAB is running (incl port)
    :param username: The username to use for the HTTP request
    :param password: The password to use for the HTTP request
    :param apikey: The API key to provide to SAB
    :return: A tuple containing the success boolean and a message
    """
    session.params.update({
        'ma_username': username or app.SAB_USERNAME,
        'ma_password': password or app.SAB_PASSWORD,
        'apikey': apikey or app.SAB_APIKEY,
        'mode': 'queue',
        'output': 'json'
    })
    url = urljoin(host or app.SAB_HOST, 'api')

    data = session.get_json(url, verify=False)

    if not data:
        msg = 'Error connecting to SABnzbd, no data returned'
        log.warning(msg)
        return False, msg
    else:
        # check the result and determine if it's good or not
        result, text = _check_sab_response(data)
        return result, 'Successfully connected to SABnzbd' if result else text


def _validate_sab_metadata(section, label):
    """Validate optional SABnzbd pagination metadata."""
    for key in ('noofslots', 'noofslots_total', 'start', 'limit', 'finish'):
        if key in section:
            value = section[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise DownloadClientConnectionException(
                    'Invalid {0} metadata while fetching sabnzbd {1}.'.format(key, label))


def _sab_section_complete(section):
    """Return whether a returned SABnzbd page is a complete snapshot."""
    slots = section['slots']
    if section.get('start', 0) != 0 or len(slots) > section.get('limit', 100):
        return False
    totals = [section[key] for key in ('noofslots_total', 'noofslots') if key in section]
    return bool(totals) and all(total == len(slots) for total in totals)


def _get_sab_section(mode, host, api_key):
    """Fetch fresh data: stale negative results can retire newly submitted downloads."""
    url = urljoin(host, 'api')
    params = {'mode': mode, 'apikey': api_key, 'output': 'json', 'failed_only': 0, 'limit': 100}
    try:
        response = session.get(url, params=params, verify=False)
        if response.status_code != 200:
            raise ValueError('Unexpected HTTP status')
        data = response.json()
    except (RequestException, ValueError, TypeError, AttributeError) as error:
        raise DownloadClientConnectionException('Failed SABnzbd ' + mode) from error

    section = data.get(mode) if isinstance(data, dict) else None
    if not isinstance(section, dict):
        raise DownloadClientConnectionException('Invalid SABnzbd ' + mode)
    for item in (data, section):
        if item.get('error') or item.get('status') is False or item.get('success') is False:
            raise DownloadClientConnectionException('SABnzbd reported an error: ' + mode)

    slots = section.get('slots')
    if not isinstance(slots, list) or not all(
            isinstance(slot, dict)
            and isinstance(slot.get('nzo_id'), str) and slot['nzo_id']
            and isinstance(slot.get('status'), str) and slot['status']
            for slot in slots):
        raise DownloadClientConnectionException(
            'Invalid sabnzbd {0} slots.'.format(mode))

    _validate_sab_metadata(section, mode)
    return section


def get_nzb_by_id(nzo_id):
    """Only consult history after a complete, successful current queue miss."""
    if not isinstance(nzo_id, str) or not nzo_id.strip():
        raise DownloadClientConnectionException('Missing SABnzbd identifier')
    host, api_key = app.SAB_HOST, app.SAB_APIKEY
    for mode in ('queue', 'history'):
        section = _get_sab_section(mode, host, api_key)
        if (host, api_key) != (app.SAB_HOST, app.SAB_APIKEY):
            raise DownloadClientConnectionException('SABnzbd configuration changed during lookup')
        for slot in section['slots']:
            if slot['nzo_id'] == nzo_id:
                return slot
        if not _sab_section_complete(section):
            raise DownloadClientConnectionException('Incomplete SABnzbd ' + mode)
    return False


def nzb_completed(nzo_id):
    """Check if an nzb has completed download."""
    nzb = get_status(nzo_id)
    if not nzb:
        return False

    return str(nzb) == 'Completed'


def get_status(nzo_id):
    """
    Return nzb status (Paused, Downloading, Downloaded, Failed, Completed).

    :return: ClientStatus object.
    """
    from medusa.schedulers.download_handler import ClientStatus

    nzb = get_nzb_by_id(nzo_id)
    if not nzb:
        return False

    client_status = ClientStatus()

    try:
        nzb_status = nzb['status']
        if not isinstance(nzb_status, str) or not nzb_status:
            raise ValueError('Invalid status')

        if nzb_status in ('Paused', 'Downloading', 'Downloaded', 'Failed', 'Extracting', 'Completed'):
            client_status.set_status_string(nzb_status)
        else:
            client_status.set_status_string('Downloading')

        # Get Progress
        if nzb_status == 'Completed':
            client_status.progress = 100
        elif nzb.get('percentage'):
            client_status.progress = int(nzb['percentage'])

        # Store destination
        storage = nzb.get('storage', '')
        if storage:
            if basename(storage) == nzb.get('name'):
                client_status.destination = storage
                client_status.resource = nzb.get('nzb_name')
            else:
                client_status.destination = dirname(storage)
                client_status.resource = basename(storage)
    except (KeyError, TypeError, ValueError) as error:
        raise DownloadClientConnectionException(
            'Incomplete data for SABnzbd item {0}. Error: {1}'.format(nzo_id, error)) from error

    return client_status
