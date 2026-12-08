# -*- coding: utf-8 -*-
import os
import sys

MEDIA_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if MEDIA_SERVER_DIR not in sys.path:
    sys.path.append(MEDIA_SERVER_DIR)

import gc
from tools.scanner.metadata import (
    parse_info_xml, parse_kavita_yaml, parse_series_json, parse_comicinfo_from_cbz,
    parse_embedded_metadata, merge_embedded_metadata, merge_local_metadata,
    merge_metadata_links, is_consonant_folder,
)
from tools.scanner.cover import get_series_cover_fallback, get_imgdir_cover, extract_cover_from_b64, download_cover_from_url, get_folder_banner, get_folder_batch_cover
from tools.scanner.folder_image import COMMON_BANNER_NAMES, find_common_banner
from utils.folder_sidecar import page_image_files
from tools.scanner.offset import collect_zip_offsets_data
from tools.scanner.path_utils import canonical_path, join_canonical
from utils.series_paths import title_for_format_folder
from embedded_metadata_version import EMBEDDED_METADATA_FORMATS, needs_comicinfo_rating_refresh

SUPPORTED_FORMATS = ('.zip', '.cbz', '.epub', '.pdf', '.txt')
SUPPORTED_METADATA_TITLE_FORMATS = ('.zip', '.cbz', '.epub', '.pdf')
SUPPORTED_IMAGE_FORMATS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')
IMGDIR_VIRTUAL_FILENAME = '__folder__.imgdir'


def _compute_offsets(full_path, filename, is_remote, root, gdrive_file_ids):
    """zip/cbz의 페이지 오프셋을 계산한다. 로컬이면 파일을 직접 열어서, 진짜 gdrive://
    가상 경로면 Range 요청으로 파일 끝(central directory)만 받아서 계산한다(전체 다운로드 없음).
    is_remote가 True인 다른 원격(rclone 마운트 등)은 기존처럼 건너뛴다 — 그런 라이브러리는
    이 함수가 손대지 않고 계속 빈 리스트를 반환한다(원래도 로컬 마운트라 직접 열어도
    되지만, 그 개선은 이 변경의 범위 밖이다)."""
    if root.startswith(('gdrive:', 'gdrive://')):
        file_id = gdrive_file_ids.get(filename) if gdrive_file_ids else None
        if not file_id:
            return []
        from utils.drive_helper import fetch_gdrive_zip_offsets
        try:
            offsets_data, _total_size = fetch_gdrive_zip_offsets(file_id)
            if offsets_data:
                print(f"[Scanner-DEBUG-Task] ⚡ [gdrive Range] '{filename}' 오프셋 계산 완료 ({len(offsets_data)}p, 전체 다운로드 없음)")
            return offsets_data
        except Exception as e:
            print(f"[Scanner-DEBUG-Task] ❌ gdrive Range 오프셋 계산 실패: '{filename}' - {e}")
            return []
    if is_remote:
        return []
    return collect_zip_offsets_data(full_path)


def _full_path_for(root, filename, gdrive_file_ids):
    """root+filename을 합친 경로에, gdrive 등록분이면 실제 Drive file_id를 얹어 반환한다.

    filename 자체는 절대 건드리지 않는다 — 제목/확장자 판별은 이 함수가 만드는
    full_path가 아니라 별도로 전달되는 원본 filename에서만 이뤄지므로, 여기서
    file_id를 붙여도 화면에 보이는 제목 등은 오염되지 않는다.
    """
    base = join_canonical(root, filename)
    if not gdrive_file_ids:
        return base
    file_id = gdrive_file_ids.get(filename)
    if not file_id:
        return base
    from utils.drive_helper import encode_gdrive_file_id
    return encode_gdrive_file_id(base, file_id)


_META_EXTENSIONS = ('.yaml', '.yml', '.json', '.xml')
_FOLDER_YAML_METADATA_FILENAMES = {'info.yaml', 'kavita.yaml', 'kavita.yml'}
_FOLDER_METADATA_FILENAMES = _FOLDER_YAML_METADATA_FILENAMES | {'info.xml'}


def _stage_gdrive_metadata_folder(root, files, gdrive_file_ids):
    """gdrive 폴더에 info.yaml/kavita.yaml/series.json/info.xml 등 메타데이터 파일이 있으면
    실제 내용을 로컬 스테이징 폴더로 받아와, merge_local_metadata()가 평소처럼
    os.path.join(folder_path, filename) + open()으로 읽을 수 있게 해준다.

    이렇게 해두면 kavita.yaml에 임베드된 Base64 커버(cover_b64_map)를 커버 스캔 때
    바로 쓸 수 있어, 표지 하나 뽑자고 수십~수백MB 압축 파일 전체를 받을 필요가 없다.

    실패해도 예외를 전파하지 않고 원본 root를 그대로 반환한다(항상 안전한 폴백).
    """
    if not gdrive_file_ids:
        return root, False

    meta_filenames = [
        f for f in files
        if f.lower().endswith(_META_EXTENSIONS) and gdrive_file_ids.get(f)
    ]
    if not meta_filenames:
        return root, False

    try:
        import hashlib
        from utils.drive_helper import download_gdrive_file
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        staging_dir = os.path.join(base_dir, 'cache', 'gdrive_meta', hashlib.md5(root.encode('utf-8')).hexdigest())
        os.makedirs(staging_dir, exist_ok=True)

        any_ready = False
        for fname in meta_filenames:
            dest = os.path.join(staging_dir, fname)
            done_marker = dest + '.done'
            if os.path.exists(dest) and os.path.exists(done_marker):
                any_ready = True
                continue
            file_id = gdrive_file_ids.get(fname)
            if download_gdrive_file(file_id, dest):
                with open(done_marker, 'w') as f:
                    f.write('done')
                any_ready = True
            else:
                print(f"[Scanner-DEBUG-Task] ⚠️ gdrive 메타데이터 파일 다운로드 실패, 건너뜀: '{fname}'")

        if any_ready:
            return staging_dir, True
    except Exception as e:
        print(f"[Scanner-DEBUG-Task] ⚠️ gdrive 메타데이터 스테이징 실패, 원본 경로로 폴백: {e}")

    return root, False


