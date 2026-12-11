# -*- coding: utf-8 -*-
"""
audiobook_routes.py – 오디오북 전용 MP3 오디오 스트리밍 및 재생 진행도 API
"""
import os
import re
import sqlite3
import subprocess
import shutil
import json
from flask import Blueprint, request, Response, jsonify, session
from werkzeug.exceptions import RequestedRangeNotSatisfiable
from utils.db_engine import is_postgresql_mode
from api.auth import login_required, check_adult_permission
from api.helpers.validation import parse_media_id
import database
from api.media_poster_access import current_media_poster

from api.media_progress import (
    MediaProgress, ProgressInputError, private_progress, progress_percent, title_progress_percent,
)
from repositories.media_progress import get_part_position
from api.query_errors import query_failure
from utils.http_errors import failure_response, protect_reference, request_rejection
from utils.request_reference import request_reference
from utils.safe_file_response import byte_range_offsets, request_byte_range, stream_file_safely

audiobook_bp = Blueprint('audiobook_api', __name__)

AUDIO_MIMETYPE_MAP = {
    'mp3': 'audio/mpeg',
    'm4a': 'audio/mp4',
    'm4b': 'audio/mp4',
    'flac': 'audio/flac',
    'aac': 'audio/aac',
    'ogg': 'audio/ogg',
    'wav': 'audio/wav',
    'opus': 'audio/opus',
}

UNSUPPORTED_BROWSER_AUDIO_EXTS = {'wma', 'ape', 'dts', 'ac3', 'ra', 'ram', 'au', 'voc', 'wv'}

# 브라우저가 네이티브로 재생 가능한 오디오 코덱. 확장자만 보고 판단하면 강좌/변환 도구가
# 실제로는 다른 코덱(wma, alac 등)을 .mp3/.m4a 확장자로 잘못 저장한 파일을 "호환"으로
# 오판해 NotSupportedError가 난다 (video의 컨테이너 오판 버그와 동일한 원인).
BROWSER_COMPATIBLE_AUDIO_CODECS = {
    'mp3', 'aac', 'vorbis', 'opus', 'flac', 'pcm_s16le', 'pcm_u8', 'pcm_s24le'
}

# 확장자가 주장하는 컨테이너와 ffprobe가 실측한 실제 컨테이너(format_name)가 일치하는지
# 검증하기 위한 힌트. video_scanner.py::CONTAINER_FORMAT_NAME_HINTS와 동일한 목적/패턴 —
# 실사용 사례(2026-08-22)로 확인: 오디오북 강좌 다운로드 도구가 실제로는 MPEG-TS 스트림인
# 파일을 확장자만 `.mp3`로 잘못 저장했다(ffprobe format_name='mpegts', 코덱 자체는 정상
# mp3). 코덱만 보는 판정으로는 "호환"으로 오판해 HTML5 <audio> 네이티브 재생이
# NotSupportedError로 실패했다 — 비디오 쪽과 원인이 같으므로 판정 로직도 같은 패턴으로
# 맞춰서, 나중에 두 스트리밍 경로를 함께 디버깅할 때 헷갈리지 않게 한다.
AUDIO_CONTAINER_FORMAT_NAME_HINTS = {
    'mp3': ('mp3',),
    'm4a': ('mp4', 'm4a'),
    'm4b': ('mp4', 'm4a'),
    'flac': ('flac',),
    'aac': ('aac', 'loas', 'adts'),
    'ogg': ('ogg',),
    'wav': ('wav',),
    'opus': ('ogg',),
}

# 실제 코덱 probe 결과 캐시 (경로+mtime+size로 키 구성, 서버 프로세스 생존 중에만 유효).
# 원격(rclone/GDrive) 마운트에서 매 Range 요청마다 ffprobe를 재실행하면 지연이 커지므로
# 파일이 바뀌지 않는 한 최초 1회만 probe한다.
_AUDIO_PROBE_CACHE = {}


