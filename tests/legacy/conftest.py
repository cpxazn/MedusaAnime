# coding=utf-8
"""Keep the legacy unittest bootstrap out of pytest collection."""

# This helper has no tests. Importing it replaces DB classes process-wide.
# Legacy suites that need the bootstrap still import it explicitly.
collect_ignore = ['test_lib.py']
