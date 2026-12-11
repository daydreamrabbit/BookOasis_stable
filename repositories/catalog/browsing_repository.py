"""Read local book cards and editions from the native PostgreSQL catalog."""

import json
import re
from contextlib import contextmanager

from repositories.catalog import catalog_repository
from repositories.catalog.book_ingest_repository import _relative_path
from services.content_rating_service import ContentRatingService, _BOOKS_LV_LEVEL_MAP


_MAX_ID = 2**63 - 1
_PAGE_LIMIT = 120
_ORDERED_PAGE_ITEM_LIMIT = 1024
_PUBLICATION_LABELS = {"0": "연재", "1": "휴재", "2": "완결"}
_UNKNOWN_PUBLICATION_LABEL = "알 수 없음"
_RATING_LEVELS = json.dumps(_BOOKS_LV_LEVEL_MAP, ensure_ascii=False)
# A token may contain the whitespace stripped by the detailed rating rules.
# Check the adult marker first so ordinary volumes avoid splitting their tags.
_TOKEN_SPACE = "[[:space:]]*"
_ADULT_MARKER = (
    "(^|[,，])" + _TOKEN_SPACE + "("
    + "|".join(_TOKEN_SPACE.join(re.escape(char) for char in word) for word in ContentRatingService.ADULT_TOKENS)
    + ")" + _TOKEN_SPACE + "([,，]|$)"
)
_LIST_ORDER = {
    "asc": "page.sort_title ASC, page.representative_book_id",
    "desc": "page.sort_title DESC, page.representative_book_id",
    "date_asc": "page.latest_added ASC, page.representative_book_id",
    "date_desc": "page.latest_added DESC, page.representative_book_id",
}

_LOCAL_BOOK_SCOPE = """
    SELECT item.*, library.hide_cover, library.hide_title, library.content_rating_max
    FROM accessible_libraries AS library
    JOIN {items} AS item ON item.library_id = library.id
    JOIN library_sources AS source ON source.id = item.source_id
                                  AND source.library_id = item.library_id
    WHERE item.deleted_at IS NULL AND source.enabled AND source.source_type = ANY(%(source_types)s::text[])
      AND (%(section_id)s::bigint IS NULL OR library.section_id = %(section_id)s)
"""

_RATING_KEYWORDS = """
    SELECT trim(keyword) AS keyword
    FROM settings
    CROSS JOIN LATERAL regexp_split_to_table(lower(value #>> '{}'), ',') AS keyword
    WHERE setting_key = 'ADULT_GENRE_TAG_KEYWORDS' AND trim(keyword) <> ''
"""

_DETAIL_JOIN = "LEFT JOIN book_details AS detail ON detail.item_id = item.id"
_INDEXED_DETAIL_JOIN = """
    LEFT JOIN LATERAL (
        SELECT detail.* FROM book_details AS detail WHERE detail.item_id = item.id OFFSET 0
    ) AS detail ON TRUE
"""

_BOOK_ROWS = """
    SELECT item.id, item.library_id, item.series_id,
           CASE WHEN item.series_id IS NULL THEN item.id END AS standalone_id,
           item.hide_cover, item.hide_title, item.content_rating_max,
           COALESCE(series.title, item.title) AS series_name,
           COALESCE(series.title_alias, '') AS series_alias,
           COALESCE(series.localized_title, '') AS localized_series,
           COALESCE(series.sort_title, series.title, item.sort_title, item.title) AS sort_title,
           item.title, item.title_alias, item.description, item.created_at, item.cover_image,
           item.cover_updated_at, item.metadata_locked, split_part(item.relative_path, '/', -1) AS file_name,
           detail.metadata_title, detail.author, detail.translator, detail.isbn, detail.file_format,
           detail.total_pages, detail.publisher, detail.link, detail.score, detail.genre, detail.tags,
           detail.rating_label, detail.publication_status, detail.release_date, detail.cover_artist, detail.teams,
           detail.locations, detail.characters, detail.document_volume_index, detail.document_number,
           detail.document_volume_count, item.relative_path AS file_path,
           detail.cover_align, COALESCE(progress.pages_read, 0) AS pages_read,
           COALESCE(progress.is_completed, FALSE) AS is_completed, progress.last_activity_at,
           progress.epub_percent, favorite.item_id IS NOT NULL AS is_favorite,
           GREATEST(COALESCE(item.rating_level, 0), metadata_rating.level) AS effective_level
    FROM scoped_items AS item
    {detail_join}
    LEFT JOIN series ON series.id = item.series_id AND series.library_id = item.library_id
    LEFT JOIN user_item_progress AS progress
           ON progress.user_id = %(user_id)s AND progress.item_id = item.id
    LEFT JOIN user_favorites AS favorite
           ON favorite.user_id = %(user_id)s AND favorite.item_id = item.id
    -- Keep repeated rating labels and tag combinations eligible for Memoize.
    CROSS JOIN LATERAL (
        SELECT GREATEST(
            CASE WHEN COALESCE(detail.rating_label, '') = '' THEN 0 ELSE COALESCE(
                (%(rating_levels)s::jsonb ->> lower(regexp_replace(detail.rating_label,
                    '^[[:space:]]+|[[:space:]]+$', '', 'g')))::int, 20)
            END,
            CASE WHEN lower(concat_ws(',', detail.genre, detail.tags)) ~ %(adult_marker)s THEN
                CASE WHEN EXISTS (
                    SELECT 1 FROM unnest(string_to_array(regexp_replace(
                        replace(lower(concat_ws(',', detail.genre, detail.tags)), '，', ','),
                        '[[:space:]]', '', 'g'), ',')) AS token
                    WHERE token = ANY(%(web_novel_tokens)s::text[])
                       OR right(token, 5) = '라이트노벨' OR right(token, 3) = '라노벨'
                       OR strpos(token, 'lightnovel') > 0
                ) THEN 19 ELSE 0 END
            ELSE 0 END,
            CASE WHEN EXISTS (
                SELECT 1 FROM rating_keywords
                WHERE strpos(lower(concat_ws(' ', detail.genre, detail.tags)), keyword) > 0
            ) THEN 18 ELSE 0 END
        ) AS level
        OFFSET 0
    ) AS metadata_rating
"""

