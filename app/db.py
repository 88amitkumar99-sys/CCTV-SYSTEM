"""SQLite storage for human-readable logs and per-file tracking (kept small on purpose, SD-card friendly)."""
import os
import sqlite3
import threading
import time

from . import config

_lock = threading.RLock()
_conn = None

MAX_LOGS = 3000
MAX_FILES = 300


def init(path=None):
    global _conn
    path = path or config.DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _lock:
        _conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS logs(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL, level TEXT NOT NULL, msg TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS files(
                id TEXT PRIMARY KEY, camera TEXT, name TEXT, start_ts REAL, end_ts REAL,
                size INTEGER DEFAULT 0, status TEXT, created REAL, updated REAL);
            CREATE TABLE IF NOT EXISTS file_events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id TEXT NOT NULL, ts REAL NOT NULL, msg TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_events_file ON file_events(file_id);
            CREATE TABLE IF NOT EXISTS downtime(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL, start_ts REAL NOT NULL, end_ts REAL, note TEXT);
            """
        )
        cols = [r["name"] for r in _conn.execute("PRAGMA table_info(logs)").fetchall()]
        if "tag" not in cols:                       # database created by an older version
            _conn.execute("ALTER TABLE logs ADD COLUMN tag TEXT")
        _conn.commit()


def _exec(sql, args=(), fetch=False):
    with _lock:
        if _conn is None:
            init()
        cur = _conn.execute(sql, args)
        rows = cur.fetchall() if fetch else None
        _conn.commit()
        return rows


# ------------------------------------------------------------------ logs
def add_log(level, msg, tag=None):
    _exec("INSERT INTO logs(ts, level, msg, tag) VALUES (?,?,?,?)", (time.time(), level, msg, tag))


def get_logs(since_id=0, limit=300):
    if since_id:
        rows = _exec("SELECT id, ts, level, msg, tag FROM logs WHERE id>? ORDER BY id ASC LIMIT ?",
                     (since_id, limit), fetch=True)
    else:
        rows = _exec("SELECT id, ts, level, msg, tag FROM (SELECT id, ts, level, msg, tag FROM logs "
                     "ORDER BY id DESC LIMIT ?) ORDER BY id ASC", (limit,), fetch=True)
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ files
def file_upsert(fid, **fields):
    now = time.time()
    with _lock:
        if _conn is None:
            init()
        row = _conn.execute("SELECT id FROM files WHERE id=?", (fid,)).fetchone()
        if row is None:
            fields.setdefault("created", now)
            fields["updated"] = now
            cols = ["id"] + list(fields.keys())
            _conn.execute(f"INSERT INTO files({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                          [fid] + list(fields.values()))
        else:
            fields["updated"] = now
            sets = ",".join(f"{k}=?" for k in fields)
            _conn.execute(f"UPDATE files SET {sets} WHERE id=?", list(fields.values()) + [fid])
        _conn.commit()


def file_event(fid, msg):
    _exec("INSERT INTO file_events(file_id, ts, msg) VALUES (?,?,?)", (fid, time.time(), msg))


def get_files(limit=100):
    with _lock:
        if _conn is None:
            init()
        files = [dict(r) for r in _conn.execute(
            "SELECT * FROM files ORDER BY created DESC LIMIT ?", (limit,)).fetchall()]
        for f in files:
            f["events"] = [dict(r) for r in _conn.execute(
                "SELECT ts, msg FROM file_events WHERE file_id=? ORDER BY id ASC LIMIT 60", (f["id"],)).fetchall()]
        return files


# ------------------------------------------------------------------ down time history
def downtime_add(kind, start, end=None, note=""):
    """kind: power (power cut / crash) | graceful (clean shutdown) | internet. end=None -> still going on."""
    with _lock:
        if _conn is None:
            init()
        cur = _conn.execute("INSERT INTO downtime(kind, start_ts, end_ts, note) VALUES (?,?,?,?)",
                            (kind, start, end, note))
        _conn.commit()
        return cur.lastrowid


def downtime_close(row_id, end):
    _exec("UPDATE downtime SET end_ts=? WHERE id=?", (end, row_id))


def downtime_close_open(kind, end):
    """A row that was still open when the container stopped ends when the container stopped."""
    _exec("UPDATE downtime SET end_ts=MAX(start_ts, ?), note=COALESCE(note,'') || ' (container stopped)' "
          "WHERE kind=? AND end_ts IS NULL", (end, kind))


def get_downtime(kind, limit=100):
    rows = _exec("SELECT start_ts, end_ts, note FROM downtime WHERE kind=? ORDER BY start_ts DESC LIMIT ?",
                 (kind, limit), fetch=True)
    return [{"start": r["start_ts"], "end": r["end_ts"], "note": r["note"] or ""} for r in rows]


def prune():
    with _lock:
        if _conn is None:
            return
        _conn.execute("DELETE FROM logs WHERE id <= (SELECT COALESCE(MAX(id),0) FROM logs) - ?", (MAX_LOGS,))
        _conn.execute("DELETE FROM files WHERE id NOT IN (SELECT id FROM files ORDER BY created DESC LIMIT ?)",
                      (MAX_FILES,))
        _conn.execute("DELETE FROM file_events WHERE file_id NOT IN (SELECT id FROM files)")
        _conn.execute("DELETE FROM downtime WHERE id NOT IN (SELECT id FROM downtime ORDER BY start_ts DESC LIMIT 500)")
        _conn.commit()


def close_stale_recordings(active_ids, older_than=90):
    """Rows still marked 'recording' although no recorder is writing that file any more
    (camera switched off, restart, crash) are closed."""
    cutoff = time.time() - older_than
    with _lock:
        if _conn is None:
            init()
        rows = _conn.execute("SELECT id, updated FROM files WHERE status='recording'").fetchall()
    n = 0
    for r in rows:
        fid = r[0]
        if fid in active_ids:
            continue
        try:
            if (r[1] or 0) > cutoff:
                continue
        except TypeError:
            pass
        file_upsert(fid, status="stopped")
        file_event(fid, "Recording stopped (camera switched off or restarted)")
        n += 1
    return n
