import json
import re
import time
from uuid import UUID, uuid4

import pymupdf
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.concurrency import run_in_threadpool

from ...core.audit import record, timestamp
from ...core.jobs import JobError
from ...core.web import current_user, get_services, render, verify_csrf
from .output import FORMATS, open_pdf
from .service import load_json, remove, save_json, upload_kind


router = APIRouter()
admin_router = APIRouter()
WORKS = """
SELECT w.*, j.status, j.error, p.completed, p.total, p.phase
FROM mask_works w LEFT JOIN core_jobs j ON j.id=w.job_id
LEFT JOIN core_job_progress p ON p.job_id=j.id
"""


def owned_work(conn, request, key):
    work = conn.execute(WORKS + "WHERE w.id=? AND w.owner=? AND w.expires>?",
                        (key.hex, current_user(request).uid, time.time())).fetchone()
    if work is None:
        raise HTTPException(404, "作業が見つかりません。")
    return work


def work_view(services, work):
    item = services.storage.expiring(work["id"])
    result = load_json(item, "results") if work["status"] == "done" else None
    now = time.time()
    hours = max(0, (work["expires"] - now) / 3600)
    return dict(work, name=load_json(item, "name"), results=result, hours=hours,
                downloaded_over_hour=work["downloaded"] is not None and work["downloaded"] <= now - 3600)


@router.get("")
def index(request: Request):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(WORKS + "WHERE w.owner=? AND w.expires>? ORDER BY w.updated DESC",
                            (current_user(request).uid, time.time())).fetchall()
        works = [dict(row, name=load_json(services.storage.expiring(row["id"]), "name"),
                      hours=max(0, (row["expires"] - time.time()) / 3600)) for row in rows]
    return render(request, "mask/index.html", works=works, limit=services.settings.mask_work_limit)


@router.post("")
async def create(request: Request):
    services = get_services(request)
    user = current_user(request)
    async with request.form(max_files=0, max_fields=2) as form:
        verify_csrf(request, form)
        name = form.get("name", "")
    if not isinstance(name, str) or len(name) > 80:
        raise HTTPException(400, "作業名は80文字以内で入力してください。")
    now, key = time.time(), uuid4().hex
    item = services.storage.expiring(key)
    try:
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT count(*) FROM mask_works WHERE owner=? AND expires>?",
                            (user.uid, now)).fetchone()[0] >= services.settings.mask_work_limit:
                raise HTTPException(409, "作業が上限に達しました。不要な作業を削除してください。")
            item.create()
            save_json(item, "name", name.strip() or f"作業 {timestamp(now)}")
            conn.execute("INSERT INTO core_storage_items VALUES(?,?,?,?,?)", (key, "mask", user.uid, "expiring", now))
            conn.execute("INSERT INTO mask_works(id,owner,created,updated,expires) VALUES(?,?,?,?,?)",
                         (key, user.uid, now, now, now + services.settings.mask_hours * 3600))
            record(conn, "mask", "mask_created", request=request, uid=user.uid, target=key, details={"files": 0, "pages": 0})
    except BaseException:
        item.erase()
        raise
    return RedirectResponse(f"/mask/{key}", status_code=303)


@router.get("/{key}")
def view(request: Request, key: UUID):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = work_view(services, owned_work(conn, request, key))
    return render(request, "mask/work.html", work=work, settings=services.settings)


@router.get("/{key}/status")
def status(request: Request, key: UUID):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = work_view(services, owned_work(conn, request, key))
    return render(request, "mask/status.html", work=work, settings=services.settings)


@router.post("/{key}/retry")
async def retry(request: Request, key: UUID):
    services = get_services(request)
    async with request.form(max_files=0, max_fields=1) as form:
        verify_csrf(request, form)
    try:
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            work = owned_work(conn, request, key)
            if work["status"] not in {"done", "failed"}:
                raise HTTPException(409, "処理が完了してからやり直してください。")
            job = services.queue.enqueue(conn, "mask", "process", work["owner"], key.hex, priority=20)
            conn.execute("UPDATE mask_works SET job_id=?,updated=?,downloaded=NULL WHERE id=?", (job, time.time(), key.hex))
    except JobError as exc:
        raise HTTPException(409, str(exc)) from None
    services.queue.wake.set()
    return RedirectResponse(f"/mask/{key.hex}", status_code=303)


def store_uploads(request, key, uploads):
    services = get_services(request)
    settings = services.settings
    item = services.storage.expiring(key.hex)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        if work["job_id"]:
            raise HTTPException(409, "この作業にはファイルを登録済みです。")
        size = 0
        files = []
        job = services.queue.enqueue(conn, "mask", "process", work["owner"], key.hex, priority=20)
        for index, upload in enumerate(uploads):
            raw = upload.file.read(settings.mask_upload_mb * 1024**2 + 1)
            if len(raw) > settings.mask_upload_mb * 1024**2:
                raise HTTPException(413, "1ファイルあたりの容量上限を超えています。")
            if not raw:
                raise HTTPException(400, "空のファイルは登録できません。")
            item.write(f"input-{index}", raw)
            size += len(raw)
            files.append({"kind": upload_kind(upload.filename)})
        save_json(item, "inputs", {"files": files, "size": size})
        conn.execute("UPDATE mask_works SET file_count=?,size=?,updated=?,job_id=? WHERE id=?",
                     (len(files), size, time.time(), job, key.hex))
    services.queue.wake.set()