_EDITION_VISIBILITY = """
    COUNT(file_format) = COUNT(*) AND MAX(effective_level) <= LEAST(MIN(content_rating_max), 20)
"""

_VISIBLE_EDITIONS = f"""
    SELECT library_id, series_id, standalone_id, MIN(id) AS representative_book_id,
           MIN(CASE WHEN hide_title THEN '' ELSE sort_title END) AS sort_title,
           COUNT(*) AS book_count, COUNT(*) FILTER (WHERE file_format = 'epub') AS epub_count,
           MAX(created_at) AS latest_added, MAX(effective_level) AS content_rating_level,
           BOOL_OR(is_favorite) AS is_favorite, BOOL_AND(is_completed) AS is_completed,
           BOOL_OR(pages_read > 0 OR last_activity_at IS NOT NULL) AS has_progress,
           BOOL_OR(metadata_locked) AS metadata_locked,
           CASE WHEN %(include_metadata)s THEN
               BOOL_OR(NOT hide_title AND (
                   COALESCE(score, 0) <> 0 OR
                   NULLIF(TRIM(concat_ws('', author, translator, isbn, publisher, link, release_date,
                                         genre, tags, rating_label, publication_status, cover_artist,
                                         teams, locations, characters, series_alias, title_alias, localized_series,
                                         NULLIF(TRIM(description), '등록된 설명이 없습니다.'))), '') IS NOT NULL
               ))
           END AS edition_has_metadata
    FROM book_rows
    GROUP BY library_id, series_id, standalone_id
    HAVING {_EDITION_VISIBILITY}
"""

_LIST_FILTERS = """
    AND (NOT %(favorite_only)s OR BOOL_OR(is_favorite))
    AND CASE %(read_filter)s
        WHEN 'only_read' THEN BOOL_AND(is_completed)
        WHEN 'exclude_read' THEN NOT BOOL_AND(is_completed)
        ELSE TRUE
    END
    AND (
        %(search)s = '' OR BOOL_OR(NOT hide_title AND strpos(
            lower(concat_ws(' ', series_name, series_alias, localized_series, title, title_alias,
                            metadata_title, author, publisher, genre, tags, isbn)),
            lower(%(search)s)
        ) > 0)
    )
"""

