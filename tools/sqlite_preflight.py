"""Read-only integrity check for existing SQLite catalog databases before startup."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys


CATALOG_FILES = ("media_general.db", "media_adult.db")


def check_database(path):
    try:
        path.stat()
        resolved = path.resolve()
        uri = resolved.as_uri()
        if uri.startswith("file://") and resolved.drive.startswith(chr(92) * 2):
            uri = uri.replace("file://", "file:////", 1)
        with closing(sqlite3.connect(f"{uri}?mode=ro", uri=True, timeout=3)) as connection:
            problems = connection.execute("PRAGMA integrity_check").fetchall()
    except FileNotFoundError:
        return "missing", None
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        name = getattr(error, "sqlite_errorname", type(error).__name__)
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return "busy", name
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return "damaged", name
        return "unavailable", name
    except OSError as error:
        return "unavailable", type(error).__name__
    if problems != [("ok",)]:
        return "damaged", "integrity_check"
    return "ok", None


def main(directory):
    failed = False
    for name in CATALOG_FILES:
        outcome, detail = check_database(Path(directory) / name)
        if outcome == "missing":
            print(f"[SQLite 검사] {name}: 기존 파일 없음.")
        elif outcome == "ok":
            print(f"[SQLite 검사] {name}: 무결성 정상.")
        else:
            reason = {"busy": "다른 작업이 사용 중", "damaged": "무결성 검사 실패",
                      "unavailable": "파일을 열 수 없음"}[outcome]
            print(f"[SQLite 검사] {name}: {reason} ({detail}).", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python3 tools/sqlite_preflight.py DB_DIRECTORY")
    raise SystemExit(main(sys.argv[1]))
