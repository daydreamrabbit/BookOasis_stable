# -*- coding: utf-8 -*-
"""Suggest unread series using the current reader's visible editions."""
from heapq import nlargest

from repositories.metadata_recommendations import find_reading_recommendation_series
from utils.cover_helper import get_cover_image_with_t


RECOMMEND_LIMIT = 20
MATCH_FIELDS = ('genre', 'tags', 'author')


def _tokenize(raw):
    if not raw:
        return set()
    return {token.strip() for token in str(raw).split(',') if token.strip()}


def _to_card_item(row):
    return {
        'id': row['id'],
        'series_name': row['series_name'],
        'library_id': row['library_id'],
        'file_format': row.get('file_format'),
        'cover_image': get_cover_image_with_t(row.get('cover_image'), row.get('cover_updated_at')),
        'score': row.get('score') or 0,
    }


def _rank_candidates(target_tokens, candidates, field, limit):
    scored = (
        (len(target_tokens & _tokenize(row[field])), row)
        for row in candidates
    )
    ranked = nlargest(
        limit, ((overlap, row) for overlap, row in scored if overlap),
        key=lambda match: (match[0], match[1]['score'] or 0, -match[1]['id']),
    )
    return [_to_card_item(row) for _, row in ranked]


def _latest_on_shelf(candidates, library_id, limit):
    latest = nlargest(
        limit, (row for row in candidates if row['library_id'] == library_id),
        key=lambda row: (str(row['created_at'] or ''), -row['id']),
    )
    return [_to_card_item(row) for row in latest]


class RecommendationService:
    @staticmethod
    def get_similar_series(db_type, series_name, library_id, *, account, limit=RECOMMEND_LIMIT):
        visible = find_reading_recommendation_series(db_type, account)
        target = min(
            (row for row in visible
             if row['series_name'] == series_name and (library_id is None or row['library_id'] == library_id)),
            key=lambda row: row['id'],
            default=None,
        )
        result = {'genre': [], 'tags': [], 'author': [],
                  'genre_is_fallback': False, 'tags_is_fallback': False}
        if target is None:
            return result

        excluded = {row['series_name'] for row in visible if row['has_read']}
        excluded.add(series_name)
        candidates = [row for row in visible if row['series_name'] not in excluded]
        tokens = {field: _tokenize(target[field]) for field in MATCH_FIELDS}
        fallback = _latest_on_shelf(candidates, target['library_id'], limit) if not (
            tokens['genre'] and tokens['tags']
        ) else []
        for field in ('genre', 'tags'):
            result[field + '_is_fallback'] = not tokens[field]
            result[field] = _rank_candidates(tokens[field], candidates, field, limit) if tokens[field] else fallback
        if tokens['author']:
            result['author'] = _rank_candidates(tokens['author'], candidates, 'author', limit)
        return result
