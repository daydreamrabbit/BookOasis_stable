# -*- coding: utf-8 -*-
"""
video_routes.py – 영상 강좌 목록/커버/스트리밍/재생 진행도 API
"""
import os
import re
import shlex
import subprocess
import threading
from flask import Blueprint, request, Response, jsonify, session, url_for
from werkzeug.exceptions import RequestedRangeNotSatisfiable
from api.auth import login_required, admin_required
from api.helpers.media_detail import display_detail_book
from api.helpers.validation import parse_media_id
import database
from api.media_poster_access import current_media_poster
from utils.db_engine import is_postgresql_mode
from utils.drive_helper import path_for_display
from utils.http_errors import failure_details, failure_response, protect_reference, request_rejection
from utils.i18n import _t
from utils.request_reference import request_reference
from utils.safe_file_response import request_byte_range, stream_file_safely

from api.media_progress import (
    MediaProgress, ProgressInputError, private_progress, progress_percent, title_progress_percent,
)
from repositories.media_progress import get_part_position
from api.query_errors import query_failure

video_bp = Blueprint('video_api', __name__)


def _is_safari_or_ios(user_agent):
    """Safari(코덱과 무관하게 mkv 컨테이너 자체를 열 수 없음) 또는 iOS(App Store 정책상
    Chrome/Firefox 등도 전부 WebKit 기반이라 동일 제약)인지 판별한다.
    UA에 'Safari'가 포함된 브라우저가 많으므로(Chrome/Edge 등) 배타 토큰으로 반드시 걸러야 한다."""
    ua = (user_agent or '').lower()
    is_ios = any(token in ua for token in ('iphone', 'ipad', 'ipod'))
    is_desktop_safari = 'safari' in ua and not any(
        token in ua for token in ('chrome', 'chromium', 'crios', 'edg', 'opr', 'firefox', 'fxios')
    )
    return is_ios or is_desktop_safari

VIDEO_MIMETYPE_MAP = {
    'mkv': 'video/x-matroska',
    'mp4': 'video/mp4',
    'm4v': 'video/mp4',
    'mov': 'video/quicktime',
    'webm': 'video/webm',
    'avi': 'video/x-msvideo',
    'ts': 'video/mp2t',
}


HLS_MIMETYPE = 'application/vnd.apple.mpegurl'


def _send_video_range_response(file_path):
    ext = os.path.splitext(file_path)[1].lstrip('.').lower()
    mimetype = VIDEO_MIMETYPE_MAP.get(ext, 'video/mp4')
    try:
        response = stream_file_safely(file_path, mimetype, chunk_size=256 * 1024, range_header=request_byte_range())
    except RequestedRangeNotSatisfiable as error:
        response = request_rejection(416, 'video_range_invalid', 'api.err_pdf_range')
        response.headers['Content-Range'] = f'bytes */{error.length}'
        response.headers['Accept-Ranges'] = 'bytes'
    except FileNotFoundError:
        return request_rejection(404, 'video_file_not_found', 'api.err_file_not_found')
    except OSError as error:
        return failure_response(error, 503, 'video_file_unavailable', 'api.err_file_temporarily_unavailable')
    response.cache_control.no_store = True
    response.cache_control.no_transform = True
    return response


def _log_ffmpeg_stderr(proc, video_id, episode_id):
    """트랜스코딩 ffmpeg 프로세스의 stderr를 서버 로그로 흘려보낸다 (파라미터 오류 진단용)."""
    try:
        for line in iter(proc.stderr.readline, b''):
            if not line:
                break
            print(f"[Video-Transcode][vid={video_id} ep={episode_id}] {line.decode('utf-8', errors='replace').rstrip()}")
    except Exception:
        pass


DEFAULT_CPU_TRANSCODE_ARGS = '-c:v libx264 -preset veryfast -crf 23 -c:a aac -b:a 128k'
DEFAULT_VAAPI_TRANSCODE_ARGS = '-vf format=nv12,hwupload -c:v h264_vaapi -qp 24 -c:a aac -b:a 128k'

# 첫 트랜스코딩 또는 관리자 점검에서 실제 인코딩을 확인하고 장치별로 재사용한다.
_vaapi_availability_cache = {}


