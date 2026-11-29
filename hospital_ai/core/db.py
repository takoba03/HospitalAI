from contextlib import contextmanager
import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS core_sessions (
    id TEXT PRIMARY KEY, uid TEXT NOT NULL, csrf TEXT NOT NULL,
    created REAL NOT NULL, last_seen REAL NOT NULL, method TEXT NOT NULL,
    name TEXT NOT NULL, depts TEXT NOT NULL, role TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS core_session_user ON core_sessions(uid);
CREATE TABLE IF NOT EXISTS core_users (
    uid TEXT PRIMARY KEY, name TEXT NOT NULL, depts TEXT NOT NULL,
    role TEXT NOT NULL, last_login REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS core_departments (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1))
);
CREATE TABLE IF NOT EXISTS core_used_nonces (nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS core_nonce_expiry ON core_used_nonces(expires);
CREATE TABLE IF NOT EXISTS core_module_access (
    module TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('all','departments','disabled')),
    departments TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS core_ollama_settings (
    port INTEGER PRIMARY KEY, answer_model TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS core_audit_logs (
    id INTEGER PRIMARY KEY, happened REAL NOT NULL, uid TEXT, module TEXT NOT NULL, action TEXT NOT NULL,
    target TEXT, details TEXT NOT NULL, ip TEXT, notebook TEXT
);
CREATE INDEX IF NOT EXISTS core_audit_time ON core_audit_logs(happened);
CREATE INDEX IF NOT EXISTS core_audit_book ON core_audit_logs(notebook,happened);
CREATE TABLE IF NOT EXISTS core_notices (
    id TEXT PRIMARY KEY, body TEXT NOT NULL, begins REAL NOT NULL, ends REAL
);
CREATE TABLE IF NOT EXISTS core_storage_items (
    id TEXT PRIMARY KEY, module TEXT NOT NULL, owner TEXT NOT NULL,
    class TEXT NOT NULL CHECK(class IN ('long_term', 'temporary', 'expiring')),
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS core_storage_deletions (id TEXT PRIMARY KEY, class TEXT NOT NULL);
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
            # 旧版はセッションに所属・権限を持たないので、一度だけ再ログインを求める。
            fields = {row["name"] for row in conn.execute("PRAGMA table_info(core_sessions)")}
            if fields and "method" not in fields:
                conn.execute("DROP TABLE core_sessions")
            conn.executescript(SCHEMA)
