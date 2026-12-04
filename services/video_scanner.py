# -*- coding: utf-8 -*-
import os
import json
import re
import subprocess
import time
import html

import yaml

from services.audiobook_scanner import natural_sort_key

VIDEO_EXTENSIONS = ('.mp4', '.mkv', '.avi', '.webm', '.mov', '.m4v', '.ts', '.wmv', '.flv')

# 자막 사이드카 탐색 확장자 (같은 파일명, 확장자만 다른 파일을 우선순위 순으로 찾음)
SUBTITLE_EXTENSIONS = ('.smi', '.srt', '.vtt')


def _find_sidecar_subtitle(file_path):
    """
    영상 파일과 같은 basename의 자막 사이드카를 찾는다. 단순 <base>.<ext> 뿐 아니라
    <base>.<lang>.<ext>, <base>.<lang>.forced.<ext> 같은 언어 태그 붙은 실제 배포 관행
    (예: Movie.mp4 + Movie.ko.srt + Movie.ko.forced.srt)도 인식한다.
    우선순위: forced(대사 일부만 있는 부분자막) 제외 > 한국어(ko/kor) 우선 > 확장자 선호(srt>smi>vtt).
    """
    folder = os.path.dirname(file_path)
    video_basename = os.path.basename(file_path)
    base = os.path.splitext(video_basename)[0]

    try:
        entries = os.listdir(folder)
    except OSError:
        return None

    ext_priority = {'.srt': 0, '.smi': 1, '.vtt': 2}
    ranked = []
    for fname in entries:
        # base 뒤에 반드시 '.'이 와야 함 (예: "Lecture.1" 이 "Lecture.10.ko.srt"에 우연히
        # 매칭되는 접두어 충돌을 방지)
        if fname == video_basename or not fname.startswith(base + '.'):
            continue
        ext = os.path.splitext(fname)[1].lower()
        if ext not in SUBTITLE_EXTENSIONS:
            continue

        stem = fname[:-len(ext)]
        tags = [t.lower() for t in stem[len(base):].split('.') if t]
        is_forced = 'forced' in tags
        is_korean = 'ko' in tags or 'kor' in tags
        priority = (1 if is_forced else 0, 0 if is_korean else 1, ext_priority.get(ext, 9))
        ranked.append((priority, os.path.join(folder, fname)))

    if not ranked:
        return None

    ranked.sort(key=lambda x: x[0])
    return ranked[0][1]

# S01E01 형식의 시즌/에피소드 번호 (Plex/Kodi TV쇼 명명 규칙)
EPISODE_CODE_RE = re.compile(r'S(\d+)E(\d+)', re.IGNORECASE)

# 파일명 앞의 "S01E02." 접두어를 제거하기 위한 정규식 (show.yaml 매칭 실패 시 title fallback용)
EPISODE_PREFIX_RE = re.compile(r'^\s*S\d+E\d+\s*(?:[.\-–_:]\s*)?', re.IGNORECASE)

FOLDER_POSTER_NAMES = (
    'poster.jpg', 'cover.jpg', 'folder.jpg', 'poster.png', 'cover.png', 'folder.png',
    'poster.jpeg', 'cover.jpeg', 'folder.jpeg', 'poster.webp', 'cover.webp', 'folder.webp',
    'poster.gif', 'cover.gif', 'folder.gif', 'poster.bmp', 'cover.bmp', 'folder.bmp',
)
FOLDER_IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp')

