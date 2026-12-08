"""The app's ES module graph (static/js), for the index page import map and module preloads.

Every module that another module imports gets an import map entry pointing at its content-hash URL
(core.py static_asset_url). A content-hash URL is cached as immutable, so a warm page load sends no
request for an unchanged module, and a changed module gets a new URL right after a deploy (the page
itself is never cached). Every import of one file resolves to the same URL, so each module still
has one instance.

The preload list is the static import closure of the page's entry modules, so the browser fetches
the whole graph in parallel instead of one import depth per round trip.

The files are listed on every call (os.scandir, about 1 ms for 230 files) and read again only when
one changed (path, mtime and size). A new listing makes a new ModuleGraph, so anything memoized on
it (graph.memo: the page's import map and preload URLs) follows every file change at once.
"""
import os
import posixpath
import re
import threading

_REGEX_AFTER = frozenset({'return', 'typeof', 'instanceof', 'in', 'of', 'new', 'delete', 'void', 'throw',
                          'case', 'do', 'else', 'yield', 'await'})
_ID = re.compile(r'[A-Za-z_$\u0080-￿][\w$\u0080-￿]*')
_NUMBER = re.compile(r'0[xXoObB]\w+|(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:[eE][+-]?\d+)?n?')
_MODULE_FILE = re.compile(r'[^?#]+\.m?js')
BACKSLASH = '\\'

_ROOTS = ('static/js', 'builtin_providers')
_LOCK = threading.Lock()
_CACHE = {}


class ModuleGraph:
    def __init__(self, static_edges, imported):
        self.static_edges = static_edges  # 'category/index.js' -> ('state.js', ...) (static imports only)
        self.imported = imported  # every static/js module some module imports (static or dynamic)
        self.memo = {}  # values derived from this exact set of files (utils/page_assets.py)

    def closure(self, entries):
        """Static imports reachable from the entries, entries excluded, in a stable order."""
        seen, order, todo = set(entries), [], list(entries)
        while todo:
            for target in self.static_edges.get(todo.pop(0), ()):
                if target not in seen:
                    seen.add(target)
                    order.append(target)
                    todo.append(target)
        return order


def _tokens(src):
    """(kind, value) tokens: 'id', 'num', 'str' (a string literal's text) and 'punc'.

    Comments are dropped; template and regex literals become an empty 'str', so an import written
    in a comment, a string, a template or a regex is not taken for a real one.
    """
    out, stack, i, n = [], [], 0, len(src)

    def template(j):
        # Inside a template literal: return the index after its end or after a '${'.
        while j < n:
            if src[j] == BACKSLASH:
                j += 2
            elif src[j] == '`':
                return j + 1
            elif src.startswith('${', j):
                stack.append('tpl')
                return j + 2
            else:
                j += 1
        return n

    def regex_allowed():
        if not out:
            return True
        kind, value = out[-1]
        return (kind == 'punc' and value not in ')]}') or (kind == 'id' and value in _REGEX_AFTER)

    while i < n:
        c = src[i]
        if c.isspace():
            i += 1
        elif src.startswith('//', i):
            j = src.find('\n', i)
            i = n if j < 0 else j
        elif src.startswith('/*', i):
            j = src.find('*/', i + 2)
            i = n if j < 0 else j + 2
        elif c in '"\'':
            j = i + 1
            while j < n and src[j] not in (c, '\n'):
                j += 2 if src[j] == BACKSLASH else 1
            out.append(('str', src[i + 1:j]))
            i = j + 1
        elif c == '`':
            i = template(i + 1)
            out.append(('str', ''))
        elif c == '/' and regex_allowed():
            j, in_class = i + 1, False
            while j < n and src[j] != '\n':
                if src[j] == BACKSLASH:
                    j += 2
                    continue
                if src[j] == '[':
                    in_class = True
                elif src[j] == ']':
                    in_class = False
                elif src[j] == '/' and not in_class:
                    break
                j += 1
            flags = _ID.match(src, j + 1)
            i = flags.end() if flags else j + 1
            out.append(('str', ''))
        elif _ID.match(src, i):
            word = _ID.match(src, i)
            out.append(('id', word.group(0)))
            i = word.end()
        elif c.isdigit() or (c == '.' and src[i + 1:i + 2].isdigit()):
            number = _NUMBER.match(src, i)
            end = number.end() if number and number.end() > i else i + 1
            out.append(('num', src[i:end]))
            i = end
        else:
            i += 1
            if c == '{':
                stack.append('{')
            elif c == '}' and stack and stack.pop() == 'tpl':
                i = template(i)
                continue
            out.append(('punc', c))
    return out


