"""List and count filtered editions in the native PostgreSQL browser catalog."""

from repositories.catalog import browsing_repository as browsing
from repositories.catalog import search_facets, search_options


_TEXT_FIELDS = {
    "series": ("series_name", "series_alias", "localized_series", "title", "title_alias", "metadata_title"),
    "author": ("author",),
    "cover_artist": ("cover_artist",),
}
_TOKEN_FIELDS = ("genre", "tags")
_SELECTION_FIELDS = ("publisher", *_TOKEN_FIELDS, *search_facets.EDITION_FACETS)
_SEARCH_FIELDS = {
    *_TEXT_FIELDS, "categories", "exclude_categories", "read_filter",
    *_SELECTION_FIELDS, *(f"exclude_{field}" for field in _SELECTION_FIELDS),
    *(f"{field}_mode" for field in _TOKEN_FIELDS),
}
_MAX_PAGE_SIZE = 200
_MAX_FILTER_VALUE = 200
_TOKEN_TRIM = " \t\r\n\"'[]"


# A positive publisher match narrows eligible editions, but never excludes
# their non-matching siblings before the content rating and read-state checks.
_PUBLISHER_CANDIDATES = """
    , matching_publishers AS MATERIALIZED (
        SELECT DISTINCT item.library_id, item.series_id,
               CASE WHEN item.series_id IS NULL THEN item.id END AS standalone_id
        FROM unnest(%(publisher)s::text[]) AS publisher(value)
        JOIN book_details AS detail ON detail.publisher = publisher.value
        JOIN catalog_items AS item ON item.id = detail.item_id
        JOIN accessible_libraries AS library ON library.id = item.library_id
        WHERE item.deleted_at IS NULL
          AND (%(section_id)s::bigint IS NULL OR library.section_id = %(section_id)s)
    )
"""
_PUBLISHER_SCOPE = """
    AND item.id IN (
        SELECT standalone_id FROM matching_publishers WHERE series_id IS NULL
        UNION ALL
        SELECT sibling.id FROM matching_publishers AS edition
        CROSS JOIN LATERAL (
            SELECT item.id FROM catalog_items AS item
            WHERE item.series_id = edition.series_id AND item.library_id = edition.library_id
              AND item.deleted_at IS NULL
            OFFSET 0
        ) AS sibling
    )
"""


class UnsupportedSearch(ValueError):
    """A filter or ordering has no native search implementation."""


class ExcludedSearchValues(ValueError):
    """A genre or tag is configured to be hidden from discovery and search."""


def _filter_text(value):
    if not isinstance(value, str) or len(value) > _MAX_FILTER_VALUE or "\x00" in value:
        raise ValueError("invalid search text")
    return value.strip()


def _filter_values(values):
    if not isinstance(values, (tuple, list)) or len(values) > _MAX_FILTER_VALUE:
        raise ValueError("invalid search choices")
    cleaned = (_filter_text(value) for value in values)
    return list(dict.fromkeys(value for value in cleaned if value))


def _parameters(user_id, db_type, filters, library_id, section_id):
    if not isinstance(filters, dict):
        raise ValueError("invalid search filters")
    if any(value for key, value in filters.items() if key not in _SEARCH_FIELDS):
        raise UnsupportedSearch("unsupported PostgreSQL search filter")
    params = browsing._parameters(user_id, db_type, library_id, section_id=section_id)
    params.update(
        categories=search_options._category_ids(filters.get("categories", ())),
        exclude_categories=search_options._category_ids(filters.get("exclude_categories", ())),
        token_pattern=search_options._OPTION_SPLIT.pattern,
        token_trim=_TOKEN_TRIM,
    )
    for field in _TEXT_FIELDS:
        params[field] = _filter_text(filters.get(field, ""))
    for field in _SELECTION_FIELDS:
        params[field] = _filter_values(filters.get(field, ()))
        params[f"exclude_{field}"] = _filter_values(filters.get(f"exclude_{field}", ()))
    read_filter = filters.get("read_filter", "")
    if read_filter not in ("", "only_read", "exclude_read"):
        raise ValueError("invalid reading filter")
    params["read_filter"] = read_filter
    return params


def _metadata_predicates(params):
    conditions = []
    for field, columns in _TEXT_FIELDS.items():
        if params[field]:
            expression = " OR ".join(
                f"strpos(lower(COALESCE({column}, '')), lower(%({field})s)) > 0" for column in columns
            )
            conditions.append(f"BOOL_OR({expression})")
    for key, negation in (("publisher", ""), ("exclude_publisher", "NOT ")):
        if params[key]:
            conditions.append(f"{negation}BOOL_OR(COALESCE(publisher, '') = ANY(%({key})s::text[]))")
    return conditions


def _token_clause(field, params, mode):
    if mode not in ("and", "or"):
        raise ValueError("invalid search match mode")
    included = params[field]
    excluded = params[f"exclude_{field}"]
    if not included and not excluded:
        return "", "", []
    params[f"{field}_matches"] = included + excluded
    matches = f"{field}_matches"
    cte = f"""
        , {matches} AS MATERIALIZED (
            SELECT book_rows.library_id, book_rows.series_id, book_rows.standalone_id,
                   ARRAY_AGG(DISTINCT normalized.value) AS values
            FROM editions AS edition
            JOIN book_rows ON {browsing._EDITION_JOIN}
            CROSS JOIN LATERAL unnest(regexp_split_to_array(COALESCE(book_rows.{field}, ''), %(token_pattern)s))
                AS token(value)
            CROSS JOIN LATERAL (SELECT lower(btrim(token.value, %(token_trim)s)) AS value) AS normalized
            WHERE normalized.value IN (
                SELECT lower(value) FROM unnest(%({field}_matches)s::text[]) AS selected(value)
            )
            GROUP BY book_rows.library_id, book_rows.series_id, book_rows.standalone_id
        )
    """
    match = browsing._EDITION_JOIN.replace("book_rows.", f"{matches}.")
    join = f" LEFT JOIN {matches} ON {match}"
    conditions = []
    matched = f"COALESCE({matches}.values, ARRAY[]::text[])"
    if included:
        operator = "@>" if mode == "and" else "&&"
        conditions.append(f"{matched} {operator} ARRAY(SELECT lower(value) FROM unnest(%({field})s::text[]) AS value)")
    if excluded:
        conditions.append(
            f"NOT ({matched} && ARRAY(SELECT lower(value) FROM unnest(%(exclude_{field})s::text[]) AS value))"
        )
    return cte, join, conditions


