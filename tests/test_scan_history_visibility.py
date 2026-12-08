import contextlib
import sqlite3
from unittest.mock import patch

from repositories import scan_history


def test_hide_only_terminal_history_without_deleting_job():
    with contextlib.closing(sqlite3.connect(':memory:')) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE libraries (id INTEGER, name TEXT);
            CREATE TABLE scan_history (
                id INTEGER PRIMARY KEY, task_type TEXT, task_key TEXT, status TEXT,
                kwargs TEXT, enqueue_at TEXT, started_at TEXT, finished_at TEXT, error_message TEXT
            );
            INSERT INTO scan_history VALUES (1, 'library_scan', 'a', 'completed', '{}', NULL, NULL, 'today', NULL);
            INSERT INTO scan_history VALUES (2, 'library_scan', 'b', 'running', '{}', NULL, NULL, NULL, NULL);
        """)
        with patch.object(scan_history.database, 'connection', side_effect=lambda _: contextlib.nullcontext(conn)):
            assert scan_history.hide_scan_history(1)
            assert not scan_history.hide_scan_history(2)
            assert not scan_history.hide_scan_history(1)
            assert [row['id'] for row in scan_history.read_scan_history(20, '?')] == [2]
        assert conn.execute('SELECT count(*) FROM scan_history').fetchone()[0] == 2