# 브라우저가 별도 트랜스코딩 없이 <video> 태그로 직접 재생 가능한 컨테이너/코덱 조합.
# mkv는 Chrome/Edge 계열에서 h264+aac 조합이면 대체로 잘 재생되지만, Safari는 MKV
# 컨테이너 자체를 지원하지 않는다 - 사용자가 이 트레이드오프를 인지하고 mkv를 호환
# 목록에 포함하기로 결정함(2026-08-17).
#
# [2026-08-17 후속] 예상대로 Safari/iOS에서 mkv 재생이 아예 안 된다는 리포트가 실제로
# 들어왔다. 이 needs_transcode 플래그는 요청자 브라우저와 무관하게 DB에 전역 1개 값으로
# 저장되므로, 여기서 policy를 다시 좁히는 대신 api/routes/video_routes.py::
# stream_video_episode()에서 요청 시점에 User-Agent로 Safari/iOS를 감지해 mkv 파일만
# 강제로 트랜스코딩 폴백으로 돌리도록 처리했다(_is_safari_or_ios()). 즉 이 상수 자체는
# 그대로 두고(Chrome/Edge는 여전히 트랜스코딩 없이 직접 재생), 브라우저별 예외를
# 라우트 레이어에서 흡수하는 방식으로 재검토를 마쳤다.
BROWSER_COMPATIBLE_CONTAINERS = {'mp4', 'm4v', 'webm', 'mkv'}
BROWSER_COMPATIBLE_VIDEO_CODECS = {'h264', 'vp8', 'vp9'}
BROWSER_COMPATIBLE_AUDIO_CODECS = {'aac', 'opus', 'vorbis', 'mp3'}

# 확장자가 주장하는 컨테이너와 ffprobe가 실측한 실제 컨테이너(format_name)가 일치하는지
# 검증하기 위한 힌트. 2026-08-17 실사용자 리포트로 발견: 인프런 등 강좌 플랫폼 다운로드
# 도구가 실제로는 MPEG-TS 스트림인 파일을 확장자만 `.mp4`로 잘못 저장하는 경우가 다수
# 있었다(ffprobe format_name이 'mpegts'로 나옴). 코덱(h264/aac)은 정상이라 확장자+코덱만
# 보던 기존 판정으로는 "호환"으로 오판했고, Chrome/Edge는 이 컨테이너 불일치에 관대해
# 우연히 재생됐지만 Safari/iOS는 엄격하게 거부(MediaError code 4)했다.
CONTAINER_FORMAT_NAME_HINTS = {
    'mp4': ('mp4',),
    'm4v': ('mp4',),
    'webm': ('webm', 'matroska'),
    'mkv': ('matroska',),
}


def is_browser_compatible(file_path, vcodec, acodec, container_format_name=None):
    """컨테이너 확장자 + 비디오/오디오 코덱 + (제공 시) 실제 컨테이너 포맷이 브라우저
    네이티브 재생 가능 조합인지 판단. container_format_name은 ffprobe format.format_name
    실측값 — 확장자와 실제 포맷이 어긋나는(예: mpegts를 .mp4로 잘못 저장) 파일을 걸러낸다."""
    ext = os.path.splitext(file_path)[1].lstrip('.').lower()
    if ext not in BROWSER_COMPATIBLE_CONTAINERS:
        return False
    if vcodec and vcodec not in BROWSER_COMPATIBLE_VIDEO_CODECS:
        return False
    if acodec and acodec not in BROWSER_COMPATIBLE_AUDIO_CODECS:
        return False
    if container_format_name:
        hints = CONTAINER_FORMAT_NAME_HINTS.get(ext)
        if hints and not any(hint in container_format_name for hint in hints):
            return False
    return True


def _probe_video_info(file_path):
    """
    ffprobe로 duration(초) + 비디오 스트림 width/height + 비디오/오디오 코덱명 +
    실제 컨테이너 포맷명(format_name)을 한 번에 조회합니다.
    실패 시 (0.0, 0, 0, '', '', '')을 반환합니다.
    """
    try:
        cmd = [
            'ffprobe',
            '-v', 'error',
            '-show_entries', 'stream=codec_type,codec_name,width,height',
            '-show_entries', 'format=duration,format_name',
            '-of', 'json',
            file_path,
        ]
        completed = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
        if completed.returncode != 0 or not completed.stdout:
            return 0.0, 0, 0, '', '', ''

        data = json.loads(completed.stdout)
        fmt = data.get('format') or {}
        duration = float(fmt.get('duration') or 0.0)
        format_name = str(fmt.get('format_name') or '')
        streams = data.get('streams') or []
        vstream = next((s for s in streams if s.get('codec_type') == 'video'), {}) or {}
        astream = next((s for s in streams if s.get('codec_type') == 'audio'), {}) or {}
        width = int(vstream.get('width') or 0)
        height = int(vstream.get('height') or 0)
        vcodec = str(vstream.get('codec_name') or '').lower()
        acodec = str(astream.get('codec_name') or '').lower()
        return duration, width, height, vcodec, acodec, format_name
    except Exception:
        return 0.0, 0, 0, '', '', ''