def _probe_audio_info(file_path):
    """ffprobe로 오디오 스트림의 실제 codec_name, 실제 컨테이너 포맷명(format_name),
    duration(초)을 한 번에 조회. (codec_name, format_name, duration) 튜플 반환,
    실패 시 ('', '', 0.0). video_scanner.py::_probe_video_info와 동일한 JSON 단일 호출
    패턴.

    duration은 트랜스코딩 스트림에서 Range(시킹) 요청을 처리할 때, 요청된 byte offset을
    ffmpeg -ss 초 단위 오프셋으로 환산하기 위해 필요하다."""
    try:
        stat = os.stat(file_path)
    except OSError:
        return '', '', 0.0

    cache_key = file_path
    cached = _AUDIO_PROBE_CACHE.get(cache_key)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2], cached[3], cached[4]

    codec_name = ''
    format_name = ''
    duration = 0.0
    ffprobe_path = shutil.which('ffprobe')
    if ffprobe_path:
        try:
            cmd = [
                ffprobe_path,
                '-v', 'error',
                '-select_streams', 'a:0',
                '-show_entries', 'stream=codec_name',
                '-show_entries', 'format=duration,format_name',
                '-of', 'json',
                file_path,
            ]
            completed = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
                check=False,
            )
            if completed.returncode == 0:
                data = json.loads(completed.stdout or '{}')
                fmt = data.get('format') or {}
                format_name = str(fmt.get('format_name') or '').lower()
                try:
                    duration = float(fmt.get('duration') or 0.0)
                except (TypeError, ValueError):
                    duration = 0.0
                streams = data.get('streams') or []
                if streams:
                    codec_name = str(streams[0].get('codec_name') or '').lower()
        except Exception as err:
            print(f"[Audio-Probe] ffprobe error for {file_path}: {err}")

    _AUDIO_PROBE_CACHE[cache_key] = (stat.st_mtime_ns, stat.st_size, codec_name, format_name, duration)
    return codec_name, format_name, duration

# 트랜스코딩 출력의 고정 비트레이트 (아래 -ab 값과 반드시 일치시켜야 seek 시 byte->시간
# 환산이 정확함). 192kbps = 192000 bit/s / 8 = 24000 byte/s.
TRANSCODE_BYTES_PER_SEC = 192000 // 8


def _stream_transcoded_audio(file_path, start_time=0.0):
    """FFmpeg를 이용하여 브라우저 미지원/손상 오디오 포맷을 audio/mpeg (MP3) 스트림으로
    온더플라이 변환 서빙. start_time(초)이 주어지면 그 지점부터 트랜스코딩해 Range(시킹)
    요청을 지원한다."""
    ffmpeg_path = shutil.which('ffmpeg')
    if not ffmpeg_path:
        return None

    cmd = [ffmpeg_path]
    if start_time > 0:
        # -i 앞에 두어 입력 단에서 빠르게 탐색(fast seek)한다.
        cmd += ['-ss', f'{start_time:.3f}']
    cmd += [
        '-i', file_path,
        '-vn',
        '-f', 'mp3',
        '-acodec', 'libmp3lame',
        '-ab', '192k',
        '-ar', '44100',
        'pipe:1'
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except Exception as err:
        print(f"[Audio-Transcode] FFmpeg spawn error: {err}")
        return None

    def generate():
        try:
            while True:
                chunk = proc.stdout.read(1024 * 64)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                proc.terminate()
            except Exception:
                pass

    rv = Response(
        generate(),
        206 if start_time > 0 else 200,
        mimetype='audio/mpeg',
        content_type='audio/mpeg',
        direct_passthrough=True
    )
    rv.headers.add('Cache-Control', 'no-cache, no-transform')
    rv.headers.add('Accept-Ranges', 'bytes')
    return rv


# FLAC 메타데이터 블록 중 재생에 필요한 것: STREAMINFO(0), SEEKTABLE(3)
_FLAC_KEEP_BLOCK_TYPES = (0, 3)
_FLAC_HEADER_SCAN_LIMIT = 16 * 1024 * 1024  # 이보다 큰 메타데이터 영역은 비정상으로 보고 원본 그대로 보낸다
_FLAC_LAYOUT_CACHE = {}


def _flac_clean_layout(file_path):
    """FLAC을 '재생용 최소 헤더 + 원본 오디오 프레임'으로 보낼 때의 (헤더 bytes, 프레임 시작 오프셋).

    태그(VORBIS_COMMENT)/앨범 아트(PICTURE)/PADDING 같은 블록을 빼고 STREAMINFO·SEEKTABLE만 남긴다.
    실제 사례: 멜론 차트 FLAC의 PICTURE 블록이 깨져 있어(ffprobe: 'Could not read mimetype from an
    attached picture') Chrome이 DEMUXER_ERROR_COULD_NOT_OPEN으로 파일 자체를 열지 못했다. 브라우저는
    태그/아트가 필요 없고(DB에 이미 있음) 오디오 프레임은 그대로라 재생·탐색에 영향이 없다.
    파싱할 수 없으면 None(호출부가 원본을 그대로 보낸다)."""
    try:
        stat = os.stat(file_path)
    except OSError:
        return None
    cached = _FLAC_LAYOUT_CACHE.get(file_path)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]

    layout = None
    try:
        with open(file_path, 'rb') as f:
            if f.read(4) == b'fLaC':
                kept = []
                while f.tell() < _FLAC_HEADER_SCAN_LIMIT:
                    head = f.read(4)
                    if len(head) < 4:
                        kept = []
                        break
                    is_last = bool(head[0] & 0x80)
                    block_type = head[0] & 0x7F
                    block_len = int.from_bytes(head[1:4], 'big')
                    if block_type in _FLAC_KEEP_BLOCK_TYPES:
                        body = f.read(block_len)
                        if len(body) < block_len:
                            kept = []
                            break
                        kept.append((block_type, body))
                    else:
                        f.seek(block_len, 1)
                    if is_last:
                        break
                else:
                    kept = []
                if kept and kept[0][0] == 0:
                    frames_offset = f.tell()
                    header = bytearray(b'fLaC')
                    for idx, (block_type, body) in enumerate(kept):
                        last_flag = 0x80 if idx == len(kept) - 1 else 0
                        header += bytes([last_flag | block_type]) + len(body).to_bytes(3, 'big') + body
                    if frames_offset <= stat.st_size:
                        layout = (bytes(header), frames_offset)
    except OSError:
        layout = None

    _FLAC_LAYOUT_CACHE[file_path] = (stat.st_mtime_ns, stat.st_size, layout)
    return layout


