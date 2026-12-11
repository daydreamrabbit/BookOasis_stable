"""Discover search metadata within the authorized PostgreSQL catalog."""

import json
import re

from repositories.catalog import browsing_repository as browsing
from repositories.catalog import catalog_repository, search_facets


_MEMBER_OPTION_FIELDS = ("publisher", "genre", "tags", "author")
_DEFAULT_OPTION_FIELDS = ("publisher", "genre", "tags")
OPTION_FIELDS = (*_DEFAULT_OPTION_FIELDS, *search_facets.EDITION_FACETS)
_SUPPORTED_OPTION_FIELDS = (*_MEMBER_OPTION_FIELDS, *search_facets.EDITION_FACETS)
_TOKEN_FIELDS = {"genre": "exclude_genres", "tags": "exclude_tags"}
_OPTION_SPLIT = re.compile(r"[,;|\n]+")
_MAX_CATEGORIES = 200
_OPTION_EDITION_BATCH_SIZE = 40_000
_SECTION_EDITION_BATCH_SIZE = 20_000
_SECTION_PUBLICATION_BATCH_SIZE = 10_000
_CATEGORY_FILTER = """
    AND (cardinality(%(categories)s::bigint[]) = 0 OR item.library_id = ANY(%(categories)s::bigint[]))
    AND NOT (item.library_id = ANY(%(exclude_categories)s::bigint[]))
"""

# All siblings share the range of their series ID. Standalone books use their
# own item ID. The edition classifier still distinguishes the two ID types.
_EDITION_RANGE = """
    AND (
        item.series_id BETWEEN %(edition_min)s AND %(edition_max)s
        OR (item.series_id IS NULL AND item.id BETWEEN %(edition_min)s AND %(edition_max)s)
    )
"""
# Keep the numeric range ahead of the shelf join. Otherwise the planner can
# start with the full library index and reread those rows for each section slice.
_SECTION_RANGE_ITEMS = """
    (SELECT item.* FROM catalog_items AS item
     WHERE item.deleted_at IS NULL {edition_range}
     OFFSET 0)
"""
_OPTION_RANGES = """
    , option_libraries AS MATERIALIZED (
        SELECT library.id FROM accessible_libraries AS library
        WHERE NOT library.hide_title
          AND (%(section_id)s::bigint IS NULL OR library.section_id = %(section_id)s)
          {categories}
    ), edition_keys AS (
        SELECT series.id FROM series JOIN option_libraries AS library ON library.id = series.library_id
        UNION
        SELECT item.id FROM catalog_items AS item
        JOIN option_libraries AS library ON library.id = item.library_id
        WHERE item.series_id IS NULL AND item.deleted_at IS NULL
    ), ranked_keys AS (
        SELECT id, row_number() OVER (ORDER BY id) AS position, max(id) OVER () AS last_id FROM edition_keys
    )
    SELECT id, last_id FROM ranked_keys WHERE mod(position - 1, %(batch_size)s) = 0 ORDER BY id
"""


class UnsupportedOptionFields(ValueError):
    """The requested facets lack a PostgreSQL implementation."""


def _category_ids(values):
    if not isinstance(values, (tuple, list)) or len(values) > _MAX_CATEGORIES:
        raise ValueError("invalid category selection")
    return [
        browsing._validate_id(int(value) if isinstance(value, str) and value.isdecimal() else value)
        for value in values
    ]


def _tokens(value):
    text = str(value or "")
    return [
        token for piece in _OPTION_SPLIT.split(text)
        if (token := piece.strip(" \t\r\n\"'[]"))
    ]


def _exclusions(conn, fields):
    if not any(field in _TOKEN_FIELDS for field in fields):
        return {}
    row = conn.execute(
        "SELECT value FROM settings WHERE setting_key = 'PLUGIN_CONFIG_rabbit_plugins'"
    ).fetchone()
    config = row["value"] if row is not None else {}
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError:
            return {}
    if not isinstance(config, dict):
        return {}
    return {
        field: {token.casefold() for token in _tokens(config.get(setting))}
        for field, setting in _TOKEN_FIELDS.items()
        if field in fields
    }


