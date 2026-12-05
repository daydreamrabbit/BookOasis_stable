# -*- coding: utf-8 -*-
import os
from repositories.book_repository import BookRepository
from repositories.book_card_info import visible_card_summary
from utils.cache_helper import get_zip_file_hybrid
from services.stream_service import get_imgdir_files
from utils.drive_helper import is_gdrive_url

class BookInfoService:
    @staticmethod
    def get_viewer_info(db_type, book_id, *, book=None):
        row = book if book is not None else BookRepository.get_book_cover_image(db_type, book_id)
        if not row:
            return None

        total_pages = BookInfoService.get_total_pages(db_type, book_id, book=book)
        if total_pages is None:
            return None

        from services.scanned_artwork import scoped_reference
        return {
            'total_pages': total_pages,
            'cover_image': scoped_reference(db_type, book_id, 'cover', row['cover_image'])
        }

    @staticmethod
    def get_card_summary(db_type, book_id=None, series_name=None, library_id=None, *, account):
        series_name = str(series_name or '').strip()
        info = visible_card_summary(db_type, account, book_id, series_name, library_id)
        if info is None:
            return None
        if series_name and 'physical_path' in info:
            info['physical_path'] = os.path.dirname(info['physical_path'])
        return info

    @staticmethod
    def get_reader_info(db_type, book_id, user_id=None, *, book=None):
        """킷오스크 모드 등에서 openReader()를 book_id만으로 즉시 호출하기 위한 메타 조회"""
        row = book if book is not None else BookRepository.get_book_reader_info(db_type, book_id, user_id=user_id)
        if not row:
            return None

        total_pages = row['total_pages'] or 0
        # PDF.js는 파일을 열며 쪽수를 확인한다. 제목 조회를 위해 원격 PDF를
        # 서버에서 먼저 열어 세면 뷰어 진입까지 같은 파일을 중복 조회한다.
        if total_pages == 0 and (row['file_format'] or '').lower() != 'pdf':
            total_pages = BookInfoService.get_total_pages(db_type, book_id, book=row) or 0

        return {
            'id': row['id'],
            'title': row['title'],
            'file_format': row['file_format'],
            'total_pages': total_pages,
            'pages_read': row['pages_read'] or 0
        }

    @staticmethod
    def get_total_pages(db_type, book_id, *, book=None):
        row = book if book is not None else BookRepository.get_book_pages_and_path(db_type, book_id)
        if not row:
            return None

        total_pages = row['total_pages'] or 0
        file_format = (row['file_format'] or '').lower()
        file_path = row['file_path']

        imgdir_exists = file_format == 'imgdir' and file_path and os.path.isdir(os.path.dirname(file_path))
        # Lazy scans can leave a one-page placeholder. Virtual Drive paths are
        # resolved by get_zip_file_hybrid, not by os.path.exists().
        needs_count = total_pages == 0 or (total_pages == 1 and file_format in ('zip', 'cbz', 'imgdir'))
        if needs_count:
            from utils.filename_page_count import filename_page_count
            declared_pages = filename_page_count(file_path, file_format)
            if declared_pages:
                BookRepository.update_book_pages(db_type, book_id, declared_pages)
                return declared_pages
        if needs_count:
            total_pages = 0
        if needs_count and file_path and (os.path.exists(file_path) or imgdir_exists or is_gdrive_url(file_path)):
            if file_format in ('zip', 'cbz'):
                zf = get_zip_file_hybrid(file_path)
                if zf:
                    try:
                        from utils.archive_entry import is_page_image_name
                        total_pages = len([n for n in zf.namelist() if is_page_image_name(n)])
                    except Exception:
                        total_pages = 0

            elif file_format == 'imgdir':
                try:
                    total_pages = len(get_imgdir_files(os.path.dirname(file_path)))
                except Exception:
                    total_pages = 0

            elif file_format == 'pdf':
                try:
                    import pypdfium2 as pdfium
                    pdf = pdfium.PdfDocument(file_path)
                    total_pages = len(pdf)
                    pdf.close()
                except Exception:
                    total_pages = 0

            if total_pages > 0:
                BookRepository.update_book_pages(db_type, book_id, total_pages)

        return total_pages
