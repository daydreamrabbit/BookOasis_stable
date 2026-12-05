import os

from flask import Response, current_app, request, stream_with_context
from werkzeug.exceptions import RequestedRangeNotSatisfiable
from werkzeug.http import parse_range_header


def request_byte_range():
    # Our streaming responses have no strong validators for If-Range.
    if request.method != 'GET' or 'If-Range' in request.headers:
        return None
    value = request.headers.get('Range')
    if not value or ',' in value:
        return None
    unit, separator, _ = value.partition('=')
    if separator and unit.strip().lower() != 'bytes':
        return None
    return value


def byte_range_offsets(range_header, size):
    requested = parse_range_header(range_header)
    offsets = requested.range_for_length(size) if requested else None
    if offsets is not None:
        return offsets
    if (size > 0 and requested and requested.units == 'bytes'
            and len(requested.ranges) == 1 and requested.ranges[0][0] < -size):
        # A suffix longer than the representation covers the whole file.
        return 0, size
    raise RequestedRangeNotSatisfiable(size)


def stream_file_safely(file_path, mimetype, chunk_size=1024 * 1024, *, range_header=None):
    """Stream a whole file or one byte range without the server's file wrapper."""
    start, length = 0, None
    try:
        with open(file_path, 'rb') as probe:
            if range_header is not None:
                size = os.fstat(probe.fileno()).st_size
                start, end = byte_range_offsets(range_header, size)
                length = end - start
                probe.seek(start)
            probe.read(1)
    except OSError as error:
        current_app.logger.warning("[File Stream] Initial read failed (%s)", type(error).__name__)
        raise

    def _iter_chunks():
        try:
            with open(file_path, 'rb') as source:
                if start:
                    source.seek(start)
                remaining = length
                while remaining is None or remaining > 0:
                    read_size = chunk_size if remaining is None else min(chunk_size, remaining)
                    chunk = source.read(read_size)
                    if not chunk:
                        break
                    if remaining is not None:
                        remaining -= len(chunk)
                    yield chunk
        except OSError as error:
            current_app.logger.warning("[File Stream] Mid-stream read failed (%s)", type(error).__name__)

    response = Response(stream_with_context(_iter_chunks()), mimetype=mimetype)
    response.headers['Accept-Ranges'] = 'bytes'
    if length is not None:
        response.status_code = 206
        response.headers['Content-Range'] = f'bytes {start}-{end-1}/{size}'
        response.content_length = length
    else:
        try:
            response.content_length = os.path.getsize(file_path)
        except OSError:
            pass
    return response