def _specifiers(text):
    """(static, dynamic) module specifiers of a source file."""
    static, dynamic = [], []
    toks = _tokens(text)
    last = len(toks) - 1
    for k, (kind, value) in enumerate(toks):
        if kind != 'id' or value not in ('import', 'export') or (k and toks[k - 1] == ('punc', '.')):
            continue
        nxt = toks[k + 1] if k < last else (None, None)
        if value == 'import':
            if nxt == ('punc', '('):
                if k + 3 <= last and toks[k + 2][0] == 'str' and toks[k + 3] == ('punc', ')'):
                    dynamic.append(toks[k + 2][1])
                continue
            if nxt[0] == 'str':
                static.append(nxt[1])
                continue
            if nxt == ('punc', '.'):
                continue  # import.meta
        elif nxt not in (('punc', '*'), ('punc', '{')):
            continue  # export const / function / default
        depth = 0
        for j in range(k + 1, min(last, k + 400)):
            tk, tv = toks[j]
            if tk == 'punc':
                depth += {'{': 1, '}': -1}.get(tv, 0)
                if tv == ';' and depth == 0:
                    break
                if tv == '}' and depth == 0 and toks[j + 1] != ('id', 'from'):
                    break
            elif tk == 'id' and tv == 'from' and depth == 0:
                if toks[j + 1][0] == 'str':
                    static.append(toks[j + 1][1])
                break
            elif tk == 'str' and depth == 0:
                break

    def files(specs):
        return [spec for spec in specs if _MODULE_FILE.fullmatch(spec)]

    return files(static), files(dynamic)


def _resolve(rel, spec, files):
    """static/js-relative path the specifier names, or None (bare names, other folders, missing files)."""
    if spec.startswith('/static/js/'):
        target = posixpath.normpath(spec[len('/static/js/'):])
    elif spec.startswith(('./', '../')) and rel.startswith('static/js/'):
        target = posixpath.normpath(posixpath.join(posixpath.dirname(rel[len('static/js/'):]), spec))
    else:
        return None
    return target if target in files and not target.startswith('../') else None


def _listing(root):
    found = []

    def walk(directory, prefix):
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    walk(entry.path, f'{prefix}{entry.name}/')
                elif entry.name.endswith(('.js', '.mjs')):
                    stat = entry.stat()
                    found.append((prefix + entry.name, stat.st_mtime_ns, stat.st_size))
            except OSError:
                continue

    for base in _ROOTS:
        walk(os.path.join(root, *base.split('/')), base + '/')
    found.sort()
    return tuple(found)


def module_graph(root):
    """Graph of the app at `root` (the folder holding static/ and builtin_providers/)."""
    listing = _listing(root)
    with _LOCK:
        hit = _CACHE.get(root)
    if hit and hit[0] == listing:
        return hit[1]
    files = {rel[len('static/js/'):] for rel, _m, _s in listing if rel.startswith('static/js/')}
    static_edges, imported = {}, set()
    for rel, _mtime, _size in listing:
        try:
            with open(os.path.join(root, *rel.split('/')), encoding='utf-8') as source:
                text = source.read()
        except (OSError, UnicodeDecodeError):
            continue
        if 'import' not in text and 'export' not in text:
            continue
        static, dynamic = _specifiers(text)
        targets = [t for t in (_resolve(rel, s, files) for s in static) if t]
        imported.update(targets)
        imported.update(t for t in (_resolve(rel, s, files) for s in dynamic) if t)
        if rel.startswith('static/js/') and targets:
            static_edges[rel[len('static/js/'):]] = tuple(dict.fromkeys(targets))
    graph = ModuleGraph(static_edges, frozenset(imported))
    with _LOCK:
        _CACHE[root] = (listing, graph)
    return graph