def _first_str(value):
    """YAML 값이 문자열 목록이어도 첫 유효 값을 반환한다."""
    if isinstance(value, list):
        value = next((item for item in value if isinstance(item, str) and item.strip()), '')
    return value.strip() if isinstance(value, str) else ''


def _pick_folder_poster_name(file_names):
    by_lower = {name.lower(): name for name in file_names}
    for candidate in FOLDER_POSTER_NAMES:
        if candidate in by_lower:
            return by_lower[candidate]
    for name in sorted(file_names, key=natural_sort_key):
        if name.lower().endswith(FOLDER_IMAGE_EXTENSIONS):
            return name
    return ''


def _load_course_metadata_json(folder_path, file_names):
    """metadata.json의 cover_url 및 clips 번호별 제목을 읽는다."""
    metadata_name = next((name for name in file_names if name.lower() == 'metadata.json'), None)
    if not metadata_name:
        return '', {}
    from services.audiobook_scanner import load_json_any_encoding
    try:
        data, _ = load_json_any_encoding(os.path.join(folder_path, metadata_name))
    except Exception as err:
        print(f"[VideoScanner Warning] metadata.json read error in {folder_path}: {err}")
        return '', {}
    if not isinstance(data, dict):
        return '', {}

    cover_url = _first_str(data.get('cover_url'))
    if not cover_url.startswith(('http://', 'https://')):
        cover_url = ''
    clip_titles = {}
    clips = data.get('clips')
    if isinstance(clips, list):
        for clip in clips:
            if not isinstance(clip, dict):
                continue
            try:
                number = int(clip.get('num'))
            except (TypeError, ValueError):
                continue
            title = html.unescape(_first_str(clip.get('title')))
            if title:
                clip_titles[number] = title
    return cover_url, clip_titles


def _resolve_course_poster(folder_path, file_names, course_meta, metadata_cover_url):
    """표지 우선순위: 폴더 이미지, show.yaml, metadata.json URL."""
    poster_name = _pick_folder_poster_name(file_names)
    if poster_name:
        return os.path.normpath(os.path.join(folder_path, poster_name))

    for key in ('art', 'posters'):
        value = _first_str((course_meta or {}).get(key))
        if not value:
            continue
        if value.startswith(('http://', 'https://')):
            return value
        relative = value.replace('\\', '/').lstrip('/')
        if relative and '..' not in relative.split('/') and os.path.isfile(os.path.join(folder_path, relative)):
            return os.path.normpath(os.path.join(folder_path, relative))
    return metadata_cover_url or ''


def _episode_code_and_title(fname, index, episode_by_index, clip_titles):
    match = EPISODE_CODE_RE.search(fname)
    if match:
        episode_num = int(match.group(2))
        episode_code = f"S{int(match.group(1)):02d}E{episode_num:02d}"
    else:
        episode_num = index
        episode_code = ''
    episode_meta = episode_by_index.get(episode_num, {})
    title = episode_meta.get('title', '') or clip_titles.get(episode_num, '')
    if not title:
        stripped = EPISODE_PREFIX_RE.sub('', fname)
        title = os.path.splitext(stripped)[0].strip() or fname
    return episode_code, title, episode_meta.get('originally_available_at', '')