# Named series already carry their alphabetical sort title. Select the leading
# titles (retaining ties), then obtain the same active representative ID used
# by the complete edition query. Hidden shelves order by representative ID.
_ORDERED_WINDOW = """
    , listed_libraries AS MATERIALIZED (
        SELECT * FROM accessible_libraries AS library
        WHERE (%(section_id)s::bigint IS NULL OR library.section_id = %(section_id)s)
          {library_filter}
    ), titled_candidates AS MATERIALIZED (
        SELECT candidate.*
        FROM (
            SELECT library.id AS library_id, series.id AS series_id, NULL::bigint AS item_id,
                   COALESCE(series.sort_title, series.title) AS sort_title
            FROM listed_libraries AS library
            JOIN series ON series.library_id = library.id
            WHERE NOT library.hide_title
            UNION ALL
            SELECT item.library_id, NULL::bigint, item.id, COALESCE(item.sort_title, item.title)
            FROM listed_libraries AS library
            JOIN catalog_items AS item ON item.library_id = library.id
            WHERE NOT library.hide_title AND item.series_id IS NULL AND item.deleted_at IS NULL
        ) AS candidate
        ORDER BY sort_title {direction}
        FETCH FIRST %(candidate_limit)s ROWS WITH TIES
    ), titled_anchors AS (
        SELECT candidate.library_id, candidate.series_id,
               COALESCE(candidate.item_id, representative.id, candidate.series_id) AS representative_book_id,
               candidate.sort_title
        FROM titled_candidates AS candidate
        LEFT JOIN LATERAL (
            SELECT item.id FROM catalog_items AS item
            JOIN library_sources AS source ON source.id = item.source_id
                                          AND source.library_id = item.library_id
            WHERE item.library_id = candidate.library_id AND item.series_id = candidate.series_id
              AND item.deleted_at IS NULL AND source.enabled
              AND source.source_type = ANY(%(source_types)s::text[])
            ORDER BY item.id LIMIT 1
        ) AS representative ON candidate.series_id IS NOT NULL
    ), hidden_anchors AS (
        SELECT library.id AS library_id, item.series_id, MIN(item.id) AS representative_book_id,
               ''::text AS sort_title
        FROM listed_libraries AS library
        JOIN catalog_items AS item ON item.library_id = library.id
        JOIN library_sources AS source ON source.id = item.source_id AND source.library_id = item.library_id
        WHERE library.hide_title AND item.deleted_at IS NULL AND source.enabled
          AND source.source_type = ANY(%(source_types)s::text[])
        GROUP BY library.id, item.series_id, CASE WHEN item.series_id IS NULL THEN item.id END
        ORDER BY representative_book_id
        LIMIT %(candidate_limit)s
    ), ordered_anchors AS MATERIALIZED (
        SELECT * FROM titled_anchors
        UNION ALL
        SELECT * FROM hidden_anchors
        ORDER BY sort_title {direction}, representative_book_id
        LIMIT %(candidate_limit)s
    )
"""
_ORDERED_MEMBER_SCOPE = """
    AND item.id IN (
        SELECT representative_book_id FROM ordered_anchors WHERE series_id IS NULL
        UNION ALL
        SELECT sibling.id FROM ordered_anchors AS edition
        JOIN catalog_items AS sibling ON sibling.series_id = edition.series_id
                                     AND sibling.library_id = edition.library_id
        WHERE sibling.deleted_at IS NULL
    )
"""
# The complete search inserts literal spaces between fields. A non-space
# fragment must occur inside one field, so it can identify candidate items
# before the exact multi-field search (including matches that span fields).
_TEXT_FRAGMENT_CANDIDATES = """
    , text_candidate_items AS MATERIALIZED (
        SELECT item.id FROM catalog_items AS item
        WHERE item.deleted_at IS NULL AND strpos(
            lower(concat_ws(' ', item.title, item.title_alias)), lower(%(text_fragment)s)) > 0
        UNION
        SELECT detail.item_id FROM book_details AS detail
        WHERE strpos(lower(concat_ws(' ', detail.metadata_title, detail.author, detail.publisher,
                                     detail.genre, detail.tags, detail.isbn)), lower(%(text_fragment)s)) > 0
        UNION
        SELECT item.id
        FROM series
        JOIN catalog_items AS item ON item.series_id = series.id AND item.library_id = series.library_id
        WHERE item.deleted_at IS NULL AND strpos(
            lower(concat_ws(' ', series.title, series.title_alias, series.localized_title)),
            lower(%(text_fragment)s)) > 0
    )
"""
_TEXT_MATCH_CANDIDATES = """
    , matching_text AS MATERIALIZED (
        SELECT DISTINCT item.library_id, item.series_id,
               CASE WHEN item.series_id IS NULL THEN item.id END AS standalone_id
        FROM ({items}) AS item
        LEFT JOIN book_details AS detail ON detail.item_id = item.id
        LEFT JOIN series ON series.id = item.series_id AND series.library_id = item.library_id
        WHERE NOT item.hide_title {fragment_filter} AND strpos(
            lower(concat_ws(' ', COALESCE(series.title, item.title),
                            COALESCE(series.title_alias, ''), COALESCE(series.localized_title, ''),
                            item.title, item.title_alias, detail.metadata_title, detail.author,
                            detail.publisher, detail.genre, detail.tags, detail.isbn)),
            lower(%(search)s)
        ) > 0
    )
"""
_TEXT_MATCH_SCOPE = """
    AND item.id IN (
        SELECT standalone_id FROM matching_text WHERE series_id IS NULL
        UNION ALL
        SELECT sibling.id FROM matching_text AS edition
        CROSS JOIN LATERAL (
            SELECT item.id FROM catalog_items AS item
            WHERE item.series_id = edition.series_id AND item.library_id = edition.library_id
              AND item.deleted_at IS NULL
            OFFSET 0
        ) AS sibling
    )
"""

# Resolve a point lookup through the item and active-series indexes before
# loading book metadata. The outer catalog scope still checks reader access.
_ANCHOR_SCOPE = """
    AND item.id IN (
        WITH anchor AS MATERIALIZED (
            SELECT anchor_item.id, anchor_item.library_id, anchor_item.series_id
            FROM catalog_items AS anchor_item
            JOIN library_sources AS source ON source.id = anchor_item.source_id
                                          AND source.library_id = anchor_item.library_id
            JOIN book_details AS detail ON detail.item_id = anchor_item.id
            WHERE anchor_item.id = %(anchor)s AND anchor_item.deleted_at IS NULL
              AND source.enabled AND source.source_type = ANY(%(source_types)s::text[])
        )
        SELECT id FROM anchor WHERE series_id IS NULL
        UNION ALL
        SELECT sibling.id FROM anchor
        JOIN catalog_items AS sibling ON sibling.series_id = anchor.series_id
                                     AND sibling.library_id = anchor.library_id
        WHERE sibling.deleted_at IS NULL
    )
"""