def _normalize_series_text(name):
    """Normalize folder-derived series text."""
    if not name:
        return ''
    import re
    return re.sub(r'^\[(?:단행|연재|소설|만화|웹툰|일반)\]\s*', '', str(name)).strip()


def _merge_comicinfo_fallback(target, comicinfo):
    """Fill only blank per-book fields from that archive's ComicInfo.xml."""
    if not isinstance(target, dict) or not isinstance(comicinfo, dict):
        return
    for key in (
        'title', 'author', 'translator', 'isbn', 'uci', 'localized_series', 'cover_artist', 'teams', 'locations',
        'characters', 'publisher', 'summary', 'release_date', 'genre', 'tags',
        'books_lv', 'link', 'document_series_name', 'document_volume_index',
        'document_number', 'document_volume_count',
    ):
        value = comicinfo.get(key)
        if not value:
            continue
        if key == 'link':
            target[key] = merge_metadata_links(target.get(key, ''), value)
        elif key == 'books_lv':
            # ComicInfo is per-volume and its AgeRating is more specific than
            # a series sidecar or a provider's generic adult-only flag.
            target[key] = value
        elif not target.get(key):
            target[key] = value


def _merge_comicinfo_rating(target, comicinfo):
    """Apply only a per-volume ComicInfo rating over folder-level metadata."""
    if not isinstance(target, dict) or not isinstance(comicinfo, dict):
        return
    value = comicinfo.get('books_lv')
    if value:
        target['books_lv'] = value


def _should_read_comicinfo(
    file_format, can_read_comicinfo, has_yaml, full_path, db_book_ids,
    db_embedded_metadata_outdated, book_meta, comicinfo_fields,
    db_comicinfo_rating_outdated=None,
):
    if file_format not in ('cbz', 'zip') or not can_read_comicinfo:
        return False
    db_comicinfo_rating_outdated = db_comicinfo_rating_outdated or set()
    return (
        full_path not in db_book_ids
        or full_path in db_comicinfo_rating_outdated
        or (
            full_path in db_embedded_metadata_outdated
            and (
                not has_yaml
                or needs_comicinfo_rating_refresh(book_meta.get('books_lv'))
                # A folder sidecar normally lets the scanner avoid reopening
                # every CBZ.  The one-time Translator migration is an
                # exception: when the sidecar and DB both lack it, read the
                # archive once and persist the missing per-book value.
                or not str(book_meta.get('translator') or '').strip()
            )
        )
        or (not has_yaml and any(not book_meta.get(key) for key in comicinfo_fields))
    )