def _load_show_yaml(folder_path):
    """
    show.yaml(Plex TV쇼 NFO 스타일 사이드카)이 있으면 파싱해서
    (course_meta_dict, episode_meta_by_index) 튜플을 반환합니다.
    없거나 파싱 실패 시 (None, {}).

    멀티 시즌은 1단계에서 미지원 — seasons[0]만 사용합니다.
    """
    yaml_path = os.path.join(folder_path, 'show.yaml')
    if not os.path.exists(yaml_path):
        return None, {}

    try:
        with open(yaml_path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}
    except Exception as err:
        print(f"[VideoScanner Warning] show.yaml read error in {folder_path}: {err}")
        return None, {}

    if not isinstance(data, dict):
        return None, {}

    # show.yaml은 강좌 플랫폼 웹페이지에서 제목/설명을 긁어오는 외부(커뮤니티) 도구가 생성하는
    # 경우가 많은데, 그런 도구 상당수가 HTML 엔티티(&lt; &amp; &#x27; 등)를 디코딩하지 않고
    # 원문 그대로 저장한다. html.unescape()는 엔티티가 없는 일반 텍스트에는 영향이 없으므로,
    # 안전하게 방어적으로 적용해 "&lt;강좌명&gt;" 같은 원문 노출을 막는다.
    genres = data.get('genres', [])
    course_meta = {
        'title': html.unescape(str(data.get('title', '')).strip()),
        'genres': ", ".join(genres) if isinstance(genres, list) else str(genres or ''),
        'summary': html.unescape(str(data.get('summary', '')).strip()),
        'art': _first_str(data.get('art')),
        'posters': _first_str(data.get('posters')),
        'code': str(data.get('code', '')).strip(),
    }

    episode_by_index = {}
    seasons = data.get('seasons', [])
    if isinstance(seasons, list) and seasons:
        season0 = seasons[0] if isinstance(seasons[0], dict) else {}
        episodes = season0.get('episodes', [])
        if isinstance(episodes, list):
            for ep in episodes:
                if not isinstance(ep, dict):
                    continue
                try:
                    idx = int(ep.get('index'))
                except (TypeError, ValueError):
                    continue
                episode_by_index[idx] = {
                    'title': html.unescape(str(ep.get('title', '')).strip()),
                    'originally_available_at': str(ep.get('originally_available_at', '')).strip(),
                }
        # 시즌 자체의 art가 있으면 최상위 art보다 우선
        if not course_meta['art']:
            course_meta['art'] = _first_str(season0.get('art'))

    return course_meta, episode_by_index