_NAME_SCOPE = """
    AND NOT library.hide_title AND (
        (item.series_id IS NULL AND item.title = %(series_name)s)
        OR EXISTS (
            SELECT 1 FROM series AS named
            WHERE named.id = item.series_id AND named.library_id = item.library_id
              AND named.title = %(series_name)s
        )
    )
"""

# Each row has exactly one edition ID. Match its kind as well, since an item
# can have the same ID as an unrelated series. Equality lets PostgreSQL hash
# the whole edition key instead of comparing every edition in the library.
_EDITION_JOIN = """
    book_rows.library_id = edition.library_id
    AND (book_rows.series_id IS NULL) = (edition.series_id IS NULL)
    AND COALESCE(book_rows.series_id, book_rows.standalone_id)
        = COALESCE(edition.series_id, edition.standalone_id)
"""


def _validate_id(value):
    if type(value) is not int or not 1 <= value <= _MAX_ID:
        raise ValueError("a positive catalog identifier is required")
    return value


def _parameters(user_id, db_type, library_id, *, section_id=None):
    if db_type not in ("general", "adult"):
        raise ValueError("only local book catalog tabs are supported")
    return {
        "user_id": _validate_id(user_id),
        "library_id": _validate_id(library_id) if library_id is not None else None,
        "section_id": _validate_id(section_id) if section_id is not None else None,
        "media_type": "book",
        "source_types": ["local"],
        "include_metadata": False,
        "is_adult": db_type == "adult",
        "rating_levels": _RATING_LEVELS,
        "adult_tokens": list(ContentRatingService.ADULT_TOKENS),
        "adult_marker": _ADULT_MARKER,
        "web_novel_tokens": list(ContentRatingService.WEB_NOVEL_TOKENS),
    }


def _catalog_ctes(scope_filter="", *, candidate_ctes="", items="catalog_items", indexed_details=False):
    local_scope = _LOCAL_BOOK_SCOPE.format(items=items)
    details = _INDEXED_DETAIL_JOIN if indexed_details else _DETAIL_JOIN
    return (
        catalog_repository._ACCESSIBLE_LIBRARIES
        + candidate_ctes
        + f", scoped_items AS ({local_scope}{scope_filter})"
        + f", rating_keywords AS MATERIALIZED ({_RATING_KEYWORDS})"
        + f", book_rows AS ({_BOOK_ROWS.format(detail_join=details)})"
    )


@contextmanager
def aggregation_connection(*, stable_snapshot=False):
    """Keep broad catalog reads off PostgreSQL's shared parallel hash tables."""
    with catalog_repository.connection() as conn:
        if stable_snapshot:
            from psycopg.pq import TransactionStatus

            # Preserve an outer transaction when a caller already owns one.
            if conn.info.transaction_status == TransactionStatus.IDLE:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        # The deployment can share a small /dev/shm across active HTTP requests.
        # Other statement types and this pooled connection's next request retain
        # the server's settings after this transaction.
        conn.execute("SET LOCAL enable_parallel_hash = off")
        conn.execute("SET LOCAL jit = off")
        conn.execute("SET LOCAL work_mem = '24MB'")
        yield conn


def _text(row, key):
    return row.get(key) or ""


def _date(value):
    return value.isoformat() if value is not None else ""


def _cover(row, db_type):
    if row["hide_cover"] or not row["cover_image"]:
        return ""
    from services.scanned_artwork import reference
    from utils.cover_helper import get_cover_image_with_t

    cover = reference(row["cover_image"])
    return (
        get_cover_image_with_t(cover, row["cover_updated_at"], kind=db_type, book_id=row["id"])
        if cover else ""
    )


def _book(row, db_type):
    hidden = row["hide_title"]
    fmt = row["file_format"]
    return {
        "id": row["id"],
        "library_id": row["library_id"],
        "title": "" if hidden else _text(row, "metadata_title") or row["title"],
        "title_alias": "" if hidden else _text(row, "title_alias"),
        "series_name": "" if hidden else row["series_name"],
        "file_format": fmt,
        "file_path": "" if hidden else row["file_name"],
        "file_name": "" if hidden else row["file_name"],
        "is_remote_file": False,
        "total_pages": row["total_pages"],
        "has_offsets": int(row["total_pages"] > 0 or fmt.lower() not in ("zip", "cbz")),
        "cover_image": _cover(row, db_type),
        "cover_align": row["cover_align"] or "center",
        "pages_read": row["pages_read"],
        "is_completed": int(row["is_completed"]),
        "is_favorite": int(row["is_favorite"]),
        "metadata_locked": int(row["metadata_locked"]),
        "last_read_at": _date(row["last_activity_at"]),
        "epub_percent": row["epub_percent"],
        "document_volume_index": row["document_volume_index"],
        "document_number": row["document_number"],
        "hide_title": int(hidden),
        "hide_cover": int(row["hide_cover"]),
    }


