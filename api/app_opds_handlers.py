# -*- coding: utf-8 -*-
"""Shared handlers used by api/app_opds.py routes."""

from flask import jsonify, request

from api.helpers.media_detail import display_detail_book
from api.opds_common.xml import build_external_request_url, opensearch_description

from services.book_detail_service import BookDetailService
from services.opds_service import (
    resolve_series_feed,
    get_book_entries,
    get_favorite_entries,
    get_library_list,
    get_recently_added_entries,
    get_recently_read_entries,
    get_series_entries,
    search_books_entries,
)
from services.opds_compat_service import comic_series_page


class AppOpdsHandlers:
    def __init__(
        self,
        *,
        check_auth_cached,
        get_current_user,
        unauthorized,
        opds_xml,
        atom_response,
        parse_paging_args,
        get_page_params,
        filter_supported_books,
        enrich_books,
    ):
        self._check_auth_cached = check_auth_cached
        self._get_current_user = get_current_user
        self._unauthorized = unauthorized
        self._opds_xml = opds_xml
        self._atom_response = atom_response
        self._parse_paging_args = parse_paging_args
        self._get_page_params = get_page_params
        self._filter_supported_books = filter_supported_books
        self._enrich_books = enrich_books

    def handle_root_feed(self, is_adult: bool):
        user = self._get_current_user(is_adult=is_adult)
        if not user:
            return self._unauthorized()

        db_type = 'adult' if is_adult else 'general'
        libs = get_library_list(db_type, account=user)
        urn_prefix = 'urn:app:adult' if is_adult else 'urn:app'
        entries = [
            {
                'id': f"{urn_prefix}:library:{lib['id']}",
                'title': lib['name'],
                'type': 'navigation',
                'href': f"/app-opds/adult/library/{lib['id']}" if is_adult else f"/app-opds/library/{lib['id']}",
            }
            for lib in libs
        ]
        if is_adult:
            entries.extend([
                {'id': 'urn:app:adult:recently-added', 'title': '신규 추가', 'type': 'navigation', 'href': '/app-opds/adult/recently-added'},
                {'id': 'urn:app:adult:recently-read', 'title': '최근 읽은 도서', 'type': 'navigation', 'href': '/app-opds/adult/recently-read'},
                {'id': 'urn:app:adult:favorite', 'title': '즐겨찾기', 'type': 'navigation', 'href': '/app-opds-adult/favorite/books'},
            ])
            title = 'BookOasis App Adult OPDS Catalog'
        else:
            entries.extend([
                {'id': 'urn:app:recently-added', 'title': '신규 추가', 'type': 'navigation', 'href': '/app-opds/recently-added'},
                {'id': 'urn:app:recently-read', 'title': '최근 읽은 도서', 'type': 'navigation', 'href': '/app-opds/recently-read'},
                {'id': 'urn:app:favorite', 'title': '즐겨찾기', 'type': 'navigation', 'href': '/app-opds/favorite/books'},
            ])
            title = 'BookOasis App OPDS Catalog'

        xml = self._opds_xml(db_type, title, entries, is_adult=is_adult)
        return self._atom_response(xml)

    def handle_media_api_compat(self, is_adult: bool):
        if not self._check_auth_cached(is_adult=is_adult):
            return self._unauthorized()

        current_user = self._get_current_user(is_adult=is_adult)
        if not current_user or not current_user.get('id'):
            return self._unauthorized()
        db_type = request.args.get('type', 'adult' if is_adult else 'general')
        if db_type not in ('general', 'adult'):
            return jsonify(success=False, error='Unsupported library type'), 400
        if (not is_adult) and db_type == 'adult' and not self._check_auth_cached(is_adult=True):
            return self._unauthorized()

        library_id = request.args.get('library_id', 'all')
        search_query = request.args.get('search', '').strip()
        sort = request.args.get('sort', 'asc').strip().lower()

        try:
            if request.path.endswith('/all-list'):
                series_list, _ = comic_series_page(db_type, current_user, library_id)
                return jsonify({'success': True, 'series': series_list})

            page, limit = self._parse_paging_args(default_limit=30)
            series_list, has_more = comic_series_page(
                db_type, current_user, library_id, page=page, limit=limit,
                search=search_query, sort=sort,
            )
            return jsonify({'success': True, 'series': series_list, 'has_more': has_more})
        except Exception:
            return jsonify(success=False, error='Reader service unavailable'), 503

    def handle_media_libraries_compat(self, is_adult: bool):
        if not self._check_auth_cached(is_adult=is_adult):
            return self._unauthorized()

        current_user = self._get_current_user(is_adult=is_adult)
        if not current_user or not current_user.get('id'):
            return self._unauthorized()

        db_type = request.args.get('type', 'adult' if is_adult else 'general')
        if db_type not in ('general', 'adult'):
            return jsonify(success=False, error='Unsupported library type'), 400
        if (not is_adult) and db_type == 'adult' and not self._check_auth_cached(is_adult=True):
            return self._unauthorized()

        try:
            libraries = get_library_list(db_type, account=current_user, include_counts=True)
            return jsonify({'success': True, 'libraries': libraries})
        except Exception:
            return jsonify(success=False, error='Reader service unavailable'), 503

    def handle_media_detail_compat(self, is_adult: bool):
        if not self._check_auth_cached(is_adult=is_adult):
            return self._unauthorized()

        current_user = self._get_current_user(is_adult=is_adult)
        if not current_user or not current_user.get('id'):
            return self._unauthorized()
        user_id = current_user['id']
        role = current_user['role']

        db_type = request.args.get('type', 'adult' if is_adult else 'general')
        if db_type not in ('general', 'adult'):
            return jsonify(success=False, error='Unsupported library type'), 400
        if (not is_adult) and db_type == 'adult' and not self._check_auth_cached(is_adult=True):
            return self._unauthorized()

        series_name = request.args.get('series', '')
        library_id = request.args.get('library_id', 'all')

        try:
            detail = BookDetailService.get_media_detail_result(
                db_type,
                series_name,
                library_id,
                user_id=user_id,
                role=role,
                restrict_same_directory=False, opds_account=current_user,
            )
            if detail.get('error_code') or not detail['books']:
                return jsonify(success=False, error='Book not found'), 404
            meta = detail['meta']
            books_list = self._filter_supported_books(detail['books'])
            books_list = self._enrich_books(books_list, db_type, is_adult_prefix=is_adult)
            return jsonify(success=True, meta=meta, books=[display_detail_book(book) for book in books_list])
        except Exception:
            return jsonify(success=False, error='Reader service unavailable'), 503

    def handle_login_compat(self, is_adult: bool):
        if not self._check_auth_cached(is_adult=is_adult):
            return self._unauthorized()
        return jsonify({'success': True})

    def handle_library_feed(self, is_adult: bool, lib_id: int):
        user = self._get_current_user(is_adult=is_adult)
        if not user:
            return self._unauthorized()

        db_type = 'adult' if is_adult else 'general'

        if is_adult:
            entries = get_series_entries('adult', lib_id, '/app-opds/adult/series', 'app:adult', account=user)
            xml = self._opds_xml('adult', 'Adult Library Series', entries, is_adult=True)
        else:
            entries = get_series_entries('general', lib_id, '/app-opds/series', 'app:general', account=user)
            xml = self._opds_xml('general', 'Library Series', entries)

        return self._atom_response(xml)

    def handle_series_feed(self, is_adult: bool, lib_id, series_name: str):
        user = self._get_current_user(is_adult=is_adult)
        if not user:
            return self._unauthorized()

        # Flask decodes the path once; decoding it again breaks names such as '100%AB'.
        resolved_series_name, title_query = resolve_series_feed(series_name, request.args)
        db_type = 'adult' if is_adult else 'general'
        page, page_size, offset = self._get_page_params()
        if is_adult:
            entries, total = get_book_entries('adult', lib_id, resolved_series_name, '/app-opds/download/adult', 'app:adult', limit=page_size, offset=offset, account=user)
        else:
            entries, total = get_book_entries('general', lib_id, resolved_series_name, '/app-opds/download/general', 'app:general', limit=page_size, offset=offset, account=user)

        next_link = None
        if offset + page_size < total:
            next_link = build_external_request_url(request, {**title_query, 'page': page + 1, 'page_size': page_size})

        if is_adult:
            xml = self._opds_xml('adult', f'Adult Series: {resolved_series_name}', entries, is_adult=True, next_link=next_link)
        else:
            xml = self._opds_xml('general', f'Series: {resolved_series_name}', entries, next_link=next_link)

        return self._atom_response(xml)

    def handle_recently_feed(self, is_adult: bool, kind: str):
        user = self._get_current_user(is_adult=is_adult)
        if not user:
            return self._unauthorized()

        db_type = 'adult' if is_adult else 'general'

        if kind == 'added':
            entries = get_recently_added_entries(db_type, f'/app-opds/download/{db_type}', f'app:{db_type}', account=user)
            title = '신규 추가'
        elif kind == 'read':
            entries = get_recently_read_entries(db_type, f'/app-opds/download/{db_type}', f'app:{db_type}', user_id=user['id'], account=user)
            title = '최근 읽은 도서'
        elif kind == 'favorite':
            entries = get_favorite_entries(db_type, f'/app-opds/download/{db_type}', f'app:{db_type}', user_id=user['id'], account=user)
            title = '즐겨찾기'
        else:
            return self._unauthorized()

        xml = self._opds_xml(db_type, title, entries, is_adult=is_adult)
        return self._atom_response(xml)

    def handle_search_feed(self, is_adult: bool):
        query = request.args.get('q') or request.args.get('query') or ''
        if not query:
            return opensearch_description(request, 'BookOasis Adult' if is_adult else 'BookOasis')

        # Actual search requests require authentication.
        if not self._check_auth_cached(is_adult=is_adult):
            return self._unauthorized()

        current_user = self._get_current_user(is_adult=is_adult)
        if not current_user:
            return self._unauthorized()

        page, page_size, offset = self._get_page_params()
        if is_adult:
            entries, total = search_books_entries(
                'adult', query, '/app-opds/download/adult', 'app:adult',
                limit=page_size, offset=offset,
                user_id=current_user['id'], role=current_user['role'], account=current_user
            )
        else:
            entries, total = search_books_entries(
                'general', query, '/app-opds/download/general', 'app:general',
                limit=page_size, offset=offset,
                user_id=current_user['id'], role=current_user['role'], account=current_user
            )

        next_link = None
        if offset + page_size < total:
            next_link = build_external_request_url(request, {'q': query, 'page': page + 1, 'page_size': page_size})

        if is_adult:
            xml = self._opds_xml('adult', f'성인 검색 결과: {query}', entries, is_adult=True, next_link=next_link)
        else:
            xml = self._opds_xml('general', f'검색 결과: {query}', entries, next_link=next_link)
        return self._atom_response(xml)
