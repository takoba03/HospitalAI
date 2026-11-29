import json
from pathlib import Path
import time
from uuid import UUID

from ...core.audit import record
from ...core.jobs import JobError, JobHandler
from ...core.modules import allowed
from ...core.storage import StorageClass
from ...core.web import stored_user
from .detect import replacements
from .output import known_names, make_output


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
        with services.db.connect() as conn:
            check_job(conn, services, job)
        item = services.storage.expiring(job["target"])
        manifest = load_json(item, "inputs")
        inputs = manifest["files"]
        names, pages = set(), 0
        for index, source in enumerate(inputs):
            count, found = known_names(item.read(f"input-{index}"), source["kind"], services.settings.mask_page_limit - pages)
            names.update(found)
            pages += count
            source["pages"] = count
            services.queue.progress(job["id"], index + 1, len(inputs) * 2, "読み取りと検出")

        assign = replacements()
        mapping = {}
        size = 0
        for index, source in enumerate(inputs):
            def replace_value(match):
                label = assign(match)
                mapping.setdefault((match.original, label), {"元の語": match.original, "代替テキスト": label, "種類": match.category})
                return label

            data = make_output(item.read(f"input-{index}"), source["kind"], services.settings.ocr_dpi, names, replace_value)
            with services.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                check_job(conn, services, job)
                item.write(f"output-{index}", data)
            size += len(data)
            source["download"] = f"document-{index + 1:02d}_masked.{source['kind']}"
            services.queue.progress(job["id"], len(inputs) + index + 1, len(inputs) * 2, "置換と出力")

        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            work = check_job(conn, services, job)
            save_json(item, "results", {"files": inputs, "replacements": list(mapping.values())})
            conn.execute("UPDATE mask_works SET page_count=?,updated=?,size=? WHERE id=?",
                         (pages, time.time(), manifest["size"] + size, work["id"]))
            record(conn, "mask", "mask_exported", uid=job["uid"], target=work["id"],
                   details={"files": len(inputs), "pages": pages})
    return JobHandler("process", "情報マスキングの検出・出力", process)


def upload_kind(filename):
    return Path(filename).suffix.removeprefix(".").lower()
