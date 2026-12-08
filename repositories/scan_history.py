"""Read and format terminal scan history for both supported storage engines."""
import json

import database
from repositories.category_lifecycle import TASK_TYPES as CATEGORY_TASK_TYPES


def _library_names(conn, kind):
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT id, name FROM libraries')
        return {f"{kind}_{row['id']}": row['name'] for row in cursor.fetchall()}
    except Exception:
        # Old/missing library metadata must not hide records from scan_history.
        return {}


def _history_item(row, names):
    item = dict(row)
    raw = item.get('kwargs')
    try:
        decoded = raw if isinstance(raw, dict) else json.loads(raw or '{}')
    except (TypeError, ValueError):
        decoded = None
    args = dict(decoded) if isinstance(decoded, dict) else {}
    if '_selected_book_results' in args:
        args.pop('_selected_book_results')
        item['kwargs'] = json.dumps(args, ensure_ascii=False)

    kind = args.get('db_type', 'general')
    library_id = args.get('library_id')
    is_cron = args.get('is_cron')
    trigger = args.get('trigger_type') or args.get('trigger')
    if trigger == 'cron' or is_cron is True:
        trigger = 'cron'
    elif trigger == 'manual' or is_cron is False:
        trigger = 'manual'
    else:
        trigger = 'cron' if 'cron' in str(item.get('task_key', '')).lower() else 'manual'

    # A delete or move keeps the name it was queued with: a finished one removed the library row.
    # Any other row of a removed library has no name here. The page names such a row in its own
    # language from library_id, db_type and task_type (static/js/settings/reports.js).
    queued_name = args.get('library_name') if item['task_type'] in CATEGORY_TASK_TYPES else None
    library_name = (queued_name if isinstance(queued_name, str) and queued_name
                    else names.get(f'{kind}_{library_id}')) or None
    item.update(db_type=kind, library_id=library_id, library_name=library_name, trigger_type=trigger)
    return item


def read_scan_history(limit, placeholder):
    with database.connection('general') as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT id, task_type, task_key, status, kwargs, enqueue_at, started_at, finished_at, error_message
            FROM scan_history
            WHERE task_type != 'lazy_scan'
              AND NOT EXISTS (
                SELECT 1 FROM settings WHERE `key` = {
                    "CONCAT('scan_history_hidden:', scan_history.id)" if placeholder == '%s'
                    else "('scan_history_hidden:' || scan_history.id)"
                }
              )
            ORDER BY id DESC
            LIMIT {placeholder}
            """, (int(limit),))
        rows = cursor.fetchall()
        if not rows:
            return []
        names = _library_names(conn, 'general')
    try:
        with database.connection('adult') as conn:
            names.update(_library_names(conn, 'adult'))
    except Exception:
        # The adult database is optional for history from other libraries.
        pass
    return [_history_item(row, names) for row in rows]


def hide_scan_history(history_id):
    with database.connection('general') as conn:
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR IGNORE INTO settings (`key`, `value`) "
                "SELECT ?, '1' FROM scan_history WHERE id=? AND task_type!='lazy_scan' "
                "AND status IN ('completed','failed','cancelled') AND finished_at IS NOT NULL",
                (f'scan_history_hidden:{history_id}', history_id),
            )
            changed = cursor.rowcount == 1
            conn.commit()
            return changed
        except Exception:
            conn.rollback()
            raise