def _iter_prefixed_file_chunks(file_path, prefix, body_offset, start, length):
    """가상 스트림(prefix + 파일[body_offset:])의 [start, start+length) 구간을 내보낸다."""
    remaining = length
    if start < len(prefix):
        head = prefix[start:start + remaining]
        remaining -= len(head)
        yield head
        start = len(prefix)
    if remaining > 0:
        yield from _iter_file_chunks(file_path, start=body_offset + (start - len(prefix)), length=remaining)


def _iter_file_chunks(file_path, start=0, length=None, chunk_size=1024 * 256):
    """Yield file content in chunks to avoid loading large audio files into memory."""
    remaining = length
    with open(file_path, 'rb') as f:
        if start > 0:
            f.seek(start)

        while True:
            if remaining is None:
                data = f.read(chunk_size)
            else:
                if remaining <= 0:
                    break
                data = f.read(min(chunk_size, remaining))

            if not data:
                break

            yield data
            if remaining is not None:
                remaining -= len(data)

def _needs_audio_transcode(file_path, ext):
    """이 파일을 브라우저에 그대로 서빙 가능한지 판정. (needs_transcode, probed_duration)
    반환 — probed_duration은 트랜스코딩이 필요한 경우 seek 시간 환산에, 아닌 경우 호출부가
    참고용으로만 쓴다(필요 없으면 0.0). 스트리밍 응답 생성과 "재생 전 미리 트랜스코딩
    여부만 알고 싶은" 가벼운 상태 조회 엔드포인트 양쪽에서 공유한다."""
    needs_transcode = ext in UNSUPPORTED_BROWSER_AUDIO_EXTS
    probed_duration = 0.0
    if not needs_transcode:
        # 확장자는 정상(mp3 등)으로 보여도 실제 코덱/컨테이너가 다를 수 있음
        # (예: wma를 mp3로 잘못 저장했거나, 강좌 다운로드 도구가 실제로는 MPEG-TS
        # 스트림인 파일을 확장자만 mp3로 잘못 저장한 경우 — video의 container_format_name
        # 오판 버그와 동일한 원인). 실제 코덱+컨테이너를 probe해 비호환이면 트랜스코딩한다.
        actual_codec, actual_format_name, probed_duration = _probe_audio_info(file_path)
        format_hints = AUDIO_CONTAINER_FORMAT_NAME_HINTS.get(ext)
        if actual_codec and actual_codec not in BROWSER_COMPATIBLE_AUDIO_CODECS:
            print(f"[Audio-Probe] Mismatched codec for .{ext}: actual codec is '{actual_codec}', forcing transcode ({file_path})")
            needs_transcode = True
        elif format_hints and actual_format_name and not any(hint in actual_format_name for hint in format_hints):
            print(f"[Audio-Probe] Mismatched container for .{ext}: actual format_name is '{actual_format_name}', forcing transcode ({file_path})")
            needs_transcode = True
    return needs_transcode, probed_duration