def _probe_vaapi_encode(device_path):
    return _run_cmd([
        'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-vaapi_device', device_path,
        '-f', 'lavfi', '-i', 'color=c=black:s=128x128:r=1', '-vf', 'format=nv12,hwupload',
        '-frames:v', '1', '-c:v', 'h264_vaapi', '-f', 'null', '-',
    ])


def _detect_vaapi_available(device_path):
    if device_path in _vaapi_availability_cache:
        return _vaapi_availability_cache[device_path]

    available = False
    if os.path.exists(device_path):
        rc, _ = _probe_vaapi_encode(device_path)
        available = rc == 0

    _vaapi_availability_cache[device_path] = available
    return available


def _video_transcode_options():
    from services.settings_service import SettingsService

    device_path = SettingsService.get('FFMPEG_VAAPI_DEVICE', '/dev/dri/renderD128') or '/dev/dri/renderD128'
    use_vaapi = _detect_vaapi_available(device_path)
    default_args = DEFAULT_VAAPI_TRANSCODE_ARGS if use_vaapi else DEFAULT_CPU_TRANSCODE_ARGS
    setting_key = 'FFMPEG_VAAPI_ARGS' if use_vaapi else 'FFMPEG_TRANSCODE_ARGS'
    args_str = SettingsService.get(setting_key, '') or default_args
    return use_vaapi, device_path, shlex.split(args_str)


def _stream_transcoded_video(file_path, video_id=None, episode_id=None):
    """
    브라우저가 원본을 직접 재생할 수 없는 경우(needs_transcode=1)의 폴백 경로.
    정책: 1) 브라우저 직접 재생 우선(이 함수 호출 이전 단계에서 이미 걸러짐)
          2) 안 되면 ffmpeg로 트랜스코딩
          3) ffmpeg는 CPU(libx264) 기본, VAAPI 하드웨어 가속이 감지되면 그것을 사용
    각 모드의 기본 인코딩 옵션은 설정 화면(FFMPEG_TRANSCODE_ARGS/FFMPEG_VAAPI_ARGS)에서
    재정의할 수 있다. 원본 그대로의 Range 서빙과 달리 HTTP Range를 지원하지 않으므로
    (항상 처음부터 파이프 출력), 브라우저에서 임의 위치 탐색(seek) 시 처음부터 다시
    트랜스코딩되어 원본 직접 스트리밍보다 반응이 느릴 수 있다.
    """
    try:
        use_vaapi, device_path, extra_args = _video_transcode_options()
    except ValueError as error:
        return failure_response(error, 500, 'video_transcode_options_invalid', 'api.err_internal')

    pre_input_args = ['-vaapi_device', device_path] if use_vaapi else []

    cmd = (
        ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'warning']
        + pre_input_args
        + ['-i', file_path]
        + extra_args
        + ['-movflags', 'frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', 'pipe:1']
    )

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as error:
        return failure_response(error, 500, 'video_transcode_start_failed', 'api.err_internal')

    print(f"[Video-Transcode][vid={video_id} ep={episode_id}] mode={'vaapi' if use_vaapi else 'fallback'} cmd={' '.join(cmd)}")
    threading.Thread(target=_log_ffmpeg_stderr, args=(proc, video_id, episode_id), daemon=True).start()

    import selectors

    # 원본이 rclone 등 원격 마운트(VFS)에 있는 경우, ffmpeg가 파일을 처음 열고
    # 첫 데이터를 내보내기까지(콜드 캐시 -> 원격에서 최초 청크 fetch) 수십 초가 걸릴 수
    # 있다. 반면 스트리밍이 일단 시작된 뒤에 데이터가 끊기는 것은 실제 stall일 가능성이
    # 높으므로, "첫 청크"와 "그 이후"의 허용 무응답 시간을 분리한다.
    FIRST_CHUNK_TIMEOUT_SEC = 60   # 원격 마운트 콜드 캐시 최초 오픈/버퍼링 허용 시간
    STALL_TIMEOUT_SEC = 15         # 스트리밍 시작 후 청크 간 최대 허용 무응답 시간

    def generate():
        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ)
        got_first_chunk = False
        try:
            while True:
                timeout = STALL_TIMEOUT_SEC if got_first_chunk else FIRST_CHUNK_TIMEOUT_SEC
                events = sel.select(timeout=timeout)
                if not events:
                    stage = 'STREAM-STALL' if got_first_chunk else 'FIRST-CHUNK-TIMEOUT'
                    print(f"[Video-Transcode][vid={video_id} ep={episode_id}] {stage} 감지 ({timeout}s 무응답) - 프로세스 강제 종료")
                    break
                # read1()을 사용해야 한다: 일반 read(n)은 BufferedReader가 n바이트를
                # 채울 때까지 내부적으로 raw read를 반복 호출하므로, select()가 이미
                # "읽을 수 있음"을 알려준 뒤에도 프로세스가 소량만 쓰고 멈추면 여기서
                # 다시 무기한 블로킹된다 (select 기반 타임아웃이 무력화됨, 실측 확인됨).
                # read1()은 내부 raw read를 최대 1회만 호출해 즉시 반환한다.
                chunk = proc.stdout.read1(1024 * 256)
                if not chunk:
                    break
                got_first_chunk = True
                yield chunk
        finally:
            sel.close()
            try:
                proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=3)
                    except Exception:
                        pass
            else:
                try:
                    proc.wait(timeout=1)
                except Exception:
                    pass

    rv = Response(generate(), 200, mimetype='video/mp4', content_type='video/mp4', direct_passthrough=True)
    rv.headers.add('Cache-Control', 'no-store')
    rv.headers.add('X-Video-Transcoded', '1')
    return rv


