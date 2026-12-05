# -*- coding: utf-8 -*-
"""관리자 표와 MCP의 일반·성인 도서 시리즈 메타데이터 부분 수정.

전달한 필드만 바꾸며 상세 화면과 같은 판본 범위, 캐시 무효화 및 자동 잠금을 사용한다.
"""
import re

ALLOWED_FIELDS = ('author', 'isbn', 'publisher', 'summary', 'link', 'genre', 'tags', 'series_alias', 'books_lv', 'publication_status')
PUBLICATION_STATUS_VALUES = ('0', '1', '2')  # 연재 / 휴재 / 완결


class SeriesMetadataError(ValueError):
    """Expected input or series selection error with a stable reason."""

    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(message)


def validate_fields(fields, strict_values=False):
    """허용 필드·값 검증. 문제가 있으면 ValueError.

    방어심층화: 이 필드들은 프론트가 이스케이프 없이 innerHTML로 그리던 저장형 XSS 싱크였다(렌더링 쪽은
    따로 고쳤다). 자유 텍스트를 넣을 수 있는 쓰기 경로라 여기서도 HTML 태그(<, >)는 거부한다.
    strict_values=True면 등급·연재 상태를 정해진 값(또는 빈 값)으로만 받는다 (화면의 선택 상자용)."""
    unknown = [k for k in fields if k not in ALLOWED_FIELDS]
    if unknown:
        raise SeriesMetadataError('field_invalid', f"허용되지 않는 필드입니다: {', '.join(unknown)} (허용: {', '.join(ALLOWED_FIELDS)})")

    for key, value in fields.items():
        if value is not None and ('<' in str(value) or '>' in str(value)):
            raise SeriesMetadataError('plain_text_required', f"'{key}' 필드에 '<' 또는 '>' 문자를 포함할 수 없습니다 (HTML 태그 삽입 방지).")
    if fields.get('link') is not None and fields['link'] and not re.match(r'^https?://', fields['link'].strip(), re.IGNORECASE):
        raise SeriesMetadataError('link_invalid', "link는 http:// 또는 https://로 시작해야 합니다.")

    if strict_values:
        from services.content_rating_service import ALLOWED_BOOKS_LV_VALUES
        books_lv = fields.get('books_lv')
        if books_lv and books_lv not in ALLOWED_BOOKS_LV_VALUES:
            raise SeriesMetadataError('rating_invalid', f"허용되지 않는 등급 값입니다: {books_lv}")
        status = fields.get('publication_status')
        if status and str(status) not in PUBLICATION_STATUS_VALUES:
            raise SeriesMetadataError('publication_invalid', f"허용되지 않는 연재 상태 값입니다: {status}")


def _prepare_fields(db_type, series_name, library_id, fields, representative_book_id):
    from repositories.book_repository import BookRepository
    series_name = str(series_name or '').strip()
    if not series_name:
        raise SeriesMetadataError('series_required', '시리즈명이 비어 있습니다.')
    library_ids = BookRepository.get_series_library_ids(db_type, series_name)
    requested = str(library_id or '').strip()
    if requested and requested.lower() != 'all':
        try:
            resolved_library_id = int(requested) if requested.isdecimal() else None
        except ValueError:
            resolved_library_id = None
        if resolved_library_id not in library_ids:
            raise SeriesMetadataError('library_not_found', '해당 카테고리에서 시리즈를 찾을 수 없습니다.')
    elif len(library_ids) == 1:
        resolved_library_id = library_ids[0]
    elif not library_ids:
        raise SeriesMetadataError('series_not_found', f'시리즈를 찾을 수 없습니다: {series_name}')
    else:
        raise SeriesMetadataError('library_required', '같은 이름의 시리즈가 여러 카테고리에 있습니다. library_id를 지정해 주세요.')

    # 현재 값은 DB 원본으로 읽는다. 예전엔 화면용 get_media_detail()의 meta를 썼는데, 그건 빈 값을
    # 표시용 문구(작가·출판사 '-', 줄거리 '등록된 설명이 없습니다.')로 채워 주므로 다른 필드 하나만 고쳐도
    # 그 문구가 DB에 저장됐다 (빈 값 필터에서도 빠진다).
    book_ids = {representative_book_id} if representative_book_id is not None else None
    current_row = BookRepository.get_series_meta(
        db_type, series_name, resolved_library_id, '', [], book_ids=book_ids,
    )
    if not current_row:
        raise SeriesMetadataError('series_not_found', f"시리즈를 찾을 수 없습니다: {series_name}")
    patch = {key: value for key, value in fields.items() if value is not None}
    before = {key: current_row.get(key) if current_row.get(key) is not None else '' for key in patch}
    changes = {key: {'before': before[key], 'after': value} for key, value in patch.items() if before[key] != value}
    return series_name, resolved_library_id, patch, changes


def preview_fields(db_type, series_name, library_id, fields):
    """읽기 전용. 실제 저장과 같은 대상 범위 및 원본 값으로 변경 내용을 계산한다."""
    from services.book_cover_uploads import MetadataValidationError, resolve_book_metadata_anchor

    series_name, resolved_library_id, _, changes = _prepare_fields(db_type, series_name, library_id, fields, None)
    try:
        anchor = resolve_book_metadata_anchor(db_type, series_name, resolved_library_id)
    except MetadataValidationError:
        raise SeriesMetadataError('target_unavailable', '편집할 작품을 하나로 구별할 수 없습니다.') from None
    return changes, {'library_id': resolved_library_id, 'representative_book_id': anchor}


def apply_fields(db_type, series_name, library_id, fields, *, representative_book_id=None):
    """시리즈의 지정된 필드만 변경하고 대표 권의 바뀐 값을 반환한다."""
    from services.book_cover_uploads import MetadataValidationError
    from services.book_detail_service import save_book_detail_fields

    series_name, resolved_library_id, patch, changes = _prepare_fields(
        db_type, series_name, library_id, fields, representative_book_id,
    )
    try:
        save_book_detail_fields(
            db_type, series_name, patch, cover=None, library_id=resolved_library_id, anchor=representative_book_id,
        )
    except MetadataValidationError:
        raise SeriesMetadataError('target_unavailable', '표를 새로고침한 뒤 편집할 작품을 다시 선택해 주세요.') from None

    return changes