def _send_audio_range_response(file_path):
    """
    MP3 오디오 파일 Range Request (206 Partial Content) 스트리밍 서빙
    """
    if not os.path.exists(file_path):
        return request_rejection(404, 'audio_file_not_found', 'api.err_file_not_found')

    ext = os.path.splitext(file_path)[1].lstrip('.').lower()
    needs_transcode, probed_duration = _needs_audio_transcode(file_path, ext)
    range_header = request_byte_range()

    if needs_transcode and request.method == 'HEAD':
        if shutil.which('ffmpeg'):
            response = Response(mimetype='audio/mpeg')
            response.automatically_set_content_length = False
            response.headers['Cache-Control'] = 'no-cache, no-transform'
            response.headers['Accept-Ranges'] = 'bytes'
            return response
    elif needs_transcode:
        # 트랜스코딩 출력은 고정 비트레이트(TRANSCODE_BYTES_PER_SEC)이므로, 요청받은 byte
        # offset을 시간으로 환산해 ffmpeg -ss로 그 지점부터 다시 인코딩하면 시킹이 된다.
        if not probed_duration:
            _, _, probed_duration = _probe_audio_info(file_path)

        start_time = 0.0
        content_range_header = None
        if range_header and probed_duration > 0:
            match = re.search(r'bytes=(\d+)-(\d*)', range_header)
            if match and match.group(1):
                byte1 = int(match.group(1))
                total_size = max(int(probed_duration * TRANSCODE_BYTES_PER_SEC), byte1 + 1)
                if byte1 > 0:
                    start_time = byte1 / TRANSCODE_BYTES_PER_SEC
                    content_range_header = f'bytes {byte1}-{total_size - 1}/{total_size}'

        transcoded = _stream_transcoded_audio(file_path, start_time=start_time)
        if transcoded:
            if content_range_header:
                transcoded.headers.set('Content-Range', content_range_header)
            print(f"[Audio-Transcode] On-the-fly MP3 transcoding served for {ext} (start={start_time:.1f}s): {file_path}")
            return transcoded

    mimetype = AUDIO_MIMETYPE_MAP.get(ext, 'audio/mpeg')
    try:
        layout = _flac_clean_layout(file_path) if ext == 'flac' else None
        if layout:
            prefix, body_offset = layout
            size = len(prefix) + os.path.getsize(file_path) - body_offset
            start, end = byte_range_offsets(range_header, size) if range_header is not None else (0, size)
            response = Response(
                _iter_prefixed_file_chunks(file_path, prefix, body_offset, start, end - start),
                status=206 if range_header is not None else 200,
                mimetype=mimetype,
                direct_passthrough=True,
            )
            response.content_length = end - start
            if range_header is not None:
                response.headers['Content-Range'] = f'bytes {start}-{end - 1}/{size}'
        else:
            response = stream_file_safely(file_path, mimetype, chunk_size=256 * 1024, range_header=range_header)
    except RequestedRangeNotSatisfiable as error:
        response = request_rejection(416, 'audio_range_invalid', 'api.err_pdf_range')
        response.headers['Content-Range'] = f'bytes */{error.length}'
    except FileNotFoundError:
        return request_rejection(404, 'audio_file_not_found', 'api.err_file_not_found')
    except OSError as error:
        return failure_response(error, 503, 'audio_file_unavailable', 'api.err_file_temporarily_unavailable')
    response.headers['Accept-Ranges'] = 'bytes'
    response.cache_control.no_transform = True
    return response


_COVER_ROW_UNSET = object()


