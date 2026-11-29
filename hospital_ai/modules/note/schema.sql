CREATE TABLE IF NOT EXISTS note_notebooks (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL, created REAL NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'private' CHECK(visibility IN ('private','dept','all')),
    department TEXT, updated REAL
);
CREATE TABLE IF NOT EXISTS note_sources (
    id TEXT PRIMARY KEY, notebook_id TEXT NOT NULL REFERENCES note_notebooks(id),
    storage_id TEXT NOT NULL REFERENCES core_storage_items(id), title TEXT NOT NULL, kind TEXT NOT NULL,
    digest TEXT NOT NULL, job_id TEXT NOT NULL REFERENCES core_jobs(id),
    page_count INTEGER, unread_count INTEGER, embedding_model TEXT, created REAL NOT NULL,
    UNIQUE(notebook_id, digest)
);
CREATE TABLE IF NOT EXISTS note_chunks (
    id INTEGER PRIMARY KEY, source_id TEXT NOT NULL REFERENCES note_sources(id),
    location TEXT NOT NULL, offset_start INTEGER NOT NULL, offset_end INTEGER NOT NULL,
    text TEXT NOT NULL, vector BLOB NOT NULL, page_number INTEGER
);
CREATE INDEX IF NOT EXISTS note_chunks_source ON note_chunks(source_id);
CREATE VIRTUAL TABLE IF NOT EXISTS note_fts USING fts5(tokens);
CREATE TABLE IF NOT EXISTS note_messages (
    id TEXT PRIMARY KEY, notebook_id TEXT NOT NULL REFERENCES note_notebooks(id), uid TEXT NOT NULL,
    question TEXT NOT NULL, answer TEXT, citations TEXT, job_id TEXT NOT NULL REFERENCES core_jobs(id),
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS note_messages_owner ON note_messages(notebook_id, uid, created);
CREATE TABLE IF NOT EXISTS note_pages (
    source_id TEXT NOT NULL REFERENCES note_sources(id) ON DELETE CASCADE, number INTEGER NOT NULL,
    label TEXT NOT NULL, text TEXT NOT NULL, method TEXT NOT NULL,
    regions TEXT NOT NULL, evidence TEXT NOT NULL, preview BLOB,
    PRIMARY KEY(source_id, number)
);
CREATE TABLE IF NOT EXISTS note_read_overrides (
    source_id TEXT NOT NULL REFERENCES note_sources(id) ON DELETE CASCADE, number INTEGER NOT NULL,
    method TEXT NOT NULL, PRIMARY KEY(source_id, number)
);
CREATE TABLE IF NOT EXISTS note_read_tasks (
    job_id TEXT PRIMARY KEY REFERENCES core_jobs(id) ON DELETE CASCADE, page_number INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS note_migrations (version INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS note_grants (
    notebook_id TEXT NOT NULL REFERENCES note_notebooks(id) ON DELETE CASCADE,
    uid TEXT NOT NULL, expires REAL, granted_by TEXT NOT NULL, created REAL NOT NULL,
    PRIMARY KEY(notebook_id,uid)
);