def process_folder_task(root, files, force, db_meta_full, db_offsets_cached, db_folder_mtimes, is_remote=False, library_id=None, db_files_cache=None, library_root=None, gdrive_file_ids=None, db_type=None, db_book_ids=None, cancel_checker=None, db_banner_missing=None, db_banner_images=None, use_folder_cover=False, db_cover_images=None, progress_callback=None, db_metadata_title_unchecked=None, db_embedded_metadata_outdated=None, db_comicinfo_rating_outdated=None, verified_sparse_archives=None, **_compat_kwargs):
    """Independent I/O scan task per folder (DB independent, pure FS/I/O scaling)"""
    root = canonical_path(root)
    db_book_ids = db_book_ids or {}
    db_cover_images = db_cover_images or {}
    db_banner_missing = db_banner_missing or set()
    db_banner_images = db_banner_images or {}
    db_metadata_title_unchecked = db_metadata_title_unchecked or set()
    # Keep the older name accepted by direct callers and tests while the
    # engine uses the more precise version-based name.
    db_embedded_metadata_outdated = (
        db_embedded_metadata_outdated
        or _compat_kwargs.get('db_embedded_metadata_outdated')
        or set()
    )
    db_comicinfo_rating_outdated = (
        db_comicinfo_rating_outdated
        or _compat_kwargs.get('db_comicinfo_rating_outdated')
        or set()
    )
    print(f"[Scanner-DEBUG-Task] 📂 entering process_folder_task - folder: '{root}'")

    def report_progress(event, current=None):
        if not callable(progress_callback):
            return
        try:
            progress_callback(event, current=current)
        except Exception:
            # Progress reporting is advisory and must never interrupt scanning.
            pass

    report_progress('folder_start', root)

    def cancellation_requested():
        if not callable(cancel_checker):
            return False
        try:
            return bool(cancel_checker())
        except Exception:
            # Cancellation is best-effort and must never turn a readable
            # folder into a scan failure when a status probe is unavailable.
            return False

    if cancellation_requested():
        print(f"[Scanner-Cancel] Folder skipped before processing: '{root}'")
        return None
    
    from utils.sort_helper import natural_sort_key
    media_files = sorted(
        (f for f in files if f.lower().endswith(SUPPORTED_FORMATS)),
        key=natural_sort_key,
    )
    image_files = [f for f in files if f.lower().endswith(SUPPORTED_IMAGE_FORMATS)]
    # 표지·배너 같은 부속 이미지(cover.jpg 등)만 있는 폴더는 책이 아니다(utils.folder_sidecar).
    has_imgdir_candidate = bool(page_image_files(image_files, SUPPORTED_IMAGE_FORMATS)) and not media_files
    if not media_files and not has_imgdir_candidate:
        print(f"[Scanner-DEBUG-Task] 📁 Unsupported folder (skip) - folder: '{root}'")
        return None

    # 1. Pre-check if metadata file exists
    folder_metadata_files = [
        filename for filename in files
        if filename.lower() in _FOLDER_METADATA_FILENAMES
    ]
    has_yaml = any(
        filename.lower() in ('kavita.yaml', 'kavita.yml')
        for filename in files
    )
    has_info_yaml = any(filename.lower() == 'info.yaml' for filename in files)
    
    dir_mtime = None
    meta_mtime = None
    
    if is_remote or root.startswith(('gdrive:', 'gdrive://')):
        is_remote = True
        dir_mtime = 0.0
        meta_mtime = 0.0
    else:
        try:
            dir_mtime = os.path.getmtime(root)
            meta_mtimes_list = [
                os.path.getmtime(join_canonical(root, filename))
                for filename in folder_metadata_files
            ]
            
            if meta_mtimes_list:
                meta_mtime = max(meta_mtimes_list)
            else:
                meta_mtime = 0.0
        except Exception as e:
            print(f"[Scanner-DEBUG-Task] ⚠️ Failed to get mtime for folder '{root}': {e}")
            dir_mtime = None

    # A new/edited local sidecar must invalidate per-file shortcuts even when
    # the book itself has not changed. Remote metadata keeps its existing policy.
    cached_mtimes = (db_folder_mtimes or {}).get(root)
    meta_changed = bool(
        folder_metadata_files and not is_remote and dir_mtime is not None
        and meta_mtime and (
            not cached_mtimes
            or int(cached_mtimes[1] or 0) != int(meta_mtime)
        )
    )

    # rclone/CIFS/NFS mounts expose ordinary filesystem paths and can read small
    # sidecar images directly. gdrive:// is an API-backed virtual path, not a
    # mounted directory, so keep its staged-metadata behavior.
    can_read_folder_banner = not (is_remote and root.startswith(('gdrive:', 'gdrive://')))
    imgdir_virtual_path = join_canonical(root, IMGDIR_VIRTUAL_FILENAME)

    # When enabled, one folder reference is used for every volume. The exact
    # cover.jpg sidecar wins; otherwise an already valid cover from the first
    # volume is used as the shared fallback. This avoids reopening archives
    # merely to create duplicate thumbnails.
    batch_cover_image = None
    shared_cover_image = None
    can_read_folder_cover = can_read_folder_banner
    if use_folder_cover and can_read_folder_cover:
        try:
            batch_cover_image = get_folder_batch_cover(root, library_id, force=force)
        except Exception as cover_error:
            print(f"[Scanner-DEBUG-Task] ⚠️ Shared folder cover processing failed ('{root}'): {cover_error}")
        shared_cover_image = batch_cover_image

    if use_folder_cover and not shared_cover_image:
        from services.cover_storage_service import get_covers_dir
        for filename in media_files:
            candidate_path = canonical_path(_full_path_for(root, filename, gdrive_file_ids))
            candidate_cover = db_cover_images.get(candidate_path)
            if not candidate_cover or candidate_cover == 'NO_COVER':
                continue
            candidate_file = os.path.join(get_covers_dir(), candidate_cover)
            try:
                if os.path.isfile(candidate_file) and os.path.getsize(candidate_file) > 0:
                    shared_cover_image = candidate_cover
                    break
            except OSError:
                continue

    folder_book_paths = [
        canonical_path(_full_path_for(root, filename, gdrive_file_ids))
        for filename in media_files
    ]
    if has_imgdir_candidate:
        folder_book_paths.append(canonical_path(imgdir_virtual_path))
    folder_cover_recheck_needed = bool(
        use_folder_cover and shared_cover_image and db_book_ids and any(
            path in db_book_ids and db_cover_images.get(path) != shared_cover_image
            for path in folder_book_paths
        )
    )

    # Confirmed archives can genuinely have no author, publisher or summary.
    # Preserve sidecar refreshes and only reuse the exact local file signature.
    sparse_without_sidecar = (verified_sparse_archives or ()) if (
        not is_remote and not folder_metadata_files and not (cached_mtimes and cached_mtimes[1])
    ) else ()
    # 2. Early skip if files are unchanged (mtime & size match DB cache)
    skipped_files = set()
    imgdir_skip = False
    if not force and not meta_changed and db_files_cache:
        for filename in media_files:
            full_path = _full_path_for(root, filename, gdrive_file_ids)
            if full_path in db_files_cache:
                try:
                    p_mtime = os.path.getmtime(full_path)
                    p_size = os.path.getsize(full_path)
                    c_mtime, c_size = db_files_cache[full_path]
                    
                    if int(c_mtime) == int(p_mtime) and c_size == p_size:
                        file_ext = os.path.splitext(filename)[1].lower()
                        if (
                            full_path in db_metadata_title_unchecked
                            and file_ext in SUPPORTED_METADATA_TITLE_FORMATS
                        ):
                            # Existing unchanged rows from older scanners have not
                            # had a chance to populate metadata_title yet.
                            # Process them once; the DB marker is set after the
                            # result is committed, even when the file has no title.
                            continue
                        if (
                            full_path in db_embedded_metadata_outdated
                            and file_ext.lstrip('.') in EMBEDDED_METADATA_FORMATS
                        ):
                            # A legacy row can look complete in its headline
                            # fields while newer embedded fields were never read.
                            continue
                        # TXT는 오프셋/표지 강제 재시도가 필요 없으므로 mtime/size 동일 시 바로 스킵
                        if file_ext == '.txt':
                            skipped_files.add(filename)
                            continue
                        if full_path not in db_meta_full and full_path not in sparse_without_sidecar:
                            continue
                        skipped_files.add(filename)
                except Exception:
                    # 원격 드라이브이고 이미 DB 캐시(mtime, 메타데이터, 커버)가 있는 경우 예외가 나더라도 스킵 처리
                    if is_remote and full_path in db_meta_full:
                        c_mtime, c_size = db_files_cache[full_path]
                        if c_mtime > 0.0:
                            skipped_files.add(filename)

        if has_imgdir_candidate and imgdir_virtual_path in db_files_cache:
            try:
                p_mtime = os.path.getmtime(root)
                p_size = sum(
                    os.path.getsize(join_canonical(root, f))
                    for f in image_files
                    if os.path.exists(join_canonical(root, f))
                )
                c_mtime, c_size = db_files_cache[imgdir_virtual_path]
                if int(c_mtime) == int(p_mtime) and int(c_size) == int(p_size):
                    imgdir_skip = True
            except Exception:
                imgdir_skip = False

        all_files_skipped = (
            len(skipped_files) == len(media_files)
            and (not has_imgdir_candidate or imgdir_skip)
        )
        if all_files_skipped:
            cached_paths_missing_banner = set(db_banner_missing or ())
            has_cached_book_without_banner = bool(
                can_read_folder_banner
                and cached_paths_missing_banner.intersection(folder_book_paths)
            )
            has_cached_book_with_banner = any(
                db_banner_images.get(full_path) for full_path in folder_book_paths
            )
            banner_sidecar_listed = any(
                filename.lower() in COMMON_BANNER_NAMES for filename in files
            )
            banner_source_candidate = banner_sidecar_listed
            if (has_cached_book_without_banner or has_cached_book_with_banner) and not banner_source_candidate:
                try:
                    banner_source_candidate = bool(find_common_banner(root))
                except Exception as banner_probe_error:
                    # Let the normal extraction path report the read failure.
                    print(f"[Scanner-DEBUG-Task] ⚠️ Banner sidecar probe failed ('{root}'): {banner_probe_error}")
                    banner_source_candidate = True

            # Folder mtimes do not change when an existing sidecar is edited in
            # place, and mounted rclone paths deliberately have unknown (0)
            # mtimes. Recheck folders with a stored banner, a visible sidecar,
            # or remote YAML so normal scans detect replacement/removal.
            banner_recheck_needed = bool(
                can_read_folder_banner
                and (
                    has_cached_book_with_banner
                    or banner_source_candidate
                    or (is_remote and has_yaml)
                )
            )
            if banner_recheck_needed:
                print(f"[Scanner-DEBUG-Task] 🖼️ Checking folder banner source during normal scan: '{root}'")
            elif folder_cover_recheck_needed:
                print(f"[Scanner-DEBUG-Task] 🖼️ Applying changed shared cover to cached books: '{root}'")
            elif not folder_metadata_files:
                print(f"[Scanner-DEBUG-Task] ⚡ [Ultra-fast skip] All files unchanged (mtime/size match) - folder: '{root}'")
                return None
            else:
                if dir_mtime is not None:
                    cached_mtimes = db_folder_mtimes.get(root)
                    if cached_mtimes:
                        c_dir_mtime, c_meta_mtime = cached_mtimes
                        if int(c_dir_mtime) == int(dir_mtime) and int(c_meta_mtime) == int(meta_mtime):
                            print(f"[Scanner-DEBUG-Task] ⚡ [Ultra-fast skip] All files unchanged and meta mtime unchanged - folder: '{root}'")
                            if not banner_recheck_needed and not folder_cover_recheck_needed:
                                return None
                        else:
                            print(f"[Scanner-DEBUG-Task] ⚠️ [Ultra-fast skip failed] mtime changed (dir: {int(c_dir_mtime)}->{int(dir_mtime)}, meta: {int(c_meta_mtime)}->{int(meta_mtime)}) - folder: '{root}'")

    folder_name = os.path.basename(root.rstrip('/'))
    series_name = _normalize_series_text(folder_name)

    print(f"[Scanner-DEBUG-Task]   - Metadata YAML/XML/JSON load started")
    meta_folder_path, meta_staged_locally = (root, False)
    if is_remote and root.startswith(('gdrive:', 'gdrive://')):
        meta_folder_path, meta_staged_locally = _stage_gdrive_metadata_folder(root, files, gdrive_file_ids)
    merged_meta = merge_local_metadata(meta_folder_path, files=files, is_remote=is_remote and not meta_staged_locally)
    print(f"[Scanner-DEBUG-Task]   - Metadata load completed")

    parser_warnings = merged_meta.pop('parser_warnings', [])

    banner_source_checked = can_read_folder_banner
    banner_sidecar_listed = any(
        filename.lower() in COMMON_BANNER_NAMES for filename in files
    )
    banner_source_present = bool(merged_meta.get('banner_b64')) or banner_sidecar_listed
    has_cached_book_with_banner = any(
        db_banner_images.get(full_path) for full_path in folder_book_paths
    )
    if can_read_folder_banner and has_cached_book_with_banner and not banner_source_present:
        try:
            banner_source_present = banner_source_present or bool(find_common_banner(root))
        except Exception as banner_probe_error:
            # An I/O failure must preserve the old DB reference instead of
            # interpreting an unreadable remote source as intentional removal.
            banner_source_checked = False
            print(f"[Scanner-DEBUG-Task] ⚠️ Banner source probe failed ('{root}'): {banner_probe_error}")
    if (has_yaml or has_info_yaml) and parser_warnings:
        banner_source_checked = False

    meta_has_data = bool(
        merged_meta['author'] or merged_meta['publisher'] or
        merged_meta['summary'] or merged_meta['release_date'] or
        merged_meta['cover_b64_map'] or
        merged_meta.get('books_lv') or merged_meta.get('publication_status')
    )
    sidecar_title = str(merged_meta.get('title') or '').strip() if has_info_yaml else ''

    is_series_folder = bool(merged_meta.get('has_yaml') and merged_meta.get('is_webtoon'))
    is_json_only_webtoon = bool(not merged_meta.get('has_yaml') and merged_meta.get('is_webtoon'))
    series_cover_url = merged_meta.get('cover_image_url', '') if is_json_only_webtoon else ''
    # shared_cover_image may already contain cover.jpg or the first cached
    # volume cover. If not, the first successful extraction below becomes it.

    # 배너는 표지와 달리 권마다 다를 필요 없는 시리즈/폴더 단위 히어로 이미지라, 폴더당
    # 한 번만 확보해 그 폴더의 모든 도서 결과에 동일하게 반영한다 (공유 드라이브 도서관리
    # 담당자와 합의된 범위: 메타 YAML의 banner 필드 우선, 없으면 폴더 내 loose banner.<ext>,
    # 둘 다 없으면 표지처럼 zip/epub 내부를 강제로 뒤지지 않고 그냥 비워둔다).
    shared_banner_image = None
    if can_read_folder_banner and media_files:
        try:
            banner_seed_path = _full_path_for(root, media_files[0], gdrive_file_ids)
            shared_banner_image = get_folder_banner(banner_seed_path, root, banner_b64=merged_meta.get('banner_b64'), force=force, library_id=library_id)
        except Exception as e:
            print(f"[Scanner-DEBUG-Task] ⚠️ Banner extraction failed ('{root}'): {e}")

    import zipfile
    results = []
    errors = list(parser_warnings)
    for filename in media_files:
        if cancellation_requested():
            print(f"[Scanner-Cancel] Folder stopped before file processing: '{root}'")
            return None
        full_path = _full_path_for(root, filename, gdrive_file_ids)
        # Folder metadata is shared, but ComicInfo.xml belongs to this archive.
        # Keep a per-book copy so one volume cannot leak its rating/author into
        # the sibling volumes in the same series folder.
        book_meta = dict(merged_meta)
        book_meta['cover_b64_map'] = merged_meta.get('cover_b64_map', {})
        _, ext = os.path.splitext(filename)
        file_format = ext.replace('.', '').lower()
        # A format folder is a storage label. The parsed sidecar title is
        # already used as metadata_title; use it for this series key too.
        item_series_name = title_for_format_folder(
            folder_name, file_format, {'title': sidecar_title},
        ) or series_name

        skip = False
        if (
            root.startswith(('gdrive:', 'gdrive://'))
            and not force
            and not meta_changed
            and not meta_has_data
            and full_path in db_meta_full
            and full_path not in db_metadata_title_unchecked
            and full_path not in db_embedded_metadata_outdated
        ):
            skip = True
        elif filename in skipped_files:
            skip = True

        cover_image = None
        offsets_data = []
        offset_only = False  # Cover/meta complete, offset-only fast path flag
        needs_folder_cover_update = bool(
            batch_cover_image
            and db_book_ids
            and canonical_path(full_path) in db_book_ids
            and db_cover_images.get(canonical_path(full_path)) != batch_cover_image
        )
        folder_cover_only_update = bool(skip and needs_folder_cover_update)

        if skip:
            if folder_cover_only_update:
                cover_image = batch_cover_image
            # Fully cached book — only emit a minimal cover update when its shared
            # folder-cover reference differs from the configured sidecar.

        else:
            # ── [General Path] Cover extraction + Offset collection ──
            print(f"[Scanner-DEBUG-Task]   - File processing started: '{filename}'")
            try:
                embedded_metadata_checked = file_format in EMBEDDED_METADATA_FORMATS and (
                    is_remote and root.startswith(('gdrive:', 'gdrive://'))
                )
                embedded_metadata_error = None
                if cancellation_requested():
                    print(f"[Scanner-Cancel] File skipped before metadata processing: '{filename}'")
                    return None
                # A mounted rclone/FUSE path can be opened like a local ZIP;
                # only API-backed gdrive:// paths must defer archive reads.
                can_read_comicinfo = not (is_remote and root.startswith(('gdrive:', 'gdrive://')))
                comicinfo_fields = (
                    'title', 'author', 'translator', 'isbn', 'uci', 'localized_series', 'cover_artist', 'teams',
                    'locations', 'characters', 'publisher', 'summary',
                    'release_date', 'genre', 'tags', 'books_lv', 'link',
                    'document_series_name', 'document_volume_index',
                    'document_number', 'document_volume_count',
                )
                # Read each newly added CBZ once even when a folder sidecar is
                # present: ComicInfo AgeRating belongs to the individual
                # volume and must override a generic folder/provider rating.
                # Existing sidecar-backed rows are reopened only when their
                # saved rating needs correction; older rows without a sidecar
                # still use the general embedded-metadata backfill.
                should_read_comicinfo = _should_read_comicinfo(
                    file_format, can_read_comicinfo, has_yaml, full_path,
                    db_book_ids, db_embedded_metadata_outdated, book_meta,
                    comicinfo_fields, db_comicinfo_rating_outdated,
                )
                if should_read_comicinfo:
                    try:
                        comicinfo_status = {}
                        comicinfo = parse_comicinfo_from_cbz(
                            full_path, is_remote=is_remote, status_out=comicinfo_status
                        )
                        if has_yaml:
                            _merge_comicinfo_rating(book_meta, comicinfo)
                            for field in ('translator', 'isbn', 'uci'):
                                if comicinfo.get(field) and not book_meta.get(field):
                                    book_meta[field] = comicinfo[field]
                        else:
                            _merge_comicinfo_fallback(book_meta, comicinfo)
                        embedded_metadata_checked = bool(comicinfo_status.get('parsed'))
                        embedded_metadata_error = comicinfo_status.get('error')
                        if comicinfo.get('author') and book_meta.get('author') == comicinfo['author']:
                            print(f"[Scanner-DEBUG-Task]     - ComicInfo.xml author fallback: {comicinfo['author']}")
                        if comicinfo.get('books_lv') and book_meta.get('books_lv') == comicinfo['books_lv']:
                            print(f"[Scanner-DEBUG-Task]     - ComicInfo.xml AgeRating fallback: {comicinfo['books_lv']}")
                    except Exception as ce:
                        print(f"[Scanner-DEBUG-Task]     - ComicInfo.xml parsing skipped: {ce}")
                elif file_format in ('cbz', 'zip') and can_read_comicinfo:
                    # New/legacy records that were parsed are marked below;
                    # otherwise a sidecar-backed row with a precise stored
                    # rating remains on the normal no-archive fast path.
                    embedded_metadata_checked = True

                defer_local_epub_metadata = (
                    file_format == 'epub'
                    and not is_remote
                    and not root.startswith(('gdrive:', 'gdrive://'))
                )
                epub_embedded_meta = {}
                epub_opf_read = {}
                embedded_status = {}
                if (
                    file_format in ('epub', 'pdf')
                    and not defer_local_epub_metadata
                    and not (is_remote and root.startswith(('gdrive:', 'gdrive://')))
                ):
                    embedded_meta = parse_embedded_metadata(
                        full_path, file_format, is_remote=is_remote, status_out=embedded_status
                    )
                    embedded_metadata_checked = bool(embedded_status.get('parsed'))
                    embedded_metadata_error = embedded_status.get('error') or embedded_metadata_error
                    if embedded_meta:
                        merge_embedded_metadata(book_meta, embedded_meta)
                        print(
                            f"[Scanner-DEBUG-Task]     - {file_format.upper()} embedded metadata loaded: "
                            f"{', '.join(sorted(embedded_meta))}"
                        )

                if cancellation_requested():
                    print(f"[Scanner-Cancel] File skipped before cover processing: '{filename}'")
                    return None

                # Convert keys to lowercase to prevent case issues in Linux
                filename_lower = filename.lower()
                b64_keys_lower = {k.lower(): v for k, v in book_meta['cover_b64_map'].items()}
                
                if batch_cover_image:
                    cover_image = batch_cover_image
                elif filename_lower in b64_keys_lower:
                    print(f"[Scanner-DEBUG-Task]     - YAML b64 cover decoding started")
                    cover_image = extract_cover_from_b64(full_path, b64_keys_lower[filename_lower], force=force, library_id=library_id)
                
                if not cover_image:
                    if (use_folder_cover or is_series_folder or is_json_only_webtoon) and shared_cover_image:
                        print(f"[Scanner-DEBUG-Task]     - Series cover (thumbnail) cloned")
                        cover_image = shared_cover_image
                    elif is_json_only_webtoon and series_cover_url:
                        print(f"[Scanner-DEBUG-Task]     - series.json URL cover download started")
                        cover_image = download_cover_from_url(full_path, series_cover_url, force=force, library_id=library_id)
                    else:
                        print(f"[Scanner-DEBUG-Task]     - Fallback cover extraction started")
                        cover_image = get_series_cover_fallback(
                            item_series_name,
                            root,
                            force=force,
                            is_remote=is_remote,
                            filename=filename,
                            file_path=full_path,
                            library_id=library_id,
                            epub_metadata_out=epub_embedded_meta if defer_local_epub_metadata else None,
                            epub_opf_read_out=epub_opf_read if defer_local_epub_metadata else None,
                        )

                if defer_local_epub_metadata:
                    if not epub_opf_read.get('parsed'):
                        # If a sidecar or loose image supplied the cover, the archive
                        # was not opened by cover extraction; parse OPF once now.
                        embedded_status = {}
                        epub_embedded_meta = parse_embedded_metadata(
                            full_path, 'epub', is_remote=False, status_out=embedded_status
                        )
                    else:
                        embedded_status = {'parsed': True}
                    embedded_metadata_checked = bool(
                        epub_opf_read.get('parsed') or embedded_status.get('parsed')
                    )
                    embedded_metadata_error = embedded_status.get('error') or embedded_metadata_error
                    if epub_embedded_meta:
                        merge_embedded_metadata(book_meta, epub_embedded_meta)
                        print(f"[Scanner-DEBUG-Task]     - EPUB embedded metadata loaded: {', '.join(sorted(epub_embedded_meta))}")

                if file_format in ('epub', 'pdf') and embedded_metadata_checked:
                    item_series_name = title_for_format_folder(
                        folder_name, file_format, book_meta,
                    ) or item_series_name

                if (file_format in EMBEDDED_METADATA_FORMATS and not embedded_metadata_checked
                        and not root.startswith(('gdrive:', 'gdrive://'))):
                    if not any(e.get('file_path') == full_path and e.get('error_type') == 'EmbeddedMetadataRead' for e in errors):
                        errors.append({
                            'file_path': full_path,
                            'filename': filename,
                            'error_type': 'EmbeddedMetadataRead',
                            'message': (
                                f'내장 메타데이터 확인 실패: {embedded_metadata_error}'
                                if embedded_metadata_error else '내장 메타데이터 확인 실패 또는 시간 초과'
                            ),
                        })
                
                # Save first successful cover as shared thumbnail for series folder regardless of source
                if use_folder_cover and cover_image and not shared_cover_image:
                    shared_cover_image = cover_image
                elif (is_series_folder or is_json_only_webtoon) and cover_image and not shared_cover_image:
                    shared_cover_image = cover_image

                # Real-time check if extracted cover is 0 bytes
                if cover_image:
                    from services.cover_storage_service import get_covers_dir
                    cover_filepath = os.path.join(get_covers_dir(), cover_image)
                    if os.path.exists(cover_filepath) and os.path.getsize(cover_filepath) == 0:
                        print(f"[Scanner-DEBUG-Task] ⚠️ Extracted cover file is 0 bytes: {cover_filepath}")
                        try:
                            os.remove(cover_filepath)
                        except Exception:
                            pass
                        cover_image = None  # Invalidate to include in error report collection
                
                # EPUB 사전 캐싱 (Pre-caching) 트리거
                # get_epub_meta()는 book_id가 있어야만(캐시 키를 만들 수 있어야만) 실제로
                # Redis에 결과를 써서 캐싱한다. 이 시점은 아직 신규 도서를 DB에 insert하기
                # 전(폴더 단위 순수 I/O 스캔 - 실제 insert/update 분기 및 커밋은 나중에
                # engine.py의 as_completed 루프+process_batch에서 일괄 처리됨)라, 신규 도서는
                # book_id가 없어 캐싱이 스킵된다. 다만 재스캔되는 "기존" 도서는 스캔 시작
                # 시점에 이미 조회해둔 db_book_ids(파일 경로 -> book id)로 알 수 있으므로,
                # 이 경우엔 실제로 캐시를 채워 이후 뷰어가 처음 열 때부터 바로 히트하게 한다.
                if file_format == 'epub' and not is_remote:
                    try:
                        from services.text_epub_content_service import TextEpubContentService
                        existing_book_id = db_book_ids.get(full_path) if db_book_ids else None
                        TextEpubContentService.get_epub_meta(full_path, existing_book_id, db_type)
                    except Exception as pre_err:
                        print(f"[Scanner-EPUB-Precache] Notice: {pre_err}")

                # Log to error list if Zip/EPUB format but no cover acquired
                if not cover_image and file_format in ('zip', 'cbz', 'epub'):
                    if is_remote:
                        print(f"[Scanner-DEBUG-Task] ⚠️ No cover for remote archive (deferred to lazy scanner): '{filename}'")
                    else:
                        errors.append({
                            'file_path': full_path,
                            'filename': filename,
                            'error_type': 'NoCover',
                            'message': 'ERR_NO_COVER'
                        })
            except zipfile.BadZipFile as bzf:
                print(f"[Scanner-DEBUG-Task] ❌ BadZipFile detected: '{filename}' - {bzf}")
                errors.append({
                    'file_path': full_path,
                    'filename': filename,
                    'error_type': 'BadZipFile',
                    'message': str(bzf)
                })
            except ValueError as ve:
                print(f"[Scanner-DEBUG-Task] ❌ ValueError detected: '{filename}' - {ve}")
                errors.append({
                    'file_path': full_path,
                    'filename': filename,
                    'error_type': 'NoCover',
                    'message': str(ve)
                })
            except Exception as e:
                print(f"[Scanner-DEBUG-Task] ❌ General exception detected: '{filename}' - {e}")
                errors.append({
                    'file_path': full_path,
                    'filename': filename,
                    'error_type': 'Exception',
                    'message': str(e)
                })

            try:
                if cancellation_requested():
                    print(f"[Scanner-Cancel] File skipped before offset processing: '{filename}'")
                    return None
                if _compat_kwargs.get('collect_page_offsets', False) and file_format in ('zip', 'cbz') and (force or full_path not in db_offsets_cached):
                    print(f"[Scanner-DEBUG-Task]     - Offset analysis started: '{filename}'")
                    offsets_data = _compute_offsets(full_path, filename, is_remote, root, gdrive_file_ids)
            except Exception as e:
                print(f"[Scanner-DEBUG-Task] ❌ Offset analysis failed: '{filename}' - {e}")
                if not any(err['file_path'] == full_path for err in errors):
                    errors.append({
                        'file_path': full_path,
                        'filename': filename,
                        'error_type': 'OffsetAnalysis',
                        'message': f"ERR_OFFSET_FAIL: {str(e)}"
                    })
            print(f"[Scanner-DEBUG-Task]   - File processing completed: '{filename}'")

        f_mtime = 0.0
        f_size = 0
        try:
            f_mtime = os.path.getmtime(full_path)
            f_size = os.path.getsize(full_path)
        except Exception:
            pass

        results.append({
            'full_path': full_path,
            'filename': filename,
            'file_format': file_format,
            'series_name': item_series_name,
            'title': None,
            'cover_image': cover_image,
            'banner_image': shared_banner_image,
            'clear_banner': bool(
                banner_source_checked
                and db_banner_images.get(full_path)
                and not banner_source_present
            ),
            'offsets_data': offsets_data,
            'skip': skip,
            'offset_only': offset_only,  # Whether it's offset-only fast path
            'embedded_metadata_checked': (
                embedded_metadata_checked if not skip and not offset_only else False
            ),
            'folder_cover_only': folder_cover_only_update,
            'file_mtime': f_mtime,
            'file_size': f_size,
            'merged_meta': {
                key: value for key, value in book_meta.items()
                if key not in ('cover_b64_map', 'parser_warnings')
            },
        })
        report_progress('item_done', full_path)

    if has_imgdir_candidate:
        # 이미지 폴더(imgdir)는 "현재 폴더=책", "부모 폴더=시리즈" 규칙을 사용한다.
        parent_folder = os.path.basename(os.path.dirname(root.rstrip('/')))
        imgdir_series_name = _normalize_series_text(parent_folder) if parent_folder else series_name
        imgdir_title = os.path.basename(root)
        imgdir_folder_cover_only_update = bool(
            imgdir_skip
            and batch_cover_image
            and db_book_ids
            and imgdir_virtual_path in db_book_ids
            and db_cover_images.get(canonical_path(imgdir_virtual_path)) != batch_cover_image
        )
        imgdir_cover = batch_cover_image
        imgdir_banner = shared_banner_image
        if not imgdir_skip and not imgdir_cover:
            try:
                imgdir_cover = get_imgdir_cover(root, imgdir_virtual_path, force=force, library_id=library_id)
            except Exception as e:
                print(f"[Scanner-DEBUG-Task] ❌ IMGDIR cover extraction failed: '{root}' - {e}")
                errors.append({
                    'file_path': imgdir_virtual_path,
                    'filename': IMGDIR_VIRTUAL_FILENAME,
                    'error_type': 'NoCover',
                    'message': f"IMGDIR cover extraction failed: {str(e)}"
                })
            if imgdir_banner is None and can_read_folder_banner:
                try:
                    imgdir_banner = get_folder_banner(imgdir_virtual_path, root, banner_b64=merged_meta.get('banner_b64'), force=force, library_id=library_id)
                except Exception as e:
                    print(f"[Scanner-DEBUG-Task] ⚠️ IMGDIR banner extraction failed ('{root}'): {e}")

        f_mtime = 0.0
        f_size = 0
        try:
            f_mtime = os.path.getmtime(root)
            f_size = sum(
                os.path.getsize(join_canonical(root, f))
                for f in image_files
                if os.path.exists(join_canonical(root, f))
            )
        except Exception:
            pass

        results.append({
            'full_path': imgdir_virtual_path,
            'filename': IMGDIR_VIRTUAL_FILENAME,
            'file_format': 'imgdir',
            'series_name': imgdir_series_name,
            'title': imgdir_title,
            'cover_image': imgdir_cover,
            'banner_image': imgdir_banner,
            'clear_banner': bool(
                banner_source_checked
                and db_banner_images.get(imgdir_virtual_path)
                and not banner_source_present
            ),
            'offsets_data': [],
            'skip': imgdir_skip,
            'offset_only': False,
            'file_mtime': f_mtime,
            'file_size': f_size,
        })

    # Clear references to large base64 maps used to free memory
    merged_meta.pop('cover_b64_map', None)

    gc.collect()
    print(f"[Scanner-DEBUG-Task] 📁 process_folder_task completed - folder: '{root}'")
    return {
        'root': root,
        'merged_meta': merged_meta,
        'results': results,
        'errors': errors,
        'dir_mtime': dir_mtime,
        'meta_mtime': meta_mtime
    }