def _native_track_path(aid, tid):
    from api.helpers.validation import parse_media_id
    from api.catalog.playable_media import playback_rejection
    from repositories.catalog.playable_media_repository import get_local_part, get_title

    user_id = session['user_id']
    try:
        if parse_media_id(aid) is None or not get_title(user_id, 'audiobook', item_id=aid):
            return None, playback_rejection('audiobook')
        row = get_local_part(user_id, 'audiobook', aid, tid) if parse_media_id(tid) is not None else None
    except Exception as error:
        return None, query_failure(error)
    path = row['file_path'] if row else None
    if path:
        ext = os.path.splitext(path)[1].lstrip('.').lower()
        if ext in AUDIO_MIMETYPE_MAP or ext in UNSUPPORTED_BROWSER_AUDIO_EXTS:
            return path, None
    return None, request_rejection(404, 'audio_file_not_found', 'api.err_file_not_found')


def _has_audiobook_library_access(aid, row=_COVER_ROW_UNSET):
    user_id = session.get('user_id')
    if not user_id:
        return False

    from repositories.audiobook_repository import AudiobookRepository
    from repositories.category_repository import CategoryRepository
    ab = AudiobookRepository.get_audiobook_by_id(aid) if row is _COVER_ROW_UNSET else row
    if not ab or not ab.get('library_id'):
        return False
    return CategoryRepository.check_user_category_access('audiobook', user_id, ab['library_id'])

@audiobook_bp.route('/api/media/audiobooks/<int:aid>/tracks/<int:tid>/cover', methods=['GET'])
def get_audiobook_track_cover(aid, tid):
    """곡별 커버(음악 카테고리): 그 곡 파일의 내장 앨범 아트. 없으면 앨범 커버로 대신한다.
    차트 모음처럼 곡마다 원래 앨범이 다른 폴더에서 재생 중인 곡에 맞는 아트를 보여 주기 위함."""
    from repositories.audiobook_repository import AudiobookRepository
    row = current_media_poster('audiobook', aid)
    if not row:
        return jsonify({'success': False, 'error': '오디오북 접근 권한이 없습니다.'}), 403

    track = AudiobookRepository.get_track_by_id_and_audiobook_id(tid, aid)
    if track and track.get('file_path'):
        from utils.cover_helper import get_or_cache_remote_poster_webp
        # 곡 경로를 포스터 소스로 넘기면 내장 아트만 꺼내 WebP로 캐시한다(없으면 .none 표시로 재시도 안 함)
        cache_path = get_or_cache_remote_poster_webp(track['file_path'], 'audio', library_id=(row or {}).get('library_id'))
        if cache_path:
            from api.stream import send_cached_cover_file
            return send_cached_cover_file(cache_path)
    return _audiobook_cover_response(aid, row)


@audiobook_bp.route('/api/media/audiobooks/<int:aid>/tracks/<int:tid>/lyrics', methods=['GET'])
@login_required
def get_audiobook_track_lyrics(aid, tid):
    """곡 가사 (album.yaml → 곡 파일 태그). {success, source, synced, lines:[{t, text}]}"""
    from repositories.audiobook_repository import AudiobookRepository
    from services.music_lyrics_service import get_track_lyrics

    try:
        row = AudiobookRepository.get_audiobook_by_id(aid) if parse_media_id(aid) is not None else None
        if not _has_audiobook_library_access(aid, row=row):
            return request_rejection(403, 'lyrics_access_forbidden', 'header.library_access_denied_audiobook')

        tracks = AudiobookRepository.get_audiobook_tracks(aid) if parse_media_id(tid) is not None else ()
        index = next((i for i, track in enumerate(tracks) if int(track['id']) == tid), -1)
        if index < 0:
            return request_rejection(404, 'lyrics_track_not_found', 'api.lyrics_track_not_found')
        track = tracks[index]
        lyrics = get_track_lyrics(
            row.get('folder_path'), track.get('file_path'),
            track.get('title') or track.get('filename'), index, len(tracks),
        )
        return protect_reference(jsonify(success=True, **lyrics), request_reference())
    except Exception as error:
        return query_failure(error)


@audiobook_bp.route('/api/media/audiobooks/<int:aid>/cover', methods=['GET'])
def get_audiobook_cover(aid):
    if is_postgresql_mode():
        from api.catalog.playable_media import cover_response

        try:
            return cover_response('audiobook', aid)
        except Exception as error:
            return query_failure(error)
    """오디오북 대표 앨범 포스터 이미지 서빙"""
    row = current_media_poster('audiobook', aid)
    if not row:
        return jsonify({'success': False, 'error': '오디오북 접근 권한이 없습니다.'}), 403

    return _audiobook_cover_response(aid, row)


