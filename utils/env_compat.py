"""Environment settings that moved from the former product prefix to the current one.

The product was renamed (tools/kiwiki_rename.py). Settings are read as KIWIKI_<name> first and
then under the former BOOKOASIS_<name>, so existing .env files, compose overrides and systemd
units keep working. An empty value counts as unset, as it did for the old readers.
"""
import os

PREFIX = 'KIWIKI_'
LEGACY_PREFIX = 'BOOKOASIS_'  # kiwiki-rename: keep (installs configured before the rename)


def env_names(name):
    """Both spellings of a setting, current first."""
    return PREFIX + name, LEGACY_PREFIX + name


def env(name, default=None, environ=None):
    """Value of KIWIKI_<name>, else BOOKOASIS_<name>, else default."""
    environ = os.environ if environ is None else environ
    for key in env_names(name):
        value = environ.get(key)
        if value:
            return value
    return default
