# -*- coding: utf-8 -*-
"""Read the flat info.yaml sidecar used by text novel folders."""
import datetime
import os

import yaml

from .kavita_yaml import clean_html_tags, read_file_with_timeout

TARGET_FILENAME = 'info.yaml'

_STATUS_VALUES = {
    'ongoing': '0',
    'serializing': '0',
    'serial': '0',
    'serialized': '0',
    'publishing': '0',
    'in_progress': '0',
    '연재': '0',
    '연재중': '0',
    'hiatus': '1',
    'paused': '1',
    'suspended': '1',
    'on_hold': '1',
    '휴재': '1',
    '휴재중': '1',
    'complete': '2',
    'completed': '2',
    'finished': '2',
    'ended': '2',
    '완결': '2',
    '완결됨': '2',
}


def _normalize_key(value):
    return str(value or '').strip().casefold().replace('-', '_').replace(' ', '_')


def _as_text(value):
    if value is None or isinstance(value, dict):
        return ''
    if isinstance(value, set):
        value = sorted(value, key=str)
    if isinstance(value, (list, tuple)):
        return ', '.join(text for item in value if (text := _as_text(item)))
    return str(value).strip()


def _get_value(sources, *keys):
    wanted = {_normalize_key(key) for key in keys}
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if _normalize_key(key) not in wanted or value is None or value == '':
                continue
            if isinstance(value, (list, tuple, set, dict)) and not value:
                continue
            return value
    return None


def _normalize_status(value):
    text = _as_text(value)
    if text in ('0', '1', '2'):
        return text
    normalized = _normalize_key(text)
    return _STATUS_VALUES.get(normalized, '')


def _date_from_parts(sources):
    """Build an ISO date from separate year/month/day YAML fields."""
    year_value = _get_value(sources, 'year')
    if year_value is None:
        return ''

    month_value = _get_value(sources, 'month')
    day_value = _get_value(sources, 'day')
    try:
        year = int(_as_text(year_value))
        month = int(_as_text(month_value)) if month_value is not None else 1
        day = int(_as_text(day_value)) if day_value is not None else 1
        return datetime.date(year, month, day).isoformat()
    except (TypeError, ValueError, OverflowError):
        return ''


def _empty_metadata():
    return {
        'title': '',
        'author': '',
        'isbn': '',
        'publisher': '',
        'summary': '',
        'link': '',
        'release_date': '',
        'genre': '',
        'tags': '',
        'books_lv': '',
        'publication_status': '',
        'parser_warnings': [],
    }


def parse(target_path, files=None, is_remote=False):
    return parse_info_yaml(target_path, files=files, is_remote=is_remote)


def parse_info_yaml(folder_path, files=None, is_remote=False):
    meta = _empty_metadata()
    actual_filename = TARGET_FILENAME

    if files is not None:
        actual_filename = next(
            (name for name in files if name.lower() == TARGET_FILENAME),
            None,
        )
        if not actual_filename:
            return meta
    else:
        try:
            actual_filename = next(
                (name for name in os.listdir(folder_path) if name.lower() == TARGET_FILENAME),
                None,
            )
        except Exception:
            return meta
        if not actual_filename:
            return meta

    yaml_path = os.path.join(folder_path, actual_filename)
    content = read_file_with_timeout(yaml_path, is_remote)
    if content is None:
        meta['parser_warnings'].append({
            'file_path': yaml_path,
            'filename': actual_filename,
            'error_type': 'YamlReadError',
            'message': 'Could not read info.yaml',
        })
        return meta

    try:
        data = yaml.safe_load(content)
    except Exception as exc:
        meta['parser_warnings'].append({
            'file_path': yaml_path,
            'filename': actual_filename,
            'error_type': 'YamlParseError',
            'message': str(exc),
        })
        return meta

    if not isinstance(data, dict):
        meta['parser_warnings'].append({
            'file_path': yaml_path,
            'filename': actual_filename,
            'error_type': 'YamlParseError',
            'message': 'Expected a YAML mapping at the document root',
        })
        return meta

    sources = [data, data.get('metadata'), data.get('meta')]
    meta['title'] = _as_text(_get_value(sources, 'title'))
    meta['author'] = _as_text(_get_value(sources, 'author', 'writer', 'writers'))
    meta['isbn'] = _as_text(_get_value(sources, 'isbn', 'isbn13', 'isbn_13'))
    meta['publisher'] = _as_text(_get_value(sources, 'publisher'))
    meta['summary'] = clean_html_tags(_as_text(
        _get_value(sources, 'summary', 'description', 'desc')
    ))
    meta['link'] = _as_text(_get_value(sources, 'source_url', 'web_link', 'link', 'url'))
    release_date = _get_value(sources, 'release_date', 'published_at')
    meta['release_date'] = _as_text(release_date) or _date_from_parts(sources)
    meta['genre'] = _as_text(_get_value(sources, 'genre', 'genres'))
    meta['tags'] = _as_text(_get_value(sources, 'tags', 'tag'))
    meta['books_lv'] = _as_text(_get_value(
        sources, 'age_rating', 'age rating', 'rating', 'books_lv'
    ))
    meta['publication_status'] = _normalize_status(_get_value(
        sources, 'status', 'publication_status', 'publication status'
    ))

    # Generic number/count fields can mean chapter totals, not book volume counts.
    # Leave document-volume fields unset unless the sidecar uses an explicit schema.
    return meta
