# -*- coding: utf-8 -*-
"""Shared path grouping rules for books stored in sibling format folders."""
import posixpath


_FORMAT_FOLDER_MARKERS = {
    'txt': '텍본',
    'epub': '이펍',
}


def is_book_format_folder(name, file_format):
    kind = str(file_format or '').casefold()
    marker = 'pdf' if kind == 'pdf' else _FORMAT_FOLDER_MARKERS.get(kind)
    return bool(marker and str(name or '').strip().casefold() == marker)


def title_for_format_folder(name, file_format, metadata, *, document_title=''):
    """Use a real series title only where the folder name is a format label."""
    if not is_book_format_folder(name, file_format):
        return ''
    return next((str(value).strip() for value in (
        metadata.get('document_series_name'), metadata.get('title'), document_title,
    ) if value and str(value).strip()), '')


def comparison_dir_for_book(file_path, file_format):
    """Return the series comparison directory, joining matching TXT/EPUB siblings.

    Some libraries keep one work in parallel ``텍본/<series>`` and
    ``이펍/<series>`` folders. Drop only that format-specific parent segment;
    all other directory boundaries continue to distinguish same-named works.
    """
    normalized = str(file_path or '').replace('\\', '/')
    if not normalized:
        return ''

    file_format = str(file_format or '').strip().casefold()
    if file_format == 'imgdir' and normalized.endswith('/__folder__.imgdir'):
        directory = posixpath.dirname(posixpath.dirname(normalized))
    else:
        directory = posixpath.dirname(normalized)

    expected_marker = _FORMAT_FOLDER_MARKERS.get(file_format)
    if expected_marker:
        parts = directory.split('/')
        if len(parts) >= 2 and parts[-2].casefold() == expected_marker.casefold():
            del parts[-2]
            directory = '/'.join(parts)
            if not directory and normalized.startswith('/'):
                directory = '/'
    return directory