def _card(row, db_type):
    book = _book(row, db_type)
    hidden = row["hide_title"]
    alias = "" if hidden else row["series_alias"]
    return {
        **book,
        "series_alias": alias,
        "display_name": alias or book["series_name"],
        "representative_title": book["title_alias"] or book["title"],
        "representative_book_id": row["representative_book_id"],
        "book_count": row["book_count"],
        "epub_count": row["epub_count"],
        "author": "" if hidden else _text(row, "author"),
        "genre": "" if hidden else _text(row, "genre"),
        "tags": "" if hidden else _text(row, "tags"),
        "books_lv": "" if hidden else _text(row, "rating_label"),
        "is_completed": int(row["series_completed"]),
        "is_favorite": int(row["series_favorite"]),
        "has_progress": int(row["has_progress"]),
        "has_metadata": (int(row["edition_has_metadata"])
                         if row.get("edition_has_metadata") is not None else None),
        "latest_added": _date(row["latest_added"]),
        "content_rating_level": row["content_rating_level"],
    }


def _detail(rows, db_type):
    representative = rows[0]
    meta = {**_book(representative, db_type), "content_rating_level": representative["content_rating_level"]}
    metadata = {
        surface: next((_text(row, key) for row in rows if row.get(key)), "")
        for surface, key in (
            ("author", "author"), ("publisher", "publisher"), ("translator", "translator"),
            ("summary", "description"), ("genre", "genre"), ("tags", "tags"),
            ("series_alias", "series_alias"), ("localized_series", "localized_series"),
            ("books_lv", "rating_label"), ("cover_artist", "cover_artist"), ("teams", "teams"),
            ("locations", "locations"), ("characters", "characters"), ("isbn", "isbn"),
            ("link", "link"), ("publication_status", "publication_status"),
        )
    } if not representative["hide_title"] else {}
    meta.update(metadata)
    meta["has_metadata"] = int(any(metadata.values()))
    meta["content_rating_label"] = ContentRatingService.get_level_label(meta["content_rating_level"])
    if not meta["cover_image"]:
        meta["cover_image"] = next((cover for row in rows if (cover := _cover(row, db_type))), "")
    from services.book_detail_service import _series_book_sort_key

    books = [_book(row, db_type) for row in rows]
    books.sort(key=_series_book_sort_key if not representative["hide_title"] else _hidden_volume_order)
    return {"meta": meta, "books": books}


def _hidden_volume_order(book):
    return book["id"]


_RATING_SORTS = ("rating_desc", "rating_asc")


def _list_options(user_id, db_type, library_id, section_id, search, read_filter):
    if not isinstance(search, str) or len(search) > 512 or "\x00" in search:
        raise ValueError("invalid catalog search")
    if read_filter not in ("", "only_read", "exclude_read"):
        read_filter = ""
    params = _parameters(user_id, db_type, library_id, section_id=section_id)
    params.update(search=search.strip(), read_filter=read_filter)
    return params


def _rated_sort(sort):
    if sort in _RATING_SORTS:
        from services.rating_service import enabled

        if not enabled():
            return "asc"
    return sort


def _ordered_page(conn, scope, edition_source, params, sort, *, index=False):
    order = _LIST_ORDER.get(sort)
    score = score_join = ""
    if sort == "score_desc":
        score_join = " JOIN book_rows AS scored ON scored.id = page.representative_book_id"
        score = ", CASE WHEN scored.hide_title THEN 0 ELSE COALESCE(scored.score, 0) END AS order_score"
        order = "page.order_score DESC, page.representative_book_id"
    elif sort in _RATING_SORTS:
        # services.rating_service.series_hash serializes a two-value JSON array with one separating space.
        score_join = """
            JOIN book_rows AS scored ON scored.id = page.representative_book_id
            LEFT JOIN reader_series_ratings AS rating
                   ON rating.user_id = %(user_id)s AND rating.library_id = page.library_id
                  AND NOT scored.hide_title
                  AND rating.series_digest = encode(sha256(convert_to(
                      '[' || page.library_id || ', ' || to_json(scored.series_name)::text || ']', 'UTF8'
                  )), 'hex')
        """
        score = ", COALESCE(rating.half_steps, 0) AS order_score"
        direction = "DESC" if sort == "rating_desc" else "ASC"
        order = f"page.order_score {direction}, page.representative_book_id"
    if score:
        scope += f", scored_editions AS (SELECT page.*{score} FROM {edition_source} AS page{score_join})"
        edition_source = "scored_editions"
    if index:
        return conn.execute(
            scope + f"""
            SELECT page.representative_book_id AS id, page.library_id, book_rows.file_format,
                   CASE WHEN book_rows.hide_title THEN '' ELSE book_rows.series_name END AS series_name,
                   CASE WHEN book_rows.hide_title THEN '' ELSE
                       COALESCE(NULLIF(book_rows.title_alias, ''), book_rows.title) END AS title
            FROM {edition_source} AS page JOIN book_rows ON book_rows.id = page.representative_book_id
            ORDER BY {order}
            """,
            params,
        ).fetchall()
    return conn.execute(
        scope + f"""
        , page AS (
            SELECT * FROM {edition_source} AS page ORDER BY {order}
            LIMIT %(fetch_count)s OFFSET %(offset)s
        )
        SELECT book_rows.*, page.representative_book_id, page.book_count, page.epub_count,
               page.latest_added, page.content_rating_level, page.has_progress, page.edition_has_metadata,
               page.is_completed AS series_completed, page.is_favorite AS series_favorite
        FROM page JOIN book_rows ON book_rows.id = page.representative_book_id
        ORDER BY {order}
        """,
        params,
    ).fetchall()


