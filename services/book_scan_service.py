# -*- coding: utf-8 -*-
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from repositories.book_scan_repository import BookScanRepository
from repositories.category_lifecycle import LibraryNotWritable, library_writable
from utils.redis_helper import redis_delete_pattern
from utils.i18n import _t
from tools.scanner import (
    merge_local_metadata,
    extract_cover_from_b64,
    get_series_cover_fallback,
    parse_comicinfo_from_cbz,
)
from tools.scanner.metadata import merge_metadata_links, parse_embedded_metadata, merge_embedded_metadata
from utils.series_paths import is_book_format_folder, title_for_format_folder

# 문서(PDF) 표지 일괄 추출 제한 시간: PDF 파서가 멈추면 큐 워커가 영구히 붙잡히므로 상한을 둔다.
_DOCUMENT_SCAN_BASE_TIMEOUT_SECONDS = 300
_DOCUMENT_SCAN_PER_BOOK_TIMEOUT_SECONDS = 180
_DOCUMENT_SCAN_MAX_TIMEOUT_SECONDS = 3600

_COMICINFO_SINGLE_BOOK_FIELDS = (
    'title', 'author', 'translator', 'isbn', 'uci', 'localized_series', 'cover_artist', 'teams', 'locations',
    'characters', 'publisher', 'summary', 'release_date', 'genre', 'tags',
    'books_lv', 'link', 'document_series_name', 'document_volume_index',
    'document_number', 'document_volume_count',
)


def _cover_digest(cover):
    if not cover or cover == 'NO_COVER':
        return None
    from services.cover_storage_service import get_covers_dir
    root = Path(get_covers_dir()).resolve()
    try:
        path = (root / cover).resolve()
        if not path.is_relative_to(root):
            return None
        with path.open('rb') as reader:
            data = reader.read(8 * 1024 * 1024 + 1)
    except OSError:
        return None
    return hashlib.sha256(data).digest() if 0 < len(data) <= 8 * 1024 * 1024 else None


def _scan_metadata_changed(db_type, book_id, series_name, cover, metadata):
    import database
    fields = dict.fromkeys(_COMICINFO_SINGLE_BOOK_FIELDS + ('publication_status', 'score'))
    fields.pop('uci', None)
    fields['title'] = 'metadata_title'
    candidates = {
        column or field: metadata.get(field)
        for field, column in fields.items()
        if metadata.get(field) not in (None, '') and (field != 'score' or metadata[field] != 0)
    }
    columns = ', '.join(['series_name', 'metadata_locked', *candidates])
    with database.connection(db_type) as conn:
        cursor = conn.cursor()
        cursor.execute(f'SELECT {columns} FROM books WHERE id=? AND COALESCE(is_deleted,0)=0', (book_id,))
        row = cursor.fetchone()
        if row is None:
            raise BookScanRequestError('book_not_found')
        if series_name and row['series_name'] != series_name:
            return True
        if int(row['metadata_locked'] or 0):
            return False
        if cover:
            return True
        if any(str(row[key]) != str(value) and row[key] != value for key, value in candidates.items()):
            return True
        if metadata.get('uci'):
            cursor.execute('SELECT value FROM settings WHERE `key`=?', (f'book:uci:{book_id}',))
            stored_uci = cursor.fetchone()
            return not stored_uci or stored_uci['value'] != metadata['uci']
    return False


class BookScanRequestError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _reject_book_scan(code, detail, raise_on_error):
    if raise_on_error:
        raise BookScanRequestError(code)
    return False, detail, None


def _merge_comicinfo_metadata(target, comicinfo):
    """Use archive metadata only for fields not supplied by a folder sidecar."""
    if not isinstance(target, dict) or not isinstance(comicinfo, dict):
        return
    for key in _COMICINFO_SINGLE_BOOK_FIELDS:
        value = comicinfo.get(key)
        if not value:
            continue
        if key == 'link':
            target[key] = merge_metadata_links(target.get(key, ''), value)
        elif key == 'books_lv':
            # ComicInfo carries the rating for this exact volume; retain it
            # over folder-wide Kavita data and provider metadata.
            target[key] = value
        elif not target.get(key):
            target[key] = value


