"""Validate provider identifiers and resolve files under a caller-selected provider root."""
import os
import re
from pathlib import Path, PureWindowsPath


def validate_provider_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', value):
        raise ValueError('Invalid provider ID')
    return value


def provider_path(root, *parts):
    base = Path(root).resolve()
    relative = []
    for part in parts:
        name = os.fspath(part)
        if not isinstance(name, str):
            raise ValueError('Invalid provider path')
        segments = name.replace('\\', '/').split('/')
        if any(segment in ('', '.', '..') or ':' in segment or '\x00' in segment
               for segment in segments) or PureWindowsPath(name).drive:
            raise ValueError('Invalid provider path')
        relative.extend(segments)
    if not relative:
        raise ValueError('Expected a file or directory under the provider root')
    target = base.joinpath(*relative).resolve()
    if target == base or not target.is_relative_to(base):
        raise ValueError('Provider path is outside its root')
    return target
