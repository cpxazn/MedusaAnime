# coding=utf-8
"""Medusa patch for GuessIt expected_title / expected_group values."""
from __future__ import unicode_literals

from guessit.rules.common import dash, seps

from rebulk import Rebulk
from rebulk.remodule import re
from rebulk.utils import find_all


def build_expected_function(context_key):
    """Match loosely but keep the original expected string as Match.value.

    GuessIt 4.1.0 otherwise uses the separator-normalized substring as the value
    (``11.22.63`` -> ``11 22 63``). Medusa needs GuessIt 3.x semantics: punctuation
    from the expected search string is preserved (Rebulk skips formatters when
    value is set).

    Applied from :mod:`medusa.name_parser.rules` before ``default_api.configure``
    so a future vendoring of ``lib/guessit`` does not silently drop the fix.
    Consider proposing this behavior upstream.
    """

    def expected(input_string, context):
        ret = []
        for search in context.get(context_key) or ():
            if search.startswith('re:'):
                search = search[3:]
                search = search.replace(' ', '-')
                matches = (
                    Rebulk()
                    .regex(search, abbreviations=[dash], flags=re.IGNORECASE)
                    .matches(input_string, context)
                )
                for match in matches:
                    ret.append(match.span)
            else:
                value = search
                normalized_input = input_string
                normalized_search = search
                for sep in seps:
                    normalized_input = normalized_input.replace(sep, ' ')
                    normalized_search = normalized_search.replace(sep, ' ')
                for start in find_all(normalized_input, normalized_search, ignore_case=True):
                    ret.append({
                        'start': start,
                        'end': start + len(normalized_search),
                        'value': value,
                    })
        return ret

    return expected


def _append_tags_then(self, matches, when_response, context):
    """Copy ``match.tags`` before appending so shared pattern tag lists stay isolated."""
    from rebulk.utils import is_iterable

    removed = self.remove.then(matches, when_response, context)
    if is_iterable(removed):
        removed = list(removed)
        for match in removed:
            match.tags = list(match.tags) + [tag for tag in self.tags if tag not in match.tags]
    elif removed:
        removed.tags = list(removed.tags) + [tag for tag in self.tags if tag not in removed.tags]
    if removed:
        self.append.then(matches, removed, context)


def _remove_tags_then(self, matches, when_response, context):
    """Copy ``match.tags`` before removing so shared pattern tag lists stay isolated."""
    from rebulk.utils import is_iterable

    removed = self.remove.then(matches, when_response, context)
    if is_iterable(removed):
        removed = list(removed)
        for match in removed:
            match.tags = [tag for tag in match.tags if tag not in self.tags]
    elif removed:
        removed.tags = [tag for tag in removed.tags if tag not in self.tags]
    if removed:
        self.append.then(matches, removed, context)


def apply_expected_value_patch():
    """Patch GuessIt expected matchers and Rebulk tag consequences."""
    import guessit.rules.common.expected as expected_mod
    import guessit.rules.properties.release_group as release_group_mod
    import guessit.rules.properties.title as title_mod
    import rebulk.rules as rebulk_rules

    expected_mod.build_expected_function = build_expected_function
    title_mod.build_expected_function = build_expected_function
    release_group_mod.build_expected_function = build_expected_function
    rebulk_rules.AppendTags.then = _append_tags_then
    rebulk_rules.RemoveTags.then = _remove_tags_then
