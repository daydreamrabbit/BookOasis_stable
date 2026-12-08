# -*- coding: utf-8 -*-
import os
import json
import re
import subprocess
import time
import html

import yaml

from repositories.category_lifecycle import LibraryNotWritable
from services.audiobook_scanner import natural_sort_key

VIDEO_EXTENSIONS = ('.mp4', '.mkv', '.avi', '.webm', '.mov', '.m4v', '.ts', '.wmv', '.flv')
POSTER_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp')
POSTER_FILENAMES = tuple(
    stem + extension for extension in POSTER_EXTENSIONS for stem in ('poster', 'cover', 'folder')
)
COURSE_SIDECARS = ('show.yaml', 'metadata.json')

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
EPISODE_PREFIX_RE = re.compile(r'^\s*S\d+E\d+(?=[.\-–_:\s]|$)\s*[.\-–_:]?\s*', re.IGNORECASE)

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


def _sidecar_texts(value):
    candidates = value if isinstance(value, list) else (value,)
    return [item.strip() for item in candidates if isinstance(item, str) and item.strip()]


def _course_file(folder_path, name):
    root = os.path.realpath(folder_path)
    try:
        candidate = os.path.realpath(os.path.join(root, name.replace('\\', os.sep)))
        if os.path.normcase(os.path.commonpath((root, candidate))) != os.path.normcase(root):
            return ''
    except (OSError, ValueError):
        return ''
    return candidate if os.path.isfile(candidate) else ''


def _poster_source(folder_path, value):
    for name in _sidecar_texts(value):
        if name.startswith(('http://', 'https://')):
            return name
        if name.lower().endswith(POSTER_EXTENSIONS):
            resolved = _course_file(folder_path, name)
            if resolved:
                return resolved
    return ''


def _load_course_json(folder_path, file_names):
    name = next((item for item in file_names if item.casefold() == 'metadata.json'), '')
    path = _course_file(folder_path, name) if name else ''
    if not path:
        return '', {}

    from services.audiobook_scanner import load_json_any_encoding
    try:
        if os.path.getsize(path) > 20 * 1024 * 1024:
            return '', {}
        data, _ = load_json_any_encoding(path)
    except (OSError, ValueError) as error:
        print(f"[VideoScanner] metadata.json could not be read ({type(error).__name__})")
        return '', {}
    if not isinstance(data, dict):
        return '', {}

    cover = next((value for value in _sidecar_texts(data.get('cover_url'))
                  if value.startswith(('http://', 'https://'))), '')
    titles = {}
    clips = data.get('clips')
    if not isinstance(clips, list):
        return cover, titles
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        number = str(clip.get('num', '')).strip()
        title = _sidecar_texts(clip.get('title'))
        if number.isascii() and number.isdigit() and len(number) <= 9 and title:
            titles.setdefault(int(number), html.unescape(title[0]))
    return cover, titles


def _course_posters(folder_path, file_names, meta, json_cover):
    names = {name.casefold(): name for name in file_names}
    named = _poster_source(folder_path, [names[key] for key in POSTER_FILENAMES if key in names])
    art = _poster_source(folder_path, meta.get('art'))
    declared = _poster_source(folder_path, meta.get('posters'))
    if named or art or declared:
        return named or art or declared, art
    other = _poster_source(folder_path, sorted(file_names, key=natural_sort_key))
    return other or json_cover, art


def _load_show_yaml(folder_path):
    """
    show.yaml(Plex TV쇼 NFO 스타일 사이드카)이 있으면 파싱해서
    (course_meta_dict, episode_meta_by_index) 튜플을 반환합니다.
    없거나 파싱 실패 시 (None, {}).

    멀티 시즌은 1단계에서 미지원 — seasons[0]만 사용합니다.
    """
    yaml_path = _course_file(folder_path, 'show.yaml')
    if not yaml_path:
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
    course_meta = {
        'title': html.unescape(str(data.get('title') or '').strip()),
        'genres': ", ".join(_sidecar_texts(data.get('genres'))),
        'summary': html.unescape(str(data.get('summary', '')).strip()),
        'art': _sidecar_texts(data.get('art')),
        'posters': _sidecar_texts(data.get('posters')),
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
                    'title': html.unescape(str(ep.get('title') or '').strip()),
                    'originally_available_at': str(ep.get('originally_available_at') or '').strip(),
                }
        # 시즌 자체의 art가 있으면 최상위 art보다 우선
        if not course_meta['art']:
            course_meta['art'] = _sidecar_texts(season0.get('art'))

    return course_meta, episode_by_index