_COVER_ROW_UNSET = object()


def _has_video_library_access(vid, row=_COVER_ROW_UNSET):
    user_id = session.get('user_id')
    if not user_id:
        return False

    from repositories.video_repository import VideoRepository
    from repositories.category_repository import CategoryRepository
    row = VideoRepository.get_video_by_id(vid) if row is _COVER_ROW_UNSET else row
    if not row or not row.get('library_id'):
        return False
    return CategoryRepository.check_user_category_access('video', user_id, row['library_id'])


def _video_episode_or_rejection(vid, eid):
    if is_postgresql_mode():
        from api.catalog.playable_media import playback_rejection
        from repositories.catalog.playable_media_repository import get_local_part, get_title

        user_id = session['user_id']
        try:
            if parse_media_id(vid) is None or not get_title(user_id, 'video', item_id=vid):
                return None, playback_rejection('video')
            row = get_local_part(user_id, 'video', vid, eid) if parse_media_id(eid) is not None else None
        except Exception as error:
            return None, query_failure(error)
        if not row:
            return None, request_rejection(404, 'video_episode_not_found', 'api.err_file_not_found')
        return row, None
    from repositories.video_repository import VideoRepository

    try:
        if parse_media_id(vid) is None or not _has_video_library_access(vid):
            return None, request_rejection(403, 'video_access_forbidden', 'header.library_access_denied_video')
        row = VideoRepository.get_episode_by_id_and_video_id(eid, vid) if parse_media_id(eid) is not None else None
    except Exception as error:
        return None, query_failure(error)
    if not row:
        return None, request_rejection(404, 'video_episode_not_found', 'api.err_file_not_found')
    return row, None


def _display_video_metadata(row):
    metadata = dict(row)
    folder = metadata.pop('folder_path', None)
    if folder and not metadata.get('folder_name'):
        metadata['folder_name'] = path_for_display(str(folder)).replace(chr(92), '/').rstrip('/').rsplit('/', 1)[-1]
    if metadata.get('poster'):
        metadata['poster'] = url_for('.get_video_cover', vid=row['id'])
    metadata.pop('backdrop', None)
    return metadata


def _display_video_episode(row, video_id):
    episode = display_detail_book(row)
    # Keep the subtitle field consumable as a URL and expose a separate display flag.
    if episode.get('subtitle_path'):
        episode['subtitle_path'] = url_for('.get_video_episode_subtitle', vid=video_id, eid=row['id'])
    episode['has_subtitle'] = bool(episode.get('subtitle_path'))
    return episode


