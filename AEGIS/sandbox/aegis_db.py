"""Runs one SQLite statement inside the sandbox. It reads a JSON order from standard input."""

import json
import sqlite3
import sys

ORDER = json.load(sys.stdin)
WRITE = ORDER["mode"] == "modify"

READ_ACTIONS = {
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE,
}
# ATTACH opens other files, and PRAGMA can change how the database is stored.
NEVER = {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_PRAGMA}


def guard(action, first, second, database, trigger):
    if action in NEVER or (action == sqlite3.SQLITE_FUNCTION and second == "load_extension"):
        return sqlite3.SQLITE_DENY
    if WRITE or action in READ_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def plain(value):
    if isinstance(value, bytes):
        return f"[{len(value)} bytes]"
    return value


def answer(**data):
    json.dump(data, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.exit(0)


try:
    mode = "rwc" if WRITE else "ro"
    path = "/workspace/" + ORDER["database"].replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    connection = sqlite3.connect(f"file:{path}?mode={mode}", uri=True, timeout=5)
    connection.set_authorizer(guard)
    cursor = connection.execute(ORDER["sql"], ORDER["parameters"])
    if WRITE:
        rows = cursor.fetchmany(100) if cursor.description else []
        connection.commit()
        answer(ok=True, changed_rows=max(cursor.rowcount, 0), rows=[[plain(v) for v in r] for r in rows])
    limit = ORDER["max_rows"]
    rows = cursor.fetchmany(limit + 1)
    answer(
        ok=True,
        columns=[c[0] for c in cursor.description or []],
        rows=[[plain(v) for v in row] for row in rows[:limit]],
        more_rows=len(rows) > limit,
    )
except sqlite3.Error as exc:
    answer(ok=False, error=str(exc)[:300])
