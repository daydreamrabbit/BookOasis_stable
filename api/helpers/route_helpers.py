# -*- coding: utf-8 -*-
"""API 예외 응답과 세션 사용자 조회 공통 처리."""
import re
from flask import jsonify, request, session


def _redact_exception(exc):
    text = str(exc)
    text = re.sub(r'(?i)(https?://)[^/@\s]+:[^/@\s]+@', r'\1[redacted]@', text)
    text = re.sub(r'(?i)(password|passwd|pwd|token|secret|api[_-]?key)(\s*[:=]\s*)[^,\s;&]+',
                  r'\1\2[redacted]', text)
    text = re.sub(r'(?i)([?&](?:token|key|secret|password)=)[^&#\s]+', r'\1[redacted]', text)
    return text


def error_response(exc, status=500, include_success=True):
    """전체 예외는 서버 로그에 남기고 응답에는 내부 경로·DB 접속 정보를 숨긴다."""
    from database import InvalidDbTypeError
    from utils.i18n import _t
    if isinstance(exc, InvalidDbTypeError):
        status = 400
        message = _t('api.err_invalid_db_type')
    elif isinstance(exc, ValueError) and status < 500:
        # A ValueError raised inside an unexpected 500 path may contain a file path,
        # query detail, or another server value. Only explicit client-error responses
        # may expose its validation text.
        message = str(exc)
    else:
        message = _t('api.err_internal')
    try:
        method, path = request.method, request.path
    except RuntimeError:
        method, path = '-', '-'
    print(f"[API-ERROR] {method} {path} -> {status}: {type(exc).__name__}: {_redact_exception(exc)}")
    payload = {'error': message}
    if include_success:
        payload['success'] = False
    return jsonify(payload), status


def current_user_id():
    return session.get('user_id')


def session_user_info():
    return session.get('user_id'), session.get('role')


def db_type_arg(allowed, default='general', param='db_type'):
    raw_type = request.args.get(param, default)
    return raw_type if raw_type in allowed else default


def sanitize_book_locations(rows):
    """도서 상세 목록에서 서버 절대 경로 대신 파일명과 원격 여부만 전달한다."""
    remote_markers = ('gdrive:', 'rclone', 'vfs', 'google_drive', 'onedrive', 'sharepoint', 'nas_share', 'webdav')
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        path = str(row.get('file_path') or '')
        normalized = path.replace('\\', '/')
        row['is_remote_file'] = any(marker in normalized.lower() for marker in remote_markers)
        if path:
            normalized = normalized.rstrip('/')
            basename = normalized.rsplit('/', 1)[-1]
            if basename.lower() == '__folder__.imgdir' and '/' in normalized:
                folder_name = normalized.rsplit('/', 1)[0].rsplit('/', 1)[-1]
                row['file_path'] = f'{folder_name}/{basename}'
            else:
                row['file_path'] = basename
    return rows