def _audiobook_cover_response(aid, row):
    if row.get('poster'):
        from utils.cover_helper import get_or_cache_remote_poster_webp
        cache_path = get_or_cache_remote_poster_webp(row['poster'], 'audio', library_id=row.get('library_id'))
        if cache_path:
            from api.stream import send_cached_cover_file
            return send_cached_cover_file(cache_path)

    if row:
        # 음악 앨범에 폴더 이미지도 내장 아트도 없으면 외부 조회 결과(플러그인 폴백)의 커버
        from services.music_lookup_service import get_found_lookup
        lookup = get_found_lookup(aid)
        if lookup and lookup.get('cover_url'):
            from utils.cover_helper import get_or_cache_remote_poster_webp
            cache_path = get_or_cache_remote_poster_webp(lookup['cover_url'], 'audio', library_id=row.get('library_id'))
            if cache_path:
                from api.stream import send_cached_cover_file
                return send_cached_cover_file(cache_path)

    # Fallback SVG 생성 (만화/영상 커버와 동일하게 캐시 헤더 부여 - 그리드에 표지 없는
    # 항목이 몰려 있으면 매 리로드마다 재생성/재요청이 팬아웃되어 gunicorn 스레드를
    # 고갈시켰던 문제라 캐싱이 핵심 수정 지점)
    title = row.get('title') if row else 'Audiobook'
    from api.stream import _build_fallback_svg, _hash_string
    res = Response(mimetype='image/svg+xml')
    # Revalidate through the permission check on every reuse; never share
    # authenticated covers between users through a proxy cache.
    res.headers['Cache-Control'] = 'private, no-cache'
    res.set_etag(str(_hash_string(f"{title}|audiobook|{aid}")))
    res.make_conditional(request)
    if res.status_code != 304:
        res.set_data(_build_fallback_svg(title, file_format='audiobook', seed=str(aid)))
    return res

@audiobook_bp.route('/api/media/audiobooks/<int:aid>/tracks/<int:tid>/stream', methods=['GET'])
@login_required
def stream_audiobook_track(aid, tid):
    """오디오북 특정 트랙 MP3 오디오 스트리밍"""
    if is_postgresql_mode():
        from api.catalog.playable_media import private

        path, rejected = _native_track_path(aid, tid)
        return rejected if rejected is not None else private(_send_audio_range_response(path))
    if not _has_audiobook_library_access(aid):
        return jsonify({'success': False, 'error': '오디오북 접근 권한이 없습니다.'}), 403

    from repositories.audiobook_repository import AudiobookRepository
    row = AudiobookRepository.get_track_by_id_and_audiobook_id(tid, aid)

    if not row or not row.get('file_path'):
        return jsonify({'success': False, 'error': 'Track not found'}), 404

    from services.music_enrich_service import needs_enrich, schedule_track_enrich
    if request.method == 'GET' and needs_enrich(row):
        # 원격 카테고리는 스캔 때 파일을 열지 않아 길이(음악은 태그도)가 비어 있다. 지금 재생되며 캐시되는
        # 이 파일에서 잠시 뒤 채운다(공유 드라이브 추가 요청 없음).
        schedule_track_enrich(aid, row)

    return _send_audio_range_response(row['file_path'])

@audiobook_bp.route('/api/media/audiobooks/<int:aid>/tracks/<int:tid>/transcode-status', methods=['GET'])
@login_required
def audiobook_track_transcode_status(aid, tid):
    """이 트랙이 실제로 트랜스코딩을 거쳐 서빙되는지 가볍게 조회 (ffmpeg 프로세스는
    띄우지 않고 ffprobe 판정만 재사용 — mtime/size 캐시라 반복 호출도 빠름). 플레이어가
    재생 시작 시 이 값을 확인해 "트랜스코딩 중" 경고 배너를 보여줄지 결정한다."""
    if is_postgresql_mode():
        from api.catalog.playable_media import private

        path, rejected = _native_track_path(aid, tid)
        if rejected is not None:
            return rejected
        needs_transcode, _ = _needs_audio_transcode(path, os.path.splitext(path)[1].lstrip('.').lower())
        return private(jsonify(success=True, needs_transcode=needs_transcode))
    if not _has_audiobook_library_access(aid):
        return jsonify({'success': False, 'error': '오디오북 접근 권한이 없습니다.'}), 403

    from repositories.audiobook_repository import AudiobookRepository
    row = AudiobookRepository.get_track_by_id_and_audiobook_id(tid, aid)
    if not row or not row.get('file_path'):
        return jsonify({'success': False, 'error': 'Track not found'}), 404

    file_path = row['file_path']
    if not os.path.exists(file_path):
        return jsonify({'success': False, 'error': 'Audio file not found'}), 404

    ext = os.path.splitext(file_path)[1].lstrip('.').lower()
    needs_transcode, _ = _needs_audio_transcode(file_path, ext)
    return jsonify({'success': True, 'needs_transcode': needs_transcode})