def _filtered_editions(conn, params, filters, *, window_order=None):
    predicates = _metadata_predicates(params)
    ctes, joins, token_conditions = [], [], []
    token_fields = tuple(field for field in _TOKEN_FIELDS if params[field] or params[f"exclude_{field}"])
    if token_fields:
        exclusions = search_options._exclusions(conn, token_fields)
        for field in token_fields:
            if any(value.casefold() in exclusions.get(field, ())
                   for value in params[field] + params[f"exclude_{field}"]):
                raise ExcludedSearchValues("genre or tag is excluded from search")
            cte, join, conditions = _token_clause(field, params, filters.get(f"{field}_mode", "and"))
            ctes.append(cte)
            joins.append(join)
            token_conditions.extend(conditions)
    selected_facets = [field for field in search_facets.EDITION_FACETS if params[field] or params[f"exclude_{field}"]]
    if selected_facets:
        ctes.append(search_facets.classification_ctes(selected_facets))
        edition_match = browsing._EDITION_JOIN.replace("book_rows.", "classifications.")
        joins.append(f" JOIN classifications ON {edition_match}")
        for field in selected_facets:
            if params[field]:
                token_conditions.append(f"classifications.{field} = ANY(%({field})s::text[])")
            if params[f"exclude_{field}"]:
                token_conditions.append(f"NOT (classifications.{field} = ANY(%(exclude_{field})s::text[]))")
    hides_metadata = bool(predicates or token_conditions)
    if hides_metadata:
        # Hidden metadata cannot be inferred through a positive or negative filter.
        predicates.append("NOT BOOL_OR(hide_title)")
    if params["read_filter"]:
        predicates.append("BOOL_AND(is_completed)" if params["read_filter"] == "only_read"
                          else "NOT BOOL_AND(is_completed)")
    having = "".join(f" AND {condition}" for condition in predicates)
    where = " WHERE " + " AND ".join(token_conditions) if token_conditions else ""
    candidates = scope = ""
    if window_order is not None:
        library_filter = search_options._CATEGORY_FILTER.replace("item.library_id", "library.id")
        if hides_metadata:
            library_filter += " AND NOT library.hide_title"
        candidates = browsing._window_ctes(window_order, library_filter)
        scope = browsing._ORDERED_MEMBER_SCOPE
    elif params["publisher"]:
        candidates, scope = _PUBLISHER_CANDIDATES, _PUBLISHER_SCOPE
    return (
        browsing._catalog_ctes(search_options._CATEGORY_FILTER + scope, candidate_ctes=candidates)
        + f", editions AS ({browsing._VISIBLE_EDITIONS}{having})"
        + "".join(ctes)
        + f", filtered AS (SELECT edition.* FROM editions AS edition{''.join(joins)}{where})"
    )


def search(user_id, db_type, filters, *, library_id=None, section_id=None, page=1, limit=30,
           sort="asc", totals=False, index=False, include_metadata=False):
    """Return a bounded catalog page or matching totals under the same filter predicate."""
    if not isinstance(sort, str) or sort not in (*browsing._LIST_ORDER, "score_desc", *browsing._RATING_SORTS):
        raise UnsupportedSearch("unsupported PostgreSQL search sort")
    if (type(limit) is not int or not 1 <= limit <= _MAX_PAGE_SIZE or type(page) is not int
            or not 1 <= page or (page - 1) * limit > browsing._MAX_ID):
        raise ValueError("invalid search pagination")
    params = _parameters(user_id, db_type, filters, library_id, section_id)
    params.update(fetch_count=limit + 1, offset=(page - 1) * limit, include_metadata=include_metadata)
    if not totals:
        sort = browsing._rated_sort(sort)
    with browsing.aggregation_connection() as conn:
        if totals:
            return conn.execute(
                _filtered_editions(conn, params, filters) + """
                SELECT COUNT(*) AS total_series_count,
                       COALESCE(SUM(book_count), 0)::bigint AS total_book_count
                FROM filtered
                """,
                params,
            ).fetchone()
        rows = []
        if page == 1 and not index and sort in ("asc", "desc"):
            # Read a wider initial window than the ordinary shelf because
            # metadata filters can reject most editions. Fall back for rare
            # matches so pagination never omits an eligible edition.
            params["candidate_limit"] = min((limit + 1) * 96, 4096)
            window = _filtered_editions(conn, params, filters, window_order=sort)
            rows = browsing._ordered_page(conn, window, "filtered", params, sort)
        if len(rows) <= limit:
            filtered = _filtered_editions(conn, params, filters)
            rows = browsing._ordered_page(conn, filtered, "filtered", params, sort, index=index)
    if index:
        return rows
    return [browsing._card(row, db_type) for row in rows[:limit]], len(rows) > limit