def parse_video_folder(folder_path, existing_episode_cache=None):
    """
    단일 강좌(코스) 디렉터리를 분석하여 메타데이터 및 에피소드 목록을 파싱합니다.
    audiobook_scanner.parse_audiobook_folder()와 동일한 반환 형태를 사용합니다.
    """
    if not os.path.exists(folder_path) or not os.path.isdir(folder_path):
        return None

    folder_name = os.path.basename(os.path.normpath(folder_path))
    video_files = []

    for root, _, files in os.walk(folder_path):
        for file in files:
            if file.lower().endswith(VIDEO_EXTENSIONS):
                full_path = os.path.normpath(os.path.join(root, file))
                video_files.append(full_path)

    if not video_files:
        return None

    video_files.sort(key=lambda p: natural_sort_key(os.path.basename(p)))

    course_meta, episode_by_index = _load_show_yaml(folder_path)
    try:
        top_level_files = [name for name in os.listdir(folder_path)
                           if os.path.isfile(os.path.join(folder_path, name))]
    except OSError:
        top_level_files = []
    metadata_cover_url, clip_titles = _load_course_metadata_json(folder_path, top_level_files)

    meta = {
        'title': (course_meta or {}).get('title') or folder_name,
        'sort_title': '',
        'web_id': (course_meta or {}).get('code', ''),
        'genres': (course_meta or {}).get('genres', ''),
        'poster': _resolve_course_poster(folder_path, top_level_files, course_meta, metadata_cover_url),
        'backdrop': (course_meta or {}).get('art', ''),
        'premiered': '',
        'description': (course_meta or {}).get('summary', ''),
        'folder_name': folder_name,
        'folder_path': os.path.normpath(folder_path),
    }

    episodes = []
    total_duration = 0.0
    duration_cache_hits = 0
    file_probe_hits = 0
    episode_cache = existing_episode_cache or {}

    for idx, fpath in enumerate(video_files, start=1):
        fname = os.path.basename(fpath)
        normalized_path = os.path.normpath(fpath)

        try:
            stat_info = os.stat(fpath)
            file_size = int(stat_info.st_size)
            file_mtime = float(stat_info.st_mtime)
        except Exception:
            file_size = 0
            file_mtime = 0.0

        episode_code, title, premiered = _episode_code_and_title(
            fname, idx, episode_by_index, clip_titles)

        # duration/width/height는 여기서 ffprobe로 동기 추출하지 않는다 (원격 드라이브에서 파일당
        # 수 초씩 걸려 스캔 전체가 매우 느려짐 - Plex/Jellyfin처럼 "발견"과 "분석"을 분리).
        # 파일이 그대로면(size/mtime 동일) 기존 값(이미 lazy 백필됐다면 실제값, 아니면 0)을 유지하고,
        # 신규/변경 파일은 0으로 두어 tools/lazy_scanner.py가 백그라운드에서 채우도록 한다.
        cache_row = episode_cache.get(normalized_path)
        if (
            cache_row and
            int(cache_row.get('file_size', -1)) == int(file_size) and
            int(float(cache_row.get('file_mtime', -1.0) or -1.0)) == int(file_mtime)
        ):
            duration = float(cache_row.get('duration', 0.0) or 0.0)
            width = int(cache_row.get('width', 0) or 0)
            height = int(cache_row.get('height', 0) or 0)
            duration_cache_hits += 1
        else:
            duration, width, height = 0.0, 0, 0
            file_probe_hits += 1

        total_duration += duration
        ext = os.path.splitext(fname)[1].lstrip('.').lower()
        subtitle_path = _find_sidecar_subtitle(fpath) or ''

        episodes.append({
            'episode_number': idx,
            'episode_code': episode_code,
            'title': title,
            'filename': fname,
            'file_path': fpath,
            'file_mtime': file_mtime,
            'file_size': file_size,
            'duration': duration,
            'width': width,
            'height': height,
            'premiered': premiered,
            'format': ext,
            'subtitle_path': subtitle_path,
        })

    meta['total_duration'] = total_duration
    meta['total_episodes'] = len(episodes)

    return {
        'meta': meta,
        'episodes': episodes,
        'duration_cache_hits': duration_cache_hits,
        'file_probe_hits': file_probe_hits,
    }


def scan_and_save_video_folder(folder_path, library_id=None):
    """
    단일 강좌 폴더를 스캔하여 비디오 DB에 저장/업데이트합니다.
    """
    from repositories.video_repository import VideoRepository

    started_at = time.perf_counter()

    try:
        normalized_folder_path = os.path.normpath(folder_path)

        if library_id is not None:
            from repositories.category_repository import CategoryRepository
            if not CategoryRepository.get_library_by_id('video', library_id):
                library_id = None

        existing = VideoRepository.get_by_folder_path(normalized_folder_path)
        existing_episode_cache = {}
        if existing:
            for r in VideoRepository.get_video_episodes(existing['id']):
                if not r or not r.get('file_path'):
                    continue
                key = os.path.normpath(str(r['file_path']))
                existing_episode_cache[key] = {
                    'file_mtime': float(r.get('file_mtime') or 0.0),
                    'file_size': int(r.get('file_size') or 0),
                    'duration': float(r.get('duration') or 0.0),
                    'width': int(r.get('width') or 0),
                    'height': int(r.get('height') or 0),
                }

        result = parse_video_folder(folder_path, existing_episode_cache=existing_episode_cache)
        if not result:
            return None

        meta = result['meta']
        episodes = result['episodes']

        scan_result = VideoRepository.save_video_scan(normalized_folder_path, library_id, meta, episodes)
        video_id = scan_result['video_id']
        from services.audiobook_scanner import _touch_if_poster_replaced
        _touch_if_poster_replaced(VideoRepository, video_id, meta.get('poster'), 'video', library_id)

        elapsed_ms = int((time.perf_counter() - started_at) * 1000)
        print(
            "[VideoScanner][COURSE_PROCESSED] "
            f"video_id={video_id} "
            f"title={meta['title']} "
            f"episodes={len(episodes)} "
            f"duration_cache_hits={result.get('duration_cache_hits', 0)} "
            f"pending_lazy_analysis={result.get('file_probe_hits', 0)} "
            f"episode_inserts={scan_result.get('episode_inserts', 0)} "
            f"episode_updates={scan_result.get('episode_updates', 0)} "
            f"episode_deletes={scan_result.get('episode_deletes', 0)} "
            f"duration_sec={meta['total_duration']:.1f} "
            f"elapsed_ms={elapsed_ms} "
            f"folder_path={meta['folder_path']}"
        )
        return video_id
    except Exception as err:
        print(f"[VideoScanner ERROR] Failed to save video course {folder_path}: {err}")
        return None


