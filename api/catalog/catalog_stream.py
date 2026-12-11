"""Stream the legacy full-catalog JSON response from the native PostgreSQL catalog."""

from threading import BoundedSemaphore

from flask import Response, current_app, request, stream_with_context

from api.catalog.playable_media import private, series_card
from api.query_errors import query_failure
from repositories.catalog.browsing_repository import BrowsingRepository
from repositories.catalog.playable_media_repository import iter_titles
from utils.http_errors import request_rejection


# A full-list reader can hold one DB connection until the client consumes it.
_full_list_slots = BoundedSemaphore(1)
_output_batch = 128


def _json_chunks(rows, dumps):
    prefix = '{"success":true,"series":['
    batch = []
    for row in rows:
        batch.append(dumps(row, separators=(",", ":")))
        if len(batch) == _output_batch:
            yield prefix + ",".join(batch)
            prefix = ","
            batch.clear()
    yield (prefix if batch or prefix != "," else "") + ",".join(batch) + "]}"


def _playable_cards(user_id, db_type, library_id, **filters):
    titles = iter_titles(user_id, db_type, library_id, **filters)
    try:
        for title in titles:
            card = series_card(title)
            if title["hide_title"]:
                card.update(author="", publisher="", genres="")
            yield card
    finally:
        titles.close()


def all_series_response(user_id, db_type, library_id, **filters):
    if request.method == "HEAD":
        return private(Response(mimetype="application/json"))
    if not _full_list_slots.acquire(blocking=False):
        response = request_rejection(503, "catalog_stream_busy", "api.err_query_busy")
        response.headers["Retry-After"] = "1"
        return private(response)

    iterator = (BrowsingRepository.iter_series_cards if db_type in ("general", "adult") else _playable_cards)
    rows = iterator(user_id, db_type, library_id, **filters)
    chunks = _json_chunks(rows, current_app.json.dumps)
    closed = False

    def close():
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            chunks.close()
            rows.close()
        finally:
            _full_list_slots.release()

    try:
        first = next(chunks)
    except Exception as error:
        close()
        response = query_failure(error)
        if response.status_code == 503:
            response.headers.setdefault("Retry-After", "1")
        return private(response)

    def content():
        try:
            yield first
            yield from chunks
        finally:
            close()

    response = private(Response(stream_with_context(content()), mimetype="application/json"))
    response.call_on_close(close)
    return response
