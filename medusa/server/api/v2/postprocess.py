# coding=utf-8
"""Request handler for statistics."""
from __future__ import unicode_literals

import json
import logging
import os

from medusa import app
from medusa.logger.adapters.style import CustomBraceAdapter
from medusa.process_tv import PostProcessQueueItem, priority_identity
from medusa.server.api.v2.base import BaseRequestHandler

from tornado.escape import json_decode


log = CustomBraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())


def _unique_fields(pairs):
    """Do not let a later key override a priority authorization or target."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('Duplicate field')
    return fields


class PostProcessHandler(BaseRequestHandler):
    """Postprocess request handler."""

    #: resource name
    name = 'postprocess'
    #: identifier
    identifier = ('identifier', r'priority-v1|[0-9a-f-]+')
    #: allowed HTTP methods
    allowed_methods = ('GET', 'POST',)

    @staticmethod
    def _collect_queue_items(queue_action):
        """Collect pending, running and history items deduplicated by identifier."""
        pending = list(getattr(queue_action, 'queue', None) or [])
        current = getattr(queue_action, 'current_item', None)
        running = [current] if current is not None else []
        history = list(getattr(queue_action, 'history', None) or [])

        items = []
        seen = set()

        def add_item(item, state):
            identifier = getattr(item, 'identifier', None)
            if identifier in seen:
                return
            seen.add(identifier)
            data = dict(item.to_json)
            data['state'] = state
            items.append(data)

        for item in pending:
            add_item(item, 'pending')
        for item in running:
            is_active = getattr(item, 'inProgress', False) or getattr(item, 'success', None) is None
            is_alive = getattr(item, 'is_alive', None)
            if callable(is_alive):
                try:
                    is_active = bool(is_active or is_alive())
                except Exception:
                    pass
            if is_active:
                state = 'running'
            else:
                state = 'failed' if getattr(item, 'success', None) is False else 'finished'
            add_item(item, state)
        for item in history:
            state = 'failed' if getattr(item, 'success', None) is False else 'finished'
            add_item(item, state)
        return items

    def _get_items(self, queue_action, identifier):
        queue_action_lock = getattr(queue_action, 'lock', None)
        if queue_action_lock is not None and hasattr(type(queue_action_lock), '__enter__'):
            with queue_action_lock:
                items = self._collect_queue_items(queue_action)
        else:
            items = self._collect_queue_items(queue_action)

        if identifier:
            for item in items:
                if item.get('identifier') == identifier:
                    return self._ok(data=item)
            return self._not_found('Post process queue item not found')

        return self._ok(data=items)

    def get(self, identifier=None):
        """Collect postprocess queue items.

        :param identifier:
        """
        if identifier == 'priority-v1':
            if os.name != 'posix':
                return self._not_found('Single-resource priority unavailable')
            return self._ok(data={'singleResourcePriorityVersion': 1})
        queue_action = app.post_processor_queue_scheduler.action
        return self._get_items(queue_action, identifier)

    def post(self, identifier=None):
        """Queue a postprocess job."""
        try:
            if identifier == 'priority-v1':
                data = json.loads(self.request.body, object_pairs_hook=_unique_fields)
            else:
                data = json_decode(self.request.body)
        except ValueError:
            return self._bad_request('Expected a JSON object')
        if not isinstance(data, dict):
            return self._bad_request('Expected a JSON object')

        proc_dir = data.get('proc_dir', '')
        resource = data.get('resource', '')
        for key, target in (('proc_dir', proc_dir), ('resource', resource)):
            if not isinstance(target, str) or '\x00' in target or (target and not target.strip()):
                return self._bad_request('{0} must be a valid path string'.format(key))
        process_method = data.get('process_method', app.PROCESS_METHOD)
        proc_type = data.get('proc_type', '')

        flags = {}
        for flag in ('force', 'is_priority', 'delete_on', 'failed', 'ignore_subs'):
            value = data.get(flag, False)
            if not isinstance(value, bool):
                return self._bad_request('{0} must be a JSON boolean'.format(flag))
            flags[flag] = value

        # Older servers do not route this endpoint, even if a preflight becomes stale.
        identity = None
        if identifier == 'priority-v1' or flags['is_priority']:
            if set(data).difference(flags, ('proc_dir', 'resource', 'proc_type', 'process_method')):
                return self._bad_request('Unsupported priority field')
            if (identifier != 'priority-v1' or not flags['is_priority'] or proc_type != 'manual'
                    or data.get('process_method') != 'copy' or flags['delete_on'] or flags['failed']):
                return self._bad_request('is_priority requires /postprocess/priority-v1 and manual copy')
            try:
                identity = priority_identity(proc_dir, resource)
            except (ValueError, OSError):
                return self._bad_request('Expected one regular video in a dedicated staging directory')

        if not proc_dir:
            # A missing target can expand to the entire download tree, even for an NZB resource.
            if (any(flags[key] for key in ('is_priority', 'force', 'delete_on', 'failed'))
                    or proc_type not in ('', 'auto', 'manual') or process_method not in ('copy', 'hardlink')):
                return self._bad_request('Explicit proc_dir required for these processing options')
            if app.PROCESS_AUTOMATICALLY and app.TV_DOWNLOAD_DIR:
                proc_dir = app.TV_DOWNLOAD_DIR
                log.info('Using configured post processing directory: {directory}',
                         {'directory': proc_dir})
            else:
                return self._bad_request(
                    'Missing attribute `proc_dir`. '
                    'Provide a proc_dir. Or configure Scheduled postprocessing icw. a Post processing directory.'
                )

        queue_item = PostProcessQueueItem(
            path=proc_dir,
            process_method=process_method,
            info_hash=None,
            resource_name=resource,
            force=flags['force'],
            is_priority=flags['is_priority'],
            delete_on=flags['delete_on'],
            failed=flags['failed'],
            proc_type=proc_type,
            ignore_subs=flags['ignore_subs'],
            priority_identity=identity,
            process_single_resource=True
        )
        queue_action = app.post_processor_queue_scheduler.action

        reserve_item = getattr(type(queue_action), 'reserve_item', None)
        if callable(reserve_item):
            status, active_item, conflicts = queue_action.reserve_item(queue_item)
            if status == 'queued':
                return self._created(data={
                    'status': 'success',
                    'message': 'Post process action queued',
                    'queueItem': active_item.to_json
                }, identifier=active_item.identifier if identity is None else None)
            if status in ('already_queued', 'already_running'):
                message = (
                    'Post process action already running'
                    if status == 'already_running' else
                    'Post process action already queued'
                )
                return self._accepted(data={
                    'status': status,
                    'message': message,
                    'queueItem': active_item.to_json
                })
            conflict_fields = ', '.join(conflicts) or 'unknown'
            return self._conflict(
                'Conflicting postprocess job {identifier} is already active for path {path!r} '
                'and resource {resource!r}; conflicting options: {fields}'.format(
                    identifier=getattr(active_item, 'identifier', None),
                    path=active_item.path,
                    resource=active_item.resource_name,
                    fields=conflict_fields,
                )
            )

        if identity is not None:
            return self._bad_request('Priority requires queue reservation')

        # Fallback for custom/Mock queue actions that only expose add_item.
        existing_item = queue_action.add_item(queue_item)
        if (
            isinstance(existing_item, PostProcessQueueItem)
            and existing_item is not queue_item
        ):
            already_running = False
            try:
                already_running = bool(queue_action.is_running(existing_item))
            except Exception:
                pass
            status = 'already_running' if already_running else 'already_queued'
            return self._accepted(data={
                'status': status,
                'message': 'Post process action already running' if already_running
                           else 'Post process action already queued',
                'queueItem': existing_item.to_json
            })

        return self._created(data={
            'status': 'success',
            'message': 'Post process action queued',
            'queueItem': queue_item.to_json
        }, identifier=queue_item.identifier)
