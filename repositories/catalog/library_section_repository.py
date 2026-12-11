"""Store user-created top-level library sections and list them under the catalog ACL."""

from psycopg.errors import UniqueViolation

from repositories.catalog.catalog_repository import _ACCESSIBLE_LIBRARIES
from repositories.catalog.connection import connection
from utils.media_types import validate_media_db_type


MAX_SECTION_NAME_LENGTH = 25

_SECTION_MEDIA_ALLOWED = """
    (NOT section.is_adult OR account.has_adult_access)
    AND (section.media_type <> 'audiobook' OR account.has_audiobook_access)
    AND (section.media_type <> 'video' OR account.has_video_access)
"""


_ADMIN_SECTION_SCOPE = "account.id = %(user_id)s AND account.disabled_at IS NULL AND account.role = 'admin' AND " + _SECTION_MEDIA_ALLOWED


class LibrarySectionNameExists(ValueError):
    """A section in this media tab already has the requested name."""


def _section_view(section):
    kind = section["media_type"]
    if kind == "book":
        kind = "adult" if section["is_adult"] else "general"
    return {"id": section["id"], "name": section["name"], "type": kind}


class LibrarySectionRepository:
    @staticmethod
    def list_sections(user_id):
        with connection() as conn:
            sections = conn.execute(
                _ACCESSIBLE_LIBRARIES + f"""
                SELECT section.id, section.name, section.media_type, section.is_adult
                FROM users AS account
                CROSS JOIN library_sections AS section
                WHERE account.id = %(user_id)s AND account.disabled_at IS NULL
                  AND {_SECTION_MEDIA_ALLOWED}
                  AND (
                      account.role = 'admin' OR EXISTS (
                          SELECT 1
                          FROM libraries AS library
                          JOIN accessible_libraries AS allowed ON allowed.id = library.id
                          WHERE library.section_id = section.id
                      )
                  )
                ORDER BY COALESCE(section.sort_order, section.id), section.id
                """,
                {"user_id": user_id, "library_id": None, "media_type": None, "is_adult": None},
            ).fetchall()
        return [_section_view(section) for section in sections]

    @staticmethod
    def add_section(user_id, name, db_type):
        validate_media_db_type(db_type)
        media_type = "book" if db_type in ("general", "adult") else db_type
        try:
            with connection() as conn:
                row = conn.execute(
                    f"""
                    INSERT INTO library_sections (name, media_type, is_adult)
                    SELECT %s, section.media_type, section.is_adult
                    FROM users AS account
                    CROSS JOIN (VALUES (%s::media_format, %s::boolean)) AS section(media_type, is_adult)
                    WHERE account.id = %s AND account.disabled_at IS NULL AND account.role = 'admin'
                      AND {_SECTION_MEDIA_ALLOWED}
                    RETURNING id, name, media_type, is_adult
                    """,
                    (name, media_type, db_type == "adult", user_id),
                ).fetchone()
        except UniqueViolation as error:
            if error.diag.constraint_name == "library_sections_name_per_tab":
                raise LibrarySectionNameExists from error
            raise
        return _section_view(row) if row else None

    @staticmethod
    def rename_section(user_id, section_id, name):
        try:
            with connection() as conn:
                row = conn.execute(
                    f"""
                    UPDATE library_sections AS section SET name = %(name)s
                    FROM users AS account
                    WHERE section.id = %(id)s AND {_ADMIN_SECTION_SCOPE}
                    RETURNING section.id, section.name, section.media_type, section.is_adult
                    """,
                    {"user_id": user_id, "id": section_id, "name": name},
                ).fetchone()
        except UniqueViolation as error:
            if error.diag.constraint_name == "library_sections_name_per_tab":
                raise LibrarySectionNameExists from error
            raise
        return _section_view(row) if row else None

    @staticmethod
    def move_section(user_id, section_id, direction):
        with connection() as conn:
            rows = conn.execute(
                f"""
                SELECT section.id, COALESCE(section.sort_order, section.id) AS rank
                FROM library_sections AS section CROSS JOIN users AS account
                WHERE {_ADMIN_SECTION_SCOPE} ORDER BY section.id FOR UPDATE OF section
                """,
                {"user_id": user_id},
            ).fetchall()
            # Locking in ID order serializes overlapping moves even after the display order changes.
            rows.sort(key=lambda row: (row["rank"], row["id"]))
            index = next((i for i, row in enumerate(rows) if row["id"] == section_id), None)
            if index is None:
                return False
            neighbor = index + direction
            if 0 <= neighbor < len(rows):
                current, other = rows[index], rows[neighbor]
                conn.execute("""
                    UPDATE library_sections
                    SET sort_order = CASE WHEN id = %s THEN %s ELSE %s END
                    WHERE id IN (%s, %s)
                """, (current["id"], other["rank"], current["rank"], current["id"], other["id"]))
        return True

    @staticmethod
    def delete_section(user_id, section_id):
        with connection() as conn:
            row = conn.execute(
                f"""
                SELECT section.id FROM library_sections AS section CROSS JOIN users AS account
                WHERE section.id = %(id)s AND {_ADMIN_SECTION_SCOPE} FOR UPDATE OF section
                """,
                {"user_id": user_id, "id": section_id},
            ).fetchone()
            if row is None:
                return "missing"
            used = conn.execute("""
                SELECT 1 FROM libraries WHERE section_id = %s AND status <> 'disabled' LIMIT 1
            """, (section_id,)).fetchone()
            if used is not None:
                return "occupied"
            conn.execute("DELETE FROM library_sections WHERE id = %s", (section_id,))
        return "deleted"