def _rows(conn, params, edition_range=""):
    fields = params["fields"]
    members = [field for field in _MEMBER_OPTION_FIELDS if field in fields]
    facets = [field for field in search_facets.EDITION_FACETS if field in fields]
    columns = ("id", "library_id", "series_id", "standalone_id", "hide_title",
               "file_format", "effective_level", "content_rating_max")
    selected = ", ".join(dict.fromkeys((*columns, *members, *search_facets.projected_columns(facets))))
    scope_filter = _CATEGORY_FILTER + edition_range
    items = "catalog_items"
    bounded_section = bool(edition_range and params["section_id"] is not None)
    if bounded_section:
        scope_filter = _CATEGORY_FILTER
        items = _SECTION_RANGE_ITEMS.format(edition_range=edition_range)
    ctes = (
        browsing._catalog_ctes(scope_filter, items=items, indexed_details=bounded_section)
        + f", option_rows AS (SELECT {selected} FROM book_rows)"
        + search_facets.classification_ctes(facets, "option_rows", member_fields=members)
    )
    options = [
        f"SELECT '{field}' AS field, unnest(classifications.{field}) AS value"
        for field in members
    ]
    options.extend(f"SELECT '{field}', classifications.{field}" for field in facets)
    selections = " UNION ALL ".join(options)
    return conn.execute(ctes + f"""
        SELECT option.field, option.value
        FROM classifications CROSS JOIN LATERAL ({selections}) AS option(field, value)
        GROUP BY option.field, option.value
        """, params)


def _scoped_rows(conn, params):
    # Numeric ranges preserve locality in both catalogs while never splitting
    # an edition. Each batch dedupes its values before returning them to Python.
    categories = _CATEGORY_FILTER.replace("item.library_id", "library.id")
    batch_size = _OPTION_EDITION_BATCH_SIZE
    if params["section_id"] is not None:
        batch_size = _SECTION_EDITION_BATCH_SIZE
        if "publication_status" in params["fields"]:
            # Publication coverage reads extra volume metadata and counts.
            batch_size = min(batch_size, _SECTION_PUBLICATION_BATCH_SIZE)
    boundaries = conn.execute(
        catalog_repository._ACCESSIBLE_LIBRARIES + _OPTION_RANGES.format(categories=categories),
        {**params, "batch_size": batch_size},
    ).fetchall()
    starts = [row["id"] for row in boundaries]
    if not starts:
        return
    if len(starts) == 1:
        yield from _rows(conn, params)
        return
    ends = [next_start - 1 for next_start in starts[1:]]
    ends.append(boundaries[-1]["last_id"])
    for first, last in zip(starts, ends):
        yield from _rows(conn, {**params, "edition_min": first, "edition_max": last}, _EDITION_RANGE)


def options(user_id, db_type, *, section_id=None, library_id=None,
            categories=(), exclude_categories=(), fields=_DEFAULT_OPTION_FIELDS):
    """Return selected advanced metadata facets without widening catalog access."""
    if not isinstance(fields, (tuple, list)) or not fields or any(not isinstance(field, str) for field in fields):
        raise ValueError("invalid option fields")
    if any(field not in _SUPPORTED_OPTION_FIELDS for field in fields):
        raise UnsupportedOptionFields("unsupported PostgreSQL search option")
    params = browsing._parameters(user_id, db_type, library_id, section_id=section_id)
    params.update(categories=_category_ids(categories), exclude_categories=_category_ids(exclude_categories),
                  fields=list(fields))
    values = {field: set() for field in fields}
    with browsing.aggregation_connection(stable_snapshot=True) as conn:
        exclusions = _exclusions(conn, fields)
        for row in _scoped_rows(conn, params):
            field, text = row["field"], row["value"]
            if field in _TOKEN_FIELDS:
                excluded = exclusions.get(field, set())
                values[field].update(token for token in _tokens(text) if token.casefold() not in excluded)
            elif cleaned := text.strip():
                values[field].add(cleaned)
    return {field: sorted(items, key=lambda value: (value.casefold(), value)) for field, items in values.items()}


def metadata_values(user_id, db_type, field, *, library_id=None, section_id=None):
    """Return the comma-delimited values used by the existing quick genre/tag filters."""
    if field not in _TOKEN_FIELDS:
        raise ValueError("unsupported quick metadata field")
    params = browsing._parameters(user_id, db_type, library_id, section_id=section_id)
    params.update(categories=[], exclude_categories=[], fields=[field])
    values = set()
    with browsing.aggregation_connection(stable_snapshot=True) as conn:
        for row in _scoped_rows(conn, params):
            values.update(token for value in row["value"].split(",") if (token := value.strip()))
    return sorted(values)