def _document_scan_timeout(book_count):
    return min(
        _DOCUMENT_SCAN_MAX_TIMEOUT_SECONDS,
        _DOCUMENT_SCAN_BASE_TIMEOUT_SECONDS + _DOCUMENT_SCAN_PER_BOOK_TIMEOUT_SECONDS * max(1, int(book_count)),
    )


def _has_cover_file(covers_dir, cover):
    if not cover or cover == 'NO_COVER':
        return False
    path = os.path.join(covers_dir, cover)
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


from services.scan_cancellation import DocumentScanPaused
from services.scan_delivery import child_environment, selected_scan


def _run_document_scan(command, base_dir, timeout, check_shutdown):
    options = {
        'cwd': base_dir,
        'stdout': subprocess.DEVNULL,
        'stderr': subprocess.DEVNULL,
        **child_environment(),
    }
    if check_shutdown is None:
        return subprocess.run(command, timeout=timeout, check=False, **options).returncode, False

    if check_shutdown():
        return None, True
    deadline = time.monotonic() + timeout
    with subprocess.Popen(command, **options) as process:
        while True:
            if check_shutdown():
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    return process.wait(timeout=3), True
                except subprocess.TimeoutExpired:
                    process.kill()
                    return process.wait(), True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                process.kill()
                process.wait()
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                code = process.wait(timeout=min(0.25, remaining))
                return code, code == 10 or check_shutdown()
            except subprocess.TimeoutExpired:
                continue


