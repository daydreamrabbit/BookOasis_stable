"""PostgreSQL library registration and presentation settings for the existing media tabs."""

from psycopg.errors import ForeignKeyViolation, UniqueViolation

from repositories.library_group_errors import LibraryGroupNotFound
from repositories.catalog.catalog_repository import _ACCESSIBLE_LIBRARIES
from repositories.catalog.connection import connection
from utils.drive_helper import is_gdrive_url
from utils.library_errors import LibraryFormError
from utils.media_types import UNSPECIFIED_LIBRARY_KIND, validate_media_db_type


_LIBRARY_ROWS = """
SELECT library.id, library.name, roots.physical_path, library.scan_status,
       library.is_remote::integer AS is_remote, roots.vfs_refresh_before_scan,
       roots.rclone_rc_url, roots.gdrive_copy_remote, roots.gdrive_view_local_mirror_path,
       library.icon, library.color, library.hide_cover::integer AS hide_cover,
       library.hide_title::integer AS hide_title, library.use_folder_cover::integer AS use_folder_cover,
       library.group_id, library.section_id, library.sort_order, library.cover_aspect_ratio,
       COALESCE(library.kind_code, 'unspecified') AS content_kind,
       to_char(library.last_scanned_at, 'YYYY-MM-DD HH24:MI:SS') AS last_scanned_at,
       CASE WHEN library.status = 'deleting' THEN 1 ELSE 0 END AS pending_delete
FROM libraries AS library
LEFT JOIN LATERAL (
    SELECT string_agg(root_path, chr(10) ORDER BY position, id) AS physical_path,
           coalesce(bool_or(refresh_before_scan), FALSE)::integer AS vfs_refresh_before_scan,
           (array_agg(rclone_rc_url ORDER BY position, id))[1] AS rclone_rc_url,
           (array_agg(gdrive_copy_remote ORDER BY position, id))[1] AS gdrive_copy_remote,
           (array_agg(gdrive_view_local_mirror_path ORDER BY position, id))[1]
               AS gdrive_view_local_mirror_path
    FROM library_sources
    WHERE library_id = library.id AND enabled
) AS roots ON TRUE
WHERE library.media_type = %(media_type)s AND library.is_adult = %(is_adult)s
"""


def _media_tab(db_type):
    validate_media_db_type(db_type)
    return ("book", db_type == "adult") if db_type in ("general", "adult") else (db_type, False)


def _library_params(db_type, **params):
    media_type, is_adult = _media_tab(db_type)
    return {"media_type": media_type, "is_adult": is_adult, **params}


def _enqueue_scans(conn, library_id, requested_by_user_id, *, initial, force=False):
    # Registration and manual scans use the same dedupe identity.
    return conn.execute("""
        INSERT INTO jobs (kind, dedupe_key, args, library_id, source_id, requested_by_user_id)
        SELECT 'library_scan', 'scan:source:' || id::text,
               jsonb_build_object('initial_add_scan', %s::boolean, 'trigger_type', 'manual',
                                  'is_cron', FALSE, 'force', %s::boolean),
               library_id, id, %s
        FROM library_sources
        WHERE library_id = %s AND enabled AND (%s::boolean OR source_type = 'local')
        ON CONFLICT DO NOTHING
    """, (initial, force, requested_by_user_id, library_id, initial)).rowcount


def _kind_code(content_kind):
    return None if content_kind in (None, "", UNSPECIFIED_LIBRARY_KIND) else content_kind


def _roots(physical_path):
    # The API validates paths against the deployment's filesystem and remote rules.
    roots = list(dict.fromkeys(line.strip() for line in physical_path.splitlines() if line.strip()))
    if not roots:
        raise LibraryFormError("invalid_library_path", "api.err_physical_path_required")
    return roots