def _window_ctes(order, library_filter=""):
    return _ORDERED_WINDOW.format(
        direction="ASC" if order == "asc" else "DESC",
        library_filter=library_filter,
    )


def _list_scope(params, *, window_order=None):
    if window_order is not None:
        scope = _catalog_ctes(_ORDERED_MEMBER_SCOPE, candidate_ctes=_window_ctes(window_order))
    elif params["search"]:
        fragment = max(params["search"].split(" "), key=len)
        candidates = fragment_filter = ""
        if len(fragment) >= 3:
            params["text_fragment"] = fragment
            candidates = _TEXT_FRAGMENT_CANDIDATES
            fragment_filter = "AND item.id IN (SELECT id FROM text_candidate_items)"
        candidates += _TEXT_MATCH_CANDIDATES.format(
            items=_LOCAL_BOOK_SCOPE.format(items="catalog_items"),
            fragment_filter=fragment_filter,
        )
        scope = _catalog_ctes(_TEXT_MATCH_SCOPE, candidate_ctes=candidates)
    else:
        scope = _catalog_ctes()
    return scope + f"""
        , editions AS ({_VISIBLE_EDITIONS}{_LIST_FILTERS}
            AND (NOT %(comic_only)s OR BOOL_OR(file_format IN ('zip', 'cbz'))))
    """


def _window_page(conn, params, sort):
    params["candidate_limit"] = (params["offset"] + params["fetch_count"]) * 4
    return _ordered_page(conn, _list_scope(params, window_order=sort), "editions", params, sort)


def _edition_authors(scope):
    # Use the first named volume from each visible edition. Anonymous shelves never contribute.
    return scope + f"""
        , edition_authors AS (
            SELECT DISTINCT ON (edition.representative_book_id)
                   edition.*, book_rows.author AS group_author,
                   lower(translate(book_rows.author, %(whitespace)s, '')) AS author_key
            FROM editions AS edition JOIN book_rows ON {_EDITION_JOIN}
            WHERE NOT book_rows.hide_title
              AND translate(COALESCE(book_rows.author, ''), %(whitespace)s, '') <> ''
            ORDER BY edition.representative_book_id, book_rows.id
        )
    """


def _author_groups(conn, scope, params, sort, db_type):
    direction = "DESC" if sort in ("desc", "date_desc") else "ASC"
    field = "groups.latest_added" if sort in ("date_asc", "date_desc") else 'groups.group_author COLLATE "C"'
    rows = conn.execute(scope + f"""
        , groups AS (
            SELECT author_key, MIN(representative_book_id) AS representative_book_id,
                   (ARRAY_AGG(group_author ORDER BY representative_book_id))[1] AS group_author,
                   COUNT(*) AS series_count, SUM(book_count)::bigint AS book_count,
                   MAX(latest_added) AS latest_added, BOOL_OR(is_favorite) AS group_favorite,
                   BOOL_OR(metadata_locked) AS group_locked
            FROM edition_authors GROUP BY author_key
        )
        SELECT groups.*, book_rows.*
        FROM groups JOIN book_rows ON book_rows.id = groups.representative_book_id
        ORDER BY {field} {direction}, groups.representative_book_id
        LIMIT %(fetch_count)s OFFSET %(offset)s
    """, params).fetchall()
    size = params["fetch_count"] - 1
    return [_author_card(row, db_type) for row in rows[:size]], len(rows) > size


def _author_card(row, db_type):
    author = row["group_author"]
    return {
        **_book(row, db_type), "series_key": f"author:{row['author_key']}", "series_name": author,
        "series_alias": "", "display_name": f"{author} ({row['series_count']})",
        "representative_title": author, "author": author, "book_count": row["book_count"],
        "series_count": row["series_count"], "is_favorite": int(row["group_favorite"]),
        "metadata_locked": int(row["group_locked"]), "latest_added": _date(row["latest_added"]),
        "representative_book_id": row["representative_book_id"], "genre": "", "tags": "",
        "anchor_dir": "", "author_key": row["author_key"], "is_author_group": True,
    }


