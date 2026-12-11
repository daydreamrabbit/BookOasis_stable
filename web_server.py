"""Run the Kiwiki web server with reader and library routes."""

from functools import lru_cache
from hashlib import sha256
from hmac import digest
import os
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, jsonify, render_template, request, session, url_for

from utils.db_engine import is_postgresql_mode


_ROOT = Path(__file__).resolve().parent
_HOME = "media_api.media_admin.system.index"
_HEALTH = "media_api.media_admin.system.health"
_SCAN_STATUS = "media_api.media_admin.system.get_system_status"
_HOME_LAYOUT = "media_api.media_plugin_routes.get_home_layout_api"
_GET_ROUTES = frozenset({
    "/api/admin/series-table", "/api/admin/series-table/export",
    "/api/kosync/settings",
    "/kosync/users/auth",
    "/kosync/syncs/progress/<string:document>",
    "/api/v1/collections",
    "/api/v1/collections/<int:collection_id>",
    "/api/system/library-revisions", "/api/reader-apps/kiwiki.apk", "/api/reader-apps/bookoasis.apk",
    "/api/media/next-book", "/api/media/card-info",
    "/api/media/rating-widget", "/api/media/detail/comments",
    "/api/account/profile/library",
    "/api/account/profile/avatar",
    "/api/account/profile/bio-images/<int:owner_id>/<key>",
    "/api/account/profile/messages",
    "/api/account/community/settings",
    "/api/account/community/members",
    "/api/account/community/profiles/<int:owner_id>",
    "/api/account/community/profiles/<int:owner_id>/avatar",
    "/api/account/community/profiles/<int:owner_id>/guestbook",
    "/", "/media-library", "/health", "/favicon.ico", "/login", "/logout",
    "/api/i18n/languages", "/api/account/media-access", "/api/account/profile", "/api/admin/users",
    "/api/media/libraries", "/api/media/list", "/api/media/all-list", "/api/media/list/jump", "/api/media/list/selection-range", "/api/media/detail", "/api/media/browse-paths",
    "/api/media/library-sections", "/api/admin/permissions", "/api/media/settings",
    "/api/media/list-totals", "/api/media/recently-added", "/api/media/genres", "/api/media/tags",
    "/api/media/history",
    "/api/media/advanced-search/<action>", "/api/media/home-layout",
    "/api/media/plugins/load-status", "/api/media/category-plugins",
    "/api/media/metadata/plugins", "/api/media/metadata/plugins/manage",
    "/api/media/detail-sidebar-widgets", "/api/media/dashboard/widgets",
    "/api/media/books/<int:book_id>/reader-info", "/api/media/books/<int:book_id>/info",
    "/api/media/books/<int:book_id>/download",
    "/api/v1/books/<int:book_id>/bookmarks", "/api/v1/books/<int:book_id>/annotations",
    "/api/v1/books/<int:book_id>/drawings",
    "/api/media/settings/public", "/api/media/settings/user", "/api/media/settings/custom-themes.css",
    "/api/media/settings/custom-themes", "/api/media/settings/cover-storage/migrate/status",
    "/api/media/about", "/api/media/changelog", "/api/system/db-pool-status",
    "/api/system/scan-activity", "/api/media/system/queue", "/api/media/scan-history", "/api/admin/trash",
    "/api/system/metadata-history",
    "/api/media/libraries/<int:library_id>/reports", "/api/media/libraries/reports/view",
    "/api/media/libraries/schedules", "/api/media/libraries/<int:library_id>/watch",
    "/api/settings/metadata", "/api/webview/whitelist", "/api/webview/check", "/api/admin/mcp-pending-changes",
    "/api/media/fonts", "/api/system/status", "/api/system/library-events", "/covers/fallback", "/api/media/txt", "/api/media/epub",
    "/api/media/series/cover-ratios",
    "/api/media/epub/meta", "/api/media/epub/chapter", "/api/media/epub/chapters",
    "/api/media/epub-image", "/api/media/pdf", "/api/media/stream", "/api/media/progress-state",
    "/api/media/videos", "/api/media/videos/<int:vid>", "/api/media/videos/<int:vid>/cover",
    "/api/media/videos/<int:vid>/episodes/<int:eid>/stream",
    "/api/media/videos/<int:vid>/episodes/<int:eid>/subtitle",
    "/api/media/videos/<int:vid>/episodes/<int:eid>/hls-segment/<segment_name>",
    "/api/media/audiobooks/<int:aid>/cover",
    "/api/media/audiobooks/<int:aid>/tracks/<int:tid>/stream",
    "/api/media/audiobooks/<int:aid>/tracks/<int:tid>/transcode-status", "/api/media/meta/recommend",
    "/api/media/audiobooks/<int:aid>/progress", "/api/media/videos/<int:vid>/progress",
    "/api/dashboard/activity", "/api/dashboard/today", "/api/dashboard/insights", "/api/stats/summary",
})
_FAVORITE_ROUTES = frozenset({
    "/api/media/books/<int:book_id>/favorite",
    "/api/media/series/favorite", "/api/media/author/favorite",
})
_POST_ROUTES = frozenset({
    "/api/admin/series-table/cell",
    "/api/kosync/settings",
    "/kosync/users/create",
    "/api/v1/collections",
    "/api/v1/collections/<int:collection_id>/items",
    "/api/v1/collections/<int:collection_id>/items/by-author",
    "/api/media/rating-widget/submit", "/api/media/detail/comments",
    "/api/account/profile",
    "/api/account/profile/avatar",
    "/api/account/profile/bio-images",
    "/api/account/profile/messages",
    "/api/account/community/settings",
    "/api/account/community/profiles/<int:owner_id>/guestbook",
    "/login", "/setup", "/change-password", "/api/admin/users",
    "/api/media/series/cover-ratios", "/api/dashboard/goal", "/api/media/meta/copy",
    "/api/media/progress", "/api/media/read", "/api/media/unread", "/api/media/library-sections",
    "/api/media/audiobooks/<int:aid>/progress", "/api/media/videos/<int:vid>/progress",
    "/api/media/settings/user", "/api/admin/permissions/update", "/api/admin/permissions/bulk-update",
    "/api/media/settings", "/api/media/settings/custom-themes/rescan", "/api/webview/whitelist",
    "/api/media/system/queue/cancel", "/api/media/system/queue/clear",
    "/api/admin/trash/restore", "/api/admin/trash/empty",
    "/api/media/libraries/<int:library_id>/schedule", "/api/media/libraries/<int:library_id>/schedule-enabled",
    "/api/media/libraries/<int:library_id>/cancel-scan", "/api/media/libraries/<int:library_id>/watch",
    "/api/admin/permissions/copy-from-user", "/api/admin/permissions/update-adult",
    "/api/admin/permissions/update-download", "/api/admin/permissions/update-content-rating",
    "/api/admin/permissions/update-audiobook", "/api/admin/permissions/update-video",
    "/api/media/libraries/add", "/api/media/libraries/edit", "/api/media/libraries/move",
    "/api/media/libraries/delete",
    "/api/media/libraries/<int:library_id>/scan", "/api/media/libraries/scan-all",
    "/api/media/library-groups/add", "/api/media/library-groups/edit", "/api/media/library-groups/delete",
    "/api/v1/books/<int:book_id>/bookmarks", "/api/v1/books/<int:book_id>/annotations",
    "/api/media/library-groups/move", "/api/media/library-kinds/add",
    "/api/media/library-kinds/edit", "/api/media/library-kinds/delete",
})
_PATCH_ROUTES = frozenset({"/api/settings/metadata", "/api/media/library-sections/<int:section_id>"})
_PUT_ROUTES = frozenset({
    "/kosync/syncs/progress",
    "/api/v1/collections/<int:collection_id>",
    "/api/admin/users/<int:target_user_id>/role", "/api/admin/users/<int:target_user_id>/password",
    "/api/v1/annotations/<int:annotation_id>", "/api/v1/books/<int:book_id>/drawings",
})
_DELETE_ROUTES = frozenset({
    "/api/media/library-sections/<int:section_id>",
    "/api/kosync/settings",
    "/api/v1/collections/<int:collection_id>",
    "/api/v1/collections/<int:collection_id>/items/<int:item_id>",
    "/api/media/detail/comments", "/api/webview/whitelist",
    "/api/account/profile/messages/<message_id>",
    "/api/account/community/profiles/<int:owner_id>/guestbook/<message_id>",
    "/api/media/scan-history/<int:history_id>", "/api/media/libraries/<int:library_id>/reports",
    "/api/system/metadata-history",
    "/api/admin/users/<int:target_user_id>", "/api/v1/bookmarks/<int:bookmark_id>",
    "/api/v1/annotations/<int:annotation_id>", "/api/v1/books/<int:book_id>/drawings",
})