class BookScanService:
    @staticmethod
    def scan_document_books(db_type, book_ids, task_id=None, *, check_shutdown=None):
        """선택한 PDF 표지를 격리된 프로세스 한 번으로 추출하고 끝날 때까지 기다린다.

        PDF 파서는 OOM/세그폴트 위험 때문에 API/큐 워커 안에서 직접 돌리지 않는다. 예전에는 권마다
        detached 프로세스를 띄우고 곧바로 성공을 보고해서, 시리즈 스캔 시 PDF 수만큼 프로세스가 동시에
        뜨고 결과는 확인되지 않았다. 여기서는 lazy_scanner 한 개가 모든 권을 순차 처리하고, 종료 후
        권마다 작업자가 확인한 표지 경로가 현재 DB와 실제 파일에 일치하는지 확인한다.
        반환: (전부 성공 여부, 메시지, {book_id: 표지 경로 또는 None})
        """
        ids = []
        for raw_id in book_ids or ():
            try:
                book_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if book_id > 0 and book_id not in ids:
                ids.append(book_id)
        if not ids:
            return False, 'PDF 표지 스캔에 유효한 도서 ID가 없습니다.', {}
        if db_type not in ('general', 'adult', 'audiobook'):
            return False, f'지원하지 않는 도서 데이터베이스입니다: {db_type}', {}

        from services.cover_storage_service import get_covers_dir
        covers_dir = get_covers_dir()

        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script_path = os.path.join(base_dir, 'tools', 'lazy_scanner.py')
        command = [
            sys.executable, script_path,
            '--book-ids', *[str(book_id) for book_id in ids],
            '--db-type', str(db_type),
            '--force-document-covers',
        ]
        if task_id is not None:
            command.extend(['--task-id', str(int(task_id))])

        print(f"[BookScanService] 문서 표지 격리 스캔 시작: IDs={ids}, DB={db_type}")
        returncode = None
        timed_out = False
        paused = False
        reported = {}
        try:
            with tempfile.TemporaryDirectory(prefix='kiwiki-document-covers-') as temp_dir:
                result_path = os.path.join(temp_dir, 'covers.json')
                returncode, paused = _run_document_scan(
                    [*command, '--document-cover-results', result_path], base_dir,
                    _document_scan_timeout(len(ids)), check_shutdown,
                )
                if (returncode == 0 or paused) and os.path.isfile(result_path):
                    with open(result_path, encoding='utf-8') as result_file:
                        reported = json.load(result_file)
        except subprocess.TimeoutExpired:
            timed_out = True
            print(f"[BookScanService ERROR] 문서 표지 격리 스캔이 제한 시간을 넘겨 종료했습니다: IDs={ids}")
        except Exception as error:
            message = f'PDF 격리 스캐너 실행 실패: {error}'
            print(f"[BookScanService ERROR] {message}")
            return False, message, {book_id: None for book_id in ids}

        outcomes = {}
        for book_id in ids:
            try:
                book = BookScanRepository.get_book_basic_info_raw(db_type, book_id)
                cover = reported.get(str(book_id))
                if (cover and book and book.get('cover_image') == cover
                        and _has_cover_file(covers_dir, cover)):
                    outcomes[book_id] = cover
                    # 격리 스캐너가 books를 갱신하지만, 시리즈 대표 표지는 동기 스캔 경로처럼 함께 맞춘다.
                    try:
                        BookScanRepository.update_book_scanned_metadata(
                            db_type, book_id, book.get('series_name') or '', cover,
                            {'author': '', 'publisher': '', 'link': '', 'score': 0,
                             'summary': '', 'release_date': ''},
                            library_id=book.get('library_id'),
                        )
                    except Exception as sync_error:
                        print(f"[BookScanService WARNING] 시리즈 표지 동기화 실패 (book_id={book_id}): {sync_error}")
                else:
                    outcomes[book_id] = None
            except Exception as check_error:
                print(f"[BookScanService WARNING] 문서 표지 결과 확인 실패 (book_id={book_id}): {check_error}")
                outcomes[book_id] = None

        try:
            redis_delete_pattern(f"cache:recent_added*:{db_type}:*")
            redis_delete_pattern(f"cache:history*:{db_type}:*")
        except Exception as cache_error:
            print(f"[BookScanService WARNING] 레디스 캐시 소거 실패: {cache_error}")

        if paused:
            raise DocumentScanPaused(outcomes)
        successful_count = sum(1 for cover in outcomes.values() if cover)
        message = (
            f'EPUB/PDF 표지 스캔 완료 · 표지 확인 {successful_count}/{len(ids)}권 '
            f'(표지 추출 {successful_count}/{len(ids)}권)'
        )
        if timed_out:
            message += ' (제한 시간 초과로 중단됨)'
        elif returncode not in (0, None):
            message += f' (격리 스캐너 종료 코드 {returncode})'
        return successful_count == len(ids), message, outcomes

    @staticmethod
    def scan_single_audiobook(audiobook_id, *, raise_on_error=False):
        """오디오북 한 권(폴더)을 즉시 재스캔한다. 일반 스캔은 음원 구성이 그대로인 폴더를 건너뛰므로
        metadata.json·표지만 바뀐 책은 이 경로로 갱신한다."""
        from repositories.audiobook_repository import AudiobookRepository
        from services.audiobook_scanner import scan_and_save_audiobook_folder
        audiobook = AudiobookRepository.get_audiobook_by_id(audiobook_id)
        if not audiobook:
            return _reject_book_scan("book_not_found", "존재하지 않는 오디오북입니다.", raise_on_error)
        folder_path = audiobook.get('folder_path') or ''
        if not os.path.isdir(folder_path):
            return _reject_book_scan("book_source_missing", f"서버에 오디오북 폴더가 존재하지 않습니다: {folder_path}", raise_on_error)
        saved_id = scan_and_save_audiobook_folder(folder_path, audiobook.get('library_id'))
        if not saved_id:
            return _reject_book_scan("book_scan_incomplete", "오디오북 스캔에 실패했습니다. 알림센터에서 원인을 확인하세요.", raise_on_error)
        title = audiobook.get('title') or os.path.basename(folder_path)
        return True, _t('api.scan_request.audiobook_scanned', title=title), None

    @staticmethod
    @selected_scan
    def scan_single_book(db_type, book_id, *, raise_on_error=False, outcome=None):
        """지정 도서의 메타데이터를 동기화하고, 가능한 표지와 로컬 오프셋도 갱신합니다."""
        print(f"[BookScanService] 단일 도서 스캔 요청 시작: DB={db_type}, ID={book_id}")
        if db_type == 'audiobook':
            return BookScanService.scan_single_audiobook(book_id, raise_on_error=raise_on_error)
        # 방금 폴더에 넣은 cover.jpg 등을 이번 즉시 스캔이 바로 보도록 폴더 표지 조회 캐시를 비운다.
        from tools.scanner.folder_image import clear_folder_listing_cache
        clear_folder_listing_cache()
        try:
            # 1. 도서 기본 정보 조회
            book = BookScanRepository.get_book_basic_info_raw(db_type, book_id)
            if not book:
                print(f"[BookScanService ERROR] DB에서 book_id={book_id}를 찾을 수 없습니다.")
                return _reject_book_scan("book_not_found", "존재하지 않는 도서입니다.", raise_on_error)
                
            file_path = book['file_path']
            library_id = book['library_id']
            series_name = book['series_name']
            file_format = book['file_format']
            print(f"[BookScanService] 대상 도서 매칭 성공: Title='{book['title']}', Path='{file_path}'")
            # 삭제·이동 중인 서재의 책은 파일을 받거나 표지를 뽑기 전에 멈춘다. 쓰기 직전에도 다시 확인한다.
            if library_id is not None and not library_writable(db_type, library_id):
                raise LibraryNotWritable()

            from utils.drive_helper import is_remote_path
            is_remote_file = is_remote_path(file_path, book.get('library_is_remote'))
            
            original_file_path = file_path
            is_imgdir = (file_format == 'imgdir') or file_path.lower().endswith('.imgdir')

            from utils.drive_helper import is_gdrive_url
            if is_gdrive_url(file_path):
                from utils.drive_helper import resolve_gdrive_local_path
                resolved = resolve_gdrive_local_path(file_path)
                if resolved == file_path:
                    print(f"[BookScanService ERROR] gdrive 원격 파일 다운로드 실패: {file_path}")
                    return _reject_book_scan("book_source_unavailable", "원격(Google Drive) 파일을 받아오지 못했습니다.", raise_on_error)
                file_path = check_path = resolved
            else:
                # 가상 책(imgdir)인 경우 __folder__.imgdir 파일은 존재하지 않으므로 부모 폴더가 존재하는지 검증합니다.
                check_path = os.path.dirname(file_path) if is_imgdir else file_path

            if not is_remote_file and not os.path.exists(check_path):
                print(f"[BookScanService ERROR] 물리 파일/디렉토리가 경로에 존재하지 않음: {check_path}")
                return _reject_book_scan("book_source_missing", f"서버에 물리 파일/디렉토리가 경로에 존재하지 않습니다: {check_path}", raise_on_error)

            # PDF는 파서가 세그폴트/OOM을 일으킬 수 있어 API/큐 워커 안에서 직접 열지 않고, 격리된
            # lazy_scanner 프로세스가 끝날 때까지 기다린 실제 결과를 반환한다.
            filename = os.path.basename(file_path)
            if (file_format or '').lower() == 'pdf' or file_path.lower().endswith('.pdf'):
                scan_ok, scan_message, scan_outcomes = BookScanService.scan_document_books(db_type, [book_id])
                if raise_on_error:
                    if not scan_ok:
                        raise BookScanRequestError('book_scan_incomplete')
                    scan_message = _t('api.scan_request.document_scanned')
                return scan_ok, f"'{filename}' {scan_message}", scan_outcomes.get(int(book_id))

            # 부모 폴더 경로
            parent_dir = os.path.dirname(file_path)
            print(f"[BookScanService] 부모 폴더 디렉토리 수색: '{parent_dir}'")
            
            # 2. 로컬 메타데이터 파일 탐색
            from utils.drive_helper import is_remote_path
            is_remote_file = is_remote_path(file_path, book.get('library_is_remote'))
            merged_meta = merge_local_metadata(parent_dir, is_remote=is_remote_file)

            # 단일 도서 재스캔은 폴더 사이드카뿐 아니라 해당 CBZ의
            # ComicInfo.xml도 읽는다.  rclone/FUSE는 제한 시간 안에서만
            # 읽고, 실패하면 폴더 메타데이터 경로를 그대로 사용한다.
            if (file_format or '').lower() in ('cbz', 'zip'):
                try:
                    comicinfo_status = {}
                    comicinfo = parse_comicinfo_from_cbz(
                        file_path,
                        is_remote=is_remote_file,
                        status_out=comicinfo_status,
                    )
                    _merge_comicinfo_metadata(merged_meta, comicinfo)
                    if any(comicinfo.get(key) for key in _COMICINFO_SINGLE_BOOK_FIELDS):
                        print(f"[BookScanService] ComicInfo.xml 메타데이터 추출 성공: {filename}")
                except Exception as comicinfo_error:
                    print(f"[BookScanService WARNING] ComicInfo.xml 파싱 실패(무시): {comicinfo_error}")
            # cover_b64_map은 파일별 Base64 커버 원본을 통째로 담고 있어 그대로 출력하면
            # 로그 파일 용량을 불필요하게 낭비하므로, 개수만 요약해서 남긴다.
            meta_summary = {k: (f"<{len(v)} items>" if k == 'cover_b64_map' else v) for k, v in merged_meta.items()}
            print(f"[BookScanService] 파싱된 로컬 메타데이터: {meta_summary}")
            
            # 3. 커버 이미지 결정 (Force 재추출 강제 지정)
            cover_image = None
            previous_cover = book.get('cover_image')
            previous_digest = _cover_digest(previous_cover)
            filename = os.path.basename(file_path)
            if filename in merged_meta['cover_b64_map']:
                print(f"[BookScanService] YAML cover_b64_map 매칭 발견, Base64 추출 진행")
                cover_image = extract_cover_from_b64(filename, merged_meta['cover_b64_map'][filename], force=True, library_id=library_id)
            if not cover_image:
                print(f"[BookScanService] get_series_cover_fallback 실행 시도 (Force=True)")
                cover_image = get_series_cover_fallback(
                    series_name,
                    parent_dir,
                    force=True,
                    is_remote=is_remote_file,
                    filename=filename,
                    file_path=file_path,
                    library_id=library_id,
                    allow_remote_archive_read=is_remote_file,
                )
                
            print(f"[BookScanService] 최종 매핑된 커버 이미지명: {cover_image}")
            
            # 4. Page maps are persisted by the reader on first open.
            offsets_data = []
                
            # 5. DB 업데이트 실행
            print(f"[BookScanService] DB 업데이트 트랜잭션 쿼리 빌드")
            
            # 시리즈명은 (gdrive 로컬 캐시 경로가 아니라) 원본 가상/실제 경로의 폴더 구조에서 유도한다.
            series_parent_dir = os.path.dirname(original_file_path)
            if is_imgdir:
                series_folder = os.path.basename(os.path.dirname(series_parent_dir.rstrip('/\\')))
            else:
                series_folder = os.path.basename(series_parent_dir.rstrip('/\\'))
            real_series_name = series_folder or ""

            if real_series_name:
                import re
                real_series_name = re.sub(r'^\[(?:단행|연재|소설|만화|웹툰|일반)\]\s*', '', real_series_name).strip()

            from tools.scanner.embedded_metadata import read_embedded_metadata
            try:
                embedded_metadata = read_embedded_metadata(file_path, file_format)
            except Exception as error:
                print(f"[BookScanService] 파일 내장 메타데이터 확인 실패: {error}")
                embedded_metadata = {}
            if is_book_format_folder(series_folder, file_format):
                title_metadata = dict(merged_meta)
                if embedded_metadata.get('document_series_name'):
                    title_metadata['document_series_name'] = embedded_metadata['document_series_name']
                real_series_name = title_for_format_folder(
                    series_folder, file_format, title_metadata, document_title=embedded_metadata.get('title'),
                ) or series_name or real_series_name

            cover_for_update = cover_image
            if previous_digest and cover_image == previous_cover and _cover_digest(cover_image) == previous_digest:
                cover_for_update = None
            changed = outcome is None or _scan_metadata_changed(
                db_type, book_id, real_series_name, cover_for_update, merged_meta
            )
            if changed:
                BookScanRepository.update_book_scanned_metadata(
                    db_type, book_id, real_series_name, cover_for_update, merged_meta, library_id=library_id,
                )

            # 사용자가 직접 요청한 즉시 스캔에서만 파일 내장 메타데이터(CBZ의 ComicInfo.xml, EPUB의 OPF)로
            # DB의 "빈 칸"을 채운다. 폴더 사이드카(위)와 이미 있는 값이 우선이라 덮어쓰지 않으며, 일반/예약
            # 스캔은 이 경로를 쓰지 않는다(이미 스캔된 파일을 원격 마운트에서 대량으로 다시 열지 않기 위해).
            embedded_filled = []
            try:
                if embedded_metadata:
                    embedded_filled = BookScanRepository.fill_empty_book_metadata(
                        db_type, book_id, {key: value for key, value in embedded_metadata.items() if key != 'title'},
                        library_id=library_id,
                    )
                    if embedded_filled:
                        print(f"[BookScanService] 파일 내장 메타데이터로 빈 칸 채움: {', '.join(embedded_filled)}")
            except Exception as embedded_error:
                print(f"[BookScanService WARNING] 파일 내장 메타데이터 반영 실패(무시): {embedded_error}")
            
            if offsets_data:
                count = BookScanRepository.sync_book_offsets_transaction(db_type, book_id, offsets_data)
                print(f"[BookScanService] 오프셋 DB 데이터 {count}건 동기화 처리")

            # 대시보드 "신규 추가 도서"/최근기록 레디스 캐시가 갱신 전(빈 커버) 상태로
            # 굳어버리지 않도록, DB 반영 직후 관련 캐시를 함께 소거한다.
            if not changed and not embedded_filled and not offsets_data:
                if outcome is not None:
                    outcome['unchanged'] = True
                return True, _t('api.scan_request.book_unchanged', title=filename), previous_cover

            try:
                redis_delete_pattern(f"cache:recent_added*:{db_type}:*")
                redis_delete_pattern(f"cache:history*:{db_type}:*")
            except Exception as cache_err:
                print(f"[BookScanService WARNING] 레디스 캐시 소거 실패: {cache_err}")

            print(f"[BookScanService SUCCESS] '{filename}' 단독 재스캔 처리 최종 완료.")
            message = _t('api.scan_request.book_scanned', title=filename)
            if embedded_filled:
                message += _t('api.scan_request.book_metadata_filled', count=len(embedded_filled))
            return True, message, cover_image
            
        except (BookScanRequestError, LibraryNotWritable):
            # 서재 삭제·이동과 겹친 스캔은 실패가 아니다: 요청은 409, 큐 작업은 취소로 끝난다.
            raise
        except Exception as e:
            if raise_on_error:
                raise
            print(f"[BookScanService ERROR] 처리 중 예외 발생: {str(e)}")
            return False, f"도서 스캔 실패: {str(e)}", None
