# -*- coding: utf-8 -*-
import os
import posixpath
from decimal import Decimal, InvalidOperation
# pyrefly: ignore [missing-import]
from repositories.audiobook_repository import AudiobookRepository
from repositories.video_repository import VideoRepository
from repositories.book_repository import BookRepository
from repositories.media_detail_access import visible_media_detail
from utils.drive_helper import path_for_display
from utils.sort_helper import natural_sort_key
from utils.cover_helper import get_cover_image_with_t, resolve_series_cover, invalidate_series_cover_cache
from utils.redis_helper import redis_delete_pattern
from utils.permission_clause import build_library_permission_clause
from services.cover_storage_service import get_covers_dir
from repositories.series_metadata_utils import select_series_cover_row


def _series_book_display_title(book):
    title = (book.get('metadata_title') or '').strip()
    if title:
        return title

    title = book['title']
    file_path = path_for_display(book.get('file_path') or '').replace('\\', '/')
    if (book.get('file_format') or '').lower() == 'imgdir' and file_path:
        return posixpath.basename(posixpath.dirname(file_path)) or title
    if file_path:
        return posixpath.splitext(posixpath.basename(file_path))[0]
    return title


def _series_book_sort_key(book):
    """Sort explicit volume/chapter metadata before title-only fallbacks; zero is valid."""
    for field, upper_bound in (
        ('document_volume_index', 100000),
        ('document_number', 1000000),
    ):
        raw_value = book.get(field)
        if raw_value is None or not str(raw_value).strip():
            continue
        try:
            number = Decimal(str(raw_value))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if number.is_finite() and Decimal(0) <= number < Decimal(upper_bound):
            title = book.get('title') or ''
            return (0, number, natural_sort_key(title))

    title = book.get('title') or ''
    return (1, Decimal(0), natural_sort_key(title))


# album.yaml genres의 분류 머리말처럼 정보가 없는 값
_MUSIC_GENRE_NOISE = {'전체', 'all'}


def _music_year_and_genres(audiobook_row, lookup):
    """음악 앨범 상세 머리 정보 줄용 (발매 연도, 장르 문자열). album.yaml(발매일·장르) → 외부 조회 결과 순."""
    year = str(audiobook_row.get('premiered') or '')[:4]
    genres = []
    folder = audiobook_row.get('folder_path')
    if folder:
        from services.music_lyrics_service import load_album_yaml
        raw = (load_album_yaml(folder) or {}).get('genres')
        if isinstance(raw, list):
            genres = [str(g).strip() for g in raw if str(g).strip() and str(g).strip().lower() not in _MUSIC_GENRE_NOISE]
    if lookup:
        year = year or str(lookup.get('year') or '')[:4]
        if not genres and lookup.get('genres'):
            genres = [g.strip() for g in str(lookup['genres']).split(',') if g.strip()]
    return (year if year.isdigit() else ''), ', '.join(genres)


def save_book_detail_fields(db_type, series_name, fields, *, cover, library_id, anchor):
    from services.book_cover_uploads import write_book_metadata

    library_id = write_book_metadata(
        db_type, series_name, fields, cover=cover, library_id=library_id, anchor=anchor,
    )
    if db_type in ('general', 'adult'):
        from services.series_service import SeriesService

        SeriesService.invalidate_all_books_cache(db_type)
    invalidate_series_cover_cache(db_type=db_type, lib_id=library_id, series_name=series_name)
    invalidate_series_cover_cache(db_type=db_type)
    try:
        redis_delete_pattern(f"cache:history*:{db_type}:*")
        redis_delete_pattern(f"cache:recent_added*:{db_type}:*")
    except Exception as error:
        print(f"[BookDetailService WARNING] 레디스 캐시 소거 실패: {error}")