@video_bp.after_request
def _private_video_catalog(response):
    if (request.endpoint or '').rsplit('.', 1)[-1] in ('list_videos_api', 'get_video_detail_api'):
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.vary.add('Cookie')
    return response


@video_bp.route('/api/media/videos', methods=['GET'])
@login_required
def list_videos_api():
    """특정 라이브러리에 속한 강좌 카드 목록 조회"""
    raw_library_id = request.args.get('library_id')
    if not raw_library_id:
        return request_rejection(400, 'video_library_required', 'api.err_library_id_required')
    library_id = parse_media_id(raw_library_id)
    if library_id is None:
        return request_rejection(400, 'video_library_invalid', 'api.err_library_id_invalid')

    if is_postgresql_mode():
        from api.catalog.playable_media import playback_rejection, series_metadata
        from repositories.catalog.playable_media_repository import allows_library, list_titles

        user_id = session['user_id']
        try:
            if not allows_library(user_id, 'video', library_id):
                return playback_rejection('video')
            rows, _ = list_titles(user_id, 'video', library_id, limit=None)
            return jsonify(success=True, videos=[series_metadata(row) for row in rows])
        except Exception as error:
            return query_failure(error)

    from repositories.category_repository import CategoryRepository
    from repositories.video_repository import VideoRepository

    try:
        if not CategoryRepository.check_user_category_access('video', session.get('user_id'), library_id):
            return request_rejection(403, 'video_access_forbidden', 'header.library_access_denied_video')
        rows = VideoRepository.list_videos_by_library(library_id)
        return jsonify(success=True, videos=[_display_video_metadata(row) for row in rows])
    except Exception as error:
        return query_failure(error)


@video_bp.route('/api/media/videos/<int:vid>', methods=['GET'])
@login_required
def get_video_detail_api(vid):
    """강좌 상세(메타 + 에피소드 목록) 조회"""
    if is_postgresql_mode():
        from api.catalog.playable_media import playback_rejection, series_metadata, series_parts
        from repositories.catalog.playable_media_repository import get_parts, get_title

        user_id = session['user_id']
        try:
            row = get_title(user_id, 'video', item_id=vid) if parse_media_id(vid) is not None else None
            if row is None:
                return playback_rejection('video')
            return jsonify(success=True, meta=series_metadata(row),
                           episodes=series_parts(row, get_parts(user_id, 'video', vid)))
        except Exception as error:
            return query_failure(error)

    from repositories.video_repository import VideoRepository

    try:
        row = VideoRepository.get_video_by_id(vid) if parse_media_id(vid) is not None else None
        # The same response covers a missing or inaccessible course.
        if not _has_video_library_access(vid, row=row):
            return request_rejection(403, 'video_access_forbidden', 'header.library_access_denied_video')
        episodes = VideoRepository.get_video_episodes(vid)
        return jsonify(success=True, meta=_display_video_metadata(row),
                       episodes=[_display_video_episode(episode, vid) for episode in episodes])
    except Exception as error:
        return query_failure(error)


@video_bp.route('/api/media/videos/<int:vid>/cover', methods=['GET'])
def get_video_cover(vid):
    """강좌 대표 포스터 이미지 서빙"""
    if is_postgresql_mode():
        from api.catalog.playable_media import cover_response

        try:
            return cover_response('video', vid)
        except Exception as error:
            return query_failure(error)
    row = current_media_poster('video', vid)
    if not row:
        return jsonify({'success': False, 'error': '영상 강좌 접근 권한이 없습니다.'}), 403

    if row and row.get('poster'):
        from utils.cover_helper import get_or_cache_remote_poster_webp
        cache_path = get_or_cache_remote_poster_webp(row['poster'], 'video', library_id=row.get('library_id'))
        if cache_path:
            from api.stream import send_cached_cover_file
            return send_cached_cover_file(cache_path)

    # Fallback SVG 생성
    title = row.get('title') if row else 'Video'
    from api.stream import _build_fallback_svg, _hash_string
    res = Response(mimetype='image/svg+xml')
    # Revalidate through the permission check on every reuse; never share
    # authenticated covers between users through a proxy cache.
    res.headers['Cache-Control'] = 'private, no-cache'
    res.set_etag(str(_hash_string(f"{title}|video|{vid}")))
    res.make_conditional(request)
    if res.status_code != 304:
        res.set_data(_build_fallback_svg(title, file_format='video', seed=str(vid)))
    return res


