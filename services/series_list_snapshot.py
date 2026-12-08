# -*- coding: utf-8 -*-
"""Ordered series snapshots for the rated general/adult list.

Without this every infinite-scroll page re-ran the whole aggregation (every book in the
library, per-row rating functions, GROUP BY and sort) only to keep 60 rows, so page 20
cost as much as page 1. A snapshot keeps just the visible order (representative book ids
and book counts, about 12 bytes a series in arrays). Page N slices it and loads the rich
fields of those 60 series only; the response carries an opaque token so the next pages
of the same list keep the same order even if a scan changes the library meanwhile
(no duplicated or skipped series from OFFSET drift).

Safety rules:
- The membership key holds the db type, library scope, the account (user id, content
  rating limit, the libraries it may open and the adult keywords) and the durable
  books-cache epoch plus this process' cache generation, so a scan, a permission change
  or another account never reuses an order it may not see.
- A token names exactly one order (it hashes the order too), so the order behind a token
  never changes while a list pages through it, even mid-scan within one epoch.
- A token is honoured only for the same account/scope/sort. Rich fields are always read
  live with the full permission and rating filter, so even an old order never shows a
  series the account may no longer see.
- Only sorts whose membership does not depend on the reader's own progress or favorites
  are cached; the favorites view, read filters and plugin rating sorts use the old query.
- Memory is bounded (BoundedCache byte/item budget, TTL); old snapshots simply expire.
"""
import hashlib
import threading
import time
from array import array

from utils.bounded_cache import BoundedCache

SNAPSHOT_TTL = 180
CACHEABLE_SORTS = ('asc', 'desc', 'date_asc', 'date_desc', 'score_desc')

# token -> (family, sort, ids, counts, created, membership)
_SNAPSHOTS = BoundedCache(ttl=SNAPSHOT_TTL, max_bytes=32 * 1024 * 1024, max_items=64)
# (membership, sort) -> token, and (membership,) -> token for totals
_LATEST = BoundedCache(ttl=SNAPSHOT_TTL, max_bytes=512 * 1024, max_items=512)
_LOCK = threading.Lock()


def cacheable(library_id, sort, read_filter='', limit=1):
    return (sort in CACHEABLE_SORTS and not read_filter and int(limit or 0) > 0
            and str(library_id) not in ('favorite', 'history', 'home'))


def family_key(db_type, library_id, user_id, content_rating_max, access_scope):
    """Who may see which libraries at which rating, independent of time."""
    return (str(db_type), str(library_id), int(user_id or 0), content_rating_max, access_scope)


def membership_key(family, epoch, generation):
    return family + (str(epoch), int(generation))


def _token(membership, sort, ids, counts):
    # Deterministic and bound to the order itself: a rebuilt order of an unchanged list keeps its
    # token, so it does not look like a change to the client. A scan commits books in batches but
    # bumps the epoch only when it ends, so within one epoch the order can still change; a changed
    # order always gets a new token and never replaces the order behind a token a list is paging
    # through (no skipped series), and the client sees the new token and refreshes.
    digest = hashlib.sha256(repr((membership, sort)).encode('utf-8'))
    digest.update(ids.tobytes())
    digest.update(counts.tobytes())
    return digest.hexdigest()[:32]


def store(membership, family, sort, order):
    """Keep an order [(representative_id, book_count), ...] and return its token."""
    created = time.time_ns()
    ids = array('q', (int(item[0]) for item in order))
    counts = array('q', (int(item[1]) for item in order))
    token = _token(membership, sort, ids, counts)
    with _LOCK:
        _SNAPSHOTS[token] = (family, sort, ids, counts, created, membership)
        _LATEST[(membership, sort)] = token
        _LATEST[(membership,)] = token
    return token


def _get(token):
    if not token or not isinstance(token, str) or len(token) > 64:
        return None
    try:
        return _SNAPSHOTS.get(token)
    except Exception:
        return None


def by_token(token, family, sort):
    """The snapshot a list session started from, if it still exists and is this account's."""
    snapshot = _get(token)
    if snapshot is None or snapshot[0] != family or snapshot[1] != sort:
        return None
    return token, snapshot


def latest(membership, sort=None):
    """The newest snapshot for the current epoch (any sort when sort is None)."""
    token = _LATEST.get((membership, sort) if sort is not None else (membership,))
    snapshot = _get(token)
    if snapshot is None or snapshot[5] != membership or (sort is not None and snapshot[1] != sort):
        return None
    return token, snapshot


def totals(snapshot):
    _, _, ids, counts, _, _ = snapshot
    return {'total_series_count': len(ids), 'total_book_count': int(sum(counts))}


def clear():
    with _LOCK:
        _SNAPSHOTS.clear()
        _LATEST.clear()


def stats():
    return {'snapshots': _SNAPSHOTS.stats(), 'latest': _LATEST.stats()}
