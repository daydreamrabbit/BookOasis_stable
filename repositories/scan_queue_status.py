"""Read current tasks and recent completions for the scanner status panel."""
import database


def read_queue_status(connection, placeholder):
    cursor = connection.cursor()
    cursor.execute("""
        SELECT id, task_type, task_key, kwargs, enqueue_at, started_at, stage, status
        FROM scanner_tasks
        WHERE status IN ('running', 'exit_pending')
        ORDER BY CASE WHEN status = 'running' THEN 1 ELSE 2 END, started_at ASC
        LIMIT 1
        """)
    row = cursor.fetchone()
    running = dict(row) if row else None

    pending_query = """
        SELECT id, task_type, task_key, kwargs, enqueue_at, stage
        FROM scanner_tasks
        WHERE status = 'pending'
        """
    args = ()
    if running:
        pending_query += f' AND id != {placeholder}'
        args = (running['id'],)
    pending_query += " ORDER BY CASE WHEN task_type = 'lazy_scan' THEN 2 ELSE 1 END, id ASC"
    cursor.execute(pending_query, args)
    return running, [dict(task) for task in cursor.fetchall()]


def read_recent_scans(task_types, limit, placeholder):
    placeholders = ', '.join(placeholder for _ in task_types)
    with database.connection('general') as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT id, task_type, task_key, kwargs, enqueue_at, started_at,
                   finished_at, status, error_message
            FROM scan_history
            WHERE task_type IN ({placeholders})
              AND status IN ('completed', 'failed', 'cancelled')
              AND finished_at IS NOT NULL
            ORDER BY finished_at DESC, id DESC
            LIMIT {placeholder}
            """, (*task_types, max(1, int(limit))))
        return [dict(row) for row in cursor.fetchall()]
