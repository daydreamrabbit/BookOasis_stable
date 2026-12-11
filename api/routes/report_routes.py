# -*- coding: utf-8 -*-
"""
report_routes.py – 스캔 에러 리포트 조회 라우터
"""
import os
import json
import re
from flask import Blueprint, request, jsonify
from api.auth import admin_required
from api.helpers.validation import parse_media_id
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response, request_rejection
from utils.media_types import MEDIA_DB_TYPES

report_bp = Blueprint('report', __name__)

_SAFE_REPORT_FILENAME_RE = re.compile(r'^[A-Za-z0-9_-]+\.json$')


class ReportFilenameError(ValueError):
    pass


def _resolve_report_file_path(user_filename):
    """사용자 입력 파일명을 reports 디렉토리 내부의 안전한 절대경로로 변환합니다."""
    filename = os.path.basename(str(user_filename or '').strip())
    if not filename:
        raise ReportFilenameError()
    if '\x00' in filename:
        raise ReportFilenameError()
    if not _SAFE_REPORT_FILENAME_RE.match(filename):
        raise ReportFilenameError()

    from utils.report_helper import get_reports_dir
    reports_dir = os.path.realpath(get_reports_dir())
    filepath = os.path.realpath(os.path.join(reports_dir, filename))
    try:
        parent = os.path.commonpath((filepath, reports_dir))
    except ValueError as error:
        raise ReportFilenameError() from error
    if parent != reports_dir:
        raise ReportFilenameError()

    return filepath, filename

@report_bp.route('/api/media/libraries/<int:library_id>/reports', methods=['GET', 'DELETE'])
@admin_required
def get_library_reports(library_id):
    """특정 라이브러리 카테고리의 스캔 에러 리포트 목록 조회"""
    db_type = (request.args.get('type') or 'general').strip()
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'invalid_library_store', 'api.scan_request.invalid_library_store')
    if not 0 < library_id <= 2**63 - 1:
        return request_rejection(400, 'invalid_library_id', 'api.scan_request.invalid_library_id')
    try:
        if is_postgresql_mode():
            from services.catalog.scan_admin import hide_scan_failure_report, library_exists, scan_failure_reports

            if db_type not in ('general', 'adult'):
                return request_rejection(400, 'invalid_library_store', 'api.scan_request.invalid_library_store')
            if not library_exists(db_type, library_id):
                return request_rejection(404, 'library_not_found', 'api.err_library_not_found')
            if request.method != 'DELETE':
                return jsonify(success=True, reports=scan_failure_reports(db_type, library_id))
            body = request.get_json(silent=True)
            name = body.get('file') if isinstance(body, dict) else None
            scope = _native_report_scope(name)
            if scope is None:
                raise ReportFilenameError()
            if scope[:2] != (db_type, library_id) or not hide_scan_failure_report(*scope):
                raise FileNotFoundError()
            return jsonify(success=True)
        from utils.report_helper import list_report_files
        files = list_report_files(library_id, db_type)
        if request.method == 'DELETE':
            body = request.get_json(silent=True)
            filename = body.get('file') if isinstance(body, dict) else None
            if not isinstance(filename, str) or not _SAFE_REPORT_FILENAME_RE.fullmatch(filename):
                return request_rejection(400, 'report_filename_invalid', 'api.err_filename_param_invalid')
            if filename.startswith('task-'):
                from services.task_failure_reports import hide_task_report
                if not hide_task_report(db_type, library_id, filename):
                    return request_rejection(404, 'report_not_found', 'api.err_report_not_found')
                return jsonify(success=True)
            path, _ = _resolve_report_file_path(filename)
            if os.path.basename(path) != filename or not any(os.path.basename(candidate) == filename for candidate in files):
                return request_rejection(404, 'report_not_found', 'api.err_report_not_found')
            os.unlink(path)
            return jsonify(success=True)
        # 파일명 기준 역순(최신순) 정렬
        files.sort(key=os.path.basename, reverse=True)
        
        report_list = []
        for filepath in files:
            filename = os.path.basename(filepath)
            formatted_time = _parse_report_timestamp(filename)
            errors_count = _get_report_error_count(filepath)
            
            report_list.append({
                'filename': filename,
                'timestamp': formatted_time,
                'errors_count': errors_count
            })
        from services.task_failure_reports import list_task_reports
        report_list.extend(list_task_reports(db_type, library_id))
        report_list.sort(key=lambda item: item['timestamp'], reverse=True)
        return jsonify({'success': True, 'reports': report_list})
    except FileNotFoundError:
        return request_rejection(404, 'report_not_found', 'api.err_report_not_found')
    except ReportFilenameError:
        return request_rejection(400, 'report_filename_invalid', 'api.err_filename_param_invalid')
    except Exception as error:
        return failure_response(error, 500, 'reports_load_failed', 'api.report_request.list_failed')

def _native_report_scope(filename):
    from services.task_failure_reports import REPORT_NAME

    if not isinstance(filename, str) or len(filename) > 80:
        return None
    match = REPORT_NAME.fullmatch(filename)
    if not match:
        return None
    tab, raw_library, raw_job = match.groups()
    library_id, job_id = parse_media_id(raw_library), parse_media_id(raw_job)
    if tab in ('general', 'adult') and library_id is not None and job_id is not None:
        return tab, library_id, job_id
    return None


@report_bp.route('/api/media/libraries/reports/view', methods=['GET'])
@admin_required
def view_report_detail():
    """특정 리포트 파일의 에러 리스트 상세 조회"""
    user_file = request.args.get('file', '').strip()
    
    try:
        if is_postgresql_mode():
            from services.catalog.scan_admin import scan_failure_reports

            scope = _native_report_scope(user_file)
            if scope is None:
                raise ReportFilenameError()
            reports = scan_failure_reports(*scope)
            if not reports:
                raise FileNotFoundError()
            return jsonify(success=True, report=reports[0])
        if user_file.startswith('task-'):
            from services.task_failure_reports import task_report
            report = task_report(user_file)
            if report is None:
                return request_rejection(404, 'report_not_found', 'api.err_report_not_found')
            return jsonify({'success': True, 'report': report})
        filepath, _ = _resolve_report_file_path(user_file)
        if not os.path.exists(filepath):
            return request_rejection(404, 'report_not_found', 'api.err_report_not_found')
        
        with open(filepath, 'r', encoding='utf-8') as f:
            report_data = json.load(f)
        
        return jsonify({'success': True, 'report': report_data})
    except ReportFilenameError:
        return request_rejection(400, 'report_filename_invalid', 'api.err_filename_param_invalid')
    except FileNotFoundError:
        return request_rejection(404, 'report_not_found', 'api.err_report_not_found')
    except Exception as error:
        return failure_response(error, 500, 'report_read_failed', 'api.report_request.read_failed')

def _parse_report_timestamp(filename):
    """리포트 파일명에서 타임스탬프 파싱"""
    try:
        parts = filename.replace('.json', '').split('_')
        timestamp_str = parts[-1] if len(parts) > 1 else ''
        return f"{timestamp_str[0:4]}-{timestamp_str[4:6]}-{timestamp_str[6:8]} {timestamp_str[8:10]}:{timestamp_str[10:12]}:{timestamp_str[12:14]}"
    except Exception:
        return timestamp_str if 'timestamp_str' in locals() else '-'

def _get_report_error_count(filepath):
    """리포트 파일에서 에러 개수 조회"""
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data.get('errors_count', 0)
    except Exception:
        return 0
