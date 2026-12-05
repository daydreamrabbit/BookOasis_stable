"""Display location fields for browser detail responses."""
from urllib.parse import unquote

from utils.drive_helper import has_remote_path_marker, is_gdrive_url, path_for_display


def display_detail_book(book):
    """Keep storage identifiers internal while preserving the legacy display field."""
    path = str(book.get('file_path') or '')
    web_url = path.lower().startswith(('http://', 'https://'))
    drive_path = is_gdrive_url(path)
    remote = web_url or drive_path or path.startswith(('\\\\', '//')) or has_remote_path_marker(path)
    parts = path_for_display(path).replace('\\', '/').rstrip('/').rsplit('/', 2)
    name = parts[-1]
    label = name
    if web_url:
        name = unquote(name).replace('\\', '/').rsplit('/', 1)[-1]
        label = name
    elif str(book.get('file_format') or '').lower() == 'imgdir' and name.lower() == '__folder__.imgdir' and len(parts) > 1:
        name = parts[-2]
        label = name + '/__folder__.imgdir' if name else ''
    return {**book, 'file_path': label, 'file_name': name, 'is_remote_file': remote}
