# -*- coding: utf-8 -*-
import json
from repositories.metadata_repository import MetadataRepository

class MetadataService:
    @staticmethod
    def get_meta_recommend(db_type, series_name, account):
        rows = MetadataRepository.get_meta_recommend(db_type, series_name, account)
        return [
            {
                'id': r['id'],
                'series_name': r['series_name'],
                'author': r['author'] or '-',
                'publisher': r['publisher'] or '-',
                'summary': r['summary'],
                'cover_image': r['cover_image'] or ''
            }
            for r in rows
        ]

    @staticmethod
    def copy_metadata(db_type, target_series, target_lib_id, source_book_id):
        missing = MetadataRepository.copy_metadata(db_type, target_series, target_lib_id, source_book_id)
        if missing is None:
            from services.series_service import SeriesService

            SeriesService.invalidate_all_books_cache(db_type)
        return missing

    @staticmethod
    def get_searchable_plugins():
        """수동 검색 모달에 사용 가능한 메타데이터 플러그인 목록 조회"""
        try:
            from services.metadata_factory import MetadataFactory
            all_providers = MetadataFactory.get_all_searchable_providers()
            return [p for p in all_providers if p.get('enabled', True)]
        except Exception as e:
            print(f"[MetadataService] Plugin list retrieval failed: {type(e).__name__}")
            return []

    @staticmethod
    def search_metadata(db_type, query, source=None):
        return MetadataService.search_metadata_with_status(db_type, query, source)['results']

    @staticmethod
    def search_metadata_with_status(db_type, query, source=None):
        try:
            from services.metadata_factory import MetadataFactory
            provider = MetadataFactory.get_provider_by_id(source)
            if callable(getattr(type(provider), 'search_with_status', None)):
                result = provider.search_with_status(db_type, query)
                response = {'success': True, 'results': result['results']}
                if result.get('error_code') == 'metadata_provider_unavailable' and result.get('retryable') is True:
                    response.update(error_code='metadata_provider_unavailable', retryable=True)
                return response
            return {'success': True, 'results': provider.search(db_type, query)}
        except Exception as error:
            print(f"[MetadataService] Metadata search failed: {type(error).__name__}")
            return {'success': True, 'results': []}

    @staticmethod
    def apply_metadata(db_type, book_id, item_data, source=None):
        """지정된 source(플러그인 ID)를 이용해 선택한 메타데이터를 도서 정보에 적용"""
        from services.metadata_factory import MetadataFactory
        provider = MetadataFactory.get_provider_by_id(source)
        success, message = provider.apply(db_type, book_id, item_data)
        if success and db_type in ('general', 'adult'):
            from services.series_service import SeriesService

            SeriesService.invalidate_all_books_cache(db_type)
        return success, message

    @staticmethod
    def search_aladin(db_type, query):
        """하위 호환성 유지용"""
        from services.metadata_factory import MetadataFactory
        provider = MetadataFactory.get_provider_by_id('aladin')
        if provider:
            return provider.search(db_type, query)
        return []
