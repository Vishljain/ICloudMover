"""SQLite-backed record of every file in the job.

The manifest is what makes a 50,000-file transfer survivable: it is written
continuously, so pulling the SSD, rebooting, or crashing costs you the file in
flight and nothing else. Reopening the same manifest resumes exactly where the
previous run stopped.

Writes are funnelled through one background thread and committed in batches;
at 50k files, committing per row is the difference between minutes and hours.
"""

from __future__ import annotations

import os
import queue
import sqlite3
import threading
import time

SCHEMA_VERSION = "1"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    rel        TEXT PRIMARY KEY,
    size       INTEGER NOT NULL,
    mtime      REAL    NOT NULL,
    dehydrated INTEGER NOT NULL DEFAULT 0,
    state      TEXT    NOT NULL DEFAULT 'pending',
    attempts   INTEGER NOT NULL DEFAULT 0,
    next_try   REAL    NOT NULL DEFAULT 0,
    sha256     TEXT,
    error      TEXT,
    updated    REAL
);
CREATE INDEX IF NOT EXISTS idx_files_state ON files(state);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""

# States: pending -> done | failed | skipped
STATE_PENDING = "pending"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_SKIPPED = "skipped"


class Manifest:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        self._db.commit()
        self._lock = threading.Lock()
        self._writes: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._writer = threading.Thread(
            target=self._writer_loop, name="manifest-writer", daemon=True
        )
        self._writer.start()

    # -- lifecycle ------------------------------------------------------------

    def close(self) -> None:
        self.flush()
        self._stop.set()
        self._writes.put(None)
        self._writer.join(timeout=10)
        with self._lock:
            self._db.commit()
            self._db.close()

    def flush(self) -> None:
        """Block until every queued write has been committed."""
        done = threading.Event()
        self._writes.put(("__flush__", done))
        done.wait(timeout=60)

    def _writer_loop(self) -> None:
        pending = 0
        last_commit = time.monotonic()
        while True:
            try:
                item = self._writes.get(timeout=0.25)
            except queue.Empty:
                item = None
                if self._stop.is_set():
                    break
            if item is None and self._stop.is_set():
                break
            if item is not None:
                if item[0] == "__flush__":
                    with self._lock:
                        self._db.commit()
                    pending, last_commit = 0, time.monotonic()
                    item[1].set()
                    continue
                sql, params = item
                with self._lock:
                    try:
                        self._db.execute(sql, params)
                    except sqlite3.Error:
                        pass  # a single lost status write must not kill the run
                pending += 1
            now = time.monotonic()
            if pending and (pending >= 500 or now - last_commit >= 1.0):
                with self._lock:
                    self._db.commit()
                pending, last_commit = 0, now
        with self._lock:
            self._db.commit()

    # -- metadata -------------------------------------------------------------

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO meta(k, v) VALUES(?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, str(value)),
            )
            self._db.commit()

    def get_meta(self, key: str, default=None):
        with self._lock:
            row = self._db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return row[0] if row else default

    # -- scanning -------------------------------------------------------------

    def add_batch(self, rows) -> None:
        """Insert or refresh scanned files.

        A file whose size or mtime changed since the last scan is reset to
        pending so the newer version gets copied.
        """
        now = time.time()
        payload = [(r[0], r[1], r[2], int(r[3]), now) for r in rows]
        with self._lock:
            self._db.executemany(
                """
                INSERT INTO files(rel, size, mtime, dehydrated, state, updated)
                VALUES(?, ?, ?, ?, 'pending', ?)
                ON CONFLICT(rel) DO UPDATE SET
                    dehydrated = excluded.dehydrated,
                    state = CASE
                        WHEN files.size <> excluded.size OR files.mtime <> excluded.mtime
                        THEN 'pending' ELSE files.state END,
                    attempts = CASE
                        WHEN files.size <> excluded.size OR files.mtime <> excluded.mtime
                        THEN 0 ELSE files.attempts END,
                    size = excluded.size,
                    mtime = excluded.mtime,
                    updated = excluded.updated
                """,
                payload,
            )
            self._db.commit()

    # -- work queue -----------------------------------------------------------

    def next_pending(self, after_rel: str, limit: int):
        """Pending rows in key order, starting after *after_rel*.

        Ordering by primary key lets the feeder walk the table once with a
        watermark instead of re-querying a shrinking set 50,000 times.
        """
        with self._lock:
            return self._db.execute(
                "SELECT rel, size, mtime, attempts FROM files "
                "WHERE state='pending' AND rel > ? ORDER BY rel LIMIT ?",
                (after_rel, limit),
            ).fetchall()

    def next_retryable(self, max_attempts: int, now: float, limit: int):
        with self._lock:
            return self._db.execute(
                "SELECT rel, size, mtime, attempts FROM files "
                "WHERE state='failed' AND attempts < ? AND next_try <= ? "
                "ORDER BY next_try LIMIT ?",
                (max_attempts, now, limit),
            ).fetchall()

    # -- status updates (async) -----------------------------------------------

    def mark_done(self, rel: str, sha256: str | None) -> None:
        self._writes.put(
            (
                "UPDATE files SET state='done', sha256=?, error=NULL, updated=? "
                "WHERE rel=?",
                (sha256, time.time(), rel),
            )
        )

    def mark_skipped(self, rel: str) -> None:
        self._writes.put(
            (
                "UPDATE files SET state='skipped', error=NULL, updated=? WHERE rel=?",
                (time.time(), rel),
            )
        )

    def mark_failed(self, rel: str, error: str, next_try: float) -> None:
        self._writes.put(
            (
                "UPDATE files SET state='failed', attempts=attempts+1, "
                "next_try=?, error=?, updated=? WHERE rel=?",
                (next_try, error[:500], time.time(), rel),
            )
        )

    # -- reporting ------------------------------------------------------------

    def totals(self) -> dict:
        with self._lock:
            rows = self._db.execute(
                "SELECT state, COUNT(*), COALESCE(SUM(size), 0) FROM files GROUP BY state"
            ).fetchall()
        out = {"files": 0, "bytes": 0}
        for state, count, size in rows:
            out[f"{state}_files"] = count
            out[f"{state}_bytes"] = size
            out["files"] += count
            out["bytes"] += size
        return out

    def failures(self, limit: int = 5000):
        with self._lock:
            return self._db.execute(
                "SELECT rel, size, attempts, error FROM files "
                "WHERE state='failed' ORDER BY rel LIMIT ?",
                (limit,),
            ).fetchall()

    def requeue_failed(self) -> int:
        """Give up-to-date failures another full set of attempts."""
        self.flush()
        with self._lock:
            cur = self._db.execute(
                "UPDATE files SET state='pending', attempts=0, next_try=0 "
                "WHERE state='failed'"
            )
            self._db.commit()
            return cur.rowcount
