# -*- coding: utf-8 -*-
"""
browse_routes.py – 경로 탐색 라우터 (로컬 파일시스템)
"""
import os
from flask import Blueprint, request, jsonify
from api.auth import admin_required
from utils.http_errors import failure_response, request_rejection

browse_bp = Blueprint('browse', __name__)
MAX_BROWSE_PATH_LENGTH = 1024


class BrowseInputError(ValueError):
    pass

@browse_bp.route('/api/media/browse-paths', methods=['GET'])
@admin_required
def browse_paths():
    """경로 탐색 (로컬 파일시스템 지원)"""
    path = request.args.get('path', '').strip()
    
    if not path:
        path = '.'
    
    try:
        # 로컬 파일시스템 탐색만 지원
        # TODO: rclone RC API 지원은 향후 추가 예정
        return _browse_local(path)
        
    except Exception as error:
        return failure_response(error, 500, 'browse_failed', 'api.browse_request.failed')


def _norm_abs(path_value):
    return os.path.normcase(os.path.realpath(os.path.abspath(path_value)))


def _get_allowed_roots():
    """관리자 탐색 허용 루트 목록을 반환합니다.

    - 환경변수 `BROWSE_ALLOWED_ROOTS` (os.pathsep 구분) 우선
    - 미설정 시: Windows는 존재하는 드라이브 루트, POSIX는 '/'
    """
    env_val = str(os.environ.get('BROWSE_ALLOWED_ROOTS', '')).strip()
    roots = []
    if env_val:
        for item in env_val.split(os.pathsep):
            item = item.strip()
            if item:
                roots.append(_norm_abs(os.path.expanduser(item)))
        if roots:
            return roots

    if os.name == 'nt':
        for drive_letter in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
            drive_path = f"{drive_letter}:\\"
            if not os.path.exists(drive_path):
                continue
            try:
                roots.append(_norm_abs(drive_path))
            except OSError:
                # rclone FUSE 마운트 등 일부 드라이브는 존재는 하지만 realpath()가
                # WinError 1005("볼륨에 인식된 파일 시스템이 없습니다")로 실패할 수 있다.
                # 이런 드라이브 하나 때문에 나머지 정상 드라이브 탐색까지 막히면 안 되므로 건너뛴다.
                continue
        return roots

    return [_norm_abs('/')]


def _is_under_allowed_roots(path_norm, allowed_roots):
    for root in allowed_roots:
        try:
            if os.path.commonpath([path_norm, root]) == root:
                return True
        except ValueError:
            continue
    return False


def _resolve_request_path(raw_path):
    text = str(raw_path or '').strip()
    if '\x00' in text:
        raise BrowseInputError('invalid_path')
    if len(text) > MAX_BROWSE_PATH_LENGTH:
        raise BrowseInputError('path_too_long')
    if not text:
        return ''
    if text == '.':
        return _norm_abs(os.getcwd())
    return _norm_abs(os.path.expanduser(text))


def _list_root_entries(allowed_roots):
    items = []
    for root in allowed_roots:
        if os.path.exists(root):
            label = root
            if os.name == 'nt' and len(root) >= 2 and root[1] == ':':
                label = root[0].upper()
            items.append({'name': label, 'path': root, 'isDir': True})
    items.sort(key=lambda x: x['name'].lower())
    return jsonify({'success': True, 'items': items, 'currentPath': ''})

def _browse_local(path):
    """로컬 파일시스템 탐색"""
    allowed_roots = _get_allowed_roots()
    try:
        resolved_path = _resolve_request_path(path)
    except BrowseInputError as error:
        code = str(error)
        return request_rejection(400, f'browse_{code}', f'api.browse_request.{code}', limit=MAX_BROWSE_PATH_LENGTH)

    if not resolved_path:
        return _list_root_entries(allowed_roots)

    if not _is_under_allowed_roots(resolved_path, allowed_roots):
        return request_rejection(403, 'browse_outside_roots', 'api.browse_request.outside_roots')

    if not os.path.exists(resolved_path):
        # 존재하지 않는 경로 요청 시 루트 선택 화면으로 복귀
        return _list_root_entries(allowed_roots)
    
    # 디렉토리 내용 읽기
    if not os.path.isdir(resolved_path):
        return request_rejection(400, 'browse_directory_required', 'api.browse_request.directory_required')
    
    dirs = []
    try:
        entries = os.listdir(resolved_path)
        for entry in entries:
            try:
                full_path = _norm_abs(os.path.join(resolved_path, entry))
                is_dir = os.path.isdir(full_path)
            except OSError:
                # 끊어진 정션/심볼릭 링크나 인식 불가 파일시스템으로 연결된 항목 하나가
                # realpath()에서 실패해도 나머지 항목 목록까지 통째로 날리지 않는다.
                continue
            if is_dir and _is_under_allowed_roots(full_path, allowed_roots):
                dirs.append({
                    'name': entry,
                    'path': full_path,
                    'isDir': True
                })
    except PermissionError:
        return request_rejection(403, 'browse_permission_denied', 'api.browse_request.permission_denied')
    
    # 상위 디렉토리 (..) 추가
    parent = _norm_abs(os.path.dirname(resolved_path))
    if parent != resolved_path and _is_under_allowed_roots(parent, allowed_roots):
        dirs.insert(0, {'name': '..', 'path': parent, 'isDir': True})
    
    # 정렬
    dirs.sort(key=lambda x: (x['name'] != '..', x['name'].lower()))
    
    return jsonify({'success': True, 'items': dirs, 'currentPath': resolved_path})