def scan_video_library(library_path, library_id=None, force=False, cancel_event=None):
    """
    상위 비디오 라이브러리 디렉토리를 순회하며 모든 강좌(코스) 폴더를 스캔합니다.
    오디오북과 동일하게 "폴더 하나 = 강좌 하나" 규칙을 적용합니다
    (강좌 폴더를 찾으면 그 하위 디렉터리는 더 이상 내려가지 않음).
    """
    if not os.path.exists(library_path):
        print(f"[VideoScanner Error] Library path does not exist: {library_path}")
        return 0

    count = 0
    skipped = 0
    errors = 0
    skip_existing = not force
    library_started_at = time.perf_counter()

    from repositories.video_repository import VideoRepository
    from services.audiobook_scanner import _audio_signature
    raw_paths = VideoRepository.get_folder_paths(library_id)
    existing_folder_paths = {os.path.normpath(str(p)) for p in raw_paths if p}
    episode_signatures = VideoRepository.get_episode_signatures(library_id) if skip_existing else {}

    def cancellation_requested():
        if cancel_event is None:
            return False
        try:
            return bool(cancel_event.is_set())
        except Exception as cancel_error:
            # 취소 상태 확인 실패가 정상적인 영상 스캔을 실패시키지 않도록 한다.
            print(f"[VideoScanner][CANCEL_CHECK_WARNING] {cancel_error}")
            return False

    print(
        "[VideoScanner][LIBRARY_SCAN_START] "
        f"library_id={library_id} "
        f"force={force} "
        f"existing_records={len(existing_folder_paths)} "
        f"library_path={library_path}"
    )

    for root, dirs, files in os.walk(library_path):
        if cancellation_requested():
            print(
                "[VideoScanner][CANCELLED] "
                f"library_id={library_id} processed={count} path={library_path}"
            )
            return count
        has_video_files = any(f.lower().endswith(VIDEO_EXTENSIONS) for f in files)

        if has_video_files:
            if (skip_existing and os.path.normpath(root) in existing_folder_paths
                    and set(_audio_signature(root, VIDEO_EXTENSIONS)) == episode_signatures.get(os.path.normpath(root), set())):
                skipped += 1
                dirs.clear()
                continue

            vid = scan_and_save_video_folder(root, library_id=library_id)
            if vid:
                count += 1
                dirs.clear()
            else:
                errors += 1

    library_elapsed_ms = int((time.perf_counter() - library_started_at) * 1000)
    print(
        "[VideoScanner][LIBRARY_SCAN_DONE] "
        f"library_id={library_id} "
        f"processed={count} "
        f"skipped={skipped} "
        f"errors={errors} "
        f"force={force} "
        f"elapsed_ms={library_elapsed_ms} "
        f"library_path={library_path}"
    )
    return count