def _listening_measure(update):
    """Listening time for the statistics view, worked out inside the save.

    The repository calls the returned function under the save's write lock with the
    position this save replaces, so two saves that arrive together (pause and close
    send several) cannot both count the same stretch. It returns (today, seconds) or None.
    played_seconds is what the player reports it played since its previous save;
    pages loaded before that report existed omit it.
    """
    import datetime
    from services.audiobook_listening import listened_seconds
    data = request.get_json(force=True, silent=True)
    played = data.get('played_seconds') if isinstance(data, dict) else None
    if isinstance(played, bool) or not isinstance(played, (int, float, str)):
        played = None

    def measure(previous):
        seconds = listened_seconds(previous, update.part_id, update.current_time, update.playback_rate, played)
        return (datetime.date.today().isoformat(), seconds) if seconds > 0 else None
    return measure


@audiobook_bp.route('/api/media/audiobooks/<int:aid>/progress', methods=['GET', 'POST'])
@private_progress
@login_required
def audiobook_progress_api(aid):
    if is_postgresql_mode():
        from api.catalog.playable_media import playback_progress

        return playback_progress('audiobook', aid, measure=_listening_measure)
    from repositories.audiobook_repository import AudiobookRepository
    from repositories.book_transfer_map import BookGone

    try:
        title = AudiobookRepository.get_audiobook_by_id(aid)
        if not _has_audiobook_library_access(aid, title):
            return request_rejection(403, 'media_progress_forbidden', 'api.media_progress.forbidden')
        user_id = session['user_id']
        if request.method != 'POST':
            progress = AudiobookRepository.get_audiobook_progress(aid, user_id)
            return jsonify(success=True, progress=progress)

        update = MediaProgress.read('current_track_id')
        part = None
        if update.part_id is not None:
            part = get_part_position('audiobook', aid, update.part_id)
            if not part:
                raise ProgressInputError('foreign_part')

        total_pct = 100.0
        if not update.is_completed:
            total_pct = title_progress_percent(update.current_time, title.get('total_duration'), part)

        part_pct = progress_percent(update.current_time, part['duration'] if part else None)
        if update.is_completed:
            tracks = AudiobookRepository.get_audiobook_tracks(aid)
            track_progress = [
                (int(track['id']), float(track.get('duration') or 0.0), 100.0, 1) for track in tracks
            ]
            part_pct, part_completed = 100.0, 1
        else:
            part_completed = int(part_pct >= 95.0)
            track_progress = [(update.part_id, update.current_time, part_pct, part_completed)] if update.part_id else []

        AudiobookRepository.save_audiobook_progress(
            aid, user_id, update.part_id, update.current_time, total_pct, update.playback_rate,
            update.is_completed, track_progress=track_progress,
            listened=_listening_measure(update),
        )
    except BookGone:
        return request_rejection(404, 'media_progress_item_not_found', 'api.media_progress.item_not_found')
    except ProgressInputError as error:
        reason = str(error)
        return request_rejection(400, f'media_progress_{reason}', f'api.media_progress.{reason}')
    except Exception as error:
        return query_failure(error)

    try:
        from utils.redis_helper import redis_delete_pattern
        redis_delete_pattern(f'cache:history*:audiobook:{user_id}:*')
    except Exception:
        pass
    if update.is_completed:
        try:
            from services.series_service import SeriesService
            SeriesService.invalidate_all_books_cache()
        except Exception:
            pass
    return jsonify(success=True, track_id=update.part_id, track_progress_pct=part_pct,
                   track_is_completed=part_completed, completed_track_count=len(track_progress) if update.is_completed else 0)
