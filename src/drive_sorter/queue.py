"""Persistent SQLite queue preserving the notebook's one-next-job semantics."""

import datetime
import json
import sqlite3
import uuid
from pathlib import Path


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class QueueStore:
    def __init__(self, database):
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self.database, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    def _initialize(self):
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    output_path TEXT NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'local',
                    state TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT 'queued',
                    progress INTEGER NOT NULL DEFAULT 0,
                    queue_position INTEGER NOT NULL,
                    worker_id TEXT,
                    error TEXT,
                    result_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS jobs_queue
                    ON jobs(state, queue_position);
                CREATE TABLE IF NOT EXISTS logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL REFERENCES jobs(id),
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                INSERT OR IGNORE INTO settings(key, value) VALUES ('paused', '0');
                """
            )

    @staticmethod
    def _job(row):
        if row is None:
            return None
        job = dict(row)
        job["result"] = json.loads(job.pop("result_json")) if job["result_json"] else None
        return job

    def add_job(self, source_path, output_path, source_kind="local"):
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT id FROM jobs
                WHERE source_path = ? AND output_path = ?
                  AND state IN ('queued', 'processing', 'review')
                ORDER BY created_at LIMIT 1
                """,
                (str(source_path), str(output_path)),
            ).fetchone()
            if existing:
                return existing["id"]
            position = connection.execute(
                "SELECT COALESCE(MAX(queue_position), 0) + 1 FROM jobs"
            ).fetchone()[0]
            job_id = uuid.uuid4().hex
            connection.execute(
                """
                INSERT INTO jobs(
                    id, source_path, output_path, source_kind, state,
                    stage, progress, queue_position, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'queued', 'queued', 0, ?, ?, ?)
                """,
                (job_id, str(source_path), str(output_path), source_kind, position, now, now),
            )
            return job_id

    def get_job(self, job_id):
        with self._connect() as connection:
            return self._job(connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    def list_jobs(self, state=None, limit=200):
        query = "SELECT * FROM jobs"
        parameters = []
        if state:
            query += " WHERE state = ?"
            parameters.append(state)
        query += " ORDER BY queue_position LIMIT ?"
        parameters.append(int(limit))
        with self._connect() as connection:
            return [self._job(row) for row in connection.execute(query, parameters)]

    def current_job(self):
        jobs = self.list_jobs(state="processing", limit=1)
        return jobs[0] if jobs else None

    def remove_queued(self, job_id):
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET state = 'cancelled', stage = 'cancelled', updated_at = ?
                WHERE id = ? AND state = 'queued'
                """,
                (utc_now(), job_id),
            )
            return cursor.rowcount == 1

    def clear_queued(self):
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET state = 'cancelled', stage = 'cancelled', updated_at = ?
                WHERE state = 'queued'
                """,
                (utc_now(),),
            )
            return cursor.rowcount

    def claim_next(self, worker_id):
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            paused = connection.execute(
                "SELECT value FROM settings WHERE key = 'paused'"
            ).fetchone()[0]
            if paused == "1":
                return None
            active = connection.execute(
                "SELECT 1 FROM jobs WHERE state = 'processing' LIMIT 1"
            ).fetchone()
            if active:
                return None
            row = connection.execute(
                """
                SELECT * FROM jobs WHERE state = 'queued'
                ORDER BY queue_position LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """
                UPDATE jobs
                SET state = 'processing', stage = 'starting', progress = 0,
                    worker_id = ?, error = NULL, updated_at = ?
                WHERE id = ? AND state = 'queued'
                """,
                (worker_id, utc_now(), row["id"]),
            )
            return self.get_job(row["id"])

    def set_progress(self, job_id, progress, stage):
        value = max(0, min(100, int(progress)))
        with self._connect() as connection:
            connection.execute(
                "UPDATE jobs SET progress = ?, stage = ?, updated_at = ? WHERE id = ?",
                (value, str(stage), utc_now(), job_id),
            )

    def append_log(self, job_id, message, level="info"):
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO logs(job_id, created_at, level, message) VALUES (?, ?, ?, ?)",
                (job_id, utc_now(), level, str(message)),
            )

    def logs(self, job_id, limit=200):
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT created_at, level, message FROM logs
                WHERE job_id = ? ORDER BY id DESC LIMIT ?
                """,
                (job_id, int(limit)),
            ).fetchall()
            return [dict(row) for row in reversed(rows)]

    def complete(self, job_id, result):
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE jobs SET state = 'completed', stage = 'completed', progress = 100,
                    worker_id = NULL, result_json = ?, updated_at = ?
                WHERE id = ? AND state = 'processing'
                """,
                (json.dumps(result), utc_now(), job_id),
            )

    def fail_for_review(self, job_id, error):
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE jobs SET state = 'review', stage = 'error', worker_id = NULL,
                    error = ?, updated_at = ? WHERE id = ?
                """,
                (str(error), utc_now(), job_id),
            )

    def list_review(self):
        return self.list_jobs(state="review")

    def retry(self, job_id):
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET state = 'queued', stage = 'queued', progress = 0,
                    worker_id = NULL, error = NULL, updated_at = ?
                WHERE id = ? AND state = 'review'
                """,
                (utc_now(), job_id),
            )
            return cursor.rowcount == 1

    def pause(self):
        self._set_paused(True)

    def resume(self):
        self._set_paused(False)

    def _set_paused(self, paused):
        with self._connect() as connection:
            connection.execute(
                "UPDATE settings SET value = ? WHERE key = 'paused'",
                ("1" if paused else "0",),
            )

    def is_paused(self):
        with self._connect() as connection:
            return (
                connection.execute(
                    "SELECT value FROM settings WHERE key = 'paused'"
                ).fetchone()[0]
                == "1"
            )

    def recover_interrupted(self):
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET state = 'queued', stage = 'recovered', progress = 0,
                    worker_id = NULL, updated_at = ? WHERE state = 'processing'
                """,
                (utc_now(),),
            )
            return cursor.rowcount