@video_bp.route('/api/media/videos/<int:vid>/episodes/<int:eid>/stream', methods=['GET'])
@login_required
def stream_video_episode(vid, eid):
    """강좌 특정 에피소드 영상 스트리밍"""
    row, rejection = _video_episode_or_rejection(vid, eid)
    if rejection is not None:
        return rejection
    if not row.get('file_path'):
        return request_rejection(404, 'video_file_not_found', 'api.err_file_not_found')
    if is_postgresql_mode() and os.path.splitext(row['file_path'])[1].lower()[1:] not in VIDEO_MIMETYPE_MAP:
        return request_rejection(404, 'video_file_not_found', 'api.err_file_not_found')

    # Lazy 백필이 아직 처리 전(duration<=0)이라 needs_transcode가 미확정인 경우, "일단 원본
    # 그대로 내보내고 본다"고 낙관하면 EAC3/AC3 등 브라우저 비호환 오디오 파일이 무음으로
    # 재생되는 사고가 난다. 그래서 첫 재생 요청 시점에 즉석(JIT)으로 코덱만 빠르게 확인해서
    # needs_transcode를 확정하고 DB에도 반영한다(이후 요청/Lazy 백필은 이 값을 그대로 재사용).
    if not row.get('needs_transcode') and float(row.get('duration') or 0) <= 0:
        from repositories.video_repository import VideoRepository
        from services.video_scanner import _probe_video_info, is_browser_compatible
        duration, width, height, vcodec, acodec, format_name = _probe_video_info(row['file_path'])
        if duration > 0:
            computed_needs_transcode = 0 if is_browser_compatible(row['file_path'], vcodec, acodec, format_name) else 1
            if request.method == 'GET' and not is_postgresql_mode():
                try:
                    VideoRepository.update_episode_probe_result(eid, vid, duration, width, height, computed_needs_transcode)
                except Exception as e:
                    print(f"[Video-Stream] JIT 코덱 분석 결과 저장 실패 (vid={vid} ep={eid}): {e}")
            row['needs_transcode'] = computed_needs_transcode

    # needs_transcode는 DB에 전역 1개 값으로 저장되어(요청자 브라우저와 무관), mkv 컨테이너가
    # Chrome/Edge 기준으로 "호환"이라 needs_transcode=0으로 확정된 뒤에도 Safari/iOS는 코덱과
    # 무관하게 mkv 컨테이너 자체를 열지 못해 재생이 아예 실패한다(화면 잠금과 무관, 첫 재생부터
    # 실패). 저장된 값과 무관하게 Safari/iOS + mkv 조합에서만 요청 단위로 강제 트랜스코딩한다.
    file_ext = os.path.splitext(row['file_path'])[1].lstrip('.').lower()
    ua = request.headers.get('User-Agent')
    force_transcode_for_safari_mkv = file_ext == 'mkv' and _is_safari_or_ios(ua)
    needs_any_transcode = bool(row.get('needs_transcode')) or force_transcode_for_safari_mkv
    is_safari_ios = _is_safari_or_ios(ua)
    print(f"[Video-Stream] vid={vid} ep={eid} ext={file_ext} needs_transcode={row.get('needs_transcode')} "
          f"force_safari_mkv={force_transcode_for_safari_mkv} is_safari_ios={is_safari_ios} ua={ua}")

    if not needs_any_transcode:
        return _send_video_range_response(row['file_path'])

    if request.method == 'HEAD':
        response = Response(mimetype=HLS_MIMETYPE if is_safari_ios else 'video/mp4')
        response.automatically_set_content_length = False
        response.cache_control.no_store = True
        if not is_safari_ios:
            response.headers['X-Video-Transcoded'] = '1'
        return response

    # iOS Safari의 기본 <video> 재생 엔진은 우리 기존 트랜스코딩 방식(Content-Length 없는
    # 청크 스트림 + fragmented MP4를 pipe:1로 직결)을 사실상 지원하지 않는다(MediaError
    # code 4, MEDIA_ERR_SRC_NOT_SUPPORTED - 실사용자 리포트로 확인). mkv 컨테이너 문제와
    # 별개로, "트랜스코딩이 필요한 모든 경우"에 Safari/iOS는 HLS(m3u8) 경로로 보낸다 -
    # Safari는 HLS를 <video src="....m3u8">만으로 네이티브 지원한다. Chrome/Edge/Android는
    # 기존 pipe 트랜스코딩 경로를 그대로 사용(이미 커뮤니티에서 정상 동작 확인됨).
    if is_safari_ios:
        return _stream_hls_for_safari(row['file_path'], vid, eid)

    return _stream_transcoded_video(row['file_path'], vid, eid)


