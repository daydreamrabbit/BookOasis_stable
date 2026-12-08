"""Asset helpers for the index page (core.py inject_asset_helpers and the static response hook).

- module_import_map / module_preloads: every imported ES module resolves to its content-hash URL,
  and the entry modules' static imports are preloaded (utils/module_graph.py).
- i18n_boot: the language list and content-hash language pack URLs, carried in the page so the
  pack request starts while the page is parsed (static/js/i18n.js).
- gzip_static: static text files (JS, CSS, language packs, SVG) sent gzip-compressed.
"""
import os
import threading

from utils.module_graph import module_graph

_GZIP_TYPES = ('text/', 'application/javascript', 'application/json', 'image/svg+xml')
_GZIP_MIN_BYTES = 1024
_GZIP_MAX_BYTES = 8 * 1024 * 1024
_gzip_cache = None
_gzip_lock = threading.Lock()


def module_import_map(asset_url, root, entries=(), cache_key=None):
    """'/static/js/<module>' -> asset_url('js/<module>') for every imported module and every entry.

    With a cache_key (what else asset_url depends on: the mount path and the release), the result is
    kept on the graph, which is replaced whenever a file changes, so a page does not recompute
    hundreds of URLs while nothing changed.
    """
    graph = module_graph(root)
    memo_key = ('map', cache_key, tuple(entries))
    if cache_key is not None and memo_key in graph.memo:
        return dict(graph.memo[memo_key])
    names = sorted(set(graph.imported) | set(entries))
    mapped = {f'/static/js/{name}': asset_url(f'js/{name}') for name in names}
    if cache_key is not None:
        graph.memo[memo_key] = dict(mapped)
    return mapped


def module_preloads(asset_url, root, entries=(), cache_key=None):
    """Mapped URLs of the entries' static imports (entries excluded: their script tags load them)."""
    mapped = module_import_map(asset_url, root, entries, cache_key)
    return [mapped[f'/static/js/{name}'] for name in module_graph(root).closure(entries)]


def is_language_pack(asset_name):
    """static/i18n/<lang>.json, which static_asset_url() versions by content like CSS and JS."""
    return (asset_name.startswith('i18n/') and asset_name.endswith('.json')
            and '/' not in asset_name[len('i18n/'):])


def i18n_boot(asset_url):
    from utils.i18n_helper import get_available_languages
    languages = get_available_languages()
    return {'languages': languages,
            'packs': {lang['code']: asset_url(f"i18n/{lang['code']}.json") for lang in languages}}


def _compressed(path, size, mtime_ns):
    """gzip bytes of a file version, kept in a bounded process cache; None when not worth sending."""
    global _gzip_cache
    key = (path, mtime_ns, size)
    with _gzip_lock:
        if _gzip_cache is None:
            from utils.bounded_cache import BoundedCache
            _gzip_cache = BoundedCache(ttl=24 * 3600, max_bytes=48 * 1024 * 1024, max_items=1024)
        try:
            return _gzip_cache[key]
        except KeyError:
            pass
    import gzip
    with open(path, 'rb') as source:
        raw = source.read()
    if len(raw) != size:
        return None  # the file changed while it was read; send it as it is
    body = gzip.compress(raw, compresslevel=6, mtime=0)
    body = body if len(body) < size * 0.9 else None
    with _gzip_lock:
        _gzip_cache[key] = body
    return body


def gzip_static(response, static_folder, request):
    """Send a static text file gzip-compressed when the browser accepts it.

    Static files hold no session data, so compression cannot reveal a secret (BREACH needs one in
    the same response as attacker-chosen text). The ETag becomes weak, so a conditional request
    still gets 304 from send_file's weak comparison. HEAD and Range requests stay as they are.
    """
    if (request.method != 'GET' or response.status_code != 200 or request.range is not None
            or 'Content-Encoding' in response.headers
            or not (response.mimetype or '').startswith(_GZIP_TYPES)
            or not request.accept_encodings['gzip']):
        return response
    try:
        path = os.path.join(static_folder, request.path[len('/static/'):])
        stat = os.stat(path)
        if not _GZIP_MIN_BYTES <= stat.st_size <= _GZIP_MAX_BYTES:
            return response
        body = _compressed(path, stat.st_size, stat.st_mtime_ns)
    except OSError:
        return response
    if body is None:
        return response
    response.close()
    response.direct_passthrough = False
    response.set_data(body)
    response.headers['Content-Encoding'] = 'gzip'
    response.headers.pop('Accept-Ranges', None)
    response.vary.add('Accept-Encoding')
    etag, _weak = response.get_etag()
    if etag:
        response.set_etag(etag, weak=True)
    return response


def gzip_page(response, request):
    """Send the rendered index page gzip-compressed (about 520 KB -> 95 KB; it is never cached).

    Safe from BREACH-style length attacks because the page holds no secret token and echoes no
    request text: it is built from the session's own account values and server settings.
    """
    if (request.method != 'GET' or response.status_code != 200 or response.is_streamed
            or response.direct_passthrough or 'Content-Encoding' in response.headers
            or response.mimetype != 'text/html' or not request.accept_encodings['gzip']):
        return response
    import gzip
    body = response.get_data()
    if len(body) < _GZIP_MIN_BYTES:
        return response
    response.set_data(gzip.compress(body, compresslevel=4, mtime=0))
    response.headers['Content-Encoding'] = 'gzip'
    response.vary.add('Accept-Encoding')
    return response