def _replace_roots(conn, library_id, roots, rclone_rc_url, copy_remote, mirror_path):
    # Keep removed source IDs and their catalog items so a later re-add keeps identity and progress.
    conn.execute("""
        UPDATE library_sources
        SET enabled = FALSE, revision = revision + 1
        WHERE library_id = %s AND enabled AND NOT (root_path = ANY(%s))
    """, (library_id, roots))
    with conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO library_sources AS current_source (
                library_id, source_type, root_path, position, rclone_rc_url,
                gdrive_copy_remote, gdrive_view_local_mirror_path
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (library_id, source_type, root_path) DO UPDATE
            SET enabled = TRUE, position = EXCLUDED.position, rclone_rc_url = EXCLUDED.rclone_rc_url,
                gdrive_copy_remote = EXCLUDED.gdrive_copy_remote,
                gdrive_view_local_mirror_path = EXCLUDED.gdrive_view_local_mirror_path,
                revision = current_source.revision + 1
            WHERE (current_source.enabled, current_source.position, current_source.rclone_rc_url,
                   current_source.gdrive_copy_remote, current_source.gdrive_view_local_mirror_path)
                IS DISTINCT FROM (TRUE, EXCLUDED.position, EXCLUDED.rclone_rc_url,
                                  EXCLUDED.gdrive_copy_remote, EXCLUDED.gdrive_view_local_mirror_path)
        """, [
            (library_id, "gdrive" if is_gdrive_url(root) else "local", root, position, rclone_rc_url,
             copy_remote, mirror_path)
            for position, root in enumerate(roots)
        ])


def _carry_schedule_to_sources(conn, library_id, original_source_ids):
    template = conn.execute("""
        SELECT cron_expression, time_zone, enabled FROM scan_schedules
        WHERE source_id = ANY(%s) ORDER BY array_position(%s::bigint[], source_id), id LIMIT 1
    """, (original_source_ids, original_source_ids)).fetchone()
    if template is None:
        return
    values = {**template, "library_id": library_id}
    changed = conn.execute("""
        UPDATE scan_schedules AS schedule
        SET cron_expression = %(cron_expression)s, time_zone = %(time_zone)s, enabled = %(enabled)s,
            last_accepted_at = clock_timestamp(), revision = schedule.revision + 1
        FROM library_sources AS source
        WHERE source.id = schedule.source_id AND source.library_id = %(library_id)s
          AND source.enabled AND source.source_type = 'local'
          AND (schedule.cron_expression, schedule.time_zone, schedule.enabled)
              IS DISTINCT FROM (%(cron_expression)s, %(time_zone)s, %(enabled)s)
        RETURNING schedule.id
    """, values).fetchall()
    conn.execute("""
        INSERT INTO scan_schedules (source_id, cron_expression, time_zone, enabled, last_accepted_at)
        SELECT source.id, %(cron_expression)s, %(time_zone)s, %(enabled)s, clock_timestamp()
        FROM library_sources AS source WHERE source.library_id = %(library_id)s
          AND source.enabled AND source.source_type = 'local'
          AND NOT EXISTS (SELECT 1 FROM scan_schedules WHERE source_id = source.id)
    """, values)
    conn.execute("""
        UPDATE jobs AS job SET cancel_requested = TRUE, status = 'cancelled', finished_at = clock_timestamp()
        FROM library_sources AS source
        WHERE source.id = job.source_id AND source.library_id = %s
          AND job.kind = 'library_scan' AND job.schedule_id IS NOT NULL AND job.status = 'pending'
          AND (NOT source.enabled OR job.schedule_id = ANY(%s))
    """, (library_id, [row["id"] for row in changed]))


def _raise_library_name_conflict(error):
    if error.diag.constraint_name in (
        "libraries_name_per_media_tab", "libraries_access_group_id_media_type_name_key",
        "libraries_name_per_media_section",
    ):
        raise LibraryFormError("library_name_exists", "api.err_library_name_exists") from error
    raise error


def _raise_library_write_error(error):
    if error.diag.constraint_name == "libraries_section_per_media_tab":
        raise LibraryFormError("invalid_library_section", "api.invalid_catalog_query") from error
    if error.diag.constraint_name == "libraries_kind_per_media_tab":
        raise LibraryFormError("invalid_content_kind", "api.library_mutation.invalid_content_kind") from error
    if error.diag.constraint_name == "libraries_group_per_media_tab":
        raise LibraryFormError("library_group_not_found", "api.library_group.not_found") from error
    raise error


def _raise_group_write_error(error):
    if error.diag.constraint_name == "library_groups_media_type_is_adult_name_key":
        raise LibraryFormError("library_group_name_exists", "api.library_group.name_exists") from error
    raise error


class CategoryRepository:
    @staticmethod
    def queue_local_scan(db_type, library_id, requested_by_user_id, *, force=False):
        with connection() as conn:
            row = conn.execute(
                '''
                SELECT id FROM libraries
                WHERE id = %s AND media_type = %s AND is_adult = %s
                    AND status = 'active' AND NOT is_remote
                FOR SHARE
                ''',
                (library_id, *_media_tab(db_type)),
            ).fetchone()
            if row is None:
                return None
            return _enqueue_scans(conn, library_id, requested_by_user_id, initial=False, force=force)

    @staticmethod
    def delete_library(db_type, library_id):
        """Remove a registered shelf from use while retaining its catalog and reader history."""
        with connection() as conn:
            library = conn.execute("""
                SELECT status FROM libraries
                WHERE id = %s AND media_type = %s AND is_adult = %s
                FOR NO KEY UPDATE
            """, (library_id, *_media_tab(db_type))).fetchone()
            if library is None:
                raise LibraryFormError("library_not_found", "api.err_library_not_found")
            if library["status"] == "disabled":
                return
            if library["status"] != "active":
                raise LibraryFormError("library_pending", "api.library_operation.pending")
            active = conn.execute("""
                SELECT 1 FROM jobs AS job
                LEFT JOIN library_sources AS source ON source.id = job.source_id
                WHERE (job.library_id = %s OR job.destination_library_id = %s)
                  AND (job.status = 'running' OR (
                      job.status = 'pending' AND job.kind = 'library_scan' AND source.enabled
                      AND NOT job.cancel_requested
                  ))
                LIMIT 1
            """, (library_id, library_id)).fetchone()
            if active:
                raise LibraryFormError("library_scan_active", "api.library_mutation.scan_active")
            conn.execute("""
                UPDATE scan_schedules AS schedule SET enabled = FALSE, revision = schedule.revision + 1
                FROM library_sources AS source
                WHERE source.library_id = %s AND schedule.source_id = source.id AND schedule.enabled
            """, (library_id,))
            conn.execute("""
                UPDATE library_sources SET enabled = FALSE, revision = revision + 1
                WHERE library_id = %s AND enabled
            """, (library_id,))
            conn.execute("""
                UPDATE jobs SET status = 'cancelled', stage = 'cancelled', cancel_requested = TRUE,
                                finished_at = clock_timestamp()
                WHERE (library_id = %s OR destination_library_id = %s) AND status = 'pending'
            """, (library_id, library_id))
            conn.execute("UPDATE libraries SET status = 'disabled' WHERE id = %s", (library_id,))

    @staticmethod
    def get_library_groups(db_type):
        with connection() as conn:
            return conn.execute("""
                SELECT id, name, icon, color, sort_order FROM library_groups
                WHERE media_type = %s AND is_adult = %s
                ORDER BY sort_order, name
            """, _media_tab(db_type)).fetchall()

    @staticmethod
    def add_library_group(db_type, name, icon="fa-folder", color=None):
        scope = _media_tab(db_type)
        try:
            with connection() as conn:
                return conn.execute("""
                    INSERT INTO library_groups (media_type, is_adult, name, icon, color, sort_order)
                    SELECT %s, %s, %s, %s, %s, COALESCE(MAX(sort_order) + 1, 0)
                    FROM library_groups WHERE media_type = %s AND is_adult = %s
                    RETURNING id
                """, (*scope, name, icon, color, *scope)).fetchone()["id"]
        except UniqueViolation as error:
            _raise_group_write_error(error)

    @staticmethod
    def edit_library_group(db_type, group_id, name):
        try:
            with connection() as conn:
                result = conn.execute("""
                    UPDATE library_groups SET name = %s
                    WHERE id = %s AND media_type = %s AND is_adult = %s
                """, (name, group_id, *_media_tab(db_type)))
                if result.rowcount == 0:
                    raise LibraryGroupNotFound("그룹을 찾을 수 없습니다.")
        except UniqueViolation as error:
            _raise_group_write_error(error)

    @staticmethod
    def delete_library_group(db_type, group_id):
        with connection() as conn:
            result = conn.execute("""
                DELETE FROM library_groups
                WHERE id = %s AND media_type = %s AND is_adult = %s
            """, (group_id, *_media_tab(db_type)))
            if result.rowcount == 0:
                raise LibraryGroupNotFound("그룹을 찾을 수 없습니다.")

    @staticmethod
    def move_library_groups(db_type, items):
        scope = _media_tab(db_type)
        with connection() as conn, conn.cursor() as cursor:
            cursor.executemany("""
                UPDATE library_groups SET sort_order = %s
                WHERE id = %s AND media_type = %s AND is_adult = %s
            """, [(item["sort_order"], item["id"], *scope) for item in items])

    @staticmethod
    def get_library_kinds(db_type):
        with connection() as conn:
            return conn.execute("""
                SELECT code, name, is_builtin::integer AS is_builtin, sort_order
                FROM library_kinds WHERE media_type = %s AND is_adult = %s
                ORDER BY sort_order, name
            """, _media_tab(db_type)).fetchall()

    @staticmethod
    def add_library_kind(db_type, code, name):
        if _kind_code(code) is None:
            raise LibraryFormError("library_kind_code_invalid", "api.library_kind.invalid_code")
        scope = _media_tab(db_type)
        try:
            with connection() as conn:
                conn.execute("""
                    INSERT INTO library_kinds (media_type, is_adult, code, name, sort_order)
                    SELECT %s, %s, %s, %s, COALESCE(MAX(sort_order) + 1, 0)
                    FROM library_kinds WHERE media_type = %s AND is_adult = %s
                """, (*scope, code, name, *scope))
        except UniqueViolation as error:
            raise LibraryFormError("library_kind_duplicate", "api.library_kind.duplicate") from error

    @staticmethod
    def edit_library_kind(db_type, code, name):
        try:
            with connection() as conn:
                result = conn.execute("""
                    UPDATE library_kinds SET name = %s
                    WHERE code = %s AND media_type = %s AND is_adult = %s
                """, (name, code, *_media_tab(db_type)))
                if result.rowcount == 0:
                    raise LibraryFormError("library_kind_missing", "api.library_kind.not_found")
        except UniqueViolation as error:
            raise LibraryFormError("library_kind_duplicate", "api.library_kind.duplicate") from error

    @staticmethod
    def delete_library_kind(db_type, code):
        params = (code, *_media_tab(db_type))
        with connection() as conn:
            kind = conn.execute("""
                SELECT is_builtin FROM library_kinds
                WHERE code = %s AND media_type = %s AND is_adult = %s
                FOR UPDATE
            """, params).fetchone()
            if kind is None:
                raise LibraryFormError("library_kind_missing", "api.library_kind.not_found")
            if kind["is_builtin"]:
                raise LibraryFormError("library_kind_builtin", "api.library_kind.builtin")
            used = conn.execute("""
                SELECT COUNT(*) AS count FROM libraries
                WHERE kind_code = %s AND media_type = %s AND is_adult = %s
            """, params).fetchone()["count"]
            if used:
                raise LibraryFormError("library_kind_in_use", "api.library_kind.in_use", count=used)
            conn.execute("""
                DELETE FROM library_kinds WHERE code = %s AND media_type = %s AND is_adult = %s
            """, params)

    @staticmethod
    def get_all_libraries(db_type, *, section_id=None):
        with connection() as conn:
            return conn.execute(
                _LIBRARY_ROWS + """
                AND library.status = 'active'
                AND (%(section_id)s::bigint IS NULL OR library.section_id = %(section_id)s)
                ORDER BY library.sort_order, library.name
                """,
                _library_params(db_type, section_id=section_id),
            ).fetchall()

    @staticmethod
    def get_libraries_by_user_permissions(db_type, user_id, *, section_id=None):
        with connection() as conn:
            return conn.execute(
                _ACCESSIBLE_LIBRARIES + _LIBRARY_ROWS + """
                AND library.id IN (SELECT id FROM accessible_libraries)
                AND (%(section_id)s::bigint IS NULL OR library.section_id = %(section_id)s)
                ORDER BY library.sort_order, library.name
                """,
                _library_params(db_type, user_id=user_id, library_id=None, section_id=section_id),
            ).fetchall()

    @staticmethod
    def get_library_by_id(db_type, library_id):
        with connection() as conn:
            return conn.execute(
                _LIBRARY_ROWS + " AND library.id = %(library_id)s", _library_params(db_type, library_id=library_id),
            ).fetchone()

    @staticmethod
    def check_duplicate_name(db_type, name):
        with connection() as conn:
            row = conn.execute("""
                SELECT id FROM libraries WHERE media_type = %s AND is_adult = %s AND name = %s
            """, (*_media_tab(db_type), name)).fetchone()
            return row["id"] if row is not None else None

    @staticmethod
    def move_libraries(db_type, items, *, section_id=None):
        scope = _media_tab(db_type)
        try:
            with connection() as conn, conn.cursor() as cursor:
                cursor.executemany("""
                    UPDATE libraries SET group_id = %s, sort_order = %s
                    WHERE id = %s AND media_type = %s AND is_adult = %s AND status = 'active'
                      AND (%s::bigint IS NULL OR section_id = %s)
                """, [(item["group_id"], item["sort_order"], item["id"], *scope, section_id, section_id)
                      for item in items])
        except ForeignKeyViolation as error:
            _raise_library_write_error(error)

    @staticmethod
    def add_library(
        db_type, name, physical_path, is_remote, rclone_rc_url, icon, color, hide_cover, group_id=None,
        gdrive_copy_remote=None, gdrive_view_local_mirror_path=None, cover_aspect_ratio="4:3",
        hide_title=0, content_kind=UNSPECIFIED_LIBRARY_KIND, use_folder_cover=0, grant_existing_users=False,
        *, initial_scan_requested_by=None, section_id=None,
    ):
        scope = _media_tab(db_type)
        roots = _roots(physical_path)
        try:
            with connection() as conn:
                group_code = f"legacy_{db_type}"
                conn.execute("""
                    INSERT INTO access_groups (code, name, open_to_authenticated)
                    VALUES (%s, %s, TRUE) ON CONFLICT (code) DO NOTHING
                """, (group_code, db_type))
                # An open default avoids copying a grant for every account at library creation.
                library_id = conn.execute("""
                    INSERT INTO libraries (
                        name, access_group_id, media_type, is_adult, requires_explicit_grant,
                        is_remote, icon, color, hide_cover, group_id, cover_aspect_ratio,
                        hide_title, kind_code, use_folder_cover, section_id
                    )
                    VALUES (%s, (SELECT id FROM access_groups WHERE code = %s),
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                """, (name, group_code, *scope, not grant_existing_users, bool(is_remote), icon, color,
                      bool(hide_cover), group_id, cover_aspect_ratio, bool(hide_title),
                      _kind_code(content_kind), bool(use_folder_cover), section_id)).fetchone()["id"]
                _replace_roots(conn, library_id, roots, rclone_rc_url, gdrive_copy_remote,
                               gdrive_view_local_mirror_path)
                if initial_scan_requested_by is not None:
                    _enqueue_scans(conn, library_id, initial_scan_requested_by, initial=True)
                return library_id
        except UniqueViolation as error:
            _raise_library_name_conflict(error)
        except ForeignKeyViolation as error:
            _raise_library_write_error(error)

    @staticmethod
    def edit_library(
        db_type, library_id, name, physical_path, is_remote, rclone_rc_url, icon, color, hide_cover, group_id=None,
        gdrive_copy_remote=None, gdrive_view_local_mirror_path=None, cover_aspect_ratio="4:3",
        hide_title=0, content_kind=None, use_folder_cover=0, *, rescan_requested_by=None,
    ):
        scope = _media_tab(db_type)
        roots = _roots(physical_path)
        try:
            with connection() as conn:
                # Lock library first so all concurrent source mutations serialize with scanner ingestion.
                library = conn.execute("""
                    SELECT status, use_folder_cover FROM libraries
                    WHERE id = %s AND media_type = %s AND is_adult = %s
                    FOR UPDATE
                """, (library_id, *scope)).fetchone()
                if library is None:
                    raise LibraryFormError("library_not_found", "api.err_library_not_found")
                if library["status"] != "active":
                    raise LibraryFormError("library_pending", "api.library_operation.pending")
                old_roots = conn.execute("""
                    SELECT id, root_path FROM library_sources WHERE library_id = %s AND enabled ORDER BY position, id
                """, (library_id,)).fetchall()
                conn.execute("""
                    UPDATE libraries
                    SET name = %s, is_remote = %s, icon = %s, color = %s, hide_cover = %s,
                        group_id = %s, cover_aspect_ratio = %s, hide_title = %s,
                        kind_code = CASE WHEN %s::boolean THEN kind_code ELSE %s END, use_folder_cover = %s
                    WHERE id = %s
                """, (name, bool(is_remote), icon, color, bool(hide_cover), group_id, cover_aspect_ratio,
                      bool(hide_title), content_kind is None, _kind_code(content_kind), bool(use_folder_cover),
                      library_id))
                _replace_roots(conn, library_id, roots, rclone_rc_url, gdrive_copy_remote,
                               gdrive_view_local_mirror_path)
                paths_changed = roots != [row["root_path"] for row in old_roots]
                if paths_changed and not is_remote:
                    _carry_schedule_to_sources(conn, library_id, [row["id"] for row in old_roots])
                folder_cover_enabled = use_folder_cover and not library["use_folder_cover"]
                if (rescan_requested_by is not None and not is_remote
                        and (paths_changed or folder_cover_enabled)):
                    return _enqueue_scans(conn, library_id, rescan_requested_by, initial=False)
                return 0
        except UniqueViolation as error:
            _raise_library_name_conflict(error)
        except ForeignKeyViolation as error:
            _raise_library_write_error(error)