def _stream_hls_for_safari(file_path, vid, eid):
    """Safari/iOS 전용: 온디맨드 HLS(m3u8) 생성을 보장하고 플레이리스트를 반환한다."""
    from services import video_hls_service as hls

    try:
        use_vaapi, device_path, extra_args = _video_transcode_options()
    except ValueError as error:
        return failure_response(error, 500, 'video_transcode_options_invalid', 'api.err_internal')

    try:
        hls.ensure_hls_generation(eid, file_path, use_vaapi, device_path, extra_args)
    except OSError as error:
        return failure_response(error, 500, 'video_transcode_start_failed', 'api.err_internal')
    manifest = hls.wait_for_playlist(eid)
    if manifest is None:
        response = request_rejection(503, 'video_hls_pending', 'api.err_file_temporarily_unavailable')
        response.headers['Retry-After'] = '1'
        return response

    segment_base_url = f"/api/media/videos/{vid}/episodes/{eid}/hls-segment/"
    rewritten = hls.rewrite_playlist_segment_urls(manifest, segment_base_url)

    rv = Response(rewritten, mimetype=HLS_MIMETYPE)
    rv.headers.add('Cache-Control', 'no-store')
    return rv


@video_bp.route('/api/media/videos/<int:vid>/episodes/<int:eid>/hls-segment/<segment_name>', methods=['GET'])
@login_required
def stream_video_hls_segment(vid, eid, segment_name):
    """Safari/iOS HLS 재생용 개별 .ts 세그먼트 서빙."""
    _, rejection = _video_episode_or_rejection(vid, eid)
    if rejection is not None:
        return rejection

    from services import video_hls_service as hls
    path = hls.get_segment_path(eid, segment_name)
    if not path:
        return request_rejection(404, 'video_segment_not_found', 'api.err_file_not_found')

    from flask import send_file
    rv = send_file(path, mimetype='video/mp2t', conditional=True)
    rv.headers['Cache-Control'] = 'no-store'
    return rv


@video_bp.route('/api/media/videos/<int:vid>/episodes/<int:eid>/subtitle', methods=['GET'])
@login_required
def get_video_episode_subtitle(vid, eid):
    """에피소드 자막 사이드카(SMI/SRT/VTT)를 WebVTT로 변환해 서빙한다."""
    row, rejection = _video_episode_or_rejection(vid, eid)
    if rejection is not None:
        return rejection
    if not row.get('subtitle_path'):
        return request_rejection(404, 'video_subtitle_not_found', 'api.err_file_not_found')

    from services.subtitle_converter import convert_subtitle_to_vtt
    vtt_text = convert_subtitle_to_vtt(row['subtitle_path'])
    if vtt_text is None:
        return request_rejection(500, 'video_subtitle_conversion_failed', 'api.err_internal')

    response = Response(vtt_text, mimetype='text/vtt', content_type='text/vtt; charset=utf-8')
    if is_postgresql_mode():
        from api.catalog.playable_media import private

        return private(response)
    return response