class BookDetailService:
    @staticmethod
    def get_media_detail(db_type, series_name, library_id='all', user_id=1, role=None, restrict_same_directory=True, representative_book_id=None, content_rating_max=None):
        result = BookDetailService.get_media_detail_result(
            db_type, series_name, library_id, user_id, role, restrict_same_directory,
            representative_book_id, content_rating_max)
        return result['meta'], result['books']

    @staticmethod
    def get_media_detail_result(db_type, series_name, library_id='all', user_id=1, role=None,
                              restrict_same_directory=True, representative_book_id=None, content_rating_max=None, opds_account=None):
        """Return the existing detail fields and the book-series availability code, when known."""
        if db_type == 'audiobook':
            audiobook_row = visible_media_detail(db_type, user_id, library_id, series_name, representative_book_id)

            if not audiobook_row:
                return {'meta': {'series_name': series_name, 'author': '-', 'publisher': '-',
                                 'summary': '등록된 오디오북이 없습니다.', 'cover_image': ''}, 'books': []}

            aid = audiobook_row['id']
            from services.category_service import CategoryService
            is_music = CategoryService.is_music_library(audiobook_row.get('library_id'))

            # 사용자 진행도
            prog_row = AudiobookRepository.get_audiobook_progress(aid, user_id)
            current_track_id = prog_row['current_track_id'] if prog_row else None
            current_time = prog_row['current_time'] if prog_row else 0.0
            total_progress_pct = prog_row['total_progress_pct'] if (prog_row and 'total_progress_pct' in prog_row) else 0.0
            is_completed = prog_row['is_completed'] if (prog_row and 'is_completed' in prog_row) else 0

            # 트랙 목록
            track_rows = AudiobookRepository.get_audiobook_tracks(aid)
            track_progress = AudiobookRepository.get_audiobook_track_progress(aid, user_id)
            current_track_number = None
            if current_track_id is not None:
                current_track = next((row for row in track_rows if int(row['id']) == int(current_track_id)), None)
                if current_track:
                    current_track_number = int(current_track.get('track_number') or 0)

            meta = {
                'id': aid,
                'series_name': audiobook_row['title'],
                'series_alias': '',
                'author': audiobook_row['author'] or '-',
                'isbn': '',
                'web_id': audiobook_row['web_id'] or '',
                'publisher': audiobook_row['publisher'] or '-',
                'code': audiobook_row['code'] or '',
                'ratings': audiobook_row['ratings'] or 0.0,
                'summary': audiobook_row['description'] or audiobook_row['author_intro'] or '등록된 설명이 없습니다.',
                # 목록/대시보드와 같이 updated_at으로 주소를 바꿔, 표지를 바꾼 뒤 브라우저 캐시(1일)가 옛 표지를 보여 주지 않게 한다
                'cover_image': get_cover_image_with_t(f"/api/media/audiobooks/{aid}/cover", audiobook_row.get('updated_at')),
                'total_duration': audiobook_row['total_duration'] or 0.0,
                'total_tracks': audiobook_row['total_tracks'] or len(track_rows),
                'file_type': audiobook_row['file_type'] or 'multi',
                'is_favorite': audiobook_row['is_favorite'] or 0,
                'current_track_id': current_track_id,
                'current_time': current_time,
                'total_progress_pct': total_progress_pct,
                'is_completed': is_completed,
                'is_music': is_music,
                'metadata_locked': int(audiobook_row.get('metadata_locked') or 0)
            }
            if is_music:
                # album.yaml이 없던 앨범: 외부 조회 결과(플러그인 폴백)를 빈 칸에만 채운다
                from services.music_lookup_service import get_found_lookup
                lookup = get_found_lookup(aid)
                if lookup:
                    if meta['author'] in ('', '-') and lookup.get('artist'):
                        meta['author'] = lookup['artist']
                    if not (audiobook_row['description'] or audiobook_row['author_intro']) and lookup.get('summary'):
                        meta['summary'] = lookup['summary']
                    meta['music_lookup'] = {k: lookup.get(k) for k in ('source', 'year', 'genres', 'source_url')}
                # 상세 머리 정보 줄용: 발매 연도·장르 (album.yaml → 외부 조회 결과)
                meta['music_year'], meta['music_genres'] = _music_year_and_genres(audiobook_row, lookup)

            books_list = []
            for t in track_rows:
                dur_sec = t['duration'] or 0.0
                mins = int(dur_sec // 60)
                secs = int(dur_sec % 60)
                # 원격 카테고리는 재생하기 전엔 길이를 모른다(스캔이 파일을 열지 않음) - 00:00 대신 '-'
                time_str = '-' if dur_sec <= 0 else f"{mins:02d}:{secs:02d}"
                saved_track_progress = track_progress.get(int(t['id']))
                if is_completed:
                    track_progress_pct = 100.0
                    is_track_completed = 1
                elif saved_track_progress:
                    track_progress_pct = float(saved_track_progress.get('progress_pct') or 0.0)
                    is_track_completed = 1 if track_progress_pct >= 95.0 else 0
                elif current_track_number is not None and int(t.get('track_number') or 0) < current_track_number:
                    track_progress_pct = 100.0
                    is_track_completed = 1
                elif current_track_id is not None and int(t['id']) == int(current_track_id) and float(dur_sec or 0.0) > 0:
                    track_progress_pct = min(100.0, (float(current_time or 0.0) / float(dur_sec)) * 100.0)
                    is_track_completed = 1 if track_progress_pct >= 95.0 else 0
                else:
                    track_progress_pct = 0.0
                    is_track_completed = 0

                books_list.append({
                    'id': t['id'],
                    'audiobook_id': aid,
                    'track_number': t['track_number'],
                    'track_code': t['track_code'] or str(t['track_number']),
                    # 음악 카테고리는 태그(없으면 파일명에서 만든) 곡 제목/아티스트를 보여준다
                    'title': (t.get('title') if is_music else None) or t['filename'],
                    'artist': t.get('artist') if is_music else None,
                    'file_format': t['format'] or 'mp3',
                    'duration': dur_sec,
                    'time_str': time_str,
                    'track_progress_pct': track_progress_pct,
                    'is_track_completed': is_track_completed,
                    'file_size': t['file_size'] or 0,
                    'file_path': t['file_path'],
                    'total_pages': mins if mins > 0 else 1,
                    # 음악: 곡마다 원래 앨범이 다를 수 있어(차트 모음) 곡 파일의 내장 아트를 쓴다
                    'cover_image': f"/api/media/audiobooks/{aid}/tracks/{t['id']}/cover" if is_music else meta['cover_image'],
                    'is_completed': 1 if prog_row and prog_row['is_completed'] else 0,
                    'is_favorite': meta['is_favorite'],
                })

            return {'meta': meta, 'books': books_list}

        if db_type == 'video':
            video_row = visible_media_detail(db_type, user_id, library_id, series_name, representative_book_id)

            if not video_row:
                return {'meta': {'series_name': series_name, 'author': '-', 'publisher': '-',
                                 'summary': '등록된 영상 강좌가 없습니다.', 'cover_image': ''}, 'books': []}

            vid = video_row['id']

            # 사용자 진행도
            prog_row = VideoRepository.get_video_progress(vid, user_id)
            current_episode_id = prog_row['current_episode_id'] if prog_row else None
            current_time = prog_row['current_time'] if prog_row else 0.0
            total_progress_pct = prog_row['total_progress_pct'] if (prog_row and 'total_progress_pct' in prog_row) else 0.0
            is_completed = prog_row['is_completed'] if (prog_row and 'is_completed' in prog_row) else 0

            # 에피소드 목록
            episode_rows = VideoRepository.get_video_episodes(vid)
            episode_progress = VideoRepository.get_video_episode_progress_map(vid, user_id)

            meta = {
                'id': vid,
                'series_name': video_row['title'],
                'series_alias': '',
                'author': '-',
                'isbn': '',
                'web_id': video_row['web_id'] or '',
                'publisher': '-',
                'code': video_row['web_id'] or '',
                'ratings': 0.0,
                'summary': video_row['description'] or '등록된 설명이 없습니다.',
                'genre': video_row['genres'] or '',
                'tags': '',
                'cover_image': get_cover_image_with_t(f"/api/media/videos/{vid}/cover", video_row.get('updated_at')),
                'total_duration': video_row['total_duration'] or 0.0,
                'total_episodes': video_row['total_episodes'] or len(episode_rows),
                'is_favorite': video_row['is_favorite'] or 0,
                'current_episode_id': current_episode_id,
                'current_time': current_time,
                'total_progress_pct': total_progress_pct,
                'is_completed': is_completed,
                'metadata_locked': 0
            }

            books_list = []
            for ep in episode_rows:
                dur_sec = ep['duration'] or 0.0
                mins = int(dur_sec // 60)
                secs = int(dur_sec % 60)
                time_str = f"{mins:02d}:{secs:02d}"
                saved_ep_progress = episode_progress.get(int(ep['id']))
                if is_completed:
                    ep_progress_pct = 100.0
                    is_ep_completed = 1
                elif saved_ep_progress:
                    ep_progress_pct = float(saved_ep_progress.get('progress_pct') or 0.0)
                    is_ep_completed = 1 if ep_progress_pct >= 95.0 else 0
                elif current_episode_id is not None and int(ep['id']) == int(current_episode_id) and float(dur_sec or 0.0) > 0:
                    ep_progress_pct = min(100.0, (float(current_time or 0.0) / float(dur_sec)) * 100.0)
                    is_ep_completed = 1 if ep_progress_pct >= 95.0 else 0
                else:
                    ep_progress_pct = 0.0
                    is_ep_completed = 0

                books_list.append({
                    'id': ep['id'],
                    'video_id': vid,
                    'episode_number': ep['episode_number'],
                    'episode_code': ep['episode_code'] or '',
                    'title': ep['title'] or ep['filename'],
                    'file_format': ep['format'] or 'mp4',
                    'duration': dur_sec,
                    'time_str': time_str,
                    'premiered': ep['premiered'] or '',
                    'episode_progress_pct': ep_progress_pct,
                    'is_episode_completed': is_ep_completed,
                    'file_size': ep['file_size'] or 0,
                    'file_path': ep['file_path'],
                    'cover_image': meta['cover_image'],
                    'is_completed': 1 if prog_row and prog_row['is_completed'] else 0,
                    'is_favorite': meta['is_favorite'],
                    'has_subtitle': 1 if ep['subtitle_path'] else 0,
                })

            return {'meta': meta, 'books': books_list}

        # 권한 제어 절 정보 결정
        perm_clause, perm_params = build_library_permission_clause(user_id, role, alias='books')
        perm_clause_b, _ = build_library_permission_clause(user_id, role, alias='b')

        def _comparison_dir(path, file_format):
            normalized = (path or '').replace('\\', '/')
            if not normalized:
                return ''
            if str(file_format or '').lower() == 'imgdir' and normalized.endswith('/__folder__.imgdir'):
                return os.path.dirname(os.path.dirname(path))
            return os.path.dirname(path)

        anchor_dir = None
        requested = bool(series_name)

        if representative_book_id:
            try:
                rep_id_int = int(representative_book_id)
                requested = requested or rep_id_int > 0
                rep_row = BookRepository.get_representative_book_info(db_type, rep_id_int, perm_clause, perm_params)
                if rep_row:
                    series_name = rep_row['series_name'] or series_name
                    library_id = rep_row['library_id'] if rep_row['library_id'] is not None else library_id
                    anchor_dir = _comparison_dir(rep_row['file_path'], rep_row['file_format'])
            except (ValueError, TypeError):
                pass

        if series_name:
            series_name = BookRepository.resolve_series_name_by_alias(db_type, series_name, perm_clause, perm_params)

        if opds_account is not None:
            from repositories.opds_visibility import visible_series_book_ids
            allowed = visible_series_book_ids(db_type, opds_account, library_id, series_name)
            if not allowed:
                return {'meta': {}, 'books': [], 'error_code': 'series_not_found'}
            # Only integer primary keys returned by this account's scoped SQL reach these clauses.
            ids = ','.join(str(int(book_id)) for book_id in allowed)
            perm_clause += f' AND books.id IN ({ids})'
            perm_clause_b += f' AND b.id IN ({ids})'

        if not library_id or library_id in ('all', 'history', 'favorite', 'home'):
            resolved_lib_id = BookRepository.resolve_series_library_id(db_type, series_name, perm_clause, perm_params)
            if resolved_lib_id:
                library_id = resolved_lib_id

        use_lib_filter = library_id and library_id not in ('all', 'history', 'favorite', 'home')

        def in_folder(rows, folder):
            if not folder:
                return rows
            return [row for row in rows if _comparison_dir(row['file_path'], row['file_format']) == folder]

        # A moved representative still has the existing empty-detail response.
        # A known folder must pass the rating check for that edition.
        books_rows = BookRepository.get_books_by_series_detail(db_type, series_name, library_id, user_id, perm_clause_b, perm_params)
        series_exists = bool(books_rows)
        if restrict_same_directory and anchor_dir:
            books_rows = in_folder(books_rows, anchor_dir)
        if db_type in ('general', 'adult') and content_rating_max is not None and books_rows:
            try:
                max_level = max(0, min(20, int(content_rating_max)))
            except (TypeError, ValueError):
                max_level = 18
            from services.series_service import _filter_rows_by_content_rating
            books_rows = _filter_rows_by_content_rating(db_type, books_rows, max_level)
            if not books_rows:
                result = {'meta': {}, 'books': []}
                if requested:
                    result['error_code'] = 'series_not_found'
                return result

        # Default to the first visible directory when the caller did not select one.
        if restrict_same_directory and not anchor_dir and books_rows:
            first = books_rows[0]
            books_rows = in_folder(books_rows, _comparison_dir(first['file_path'], first['file_format']))

        book_ids = {row['id'] for row in books_rows}
        meta_row = BookRepository.get_series_meta(
            db_type, series_name, library_id, perm_clause, perm_params, book_ids=book_ids,
        ) if book_ids else None
        latest_updated = max(
            (row['cover_updated_at'] for row in books_rows if row.get('cover_updated_at')),
            key=str,
            default=None,
        )
        covers_dir = get_covers_dir()

        # library_id 정보 결정
        lib_id = None
        if use_lib_filter:
            lib_id = library_id
        elif books_rows:
            for b in books_rows:
                if b['library_id']:
                    lib_id = b['library_id']
                    break

        # 대표 커버는 권 번호가 1인 책을 우선하고, 없으면 가장 앞선 권의 표지를 사용한다.
        cover_row = select_series_cover_row(books_rows)
        artwork_anchor_id = cover_row['id'] if cover_row else (books_rows[0]['id'] if books_rows else None)

        # 대표 커버 이미지 매핑 및 실존 여부 확인 (Fallback 적용)
        final_cover = resolve_series_cover(
            series_name=series_name,
            lib_id=lib_id,
            db_cover=cover_row.get('cover_image') if cover_row else None,
            covers_dir=covers_dir,
            conn=None,
            candidates_rows=books_rows,
            db_type=db_type,
        ) if books_rows else None

        # 배너는 표지처럼 대체 후보를 뒤지지 않는다(공유 드라이브 도서관리 담당자 합의 범위 -
        # 필수 아님) - 시리즈 내 아무 권이나 배너가 있으면 그걸 대표 배너로 사용
        banner_row = next((b for b in books_rows if b.get('banner_image')), None)
        final_banner = banner_row['banner_image'] if banner_row else None
        banner_updated = banner_row['banner_updated_at'] if banner_row else None

        def _val(row, key, default=''):
            return row[key] if row and row[key] else default

        meta = {
            'series_name': series_name,
            'series_alias': _val(meta_row, 'series_alias', ''),
            'localized_series': next((b.get('localized_series') for b in books_rows if b.get('localized_series')), ''),
            'author'   : _val(meta_row, 'author',    '-'),
            'translator': _val(meta_row, 'translator', ''),
            'isbn'     : _val(meta_row, 'isbn',      ''),
            'web_id'   : '',
            'publisher': _val(meta_row, 'publisher', '-'),
            'link'     : _val(meta_row, 'link',       ''),
            'score'    : _val(meta_row, 'score',       0),
            'summary'  : _val(meta_row, 'summary', '등록된 설명이 없습니다.'),
            'genre'    : _val(meta_row, 'genre',      ''),
            'tags'     : _val(meta_row, 'tags',       ''),
            'books_lv' : _val(meta_row, 'books_lv',   ''),
            'publication_status': _val(meta_row, 'publication_status', ''),
            'cover_artist': _val(meta_row, 'cover_artist', ''),
            'teams'    : _val(meta_row, 'teams',      ''),
            'locations': _val(meta_row, 'locations',  ''),
            'characters': _val(meta_row, 'characters', ''),
            'metadata_locked': meta_row.get('metadata_locked', 0) if meta_row else (1 if any(b.get('metadata_locked', 0) == 1 for b in books_rows) else 0),
            'cover_image': get_cover_image_with_t(final_cover, latest_updated, kind=db_type,
                book_id=artwork_anchor_id),
            'banner_image': get_cover_image_with_t(final_banner, banner_updated, kind=db_type,
                book_id=banner_row['id'], role='banner') if banner_row else ''
        }

        # 그리드 카드 대신 상세화면 헤더에서만 "메타데이터 미연결"을 표시하기로 했으므로
        # (그리드에서는 카드 개수가 많아 시각적 잡음이 컸음), 시리즈 목록 조회의
        # book_metadata_exists_sql()과 동일한 판정 기준(제목/경로/커버/잠금 필드 제외)을
        # 여기서도 그대로 따른다 - 이미 로드된 meta_row 하나만 보면 된다(대표 메타 행이
        # summary 채워진 쪽을 우선 선택하므로, 그 행에 값이 하나도 없으면 시리즈 전체에
        # 실제 메타데이터가 없다고 봐도 무방하다).
        _metadata_fields = (
            'author', 'translator', 'isbn', 'publisher', 'link', 'summary', 'genre', 'tags',
            'books_lv', 'publication_status', 'cover_artist', 'teams', 'locations',
            'characters', 'series_alias',
        )
        meta['has_metadata'] = 1 if meta_row and (
            any(str(meta_row.get(field) or '').strip() not in ('', '등록된 설명이 없습니다.') for field in _metadata_fields)
            or float(meta_row.get('score') or 0) != 0
        ) else 0

        from services.content_rating_service import ContentRatingService
        effective_level = ContentRatingService.compute_effective_level(meta['books_lv'], meta['genre'], meta['tags'])
        effective_level = max([effective_level] + [int(b.get('series_level') or 0) for b in books_rows])
        meta['content_rating_level'] = effective_level
        meta['content_rating_label'] = ContentRatingService.get_level_label(effective_level)

        # publication_status(연재상태)는 원본 코드(0/1/2)로 저장되며(tools/scanner/metadata/kavita_yaml.py
        # 참고), 값이 없거나 인식되지 않는 코드(3 이상 등 향후 소스 추가분)는 "알 수 없음"으로 표시한다.
        meta['publication_status_label'] = {'0': '연재', '1': '휴재', '2': '완결'}.get(meta['publication_status'], '알 수 없음')

        books_list = []
        for b in books_rows:
            clean_title = _series_book_display_title(b)
            file_format = (b['file_format'] or '').lower()
                
            total_pages = b['total_pages'] or 0
            has_offsets_val = b.get('has_offsets', 0)
            if total_pages > 0 or (b.get('file_format') or '').lower() not in ('zip', 'cbz'):
                has_offsets_val = 1

            books_list.append({
                'id'          : b['id'],
                'title'       : clean_title,
                'title_alias' : b.get('title_alias', '') or '',
                'file_format' : b['file_format'],
                'total_pages' : total_pages,
                'has_offsets' : has_offsets_val,
                'cover_image' : get_cover_image_with_t(b['cover_image'], b['cover_updated_at'], kind=db_type, book_id=b['id']),
                'file_path'   : b['file_path'] or '',
                'pages_read'  : b['pages_read']  or 0,
                'is_completed': b['is_completed'] or 0,
                'is_favorite' : b['is_favorite'] or 0,
                'last_read_at': b['last_read_at'] or '',
                'metadata_locked': b.get('metadata_locked', 0),
                'cover_align': b.get('cover_align') or 'center',
                'document_volume_index': '' if b.get('document_volume_index') is None else str(b.get('document_volume_index')),
                'document_number': '' if b.get('document_number') is None else str(b.get('document_number')),
            })
        
        from services.series_coverage import coverage, resolve_status_label
        meta.update(coverage(books_rows, meta.get('publication_status')))
        meta['publication_status_label'] = resolve_status_label(
            books_rows, meta.get('publication_status'), book_count=len(books_rows))
        books_list.sort(key=_series_book_sort_key)
        result = {'meta': meta, 'books': books_list}
        if requested and not series_exists:
            result['error_code'] = 'series_not_found'
        return result

    @staticmethod
    def update_media_detail(db_type, series_name, author, isbn, publisher, summary, link, genre='', tags='', cover_file=None, series_alias=None, books_lv=None, publication_status=None, audiobook_id=None,
                            library_id=None, representative_book_id=None):
        import hashlib
        from utils.i18n import _t

        if db_type == 'audiobook':
            dest_path = None
            previous_poster = None
            if audiobook_id:
                previous_poster = (AudiobookRepository.get_audiobook_by_id(int(audiobook_id)) or {}).get('poster')
            if cover_file:
                # poster는 커버 캐시(/api/media/audiobooks/<id>/cover)가 읽는 로컬 경로여야 한다.
                # 캐시·ETag가 경로 기준이라 올릴 때마다 내용 해시로 새 파일명을 쓴다.
                data = cover_file.read()
                target_covers_dir = os.path.join(get_covers_dir(), 'audiobook')
                os.makedirs(target_covers_dir, exist_ok=True)
                owner = f"id{int(audiobook_id)}" if audiobook_id else hashlib.md5(series_name.encode('utf-8')).hexdigest()[:12]
                dest_path = os.path.join(target_covers_dir, f"audiobook_{owner}_{hashlib.sha1(data).hexdigest()[:12]}.jpg")
                if not os.path.isfile(dest_path):
                    from tempfile import NamedTemporaryFile
                    pending = NamedTemporaryFile(dir=target_covers_dir, delete=False)
                    try:
                        with pending:
                            pending.write(data)
                        os.replace(pending.name, dest_path)
                    finally:
                        if os.path.exists(pending.name):
                            os.unlink(pending.name)

            AudiobookRepository.update_media_detail(series_name, author, isbn, publisher, summary,
                                                    poster=dest_path, audiobook_id=audiobook_id)
            # 예전에 올린 수동 표지 파일 정리 (폴더 이미지 등 라이브러리 쪽 파일은 건드리지 않는다)
            if dest_path and previous_poster and os.path.normpath(previous_poster) != os.path.normpath(dest_path) \
                    and os.path.dirname(os.path.normpath(previous_poster)) == os.path.normpath(target_covers_dir):
                try:
                    os.remove(previous_poster)
                except OSError:
                    pass

            # In-Memory 및 Redis 캐시 파기
            try:
                invalidate_series_cover_cache(db_type='audiobook', lib_id=None, series_name=series_name)
                redis_delete_pattern("cache:history*:audiobook:*")
                redis_delete_pattern("cache:recent_added*:audiobook:*")
            except Exception as cache_err:
                print(f"[BookDetailService WARNING] 오디오북 레디스 캐시 소거 실패: {cache_err}")

            return True, _t('api.msg_book_metadata_saved', series=series_name)

        from services.book_cover_uploads import MetadataValidationError
        try:
            save_book_detail_fields(
                db_type, series_name, dict(author=author, isbn=isbn, publisher=publisher, summary=summary,
                                           link=link, genre=genre, tags=tags, books_lv=books_lv,
                                           series_alias=series_alias, publication_status=publication_status),
                cover=cover_file, library_id=library_id, anchor=representative_book_id,
            )

            return True, _t('api.msg_book_metadata_saved', series=series_name)
        except MetadataValidationError as error:
            return False, str(error)
