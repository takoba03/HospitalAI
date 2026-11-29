import json
from pathlib import Path
import time
from uuid import UUID

from ...core.audit import record
from ...core.jobs import JobError, JobHandler
from ...core.modules import allowed
from ...core.storage import StorageClass
from ...core.web import stored_user
from .detect import discover_names
from .output import make_output, read_page, replace_text, source_pages
from .review import build_review, new_state, page_key, preferences


SCHEMA = """
CREATE TABLE IF NOT EXISTS mask_works (
    id TEXT PRIMARY KEY REFERENCES core_storage_items(id),
    owner TEXT NOT NULL,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    expires REAL NOT NULL,
    file_count INTEGER NOT NULL DEFAULT 0,
    page_count INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    job_id TEXT REFERENCES core_jobs(id),
    downloaded REAL
);
CREATE INDEX IF NOT EXISTS mask_works_owner ON mask_works(owner, expires);
CREATE TABLE IF NOT EXISTS mask_preferences (
    owner TEXT PRIMARY KEY,
    options TEXT NOT NULL
);
"""


def initialize(services):
    with services.db.connect() as conn:
        conn.executescript(SCHEMA)
        # 前の起動でファイル作成後に中断した場合も、鍵ごと削除対象にする。
        base = services.storage.root / StorageClass.EXPIRING
        for directory in base.iterdir():
            if not directory.is_dir():
                continue
            try:
                identifier = UUID(directory.name).hex
            except ValueError:
                continue
            if directory.name == identifier and conn.execute(
                "SELECT 1 FROM core_storage_items WHERE id=?", (identifier,)
            ).fetchone() is None:
                conn.execute("INSERT OR IGNORE INTO core_storage_deletions VALUES(?,?)", (identifier, "expiring"))


def save_json(item, name, value):
    item.write(name, json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def load_json(item, name):
    return json.loads(item.read(name))


def read_optional(item, name):
    try:
        return load_json(item, name)
    except FileNotFoundError:
        return None


def work_state(item, job_id, conn, owner):
    return read_optional(item, f"plan-{job_id}") or new_state(preferences(conn, owner))


def queue_process(services, conn, work, state):
    job = services.queue.enqueue(conn, "mask", "process", work["owner"], work["id"], priority=20)
    save_json(services.storage.expiring(work["id"]), f"plan-{job}", state)
    conn.execute("UPDATE mask_works SET job_id=?,updated=?,downloaded=NULL WHERE id=?", (job, time.time(), work["id"]))
    return job


def remove(services, conn, work, reason, request=None):
    identifier = work["id"]
    record(conn, "mask", "mask_deleted", request=request, uid=work["owner"], target=identifier,
           details={"reason": reason, "files": work["file_count"], "pages": work["page_count"]})
    conn.execute("DELETE FROM mask_works WHERE id=?", (identifier,))
    conn.execute("DELETE FROM core_jobs WHERE module='mask' AND target=?", (identifier,))
    services.storage.defer_delete(conn, identifier)


def expire(services):
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        expired = conn.execute("SELECT * FROM mask_works WHERE expires<=?", (time.time(),)).fetchall()
        for work in expired:
            remove(services, conn, work, "expired")
    return len(expired)


def check_job(conn, services, job):
    work = conn.execute("SELECT * FROM mask_works WHERE id=? AND owner=? AND job_id=? AND expires>?",
                        (job["target"], job["uid"], job["id"], time.time())).fetchone()
    user = stored_user(conn, services.settings, job["uid"])
    if not work or not user or not allowed(conn, services.settings, user, "mask"):
        raise JobError("作業が削除されたか、利用期限・利用許可が切れました。")
    return work


def process_files(services):
    def process(job):
        item = services.storage.expiring(job["target"])
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            work = check_job(conn, services, job)
            manifest = load_json(item, "inputs")
            state = work_state(item, job["id"], conn, work["owner"])
        inputs = manifest["files"]
        dpi, limit = services.settings.ocr_dpi, services.settings.mask_page_limit
        names, pages = set(), 0
        readings = []
        for index, source in enumerate(inputs, 1):
            file_pages = []
            readings.append(file_pages)
            raw = item.read(f"input-{index - 1}")
            for page in source_pages(raw, source["kind"], dpi, limit - pages):
                key = page_key(index, page.number)
                mode = state["pages"].get(key, {}).get("mode", "auto")
                cached = read_optional(item, f"reading-{key}")
                reread = state["pages"].get(key, {}).pop("reread", False)
                if cached is None or cached["mode"] != mode or reread:
                    reading, preview = read_page(page, services.environment, mode, cached)
                    with services.db.connect() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        check_job(conn, services, job)
                        if preview:
                            item.write(f"original-{key}", preview)
                        save_json(item, f"reading-{key}", reading)
                else:
                    reading = cached
                if "人名" in state["options"]["categories"]:
                    names.update(discover_names(reading["text"]))
                file_pages.append(reading)
            pages += len(file_pages)
            source["pages"] = len(file_pages)
            services.queue.progress(job["id"], index, len(inputs) * 2, "読み取りと検出")

        reviewed, mapping, groups, keyword_hits = build_review(readings, names, state)
        size = 0
        for index, (source, file) in enumerate(zip(inputs, reviewed), 1):
            data = make_output(item.read(f"input-{index - 1}"), source["kind"], dpi, file, limit)
            source["review"] = [
                {key: reading[key] for key in ("label", "method", "number", "image", "keyword_timeouts")}
                for reading, _ in file
            ]
            if source["kind"] == "docx":
                source["text_preview"] = "\n\n".join(
                    replace_text(reading["text"], candidates) for reading, candidates in file if not reading["image"]
                )
            with services.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                check_job(conn, services, job)
                item.write(f"output-{index - 1}", data)
                for reading, candidates in file:
                    save_json(item, f"candidates-{page_key(index, reading['number'])}", candidates)
            size += len(data)
            source["download"] = f"document-{index:02d}_masked.{source['kind']}"
            services.queue.progress(job["id"], len(inputs) + index, len(inputs) * 2, "置換と出力")

        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            work = check_job(conn, services, job)
            save_json(item, f"plan-{job['id']}", state)
            save_json(item, "results", {"files": inputs, "replacements": mapping, "groups": groups,
                                       "keyword_hits": keyword_hits})
            conn.execute("UPDATE mask_works SET page_count=?,updated=?,size=? WHERE id=?",
                         (pages, time.time(), manifest["size"] + size, work["id"]))
            record(conn, "mask", "mask_exported", uid=job["uid"], target=work["id"],
                   details={"files": len(inputs), "pages": pages})
            for old_plan in item.directory.glob("plan-*"):
                if old_plan.name != f"plan-{job['id']}":
                    try:
                        old_plan.unlink()
                    except OSError:
                        continue
    return JobHandler("process", "情報マスキングの検出・出力", process)


def upload_kind(filename):
    return Path(filename).suffix.removeprefix(".").lower()
