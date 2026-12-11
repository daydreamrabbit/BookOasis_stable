"""Classify visible book editions for native search and discovery."""

from repositories.catalog import browsing_repository as browsing
from services.advanced_search_service import _publication_status_sql
from services.series_coverage import coverage_sql


EDITION_FACETS = ("publication_status", "rating")
_PUBLICATION_COLUMNS = (
    "publication_status", "document_volume_index", "document_number", "document_volume_count",
    "file_path", "metadata_title", "title", "series_name",
)
_RATING_TOKENS = """
    CROSS JOIN LATERAL (
        SELECT CASE WHEN lower(concat_ws(',', book_rows.genre, book_rows.tags)) ~ %(adult_marker)s
            THEN string_to_array(regexp_replace(
                replace(lower(concat_ws(',', book_rows.genre, book_rows.tags)), '，', ','),
                '[[:space:]]', '', 'g'
            ), ',') ELSE ARRAY[]::text[] END AS tokens
    ) AS tags
"""
_RATING_FACTS = """
    MAX(effective_level) AS series_level,
    BOOL_OR(tags.tokens && %(adult_tokens)s::text[]
        AND tags.tokens && %(web_novel_tokens)s::text[]) AS adult_web_novel,
    BOOL_OR(tags.tokens && %(adult_tokens)s::text[] AND EXISTS (
        SELECT 1 FROM unnest(tags.tokens) AS token
        WHERE right(token, 5) = '라이트노벨' OR right(token, 3) = '라노벨'
           OR strpos(token, 'lightnovel') > 0
    )) AS adult_light_novel
"""
_RATING_VALUE = """
    CASE WHEN facts.series_level <> 19 THEN facts.series_level::text
         WHEN facts.adult_web_novel THEN '19-web-novel'
         WHEN facts.adult_light_novel THEN '19-light-novel'
         ELSE '19-manga' END AS rating
"""


def projected_columns(fields):
    columns = []
    if "publication_status" in fields:
        columns.extend(_PUBLICATION_COLUMNS)
    if "rating" in fields:
        columns.extend(("genre", "tags"))
    return columns


def classification_ctes(fields, source="book_rows", *, member_fields=()):
    """Return CTEs for the selected facets; the source already applies library ACLs."""
    aggregates = [
        f"array_agg({field}) FILTER (WHERE NULLIF(btrim({field}), '') IS NOT NULL) AS {field}"
        for field in member_fields
    ]
    values = [f"facts.{field}" for field in member_fields]
    token_join = coverage_counts = ""
    facts_source = "classification_facts"
    if "rating" in fields:
        token_join = _RATING_TOKENS
        aggregates.append(_RATING_FACTS)
        values.append(_RATING_VALUE)
    if "publication_status" in fields:
        aggregates.extend((
            coverage_sql("book_rows", postgresql=True, array_counts=True),
            """MIN(id) FILTER (WHERE NULLIF(publication_status, '') IS NOT NULL) AS first_status_id""",
            """MIN(id) FILTER (WHERE publication_status = '0') AS ongoing_id""",
            """MIN(id) FILTER (WHERE publication_status = '1') AS paused_id""",
            """MIN(id) FILTER (WHERE publication_status = '2') AS finished_id""",
            """MAX(CASE WHEN strpos(concat_ws(' ', file_path, title, metadata_title), '(단편)') > 0
                             OR strpos(concat_ws(' ', file_path, title, metadata_title), '（단편）') > 0
                        THEN 1 ELSE 0 END) AS standalone_files""",
            """MAX(CASE WHEN strpos(file_path, '(완결)') > 0 OR strpos(file_path, '（완결）') > 0
                        THEN 1 ELSE 0 END) AS completed_filename""",
        ))
        values.append(_publication_status_sql("facts", "facts.stored_publication_status") + " AS publication_status")
        facts_source = "numbered_classifications"
        coverage_counts = """
        , numbered_classifications AS (
            SELECT classification_facts.*,
                   CASE first_status_id WHEN ongoing_id THEN '0'
                                        WHEN paused_id THEN '1'
                                        WHEN finished_id THEN '2'
                   END AS stored_publication_status,
                   CASE WHEN volume_numbers IS NULL THEN 0
                        ELSE (SELECT COUNT(DISTINCT number) FROM unnest(volume_numbers) AS number)
                   END AS volumes,
                   CASE WHEN chapter_numbers IS NULL THEN 0
                        ELSE (SELECT COUNT(DISTINCT number) FROM unnest(chapter_numbers) AS number)
                   END AS chapters
            FROM classification_facts
        )
        """
    if not aggregates:
        return ""
    return f"""
        , classification_facts AS (
            SELECT library_id, series_id, standalone_id, {', '.join(aggregates)}
            FROM {source} AS book_rows {token_join}
            WHERE NOT hide_title
            GROUP BY library_id, series_id, standalone_id
            HAVING {browsing._EDITION_VISIBILITY}
        ){coverage_counts}, classifications AS (
            SELECT facts.library_id, facts.series_id, facts.standalone_id, {', '.join(values)}
            FROM {facts_source} AS facts
        )
    """