def process_folder_covers(parent_dir, folder_rows, is_remote, library_id, use_folder_cover=False):
    """Extract covers by folder. Share to rest if first book succeeds."""
    from utils.sort_helper import natural_sort_key
    folder_rows = sorted(
        folder_rows,
        key=lambda row: natural_sort_key(str(row['file_path'])),
    )
    merged_meta = merge_local_metadata(parent_dir, is_remote=is_remote)
    
    is_series = bool(merged_meta.get('has_yaml') and merged_meta.get('is_webtoon'))
    is_json_only = bool(not merged_meta.get('has_yaml') and merged_meta.get('is_webtoon'))
    series_cover_url = merged_meta.get('cover_image_url', '') if is_json_only else ''
    b64_keys_lower = {k.lower(): v for k, v in merged_meta.get('cover_b64_map', {}).items()}
    
    shared_cover = None
    results = []

    if use_folder_cover and not (is_remote and parent_dir.startswith(('gdrive:', 'gdrive://'))):
        # cover.jpg is the explicit folder-level source. It is generated once
        # and every unlocked book stores the same DB reference.
        shared_cover = get_folder_batch_cover(parent_dir, library_id, force=True)

    if use_folder_cover and not shared_cover:
        # No sidecar: reuse the first valid existing reference. This makes
        # enabling the option cheap and avoids extracting a second copy.
        from services.cover_storage_service import get_covers_dir
        for row in folder_rows:
            existing_cover = row['cover_image'] if 'cover_image' in row.keys() else None
            if not existing_cover or existing_cover == 'NO_COVER':
                continue
            existing_path = os.path.join(get_covers_dir(), existing_cover)
            try:
                if os.path.isfile(existing_path) and os.path.getsize(existing_path) > 0:
                    shared_cover = existing_cover
                    break
            except OSError:
                continue

    if use_folder_cover and shared_cover:
        shared_results = []
        for row in folder_rows:
            try:
                metadata_locked = int(row['metadata_locked'] or 0)
            except (KeyError, IndexError, TypeError):
                metadata_locked = 0
            if not metadata_locked:
                shared_results.append((row['id'], shared_cover))
        return shared_results
    
    for row in folder_rows:
        book_id = row['id']
        file_path = row['file_path']
        filename = os.path.basename(file_path)
        series_name = row['series_name']
        file_format = (row['file_format'] or '').lower() if 'file_format' in row.keys() else ''
        is_imgdir = (file_format == 'imgdir') or file_path.lower().endswith('.imgdir')
        imgdir_folder_path = os.path.dirname(file_path) if is_imgdir else None
        
        file_exists = os.path.exists(file_path)
        
        cover_image = None
        filename_lower = filename.lower()
        
        # 1) kavita.yaml Base64 cover - no actual file access needed, remote files supported
        if filename_lower in b64_keys_lower:
            cover_image = extract_cover_from_b64(file_path, b64_keys_lower[filename_lower], force=True, library_id=library_id)
        
        # 2) Reuse already shared cover (if series folder) - no file access needed
        if not cover_image and shared_cover:
            print(f"[Scanner-Covers] Series cover cloned: '{filename}'")
            cover_image = shared_cover
        
        # 3) series.json URL download - no actual file access needed, remote files supported
        if not cover_image and is_json_only and series_cover_url:
            cover_image = download_cover_from_url(file_path, series_cover_url, force=True, library_id=library_id)
        
        # 4) Fallback: first image in archive - requires file access, skip if none -> delegate to Lazy Scanner
        if not cover_image:
            if is_imgdir and imgdir_folder_path and os.path.isdir(imgdir_folder_path):
                cover_image = get_imgdir_cover(imgdir_folder_path, file_path, force=True, library_id=library_id)
            elif not file_exists:
                print(f"[Scanner-Covers] Remote file unreachable -> Delegated to Lazy scanner: '{filename}'")
            else:
                cover_image = get_series_cover_fallback(
                    series_name, parent_dir, force=True, is_remote=is_remote,
                    filename=filename, file_path=file_path, library_id=library_id
                )

        
        # Cache upon first successful shared cover
        if use_folder_cover and cover_image and not shared_cover:
            shared_cover = cover_image
        elif (is_series or is_json_only) and cover_image and not shared_cover:
            shared_cover = cover_image
        
        if cover_image:
            results.append((book_id, cover_image))
    
    return results