@video_bp.route('/api/media/videos/<int:vid>/progress', methods=['GET', 'POST'])
@private_progress
@login_required
def video_progress_api(vid):
    if is_postgresql_mode():
        from api.catalog.playable_media import playback_progress

        return playback_progress('video', vid)
    from repositories.video_repository import VideoRepository
    from repositories.book_transfer_map import BookGone

    try:
        title = VideoRepository.get_video_by_id(vid)
        if not _has_video_library_access(vid, title):
            return request_rejection(403, 'media_progress_forbidden', 'api.media_progress.forbidden')
        user_id = session['user_id']
        if request.method != 'POST':
            progress = VideoRepository.get_video_progress(vid, user_id)
            return jsonify(success=True, progress=progress)

        update = MediaProgress.read('current_episode_id')
        part = None
        if update.part_id is not None:
            part = get_part_position('video', vid, update.part_id)
            if not part:
                raise ProgressInputError('foreign_part')

        total_pct = 100.0
        if not update.is_completed:
            total_pct = title_progress_percent(update.current_time, title.get('total_duration'), part)

        part_pct = progress_percent(update.current_time, part['duration'] if part else None)
        if update.is_completed and update.part_id is not None:
            part_pct = 100.0
        part_completed = int(part_pct >= 95.0)
        episode_progress = [(update.part_id, update.current_time, part_pct, part_completed)] if update.part_id else []
        VideoRepository.save_video_progress(
            vid, user_id, update.part_id, update.current_time, total_pct, update.playback_rate,
            update.is_completed, episode_progress=episode_progress,
        )
        return jsonify(success=True, episode_id=update.part_id, episode_progress_pct=part_pct,
                       episode_is_completed=part_completed)
    except BookGone:
        return request_rejection(404, 'media_progress_item_not_found', 'api.media_progress.item_not_found')
    except ProgressInputError as error:
        reason = str(error)
        return request_rejection(400, f'media_progress_{reason}', f'api.media_progress.{reason}')
    except Exception as error:
        return query_failure(error)



def _count_active_ffmpeg_processes():
    """/proc를 스캔해 현재 컨테이너 안에서 실행 중인 ffmpeg 프로세스 수를 센다(procps 같은
    별도 패키지 설치 없이 확인 가능). VAAPI 점검이 간헐적으로 8초 타임아웃 나는 현상이
    커뮤니티에서 보고됐는데, 점검 자체가 쓰는 명령(-hwaccels 등)은 GPU/디바이스를 전혀
    건드리지 않는 가벼운 조회라 디바이스 경합으로는 설명이 안 되고, 실제로는 다른 영상이
    이미 CPU 트랜스코딩 중이어서 저사양 환경의 CPU 스케줄링 경합으로 이 점검용 ffmpeg조차
    8초 안에 못 끝나는 것으로 추정된다. 원인 파악을 위해 점검 결과에 이 수치를 노출한다."""
    count = 0
    try:
        for pid in os.listdir('/proc'):
            if not pid.isdigit():
                continue
            try:
                with open(f'/proc/{pid}/comm', 'r') as f:
                    if f.read().strip() == 'ffmpeg':
                        count += 1
            except (OSError, PermissionError):
                continue
    except OSError:
        return None
    return count


def _run_cmd(cmd, timeout=8):
    """Return (exit_code, output) or (None, exception) when the probe cannot complete."""
    try:
        completed = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=timeout, check=False
        )
        return completed.returncode, completed.stdout or ''
    except Exception as error:
        return None, error


def _vaapi_probe_failure(probe, error):
    if isinstance(error, FileNotFoundError):
        key = 'settings.vaapi_vainfo_missing' if probe == 'vainfo' else 'settings.vaapi_probe_missing'
        message = _t(key)
    elif isinstance(error, subprocess.TimeoutExpired):
        message = _t('settings.vaapi_probe_timeout', seconds=error.timeout)
    else:
        message = failure_details(error, 'vaapi_probe_failed', 'settings.vaapi_probe_execution_failed')['error']
    return f'[{probe}] {message}'


def _vaapi_probe_detail(probe, returncode, output, outcome):
    if returncode is None:
        return _vaapi_probe_failure(probe, output)
    if returncode != 0:
        outcome = _t('settings.vaapi_probe_exit', code=returncode)
    return f'[{probe}] {outcome}'