class BrowsingRepository:
    @staticmethod
    def list_series(user_id, db_type, library_id=None, *, page=1, limit=30, search="", sort="asc",
                    favorite_only=False, section_id=None, comic_only=False, read_filter="",
                    include_metadata=False, index=False, group_by="", author_key=""):
        """Return an edition page or the lightweight index for the same filter and order."""
        params = _list_options(user_id, db_type, library_id, section_id, search, read_filter)
        if limit is not None and (type(limit) is not int or not 1 <= limit <= _PAGE_LIMIT):
            raise ValueError("invalid catalog page limit")
        if type(page) is not int or not 1 <= page <= _MAX_ID // (limit or 1):
            raise ValueError("invalid catalog page number")
        if sort not in (*_LIST_ORDER, "score_desc", *_RATING_SORTS):
            raise ValueError("unsupported catalog sort")
        params.update(
            fetch_count=limit + 1 if limit is not None else None, offset=(page - 1) * (limit or 1),
            favorite_only=favorite_only, comic_only=comic_only, include_metadata=include_metadata,
        )
        scope = _list_scope(params)
        if group_by not in ("", "default", "author") or len(author_key) > 512 or "\x00" in author_key:
            raise ValueError("invalid author grouping")
        edition_source = "editions"
        if author_key or group_by == "author":
            from repositories.catalog.favorites_repository import _AUTHOR_SPACES

            params.update(whitespace=_AUTHOR_SPACES, author_key=author_key)
            scope = _edition_authors(scope)
            if author_key:
                scope += ", selected_author AS (SELECT * FROM edition_authors WHERE author_key = %(author_key)s)"
                edition_source = "selected_author"
        sort = _rated_sort(sort)
        with aggregation_connection() as conn:
            if group_by == "author" and not author_key:
                return _author_groups(conn, scope, params, sort, db_type)
            rows = []
            if (limit is not None and params["offset"] + limit + 1 <= _ORDERED_PAGE_ITEM_LIMIT
                    and not index and sort in ("asc", "desc")
                    and not (search or read_filter or favorite_only or comic_only or author_key)):
                rows = _window_page(conn, params, sort)
            if len(rows) <= (limit or 0):
                # If too many leading editions were hidden or rejected, rank the full catalog.
                rows = _ordered_page(conn, scope, edition_source, params, sort, index=index)
        if index:
            return rows
        return [_card(row, db_type) for row in rows[:limit]], limit is not None and len(rows) > limit

    @staticmethod
    def iter_series_cards(user_id, db_type, library_id=None, *, section_id=None, favorite_only=False):
        """Stream the whole ordered shelf in bounded PostgreSQL cursor batches."""
        params = _list_options(user_id, db_type, library_id, section_id, "", "")
        params["favorite_only"] = favorite_only
        with aggregation_connection() as conn, conn.cursor(name="kiwiki_full_book_list") as rows:
            rows.itersize = 128
            rows.execute(
                _catalog_ctes() + f"""
                , editions AS ({_VISIBLE_EDITIONS}{_LIST_FILTERS})
                SELECT book_rows.id, book_rows.library_id, book_rows.hide_title, book_rows.hide_cover,
                       book_rows.title, book_rows.title_alias, book_rows.metadata_title, book_rows.series_name,
                       book_rows.series_alias, book_rows.file_format, book_rows.file_name, book_rows.total_pages,
                       book_rows.cover_image, book_rows.cover_updated_at, book_rows.cover_align, book_rows.pages_read,
                       book_rows.is_completed, book_rows.metadata_locked, book_rows.last_activity_at,
                       book_rows.epub_percent, book_rows.document_volume_index, book_rows.document_number,
                       book_rows.author, book_rows.genre, book_rows.tags, book_rows.rating_label,
                       page.representative_book_id, page.book_count, page.epub_count, page.latest_added,
                       page.content_rating_level, page.has_progress, page.is_completed AS series_completed,
                       page.is_favorite AS is_favorite, page.is_favorite AS series_favorite,
                       page.metadata_locked AS series_metadata_locked,
                       book_rows.score, book_rows.publication_status,
                       CASE WHEN NOT book_rows.hide_title THEN book_rows.file_path END AS relative_path
                FROM editions AS page JOIN book_rows ON book_rows.id = page.representative_book_id
                ORDER BY {_LIST_ORDER["asc"]}
                """,
                params,
            )
            for row in rows:
                card = _card(row, db_type)
                publication = "" if row["hide_title"] else _text(row, "publication_status")
                dirname = (row["relative_path"] or "").rpartition("/")[0].rpartition("/")[2]
                yield {
                    **card, "series_key": f"{row['library_id']}:{row['id']}", "total_tracks": 0,
                    "metadata_locked": int(row["series_metadata_locked"]),
                    "score": 0 if row["hide_title"] else row["score"] or 0, "plugin_rating": None,
                    "publication_status": publication,
                    "publication_status_label": _PUBLICATION_LABELS.get(publication.strip(), _UNKNOWN_PUBLICATION_LABEL),
                    "anchor_dir": dirname,
                }

    @staticmethod
    def get_series_detail(user_id, db_type, *, series_name="", library_id=None, representative_book_id=None,
                          section_id=None):
        """Resolve an authorized edition by its catalog anchor or exact visible name."""
        params = _parameters(user_id, db_type, library_id, section_id=section_id)
        if not isinstance(series_name, str) or len(series_name) > 1024 or "\x00" in series_name:
            raise ValueError("invalid catalog series name")
        params["series_name"] = series_name
        if representative_book_id is not None:
            params["anchor"] = _validate_id(representative_book_id)
            scope_filter = _ANCHOR_SCOPE
        elif series_name:
            scope_filter = _NAME_SCOPE
        else:
            return None

        with catalog_repository.connection() as conn:
            rows = conn.execute(
                _catalog_ctes(scope_filter) + f"""
                , chosen AS (
                    {_VISIBLE_EDITIONS}
                    ORDER BY library_id, representative_book_id LIMIT 1
                )
                SELECT book_rows.*, edition.content_rating_level
                FROM chosen AS edition JOIN book_rows ON {_EDITION_JOIN}
                ORDER BY book_rows.id
                """,
                params,
            ).fetchall()
        if not rows or (series_name and not rows[0]["hide_title"] and rows[0]["series_name"] != series_name):
            return None
        return _detail(rows, db_type)

    @staticmethod
    def get_book(user_id, db_type, book_id):
        """Return one visible volume in its owner's edition."""
        detail = BrowsingRepository.get_series_detail(user_id, db_type, representative_book_id=book_id)
        return next((book for book in detail["books"] if book["id"] == book_id), None) if detail else None

    @staticmethod
    def get_card_summary(user_id, db_type, *, book_id, series_name, library_id, include_path=False):
        if not isinstance(series_name, str) or len(series_name) > 1024 or "\x00" in series_name:
            raise ValueError("invalid catalog series name")
        if book_id is None and not series_name:
            return None
        params = _parameters(user_id, db_type, library_id)
        params.update(series_name=series_name, anchor=book_id, include_path=include_path)
        scope = _ANCHOR_SCOPE if book_id is not None else _NAME_SCOPE
        with catalog_repository.connection() as conn:
            row = conn.execute(
                _catalog_ctes(scope) + f"""
                , editions AS ({_VISIBLE_EDITIONS})
                SELECT COUNT(*) AS book_count, COUNT(*) FILTER (WHERE book_rows.file_format = 'epub') AS epub_count,
                       COALESCE(SUM(detail.file_size), 0)::bigint AS total_size,
                       MAX(book_rows.title) FILTER (WHERE NOT book_rows.hide_title) AS title,
                       MIN(source.root_path || '/' || item.relative_path)
                           FILTER (WHERE %(include_path)s AND NOT book_rows.hide_title) AS physical_path
                FROM editions AS edition
                JOIN book_rows ON {_EDITION_JOIN}
                JOIN catalog_items AS item ON item.id = book_rows.id
                JOIN library_sources AS source ON source.id = item.source_id AND source.library_id = item.library_id
                JOIN book_details AS detail ON detail.item_id = item.id
                WHERE (%(series_name)s = '' OR (NOT book_rows.hide_title AND book_rows.series_name = %(series_name)s))
                  AND (%(series_name)s <> '' OR item.id = %(anchor)s)
                  AND (%(anchor)s::bigint IS NULL OR EXISTS (
                      SELECT 1 FROM book_rows AS anchor WHERE anchor.id = %(anchor)s
                  ))
                """,
                params,
            ).fetchone()
        if not row["book_count"]:
            return None
        row["title"] = series_name or row["title"] or ""
        if not row.get("physical_path"):
            row.pop("physical_path", None)
        elif series_name:
            from os.path import dirname

            row["physical_path"] = dirname(row["physical_path"])
        return row


    @staticmethod
    def get_local_book_file(user_id, db_type, book_id, *, allow_mounted_remote=False):
        """Return authorized file coordinates. The caller still validates the filesystem mount."""
        params = _parameters(user_id, db_type, None)
        params["anchor"] = _validate_id(book_id)
        if allow_mounted_remote:
            params["source_types"].append("rclone")
        with catalog_repository.connection() as conn:
            row = conn.execute(
                _catalog_ctes(_ANCHOR_SCOPE) + f"""
                , editions AS ({_VISIBLE_EDITIONS})
                SELECT book_rows.id, book_rows.library_id, book_rows.file_format, book_rows.total_pages,
                       book_rows.hide_title, source.root_path AS source_root, item.relative_path
                FROM editions AS edition JOIN book_rows ON {_EDITION_JOIN}
                JOIN catalog_items AS item ON item.id = book_rows.id
                JOIN library_sources AS source ON source.id = item.source_id AND source.library_id = item.library_id
                WHERE book_rows.id = %(anchor)s
                """,
                params,
            ).fetchone()
        if row is None:
            return None
        try:
            path = _relative_path(row["relative_path"])
        except ValueError:
            return None
        return {**row, "relative_path": path}
