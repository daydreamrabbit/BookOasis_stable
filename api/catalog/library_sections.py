"""Native browser API for user-created top-level library sections."""

from flask import Blueprint, jsonify, session

from api.auth import admin_api_error, admin_mutation_json, admin_required, login_required
from api.helpers.validation import parse_media_id
from api.query_errors import query_failure
from repositories.catalog.library_section_repository import (
    MAX_SECTION_NAME_LENGTH,
    LibrarySectionNameExists,
    LibrarySectionRepository,
)
from utils.i18n import _t
from utils.media_types import MEDIA_DB_TYPES


library_sections_bp = Blueprint("postgresql_library_sections", __name__)


def _section_name(value):
    name = value.strip() if isinstance(value, str) else ""
    if 1 <= len(name) <= MAX_SECTION_NAME_LENGTH and all(ord(character) >= 32 for character in name):
        return name
    return None


def _invalid_section_name():
    return admin_api_error("invalid_section_name", _t("api.library_group.invalid_name"), 400)


@library_sections_bp.get("/api/media/library-sections")
@login_required
def list_library_sections():
    try:
        sections = LibrarySectionRepository.list_sections(session["user_id"])
    except Exception as error:
        return query_failure(error)
    response = jsonify(success=True, sections=sections)
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add("Cookie")
    return response


@library_sections_bp.post("/api/media/library-sections")
@admin_required
def add_library_section():
    data = admin_mutation_json()
    db_type = data.get("type")
    if not isinstance(db_type, str) or db_type not in MEDIA_DB_TYPES:
        return admin_api_error("invalid_media_type", _t("api.err_invalid_media_type"), 400)

    name = _section_name(data.get("name"))
    if name is None:
        return _invalid_section_name()

    try:
        section = LibrarySectionRepository.add_section(session["user_id"], name, db_type)
    except LibrarySectionNameExists:
        return admin_api_error("section_name_exists", _t("api.library_group.name_exists"), 409)
    except Exception as error:
        return query_failure(error)
    if section is None:
        return admin_api_error("section_media_access_denied", _t("api.err_no_adult_access"), 403)
    return jsonify(success=True, section=section), 201

def _missing_section():
    return admin_api_error("section_not_found", _t("header.library_section_not_found"), 404)


@library_sections_bp.patch("/api/media/library-sections/<int:section_id>")
@admin_required
def update_library_section(section_id):
    if parse_media_id(section_id) is None:
        return _missing_section()
    data = admin_mutation_json()
    try:
        if set(data) == {"name"}:
            name = _section_name(data["name"])
            if name is None:
                return _invalid_section_name()
            section = LibrarySectionRepository.rename_section(session["user_id"], section_id, name)
            return jsonify(success=True, section=section) if section is not None else _missing_section()
        if set(data) == {"direction"} and data["direction"] in ("previous", "next"):
            direction = -1 if data["direction"] == "previous" else 1
            if not LibrarySectionRepository.move_section(session["user_id"], section_id, direction):
                return _missing_section()
            return jsonify(success=True, sections=LibrarySectionRepository.list_sections(session["user_id"]))
        return admin_api_error("invalid_section_update", _t("header.library_section_update_error"), 400)
    except LibrarySectionNameExists:
        return admin_api_error("section_name_exists", _t("api.library_group.name_exists"), 409)
    except Exception as error:
        return query_failure(error)


@library_sections_bp.delete("/api/media/library-sections/<int:section_id>")
@admin_required
def delete_library_section(section_id):
    if parse_media_id(section_id) is None:
        return _missing_section()
    try:
        result = LibrarySectionRepository.delete_section(session["user_id"], section_id)
    except Exception as error:
        return query_failure(error)
    if result == "missing":
        return _missing_section()
    if result == "occupied":
        return admin_api_error("section_not_empty", _t("header.library_section_not_empty"), 409)
    return jsonify(success=True)