@video_bp.route('/api/media/videos/check-vaapi', methods=['GET'])
@admin_required
def check_vaapi_support():
    """Check FFmpeg and the selected DRM device and refresh streaming availability."""
    device_path = request.args.get('device', '/dev/dri/renderD128')
    # Require one device name under /dev/dri before touching the filesystem.
    device_name = device_path.rsplit('/', 1)[-1]
    if not re.fullmatch(r'/dev/dri/[A-Za-z0-9_.-]+', device_path) or device_name in ('.', '..'):
        response = jsonify(success=False, error=_t('settings.vaapi_invalid_device'))
        response.status_code = 400
        return protect_reference(response, request_reference())

    result = {
        'ffmpeg_found': False,
        'hwaccels_supported': False,
        'encoder_available': False,
        'encode_probe_ok': False,
        'buildconf_enabled': False,
        'device_path': device_path,
        'device_exists': os.path.exists(device_path),
        'vainfo_found': False,
        'vainfo_output': None,
        'active_ffmpeg_count': None,
        'overall': 'unavailable',
        'detail': [],
    }

    detail = result['detail']
    active_ffmpeg_count = _count_active_ffmpeg_processes()
    result['active_ffmpeg_count'] = active_ffmpeg_count
    if active_ffmpeg_count is not None:
        key = 'settings.vaapi_active_busy' if active_ffmpeg_count > 0 else 'settings.vaapi_active_idle'
        detail.append(_t(key, count=active_ffmpeg_count))

    rc, out = _run_cmd(['ffmpeg', '-hide_banner', '-hwaccels'])
    result['ffmpeg_found'] = rc is not None
    result['hwaccels_supported'] = rc == 0 and 'vaapi' in out.lower()
    key = 'settings.vaapi_detected' if result['hwaccels_supported'] else 'settings.vaapi_not_detected'
    detail.append(_vaapi_probe_detail('ffmpeg -hwaccels', rc, out, _t(key)))

    if result['ffmpeg_found']:
        rc, out = _run_cmd(['ffmpeg', '-hide_banner', '-h', 'encoder=h264_vaapi'])
        result['encoder_available'] = rc == 0 and 'Unknown encoder' not in out and 'h264_vaapi' in out
        key = 'settings.vaapi_encoder_available' if result['encoder_available'] else 'settings.vaapi_encoder_unavailable'
        detail.append(_vaapi_probe_detail('encoder=h264_vaapi', rc, out, _t(key)))

        rc, out = _run_cmd(['ffmpeg', '-hide_banner', '-buildconf'])
        result['buildconf_enabled'] = rc == 0 and '--enable-vaapi' in out
        key = 'settings.vaapi_buildconf_enabled' if result['buildconf_enabled'] else 'settings.vaapi_buildconf_unknown'
        detail.append(_vaapi_probe_detail('ffmpeg -buildconf', rc, out, _t(key)))

    key = 'settings.vaapi_device_present' if result['device_exists'] else 'settings.vaapi_device_missing'
    detail.append(_t(key, device=device_path))

    if result['device_exists'] and result['encoder_available'] and result['hwaccels_supported']:
        rc, out = _probe_vaapi_encode(device_path)
        result['encode_probe_ok'] = rc == 0
        key = 'settings.vaapi_encode_probe_ok' if result['encode_probe_ok'] else 'settings.vaapi_encode_probe_failed'
        detail.append(_vaapi_probe_detail('ffmpeg h264_vaapi', rc, out, _t(key)))

    vainfo_rc, vainfo_out = _run_cmd(['vainfo', '--display', 'drm', '--device', device_path])
    if vainfo_rc is None:
        detail.append(_vaapi_probe_failure('vainfo', vainfo_out))
    else:
        result['vainfo_found'] = True
        result['vainfo_output'] = vainfo_out.strip()[:2000]
        key = 'settings.vaapi_vainfo_ok' if vainfo_rc == 0 else 'settings.vaapi_probe_exit'
        detail.append(f"[vainfo] {_t(key, code=vainfo_rc)}")

    if not result['ffmpeg_found']:
        result['overall'] = 'error'
    elif result['encode_probe_ok']:
        result['overall'] = 'ok' if vainfo_rc == 0 else 'partial'
    else:
        result['overall'] = 'unavailable'

    _vaapi_availability_cache[device_path] = result['encode_probe_ok']

    return protect_reference(jsonify(success=True, **result), request_reference())
