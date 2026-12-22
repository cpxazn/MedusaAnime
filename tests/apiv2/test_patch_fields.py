# coding=utf-8
"""Regression tests for API patch-field setter error handling."""

from medusa.server.api.v2.base import ListField

import pytest


class _Target(object):
    aliases = set()


def _broken_setter(target, attr, value):
    raise AttributeError('setter failed after partial work')


def test_custom_setter_error_can_abort_transaction_patch():
    target = _Target()
    field = ListField(
        target, 'aliases', setter=_broken_setter, check_target=False,
        suppress_setter_errors=False,
    )

    with pytest.raises(AttributeError, match='setter failed'):
        field.patch(target, [])


class _PropertyTarget:
    def __init__(self):
        self._aliases = []

    @property
    def aliases(self):
        return self._aliases

    @aliases.setter
    def aliases(self, value):
        self._aliases = value
        raise AttributeError('property setter failed after partial work')


def test_real_property_setter_error_is_not_suppressed():
    target = _PropertyTarget()
    field = ListField(
        target, 'aliases', check_target=False, suppress_setter_errors=False,
    )

    with pytest.raises(AttributeError, match='property setter failed'):
        field.patch(target, ['New Alias'])


def test_legacy_setter_error_suppression_remains_available():
    target = _Target()
    field = ListField(target, 'aliases', setter=_broken_setter, check_target=False)

    assert field.patch(target, []) is False
