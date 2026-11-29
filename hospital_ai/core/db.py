from contextlib import contextmanager
import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS core_sessions (
    id TEXT PRIMARY KEY, uid TEXT NOT NULL, csrf TEXT NOT NULL,
    created REAL NOT NULL, last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS core_storage_items (
    id TEXT PRIMARY KEY, module TEXT NOT NULL, owner TEXT NOT NULL,
    class TEXT NOT NULL CHECK(class IN ('long_term', 'temporary', 'expiring')),
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS core_jobs (
    id TEXT PRIMARY KEY, module TEXT NOT NULL, kind TEXT NOT NULL,
    uid TEXT NOT NULL, target TEXT NOT NULL, priority INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued', error TEXT,
    created REAL NOT NULL, finished REAL
);
CREATE INDEX IF NOT EXISTS core_job_order ON core_jobs(status, priority, created);
CREATE INDEX IF NOT EXISTS core_job_owner ON core_jobs(uid, created);
CREATE TABLE IF NOT EXISTS core_job_progress (
    job_id TEXT PRIMARY KEY REFERENCES core_jobs(id) ON DELETE CASCADE,
    completed INTEGER NOT NULL, total INTEGER NOT NULL, phase TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self):
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