@lru_cache(maxsize=2048)
def _asset_digest(path, mtime_ns, file_size):
    return sha256(path.read_bytes()).hexdigest()[:16]


def create_app():
    """Build a fresh PostgreSQL process without invoking the legacy database boot."""
    if not is_postgresql_mode():
        raise RuntimeError("The PostgreSQL web candidate requires DB_ENGINE=postgresql")
    secret_key = os.environ.get("SECRET_KEY", "")
    if not secret_key.strip():
        raise RuntimeError("The PostgreSQL web candidate requires SECRET_KEY")

    from api import api_bp
    from api.auth import login_required
    from api.catalog.opds import POSTGRESQL_APP_OPDS_WRITES, POSTGRESQL_OPDS_VIEWS
    from api.catalog.library_sections import library_sections_bp
    from api.catalog import reader_progress
    from repositories.catalog.connection import connection, get_config
    from repositories.settings_repository import SettingsRepository
    from repositories.user_repository import UserRepository
    from services.catalog.scan_status import get_scan_status
    from services.settings_service import DEFAULT_DASHBOARD_THEME, SettingsService
    from services.stats_service import stats_enabled
    from utils import page_assets
    from utils.request_reference import add_request_reference

    if not all(repository.__module__.startswith("repositories.catalog.")
               for repository in (UserRepository, SettingsRepository)):
        raise RuntimeError("Start Kiwiki in a fresh PostgreSQL process")
    get_config()
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=digest(secret_key.encode("utf-8"), b"kiwiki-postgresql-web-session-v1", "sha256"),
        SESSION_COOKIE_NAME="kiwiki_postgresql_session",
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "").strip().lower()
        in {"1", "true", "on", "yes"},
        MAX_CONTENT_LENGTH=100 * 1024 * 1024,
        RELEASE_VERSION=os.environ.get("KIWIKI_RELEASE_SHA", "postgresql"),
    )

    @app.before_request
    def require_native_route():
        rule = request.url_rule
        if rule is None or request.endpoint == "static":
            return None
        method = request.method
        allowed = (
            (method in {"GET", "HEAD"} and (rule.rule in _GET_ROUTES or request.endpoint in POSTGRESQL_OPDS_VIEWS))
            or (method in {"POST", "PATCH"} and rule.rule in _FAVORITE_ROUTES)
            or (method == "POST" and (rule.rule in _POST_ROUTES or request.endpoint in POSTGRESQL_APP_OPDS_WRITES))
            or (method == "PATCH" and rule.rule in _PATCH_ROUTES)
            or (method == "PUT" and rule.rule in _PUT_ROUTES)
            or (method == "DELETE" and rule.rule in _DELETE_ROUTES)
        )
        if not allowed:
            response = jsonify(success=False, error_code="postgresql_route_unavailable")
            response.cache_control.no_store = True
            return response, 503
        return None

    def static_asset_url(filename, **kwargs):
        kwargs.setdefault("v", app.config["RELEASE_VERSION"])
        asset_name = os.fspath(filename)
        if asset_name.lower().endswith((".js", ".css")) or page_assets.is_language_pack(asset_name):
            path = _ROOT / "static" / asset_name
            try:
                info = path.stat()
                kwargs.setdefault("asset", _asset_digest(path, info.st_mtime_ns, info.st_size))
            except OSError:
                pass
        return url_for("static", filename=filename, **kwargs)

    def append_release_version(url):
        if not url or "v=" in url:
            return url
        return f"{url}{'&' if '?' in url else '?'}{urlencode({'v': app.config['RELEASE_VERSION']})}"

    @app.context_processor
    def inject_assets():
        def module_cache_key():
            return (request.script_root, app.config["RELEASE_VERSION"])
        return {
            "audiobook_enabled": False,
            "library_sections_enabled": True,
            "kosync_supported": True,
            "release_version": app.config["RELEASE_VERSION"],
            "static_asset_url": static_asset_url,
            "append_release_version": append_release_version,
            "i18n_boot": lambda: page_assets.i18n_boot(static_asset_url),
            "module_import_map": lambda *entries: page_assets.module_import_map(
                static_asset_url, str(_ROOT), entries, module_cache_key(),
            ),
            "module_preloads": lambda *entries: page_assets.module_preloads(
                static_asset_url, str(_ROOT), entries, module_cache_key(),
            ),
            "custom_themes_css_url": lambda: f"{request.script_root}/api/media/settings/custom-themes.css",
        }

    @login_required
    def native_home():
        return render_template(
            "index.html", active_page="media_library",
            settings={
                "DASHBOARD_THEME": SettingsService.get_effective(
                    "DASHBOARD_THEME", session["user_id"], DEFAULT_DASHBOARD_THEME,
                ),
                "SHOW_DASHBOARD_INSIGHTS": SettingsService.get_effective(
                    "SHOW_DASHBOARD_INSIGHTS", session["user_id"], "1",
                ),
            },
            view_log_enabled=False, develop_mode=False, require_account_identity=True,
            home_layout={"mode": "classic", "widgets": [], "catalog": []},
            home_widget_initial_data={}, menu_has_categories={"audiobook": False, "video": False},
            stats_menu_visible=stats_enabled(),
        )

    @login_required
    def native_home_layout():
        return jsonify(success=True, mode="classic", widgets=[], catalog=[])

    def health():
        try:
            with connection(wait_timeout=2) as conn:
                initialized = conn.execute(
                    """SELECT EXISTS (SELECT 1 FROM public.schema_migrations) AS initialized,
                              EXISTS (SELECT 1 FROM public.users) AS has_users"""
                ).fetchone()
            if not initialized["initialized"]:
                raise RuntimeError("PostgreSQL schema has no recorded migrations")
        except Exception:
            response = jsonify(service="Kiwiki", status="unavailable", database="postgresql")
            response.cache_control.no_store = True
            return response, 503
        response = jsonify(service="Kiwiki", status="healthy", database="postgresql")
        response.cache_control.no_store = True
        return response

    @login_required
    def native_scan_status():
        tab = request.args.get("type", "general")
        if tab not in {"general", "adult", "audiobook", "video"}:
            return jsonify(success=False, error_code="invalid_media_type"), 400
        try:
            response = jsonify(get_scan_status(session["user_id"], tab))
        except Exception as error:
            app.logger.warning("PostgreSQL scan status unavailable (%s)", type(error).__name__)
            return jsonify(success=False, error_code="system_status_unavailable"), 503
        response.cache_control.no_store = True
        return response

    app.register_blueprint(api_bp)
    app.register_blueprint(library_sections_bp)
    app.view_functions.update(POSTGRESQL_OPDS_VIEWS)
    app.view_functions.update({
        "media_api.media_stream.save_viewer_progress": reader_progress.save_viewer_progress,
        "media_api.media_stream.get_viewer_progress_state": reader_progress.get_viewer_progress_state,
        "media_api.media_stream.mark_book_as_read": reader_progress.mark_book_as_read,
        "media_api.media_stream.mark_book_as_unread": reader_progress.mark_book_as_unread,
    })
    app.view_functions[_SCAN_STATUS] = native_scan_status
    app.view_functions[_HOME_LAYOUT] = native_home_layout
    app.view_functions[_HOME] = native_home
    app.view_functions[_HEALTH] = health

    @app.after_request
    def safe_response_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response

    app.after_request(add_request_reference)
    return app


app = create_app()
