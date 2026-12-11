# -*- coding: utf-8 -*-
from collections import Counter
import datetime

from flask import Blueprint, jsonify, request, session

from api.auth import admin_required, check_adult_permission, login_required
from repositories.reading_progress_repository import ReadingProgressRepository
from repositories.settings_repository import SettingsRepository
from services.home_welcome_service import InvalidActivityYear, get_reading_activity, get_today_reading
from services.reading_history_service import ReadingHistoryService
from services.stats_service import reading_days, reading_streak_days
from utils.db_engine import is_postgresql_mode
from utils.http_errors import failure_response, request_rejection
from utils.media_types import MEDIA_DB_TYPES

dashboard_insights_bp = Blueprint('dashboard_insights_api', __name__)


@dashboard_insights_bp.after_request
def dashboard_personal_response(response):
    response.cache_control.private = True
    response.cache_control.no_store = True
    response.vary.add('Cookie')
    return response


@dashboard_insights_bp.route('/api/dashboard/activity', methods=['GET'])
@login_required
def get_reading_activity_api():
    db_type = request.args.get('library_type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'dashboard_library_invalid', 'api.err_edition_context')
    if db_type == 'adult' and not check_adult_permission(db_type):
        return request_rejection(403, 'dashboard_library_forbidden', 'api.err_no_adult_access')
    try:
        if is_postgresql_mode():
            from services.catalog.dashboard import get_activity

            activity = get_activity(db_type, session['user_id'], request.args.get('year'))
        else:
            activity = get_reading_activity(db_type, session['user_id'], request.args.get('year'))
        return jsonify(success=True, activity=activity)
    except InvalidActivityYear:
        return request_rejection(400, 'reading_activity_invalid_year', 'dashboard.activity_invalid_year')
    except Exception as error:
        return failure_response(error, 500, 'reading_activity_failed', 'dashboard.activity_load_fail')


@dashboard_insights_bp.route('/api/dashboard/today', methods=['GET'])
@login_required
def get_today_reading_api():
    db_type = request.args.get('library_type', 'general')
    if db_type not in MEDIA_DB_TYPES:
        return request_rejection(400, 'dashboard_library_invalid', 'api.err_edition_context')
    if db_type == 'adult' and not check_adult_permission(db_type):
        return request_rejection(403, 'dashboard_library_forbidden', 'api.err_no_adult_access')
    try:
        if is_postgresql_mode():
            from services.catalog.dashboard import get_today

            return jsonify(success=True, today=get_today(db_type, session['user_id']))
        return jsonify(success=True, today=get_today_reading(db_type, session['user_id']))
    except Exception as error:
        return failure_response(error, 500, 'today_reading_failed', 'api.err_dashboard_reading_failed')


@dashboard_insights_bp.route('/api/dashboard/insights', methods=['GET'])
@login_required
def get_dashboard_insights():
    try:
        user_id = session['user_id']

        db_type = request.args.get('library_type', 'general')
        if db_type not in MEDIA_DB_TYPES:
            db_type = 'general'

        if db_type == 'adult' and not check_adult_permission(db_type):
            return request_rejection(403, 'dashboard_library_forbidden', 'api.err_no_adult_access')

        if is_postgresql_mode():
            from services.catalog.dashboard import get_insights

            return jsonify(success=True, **get_insights(db_type, user_id))

        # 1. Currently Reading & 히스토리 도서 목록 (검증된 ReadingHistoryService 활용)
        currently_reading = []
        history_books = []
        try:
            history_books = ReadingHistoryService.get_history(
                db_type,
                user_id=user_id,
                content_rating_max=session.get('content_rating_max', 18),
            ) or []
            playback = db_type in ('audiobook', 'video')
            for book in history_books:
                position = book.get('pages_read') or 0
                playback_percent = book.get('total_progress_pct') or 0
                if book.get('is_completed') == 1 or (position <= 0 and playback_percent <= 0):
                    continue

                if playback:
                    percent = round(playback_percent)
                else:
                    pages = book.get('total_pages') or 0
                    percent = round(position / pages * 100) if pages > 0 else 10
                item = dict(book)
                item['progress_pct'] = max(1, min(98, percent))
                item['format'] = item.get('file_format', '')
                item['cover_url'] = book.get('cover_image') or f'/api/cover/{book["id"]}?type={db_type}'
                currently_reading.append(item)
                if len(currently_reading) >= 2:
                    break
        except Exception as e:
            print(f"[Insights] Reading history error: {e}")

        # DB settings 테이블에서 저장된 연간 목표 권수 읽기
        target_annual_books = 30
        try:
            val = SettingsRepository.get_user_value(user_id, 'ANNUAL_READING_GOAL')
            if val is None:
                val = SettingsRepository.get_value('ANNUAL_READING_GOAL')
            if val and str(val).isdigit():
                target_annual_books = max(1, int(val))
        except Exception as e:
            print(f"[Insights] Read ANNUAL_READING_GOAL error: {e}")

        # 2. Reading Streak & Last 7 Days
        streak_days = 0
        last_7_days = [False] * 7
        today = datetime.date.today()
        
        try:
            if db_type in ('general', 'adult'):
                # Every day in the daily reading log, as the statistics view counts its streak;
                # user_progress keeps only the last date of each book.
                read_dates_set = set(reading_days(db_type, user_id))
            else:
                read_dates_set = set(ReadingProgressRepository.get_distinct_read_dates(db_type, user_id))

            for i in range(7):
                day_target = today - datetime.timedelta(days=(6 - i))
                if day_target.strftime('%Y-%m-%d') in read_dates_set:
                    last_7_days[i] = True

            # The statistics view shows the same streak (services/stats_service.py), except that
            # this card keeps its minimum of one day once anything was read.
            streak_days = reading_streak_days(read_dates_set, today, minimum_one=True)

        except Exception as e:
            print(f"[Insights] Streak query error: {e}")

        # 3. Annual Goal (2026 연간 완독 목표)
        completed_this_year = 0
        current_year = today.year
        try:
            completed_this_year = ReadingProgressRepository.get_completed_count_by_year(db_type, user_id, str(current_year))
        except Exception as e:
            print(f"[Insights] Annual goal error: {e}")

        annual_pct = min(100, int((completed_this_year / target_annual_books) * 100))

        # 4. Monthly Challenge
        completed_this_month = 0
        current_month_str = today.strftime('%Y-%m')
        try:
            completed_this_month = ReadingProgressRepository.get_completed_count_by_month(db_type, user_id, current_month_str)
        except Exception as e:
            print(f"[Insights] Monthly challenge error: {e}")

        target_monthly_books = 5
        monthly_pct = min(100, int((completed_this_month / target_monthly_books) * 100))

        # 5. Genre Breakdown 2026 (읽은 도서 장르/포맷 집계)
        genre_breakdown = []
        try:
            counts = Counter()
            for b in history_books:
                genre = b.get('genre') or b.get('category') or ''
                fmt = b.get('file_format') or ''
                
                if genre and str(genre).strip():
                    g_name = str(genre).strip()
                elif fmt and str(fmt).strip():
                    fmt_str = str(fmt).strip().upper()
                    if fmt_str in ('CBZ', 'CBR', 'ZIP', 'RAR'):
                        g_name = '만화책 (' + fmt_str + ')'
                    elif fmt_str == 'EPUB':
                        g_name = '전자책 (EPUB)'
                    elif fmt_str == 'TXT':
                        g_name = '텍스트 (TXT)'
                    elif fmt_str == 'PDF':
                        g_name = '문서 (PDF)'
                    elif fmt_str in ('MP3', 'M4B'):
                        g_name = '오디오북 (' + fmt_str + ')'
                    elif fmt_str == 'VIDEO':
                        g_name = '영상 강좌'
                    else:
                        g_name = fmt_str + ' 도서'
                else:
                    g_name = '기타/단행본'
                
                counts[g_name] += 1

            total_genre_cnt = sum(counts.values())
            colors = ['#a855f7', '#38bdf8', '#34d399', '#f97316', '#ec4899']

            for idx, (g_name, g_cnt) in enumerate(counts.most_common(4)):
                g_pct = int(round((g_cnt / total_genre_cnt) * 100)) if total_genre_cnt > 0 else 0
                genre_breakdown.append({
                    'name': g_name,
                    'count': g_cnt,
                    'pct': g_pct,
                    'color': colors[idx % len(colors)]
                })
        except Exception as e:
            print(f"[Insights] Genre breakdown error: {e}")

        return jsonify({
            'success': True,
            'streak': {
                'days': streak_days,
                'last_7_days': last_7_days
            },
            'currently_reading': currently_reading,
            'annual_goal': {
                'year': current_year,
                'target': target_annual_books,
                'completed': completed_this_year,
                'pct': annual_pct
            },
            'monthly_challenge': {
                'month_name': today.strftime('%B'),
                'target': target_monthly_books,
                'completed': completed_this_month,
                'pct': monthly_pct
            },
            'genre_breakdown': genre_breakdown
        })
    except Exception as error:
        return failure_response(error, 500, 'reading_insights_failed', 'api.err_dashboard_reading_failed')


@dashboard_insights_bp.route('/api/dashboard/goal', methods=['POST'])
@login_required
def save_reading_goal():
    """Save the signed-in reader's annual goal across their media libraries."""
    data = request.get_json(silent=True)
    value = data.get('target_books') if isinstance(data, dict) else None
    try:
        if not str(value).isdecimal():
            raise ValueError
        target = max(1, int(value))
    except (ValueError, TypeError):
        return request_rejection(400, 'reading_goal_invalid', 'dashboard.insights_goal_invalid')
    try:
        if is_postgresql_mode():
            from repositories.catalog.settings_repository import SettingsRepository as NativeSettings

            NativeSettings.set_user_value(session['user_id'], 'ANNUAL_READING_GOAL', str(target))
        else:
            SettingsRepository.set_user_value(session['user_id'], 'ANNUAL_READING_GOAL', str(target))
    except Exception as error:
        return failure_response(error, 503, 'reading_goal_save_failed', 'dashboard.insights_goal_save_fail')
    return jsonify(success=True, target_books=target)


@dashboard_insights_bp.route('/api/dashboard/top100', methods=['GET'])
@login_required
def get_dashboard_top100_api():
    """Return daily Ridibooks TOP 100 rankings filtered to libraries accessible by the reader."""
    from services.content_rating_service import get_user_content_rating_max
    from services.ridibooks_top100_service import query_top100

    db_type = request.args.get('library_type', 'general')
    if db_type not in ('general', 'adult'):
        db_type = 'general'
    if db_type == 'adult' and not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')

    category = request.args.get('category', 'comics')
    period = request.args.get('period', 'weekly')
    novel_format = request.args.get('format', 'all')
    if category not in ('comics', 'novel'):
        return request_rejection(400, 'invalid_top100_category', 'api.invalid_request')
    if period not in ('weekly', 'monthly', 'steady'):
        return request_rejection(400, 'invalid_top100_period', 'api.invalid_request')
    if novel_format not in ('all', 'lightnovel', 'webnovel'):
        return request_rejection(400, 'invalid_top100_format', 'api.invalid_request')

    try:
        user_id = session.get('user_id')
        max_rating = get_user_content_rating_max({'content_rating_max': session.get('content_rating_max', 18)})
        result = query_top100(
            user_id,
            db_type=db_type,
            content_rating_max=max_rating,
            category=category,
            period=period,
            novel_format=novel_format,
        )
        return jsonify(result)
    except Exception as error:
        return failure_response(error, 500, 'top100_failed', 'api.err_dashboard_reading_failed')


@dashboard_insights_bp.route('/api/dashboard/top100/refresh', methods=['GET'])
@admin_required
def get_dashboard_top100_refresh_api():
    from services.ridibooks_top100_service import collection_progress

    return jsonify(success=True, progress=collection_progress()), 200, {'Cache-Control': 'no-store'}


@dashboard_insights_bp.route('/api/dashboard/top100/refresh', methods=['POST'])
@login_required
@admin_required
def refresh_dashboard_top100_api():
    """Force-refresh daily Ridibooks TOP 100 rankings immediately (admin only)."""
    from services.content_rating_service import get_user_content_rating_max
    from services.ridibooks_top100_service import collection_progress, collect_daily_snapshot, query_top100

    payload = request.get_json(silent=True) or {}
    db_type = str(payload.get('library_type') or request.args.get('library_type') or 'general').strip()
    if db_type not in ('general', 'adult'):
        db_type = 'general'
    if db_type == 'adult' and not check_adult_permission(db_type):
        return request_rejection(403, 'media_access_forbidden', 'api.err_no_adult_access')

    category = str(payload.get('category') or request.args.get('category') or 'comics').strip()
    period = str(payload.get('period') or request.args.get('period') or 'weekly').strip()
    novel_format = str(payload.get('format') or request.args.get('format') or 'all').strip()
    if category not in ('comics', 'novel'):
        return request_rejection(400, 'invalid_top100_category', 'api.invalid_request')
    if period not in ('weekly', 'monthly', 'steady'):
        return request_rejection(400, 'invalid_top100_period', 'api.invalid_request')
    if novel_format not in ('all', 'lightnovel', 'webnovel'):
        return request_rejection(400, 'invalid_top100_format', 'api.invalid_request')

    try:
        if payload.get('background') is True:
            collect_daily_snapshot(force=True, background=True)
            return jsonify(success=True, progress=collection_progress()), 202
        snapshot = collect_daily_snapshot(force=True)
        if collection_progress()['status'] == 'running':
            return jsonify(success=True, progress=collection_progress()), 202
        user_id = session.get('user_id')
        max_rating = get_user_content_rating_max({'content_rating_max': session.get('content_rating_max', 18)})
        result = query_top100(
            user_id,
            db_type=db_type,
            content_rating_max=max_rating,
            category=category,
            period=period,
            novel_format=novel_format,
            snapshot=snapshot,
        )
        result['collected_at'] = snapshot.get('collected_at', '') if isinstance(snapshot, dict) else ''
        return jsonify(result)
    except Exception as error:
        return failure_response(error, 500, 'top100_refresh_failed', 'api.err_dashboard_reading_failed')
