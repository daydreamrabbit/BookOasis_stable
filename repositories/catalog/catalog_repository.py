"""Read-only PostgreSQL catalog queries for the canonical clean-install schema.

These queries expose individual items. Legacy series views require a separate
policy that evaluates ratings across the volumes in a series.
"""

from dataclasses import dataclass
from datetime import datetime

from repositories.catalog.connection import connection
from utils.media_types import validate_media_db_type


_MEDIA_TYPES = frozenset(("book", "audiobook", "video"))
_MAX_PAGE_SIZE = 100

# The media toggle and group access are prerequisites for any per-library grant.
_ACCESSIBLE_LIBRARIES = """
WITH accessible_libraries AS (
    SELECT library.id, library.name, library.media_type, library.is_adult, library.group_id, library.section_id,
           library.kind_code, library.icon, library.color, library.sort_order,
           library.hide_cover, library.hide_title, library.use_folder_cover,
           library.cover_aspect_ratio, account.content_rating_max
    FROM users AS account
    CROSS JOIN libraries AS library
    JOIN access_groups AS scope ON scope.id = library.access_group_id
    LEFT JOIN user_access_groups AS membership
           ON membership.user_id = account.id AND membership.access_group_id = scope.id
    LEFT JOIN library_user_grants AS library_grant
           ON library_grant.user_id = account.id AND library_grant.library_id = library.id
    WHERE account.id = %(user_id)s AND account.disabled_at IS NULL
      AND library.status = 'active'
      AND (NOT library.is_adult OR account.has_adult_access)
      AND (library.media_type <> 'audiobook' OR account.has_audiobook_access)
      AND (library.media_type <> 'video' OR account.has_video_access)
      AND (%(is_adult)s::boolean IS NULL OR library.is_adult = %(is_adult)s)
      AND (scope.open_to_authenticated OR membership.user_id IS NOT NULL)
      AND library_grant.allow IS NOT FALSE
      AND (NOT library.requires_explicit_grant OR library_grant.allow IS TRUE)
      AND (%(library_id)s::bigint IS NULL OR library.id = %(library_id)s)
      AND (%(media_type)s::media_format IS NULL OR library.media_type = %(media_type)s)
)
"""

_ITEM_SCAN = """
SELECT item.id, item.library_id, item.media_type, item.series_id, item.title,
       item.title_alias, item.cover_image, item.rating_level, item.created_at
FROM catalog_items AS item
WHERE item.library_id = library.id AND item.deleted_at IS NULL
  AND COALESCE(item.rating_level, 0) <= library.content_rating_max
  AND EXISTS (
      SELECT 1 FROM library_sources AS source
      WHERE source.id = item.source_id AND source.library_id = library.id AND source.enabled
  )
  {boundary}
ORDER BY item.created_at DESC, item.id
LIMIT %(fetch_count)s
"""

_ITEM_LIST = """
SELECT page.id, page.library_id, page.media_type, page.series_id, page.title,
       page.title_alias, page.cover_image, page.rating_level, page.created_at,
       details.author, details.file_format, details.total_pages
FROM accessible_libraries AS library
CROSS JOIN LATERAL ({scan}) AS page
LEFT JOIN book_details AS details ON details.item_id = page.id
ORDER BY page.created_at DESC, page.id
"""


@dataclass(frozen=True)
class CatalogCursor:
    created_at: datetime
    item_id: int


@dataclass(frozen=True)
class CatalogPage:
    items: list[dict]
    next_cursor: CatalogCursor | None


def _media_filter(media_type, db_type):
    if media_type is not None and media_type not in _MEDIA_TYPES:
        raise ValueError("unsupported catalog media type")
    if db_type is None:
        return media_type, None

    validate_media_db_type(db_type)
    tab_media = "book" if db_type in ("general", "adult") else db_type
    if media_type is not None and media_type != tab_media:
        raise ValueError("catalog media type does not match the requested tab")
    return tab_media, db_type == "adult"


def _validate_cursor(cursor):
    if (not isinstance(cursor, CatalogCursor) or not isinstance(cursor.created_at, datetime)
            or cursor.created_at.utcoffset() is None or type(cursor.item_id) is not int
            or cursor.item_id < 1):
        raise ValueError("invalid catalog cursor")


def _page_scan(after):
    if after is None:
        return _ITEM_SCAN.format(boundary="")

    # The packaged partial index sorts timestamps descending and item IDs ascending.
    # Split the two cursor ranges so a large set sharing a timestamp can seek by ID.
    same_time = _ITEM_SCAN.format(
        boundary="AND item.created_at = %(after_time)s AND item.id > %(after_id)s"
    )
    older = _ITEM_SCAN.format(boundary="AND item.created_at < %(after_time)s")
    return f"""
        ({same_time}) UNION ALL ({older})
        ORDER BY created_at DESC, id
        LIMIT %(fetch_count)s
    """


class CatalogRepository:
    @staticmethod
    def list_libraries(user_id, *, media_type=None, db_type=None):
        """List this account's active libraries and presentation settings."""
        media_type, is_adult = _media_filter(media_type, db_type)
        if user_id is None:
            return []
        params = {"user_id": user_id, "library_id": None, "media_type": media_type, "is_adult": is_adult}
        with connection() as conn:
            return conn.execute(
                _ACCESSIBLE_LIBRARIES + """
                SELECT id, name, media_type, is_adult, group_id, kind_code, icon, color, sort_order,
                       hide_cover, hide_title, use_folder_cover, cover_aspect_ratio
                FROM accessible_libraries
                ORDER BY sort_order, id
                """,
                params,
            ).fetchall()

    @staticmethod
    def list_items(user_id, library_id, *, media_type=None, db_type=None, limit=30, after=None):
        """Page by insertion time and ID within one library under the current grants."""
        media_type, is_adult = _media_filter(media_type, db_type)
        if type(library_id) is not int or library_id < 1:
            raise ValueError("a specific catalog library is required")
        if type(limit) is not int or not 1 <= limit <= _MAX_PAGE_SIZE:
            raise ValueError(f"catalog page size must be between 1 and {_MAX_PAGE_SIZE}")
        if after is not None:
            _validate_cursor(after)
        if user_id is None:
            return CatalogPage([], None)

        params = {
            "user_id": user_id, "library_id": library_id, "media_type": media_type,
            "is_adult": is_adult, "fetch_count": limit + 1,
        }
        if after is not None:
            params.update(after_time=after.created_at, after_id=after.item_id)
        with connection() as conn:
            rows = conn.execute(
                _ACCESSIBLE_LIBRARIES + _ITEM_LIST.format(scan=_page_scan(after)), params,
            ).fetchall()

        items = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last_item = items[-1]
            next_cursor = CatalogCursor(last_item["created_at"], last_item["id"])
        return CatalogPage(items, next_cursor)
