"""Normalize browser CSP reports before recording diagnostics."""
import re
from urllib.parse import urlsplit

MAX_REPORT_BYTES = 16 * 1024


def _origin(value):
    if not isinstance(value, str):
        return None
    if value in ('inline', 'eval', 'self', 'none', 'wasm-eval', 'trusted-types-sink'):
        return value
    try:
        url = urlsplit(value)
        if url.scheme not in ('https', 'http'):
            return url.scheme + ':' if url.scheme in ('data', 'blob', 'file', 'about', 'chrome-extension', 'moz-extension') else None
        host, port = url.hostname, url.port
        if not host or len(host) > 253:
            return None
        if ':' in host:
            host = '[' + host + ']'
        return f'{url.scheme}://{host}' + (f':{port}' if port else '')
    except ValueError:
        return None


def _directive(value):
    if isinstance(value, str):
        name = value.split(' ', 1)[0]
        if re.fullmatch('[a-zA-Z0-9-]{1,64}', name):
            return name
    return None


def _position(value):
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else None


def reports_for_log(payload, headers):
    for entry in payload if isinstance(payload, list) else [payload]:
        if not isinstance(entry, dict) or entry.get('type', 'csp-violation') != 'csp-violation':
            continue
        body = entry.get('csp-report', entry.get('body', entry))
        if not isinstance(body, dict):
            continue
        effective = _directive(body.get('effective-directive') or body.get('effectiveDirective') or body.get('violated-directive'))
        if not effective:
            continue
        yield {
            'effective_directive': effective,
            'violated_directive': _directive(body.get('violated-directive')),
            'blocked_uri': _origin(body.get('blocked-uri') or body.get('blockedURL')),
            'source_file': _origin(body.get('source-file') or body.get('sourceFile')),
            'line_number': _position(body.get('line-number', body.get('lineNumber'))),
            'column_number': _position(body.get('column-number', body.get('columnNumber'))),
            'document_uri': _origin(body.get('document-uri') or body.get('documentURL')),
            'user_agent': ' '.join(headers.get('User-Agent', '')[:256].split()),
            'referer': _origin(headers.get('Referer')),
        }