@router.post("/{key}/files")
async def upload(request: Request, key: UUID):
    services = get_services(request)
    settings = services.settings
    with services.db.connect() as conn:
        owned_work(conn, request, key)
    parser = MultiPartParser(request.headers, request.stream(), max_files=settings.mask_file_limit,
                             max_fields=1, max_part_size=1024)
    # 受信中の平文を一時ファイルに書かない。全体の上限は共通ミドルウェアで確認する。
    parser.spool_max_size = settings.upload_mb * 1024**2 + 65536
    try:
        form = await parser.parse()
    except MultiPartException:
        raise HTTPException(400, "ファイルの形式と件数を確認してください。") from None
    try:
        verify_csrf(request, form)
        uploads = form.getlist("files")
        if not uploads or any(not isinstance(file, UploadFile) or not file.filename
                              or upload_kind(file.filename) not in FORMATS for file in uploads):
            raise HTTPException(400, "PDF・テキスト・Markdown・CSVのいずれかを選んでください。")
        if any(not file.size or file.size > settings.mask_upload_mb * 1024**2 for file in uploads):
            raise HTTPException(400, "ファイルが空か、容量上限を超えています。")
        try:
            await run_in_threadpool(store_uploads, request, key, uploads)
        except JobError as exc:
            raise HTTPException(409, str(exc)) from None
    finally:
        await form.close()
    return RedirectResponse(f"/mask/{key.hex}", status_code=303)


def output_file(services, work, number):
    item = services.storage.expiring(work["id"])
    result = load_json(item, "results") if work["status"] == "done" else None
    if result is None or not 1 <= number <= len(result["files"]):
        raise HTTPException(404, "出力ファイルが見つかりません。")
    return result["files"][number - 1], item.read(f"output-{number - 1}")


@router.get("/{key}/preview/{number}")
def preview(request: Request, key: UUID, number: int, page: int = 1):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        file, data = output_file(services, work, number)
    if file["kind"] != "pdf":
        return render(request, "mask/preview.html", key=key.hex, text=data.decode("utf-8-sig"))
    with open_pdf(data) as pdf:
        if not 1 <= page <= len(pdf):
            raise HTTPException(404, "ページが見つかりません。")
        image = pdf[page - 1].get_pixmap(matrix=pymupdf.Matrix(1.35, 1.35)).tobytes("png")
    return Response(image, media_type="image/png")


@router.post("/{key}/download/{part}")
async def download(request: Request, key: UUID, part: str):
    services = get_services(request)
    async with request.form(max_files=0, max_fields=2) as form:
        verify_csrf(request, form)
        confirmed = form.get("confirmed") == "yes"
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        if not services.settings.development or not confirmed or work["status"] != "done":
            raise HTTPException(403, "プレビューを確認してください。検証用の出力は開発環境で利用できます。")
        if part == "replacements":
            item = services.storage.expiring(work["id"])
            data = json.dumps(load_json(item, "results")["replacements"], ensure_ascii=False, indent=2).encode("utf8")
            filename, mime = "replacements.json", "application/json"
        elif re.fullmatch(r"[1-9][0-9]?", part):
            file, data = output_file(services, work, int(part))
            filename, mime = file["download"], FORMATS[file["kind"]]
        else:
            raise HTTPException(404, "出力ファイルが見つかりません。")
        conn.execute("UPDATE mask_works SET downloaded=coalesce(downloaded,?),updated=? WHERE id=?",
                     (time.time(), time.time(), key.hex))
        record(conn, "mask", "mask_downloaded", request=request, uid=work["owner"], target=key.hex,
               details={"part": "replacements" if part == "replacements" else "output"})
    return Response(data, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/{key}/delete")
async def delete(request: Request, key: UUID):
    services = get_services(request)
    async with request.form(max_files=0, max_fields=2) as form:
        verify_csrf(request, form)
        reason = form.get("reason", "manual")
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        if reason not in ("manual", "complete") or (reason == "complete" and not work["downloaded"]):
            raise HTTPException(400, "削除の操作を確認してください。")
        remove(services, conn, work, reason, request)
    services.storage.cleanup(services.db)
    return RedirectResponse("/mask", status_code=303)


@admin_router.get("/works")
def admin_works(request: Request):
    services = get_services(request)
    with services.db.connect() as conn:
        works = conn.execute(WORKS + "ORDER BY w.expires").fetchall()
        pending = conn.execute("SELECT count(*) FROM core_storage_deletions WHERE class='expiring'").fetchone()[0]
    return render(request, "mask/admin.html", title="マスキングの保管状況", works=works, pending=pending, now=time.time())