def parse_video_folder(folder_path, existing_episode_cache=None):
    """
    단일 강좌(코스) 디렉터리를 분석하여 메타데이터 및 에피소드 목록을 파싱합니다.
    audiobook_scanner.parse_audiobook_folder()와 동일한 반환 형태를 사용합니다.
    """
    if not os.path.exists(folder_path) or not os.path.isdir(folder_path):
        return None

    folder_path = os.path.normpath(folder_path)
    folder_name = os.path.basename(folder_path)
    video_files = []
    top_files = []

    for root, _, files in os.walk(folder_path):
        if root == folder_path:
            top_files = files
        for file in files:
            if file.lower().endswith(VIDEO_EXTENSIONS):
                full_path = os.path.normpath(os.path.join(root, file))
                video_files.append(full_path)

    if not video_files:
        return None

    video_files.sort(key=lambda p: natural_sort_key(os.path.basename(p)))

    course_meta, episode_by_index = _load_show_yaml(folder_path)
    json_cover, clip_titles = _load_course_json(folder_path, top_files)
    poster, backdrop = _course_posters(folder_path, top_files, course_meta or {}, json_cover)

    meta = {
        'title': (course_meta or {}).get('title') or folder_name,
        'sort_title': '',
        'web_id': (course_meta or {}).get('code', ''),
        'genres': (course_meta or {}).get('genres', ''),
        'poster': poster,
        'backdrop': backdrop,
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

        m = EPISODE_CODE_RE.search(fname)
        if m:
            season_num = int(m.group(1))
            ep_num = int(m.group(2))
            episode_code = f"S{season_num:02d}E{ep_num:02d}"
        else:
            ep_num = idx
            episode_code = ''

        ep_meta = episode_by_index.get(ep_num, {})
        title = ep_meta.get('title') or clip_titles.get(ep_num)
        if not title:
            stem = os.path.splitext(fname)[0]
            title = EPISODE_PREFIX_RE.sub('', stem).strip() or stem or fname
        premiered = ep_meta.get('originally_available_at', '')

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
    except LibraryNotWritable:
        # A category delete took the library: stop the whole scan.
        raise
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
    walk_errors = []

    from repositories.video_repository import VideoRepository
    from services.audiobook_scanner import _audio_signature
    folder_rows = VideoRepository.get_folder_rows(library_id)
    # 숨긴(폴더가 사라졌던) 강좌는 '등록됨'으로 보지 않는다 - 폴더가 다시 나타나면 다시 스캔해 복원한다.
    existing_folder_paths = {
        os.path.normpath(str(row['folder_path'])) for row in folder_rows
        if row.get('folder_path') and not row.get('is_deleted')
    }
    episode_signatures = VideoRepository.get_episode_signatures(library_id) if skip_existing else {}
    moved_finder = _MovedVideoFinder(library_path, folder_rows)

    def cancellation_requested():
        if cancel_event is None:
            return False
        try:
            return bool(cancel_event.is_set())
        except Exception as cancel_error:
            # 취소 상태 확인 실패가 정상적인 영상 스캔을 실패시키지 않도록 한다.
            print(f"[VideoScanner][CANCEL_CHECK_WARNING] {cancel_error}")
            return False

    def on_walk_error(error):
        # 읽지 못한 폴더가 있으면 그 아래 강좌가 사라진 것처럼 보이므로 이번 실행에서는 숨기지 않는다.
        walk_errors.append(error)
        print(f"[VideoScanner][WALK_ERROR] library_id={library_id} path={getattr(error, 'filename', '')}: {error}")

    print(
        "[VideoScanner][LIBRARY_SCAN_START] "
        f"library_id={library_id} "
        f"force={force} "
        f"existing_records={len(existing_folder_paths)} "
        f"library_path={library_path}"
    )

    for root, dirs, files in os.walk(library_path, onerror=on_walk_error):
        if cancellation_requested():
            print(
                "[VideoScanner][CANCELLED] "
                f"library_id={library_id} processed={count} path={library_path}"
            )
            return count
        has_video_files = any(f.lower().endswith(VIDEO_EXTENSIONS) for f in files)

        if has_video_files:
            normalized_root = os.path.normpath(root)
            # 숨긴 강좌의 경로는 다른 강좌가 옮겨 온 곳으로 보지 않는다. 아래 일반 스캔이 숨긴 강좌를 복원한다
            # (그 경로로 옮기면 경로 UNIQUE 제약에 걸려 실패한다).
            if normalized_root not in existing_folder_paths and normalized_root not in moved_finder.hidden_paths:
                moved = moved_finder.find(normalized_root)
                if moved:
                    old_row, episode_paths = moved
                    try:
                        VideoRepository.relocate_video(
                            old_row['id'], normalized_root, os.path.basename(normalized_root), episode_paths)
                    except Exception as move_error:
                        # 옛 강좌는 그대로 두고(이번 실행에서 숨기지 않음) 이 폴더는 건너뛴다. 다음 스캔이 다시 옮겨 본다.
                        moved_finder.held_ids.add(old_row['id'])
                        errors += 1
                        print(f"[VideoScanner][MOVE_ERROR] video_id={old_row['id']} to={normalized_root}: {move_error}")
                        dirs.clear()
                        continue
                    moved_finder.moved_ids.add(old_row['id'])
                    print(f"[VideoScanner][MOVED] video_id={old_row['id']} from={old_row['folder_path']} to={normalized_root}; watch history retained")

            has_sidecar = any(name.casefold() in COURSE_SIDECARS or
                              name.casefold().endswith(POSTER_EXTENSIONS) for name in files)
            if (skip_existing and not has_sidecar and normalized_root in existing_folder_paths
                    and set(_audio_signature(root, VIDEO_EXTENSIONS)) == episode_signatures.get(normalized_root, set())):
                skipped += 1
                dirs.clear()
                continue

            vid = scan_and_save_video_folder(root, library_id=library_id)
            if vid:
                if normalized_root in moved_finder.hidden_paths:
                    try:
                        if VideoRepository.set_deleted(vid, False):
                            print(f"[VideoScanner][RESTORED] video_id={vid} folder_path={normalized_root}")
                    except Exception as restore_error:
                        errors += 1
                        print(f"[VideoScanner][RESTORE_ERROR] video_id={vid} folder_path={normalized_root}: {restore_error}")
                count += 1
                dirs.clear()
            else:
                errors += 1

    hidden = 0
    if cancellation_requested():
        print(f"[VideoScanner][MISSING_HELD] library_id={library_id} reason=cancelled")
    elif walk_errors:
        print(f"[VideoScanner][MISSING_HELD] library_id={library_id} reason=walk_error count={len(walk_errors)}")
    else:
        hidden = _hide_unmatched_missing(moved_finder, library_path, library_id)

    library_elapsed_ms = int((time.perf_counter() - library_started_at) * 1000)
    print(
        "[VideoScanner][LIBRARY_SCAN_DONE] "
        f"library_id={library_id} "
        f"processed={count} "
        f"skipped={skipped} "
        f"errors={errors} "
        f"moved={len(moved_finder.moved_ids)} "
        f"hidden={hidden} "
        f"force={force} "
        f"elapsed_ms={library_elapsed_ms} "
        f"library_path={library_path}"
    )
    return count


class _MovedVideoFinder:
    """Match only one vanished course with the same complete relative episode set."""

    def __init__(self, library_path, rows):
        root = os.path.normpath(library_path)
        self.rows = [row for row in rows if not row.get('is_deleted') and
                     (os.path.normpath(row['folder_path']) == root or
                      os.path.normpath(row['folder_path']).startswith(root + os.sep))]
        # 숨긴 강좌의 경로. 이 경로로는 다른 강좌를 옮기지 않는다.
        self.hidden_paths = {os.path.normpath(str(row['folder_path'])) for row in rows if row.get('is_deleted')}
        self._missing = None
        self._old_signatures = {}
        self.moved_ids = set()
        self.held_ids = set()   # 옮기다 실패한 강좌: 이번 실행에서는 다시 옮기지도 숨기지도 않는다

    def missing(self):
        if self._missing is None:
            self._missing = [row for row in self.rows if not os.path.isdir(row['folder_path'])]
        return self._missing

    def unmatched_missing(self):
        return [row for row in self.missing() if row['id'] not in self.moved_ids and row['id'] not in self.held_ids]

    def _old_signature(self, row):
        """강좌마다 회차를 한 번만 읽는다(새 폴더마다 다시 읽으면 대량 이동에서 조회가 제곱으로 는다).
        {(상대 경로, 크기): 회차 id}. 같은 키가 둘이면 값은 None이고 그 강좌는 맞추지 않는다."""
        if row['id'] not in self._old_signatures:
            from repositories.video_repository import VideoRepository
            old_folder = os.path.normpath(row['folder_path'])
            signature = {}
            for episode in VideoRepository.get_video_episodes(row['id']):
                old_path = episode.get('file_path')
                if not old_path:
                    continue
                key = (os.path.relpath(os.path.normpath(old_path), old_folder),
                       int(episode.get('file_size') or 0))
                signature[key] = None if key in signature else int(episode['id'])
            self._old_signatures[row['id']] = signature
        return self._old_signatures[row['id']]

    def find(self, new_folder):
        from services.audiobook_scanner import _audio_signature

        candidates = [row for row in self.missing() if row['id'] not in self.moved_ids]
        if not candidates:
            return None
        new_signature = _audio_signature(new_folder, VIDEO_EXTENSIONS)
        new_keys = set(new_signature)
        matches = []
        for row in candidates:
            old_signature = self._old_signature(row)
            if old_signature and all(old_signature.values()) and new_keys.issuperset(old_signature):
                matches.append((row, [(episode_id, new_signature[key])
                                      for key, episode_id in old_signature.items()]))
        if len(matches) != 1 or matches[0][0]['id'] in self.held_ids:
            return None  # 없거나 애매하거나, 이번 실행에서 이미 옮기지 못한 강좌면 옮기지 않는다
        return matches[0]


def _hide_unmatched_missing(finder, library_path, library_id):
    """Hide missing courses only after a complete, reachable scan."""
    from repositories.video_repository import VideoRepository

    missing = finder.unmatched_missing()
    if not missing:
        return 0
    try:
        if not os.path.isdir(library_path):
            raise OSError('library root is not a directory')
        with os.scandir(library_path) as entries:
            if next(entries, None) is None:
                print(f"[VideoScanner][MISSING_HELD] library_id={library_id} reason=empty_or_unavailable_root missing={len(missing)}")
                return 0
    except OSError as error:
        print(f"[VideoScanner][MISSING_HELD] library_id={library_id} reason=library_unreachable missing={len(missing)} error={error}")
        return 0

    from services.scan_problem_service import is_mass_missing
    if is_mass_missing('video', library_id, len(missing), len(finder.rows)):
        print(f"[VideoScanner][MISSING_HELD] library_id={library_id} reason=mass_missing missing={len(missing)} total={len(finder.rows)}")
        return 0

    hidden = 0
    for row in missing:
        try:
            if VideoRepository.set_deleted(row['id'], True):
                hidden += 1
                print(f"[VideoScanner][MISSING_HIDDEN] video_id={row['id']} folder_path={row['folder_path']}")
        except Exception as error:
            print(f"[VideoScanner][MISSING_HIDE_ERROR] video_id={row['id']} folder_path={row['folder_path']}: {error}")
    return hidden
