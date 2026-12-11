"""File responses for authenticated acquisitions in both reader catalogs."""
import hashlib
import os
import re
import stat
from io import BytesIO
from urllib.parse import quote

from flask import current_app, jsonify, make_response, request, send_file
from werkzeug.exceptions import HTTPException

from services.app_opds_viewer_service import record_stream_page
from services.opds_service import _guess_mime_type
from utils.opds_thumbnail import jpeg_page
from utils.drive_helper import is_gdrive_url
from utils.i18n import _t


def reader_bytes(content, mime):
    return send_file(BytesIO(content), mimetype=mime, conditional=True,
                     etag=hashlib.sha256(content).hexdigest())


def reader_jpeg_page(content):
    """Deliver the representation advertised in a page-stream link."""
    encoded = jpeg_page(content)
    if encoded is None:
        return jsonify(success=False, error=_t('api.err_reader_jpeg_page')), 422
    return reader_bytes(encoded, 'image/jpeg')


def send_reader_page(result, db_type, book_id, page, user_id, *, jpeg):
    if jpeg:
        response = make_response(reader_jpeg_page(result['img_data']))
    else:
        response = reader_bytes(result['img_data'], result['mime_type'])
    if request.method == 'GET' and response.status_code in (200, 206):
        record_stream_page(db_type, book_id, page, result, user_id=user_id)
    return response


def send_acquisition(db_type, book_id, row, *, attachment=False, record_document=True):
    path = row['file_path']
    if is_gdrive_url(path):
        from services.stream_page_service import StreamPageService
        path = StreamPageService._resolve_gdrive_view_copy(db_type, book_id, path, row['library_id'])
        if is_gdrive_url(path):
            return jsonify(error=_t('api.err_file_temporarily_unavailable')), 503, {'Retry-After': '5'}
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError
    except (FileNotFoundError, NotADirectoryError, TypeError):
        return jsonify(error=_t('api.err_file_not_found')), 404
    except OSError:
        return jsonify(error=_t('api.err_file_temporarily_unavailable')), 503

    mime = _guess_mime_type(path)
    name = re.sub(r"""[#?"'\r\n]""", '_', os.path.basename(path))
    stem, extension = os.path.splitext(name)
    if extension.lower() == '.zip':
        name, extension = stem + '.cbz', '.cbz'
    suffix = extension if re.fullmatch(r'\.[A-Za-z0-9]+', extension) else '.bin'
    fallback_name = f'book_{book_id}{suffix}'
    etag = hashlib.sha256(f'{db_type}:{book_id}:{info.st_size}:{info.st_mtime_ns}'.encode()).hexdigest()
    try:
        response = send_file(path, mimetype=mime, download_name=fallback_name,
                             as_attachment=attachment, etag=etag, conditional=True)
    except HTTPException:
        raise
    except OSError:
        # Some remote mounts can be read but do not support the server's file wrapper.
        from utils.safe_file_response import stream_file_safely
        try:
            response = stream_file_safely(path, mimetype=mime, chunk_size=4 * 1024 * 1024)
        except FileNotFoundError:
            return jsonify(error=_t('api.err_file_not_found')), 404
        except OSError:
            return jsonify(error=_t('api.err_file_temporarily_unavailable')), 503
        response.set_etag(etag)
        response.last_modified = info.st_mtime
        try:
            response.make_conditional(request.environ, accept_ranges=True, complete_length=info.st_size)
        except HTTPException:
            response.close()
            raise
    disposition = 'attachment' if attachment else 'inline'
    response.headers['Content-Disposition'] = f"""{disposition}; filename="{fallback_name}"; filename*=UTF-8''{quote(name, safe='')}"""
    response.headers['Accept-Ranges'] = 'bytes'
    response.headers['X-Accel-Buffering'] = 'no'
    if record_document and not attachment and request.method == 'GET' and response.status_code in (200, 206):
        from services.kosync_service import remember_document_async
        try:
            remember_document_async(db_type, book_id, path)
        except Exception:
            current_app.logger.warning('KOReader document registration unavailable for %s/%s', db_type, book_id)
    return response
