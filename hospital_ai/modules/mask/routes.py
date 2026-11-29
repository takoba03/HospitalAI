import json
from io import BytesIO
import re
import time
from uuid import UUID, uuid4

import pymupdf
from PIL import Image
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.concurrency import run_in_threadpool

from ...core.audit import record, timestamp
from ...core.documents import IMAGE_KINDS
from ...core.jobs import JobError
from ...core.web import current_user, get_services, render, verify_csrf
from .detect import CATEGORIES
from .output import FORMATS, draw_masks, open_pdf
from .review import (CLASSES, FACE_METHODS, METHODS, METHOD_NAMES, editable_methods, new_state,
                     page_key, preferences, validate_box, validate_keywords)
from .service import load_json, queue_process, read_optional, remove, save_json, upload_kind, work_state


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


def checked_page_count(state):
    return sum(page.get("checked") is True for page in state["pages"].values()) if state else 0


def work_view(services, work, conn):
    item = services.storage.expiring(work["id"])
    result = load_json(item, "results") if work["status"] == "done" else None
    now = time.time()
    hours = max(0, (work["expires"] - now) / 3600)
    position = read_optional(item, "position") if result and "groups" in result else None
    unchecked, keyword_timeouts = 0, 0
    if result and "groups" in result:
        state = work_state(item, work["job_id"], conn, work["owner"])
        unchecked = work["page_count"] - checked_page_count(state)
        keyword_timeouts = sum(bool(page.get("keyword_timeouts")) for file in result["files"] for page in file["review"])
    return dict(work, name=load_json(item, "name"), results=result, hours=hours, position=position, unchecked=unchecked,
                keyword_timeouts=keyword_timeouts,
                downloaded_over_hour=work["downloaded"] is not None and work["downloaded"] <= now - 3600)


@router.get("")
def index(request: Request):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(WORKS + "WHERE w.owner=? AND w.expires>? ORDER BY w.updated DESC",
                            (current_user(request).uid, time.time())).fetchall()
        works = []
        for row in rows:
            item = services.storage.expiring(row["id"])
            state = read_optional(item, f"plan-{row['job_id']}") if row["status"] == "done" else None
            works.append(dict(row, name=load_json(item, "name"), checked=checked_page_count(state),
                              hours=max(0, (row["expires"] - time.time()) / 3600)))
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


@router.get("/settings")
def settings_view(request: Request, saved: bool = False):
    services = get_services(request)
    with services.db.connect() as conn:
        options = preferences(conn, current_user(request).uid)
    return render(request, "mask/settings.html", options=options, categories=CATEGORIES, methods=METHODS, saved=saved)


@router.post("/settings")
async def save_settings(request: Request):
    services = get_services(request)
    user = current_user(request)
    async with request.form(max_files=1, max_fields=32, max_part_size=16 * 1024) as form:
        verify_csrf(request, form)
        action = form.get("action")
        try:
            with services.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                options = preferences(conn, user.uid)
                if action == "save":
                    options["categories"] = [category for category in CATEGORIES if category in form.getlist("categories")]
                    options["methods"] = {category: form.get(f"method-{i}") for i, category in enumerate(CATEGORIES)
                                          if form.get(f"method-{i}") in ("black", "white", "stars")}
                    options["keywords"] = validate_keywords(
                        [[kind, line.strip()] for kind in ("literal", "regex")
                         for line in form.get(kind, "").splitlines() if line.strip()]
                    )
                elif action == "import":
                    file = form.get("file")
                    if not isinstance(file, UploadFile) or not file.size or file.size > 16 * 1024:
                        raise ValueError("16KB以内のキーワード一覧のJSONファイルを選んでください。")
                    options["keywords"] = validate_keywords(json.loads(file.file.read()))
                else:
                    raise ValueError("設定の保存方法を確認してください。")
                conn.execute("INSERT INTO mask_preferences VALUES(?,?) ON CONFLICT(owner) DO UPDATE SET options=excluded.options",
                             (user.uid, json.dumps(options, ensure_ascii=False)))
        except (json.JSONDecodeError, UnicodeError):
            raise HTTPException(400, "キーワード一覧のJSON形式を確認してください。") from None
        except (ValueError, AttributeError) as exc:
            raise HTTPException(400, str(exc) if isinstance(exc, ValueError) else "設定の入力を確認してください。") from None
    return RedirectResponse("/mask/settings?saved=true", status_code=303)


@router.get("/settings/keywords.json")
def export_keywords(request: Request):
    with get_services(request).db.connect() as conn:
        keywords = preferences(conn, current_user(request).uid)["keywords"]
    return Response(json.dumps(keywords, ensure_ascii=False, indent=2), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="mask-keywords.json"'})


@router.get("/{key}")
def view(request: Request, key: UUID, resume: bool = False):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = work_view(services, owned_work(conn, request, key), conn)
        options = preferences(conn, work["owner"])
    if resume and work["position"]:
        return RedirectResponse(resume_url(work), status_code=303)
    return render(request, "mask/work.html", work=work, settings=services.settings, options=options,
                  categories=CATEGORIES, resume=resume)


def resume_url(work):
    position = work["position"]
    return f"/mask/{work['id']}/review/{position['file']}/{position['page']}?tab={position['tab']}"


@router.get("/{key}/status")
def status(request: Request, key: UUID, resume: bool = False):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = work_view(services, owned_work(conn, request, key), conn)
    if resume and work["position"]:
        return Response(status_code=200, headers={"HX-Redirect": resume_url(work)})
    return render(request, "mask/status.html", work=work, settings=services.settings, resume=resume)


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
            item = services.storage.expiring(key.hex)
            state = work_state(item, work["job_id"], conn, work["owner"])
            queue_process(services, conn, work, state)
    except JobError as exc:
        raise HTTPException(409, str(exc)) from None
    services.queue.wake.set()
    return RedirectResponse(f"/mask/{key.hex}", status_code=303)


def store_uploads(request, key, uploads, categories):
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
        options = preferences(conn, work["owner"])
        if categories is not None:
            options["categories"] = categories
        job = queue_process(services, conn, work, new_state(options))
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
                             max_fields=len(CATEGORIES) + 2, max_part_size=1024)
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
            raise HTTPException(400, "PDF・画像・Word・テキストのいずれかを選んでください。")
        if any(not file.size or file.size > settings.mask_upload_mb * 1024**2 for file in uploads):
            raise HTTPException(400, "ファイルが空か、容量上限を超えています。")
        try:
            categories = [category for category in CATEGORIES if category in form.getlist("categories")]
            await run_in_threadpool(store_uploads, request, key, uploads, categories if "choose_categories" in form else None)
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


def review_data(services, conn, request, key, number, page):
    work = owned_work(conn, request, key)
    item = services.storage.expiring(work["id"])
    results = load_json(item, "results") if work["status"] == "done" else None
    if (not results or "groups" not in results or not 1 <= number <= len(results["files"]) or
            not 1 <= page <= results["files"][number - 1]["pages"]):
        raise HTTPException(404, "確認するページが見つかりません。")
    position = page_key(number, page)
    reading = load_json(item, f"reading-{position}")
    reading["keyword_timeouts"] = results["files"][number - 1]["review"][page - 1].get("keyword_timeouts", 0)
    candidates = load_json(item, f"candidates-{position}")
    return work, item, results, position, reading, candidates


@router.get("/{key}/review/{number}/{page}")
def review_view(request: Request, key: UUID, number: int, page: int, tab: str = "page"):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work, item, results, position, reading, candidates = review_data(services, conn, request, key, number, page)
        state = work_state(item, work["job_id"], conn, work["owner"])
        save_json(item, "position", {"file": number, "page": page, "tab": "list" if tab == "list" else "page"})
        name = load_json(item, "name")
    return render(request, "mask/review.html", work=work, name=name, results=results, number=number, page=page,
                  reading=reading, candidates=candidates, state=state, position=position, tab=tab,
                  mode_names=METHOD_NAMES, classes=CLASSES, methods=METHODS, editable_methods=editable_methods,
                  categories=CATEGORIES, key_for_page=page_key, threshold=services.settings.image_min_confidence)


@router.get("/{key}/review/{number}/{page}/image")
def review_image(request: Request, key: UUID, number: int, page: int, masked: bool = False):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _, item, _, position, reading, candidates = review_data(services, conn, request, key, number, page)
        if not reading["image"]:
            raise HTTPException(404, "ページ画像が見つかりません。")
        raw = item.read(f"original-{position}")
    if not masked:
        return Response(raw, media_type="image/jpeg")
    output = BytesIO()
    with Image.open(BytesIO(raw)) as image:
        draw_masks(image.convert("RGB"), candidates).save(output, format="PNG")
    return Response(output.getvalue(), media_type="image/png")


def clear_checks(state):
    for page in state["pages"].values():
        page.pop("checked", None)


@router.post("/{key}/review/{number}/{page}")
async def review_edit(request: Request, key: UUID, number: int, page: int):
    services = get_services(request)
    async with request.form(max_files=0, max_fields=24, max_part_size=4096) as form:
        verify_csrf(request, form)
        action, target = form.get("action"), form.get("target")
        tab = "list" if form.get("tab") == "list" else "page"
        try:
            with services.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                work, item, results, position, reading, candidates = review_data(services, conn, request, key, number, page)
                if form.get("revision") != work["job_id"]:
                    raise HTTPException(409, "別の画面で作業が更新されました。開き直してください。")
                state = work_state(item, work["job_id"], conn, work["owner"])
                current = state["pages"].setdefault(position, {})
                if action in {"check", "check-file"}:
                    selections = (page,) if action == "check" else range(1, results["files"][number - 1]["pages"] + 1)
                    for selection in selections:
                        state["pages"].setdefault(page_key(number, selection), {})["checked"] = form.get("enabled") == "yes"
                    save_json(item, f"plan-{work['job_id']}", state)
                    conn.execute("UPDATE mask_works SET updated=? WHERE id=?", (time.time(), key.hex))
                    return RedirectResponse(f"/mask/{key.hex}/review/{number}/{page}?tab={tab}", status_code=303)
                if action in {"candidate", "remove"}:
                    candidate = next((row for row in candidates if row["id"] == target), None)
                    if candidate is None:
                        raise ValueError("マスキング候補を選んでください。")
                    if action == "remove" and target in current.get("manual", {}):
                        del current["manual"][target]
                    elif action == "candidate":
                        method = form.get("method", candidate["method"])
                        if method not in editable_methods(candidate, reading["image"]):
                            raise ValueError("マスキング方式を確認してください。")
                        edit = {"enabled": form.get("enabled") == "yes", "method": method}
                        if target in current.get("manual", {}):
                            current["manual"][target].update(edit)
                        else:
                            current.setdefault("candidates", {})[target] = edit
                    else:
                        raise ValueError("削除する手動範囲を選んでください。")
                elif action == "manual":
                    method = form.get("method")
                    if not reading["image"] or method not in FACE_METHODS or len(current.get("manual", {})) >= 100:
                        raise ValueError("ページ画像とマスキング方式を確認してください。")
                    identifier = uuid4().hex
                    current.setdefault("manual", {})[identifier] = {
                        "id": identifier, "category": "手動範囲", "original": "手動範囲", "start": None,
                        "boxes": [validate_box(form)], "enabled": True, "label": "", "method": method,
                    }
                elif action == "group":
                    group = next((row for row in results["groups"] if row["id"] == target), None)
                    if group is None:
                        raise ValueError("マスキング候補を選んでください。")
                    state["groups"][target] = form.get("enabled") == "yes"
                    for file_no, file in enumerate(results["files"], 1):
                        for page_no in range(1, file["pages"] + 1):
                            affected = page_key(file_no, page_no)
                            edits = state["pages"].get(affected, {}).get("candidates", {})
                            if not edits:
                                continue
                            for row in load_json(item, f"candidates-{affected}"):
                                if row.get("group") == target and row["id"] in edits:
                                    edits[row["id"]].pop("enabled", None)
                    clear_checks(state)
                elif action == "mode":
                    mode = form.get("mode")
                    allowed = ("auto", "ocr", "text") if results["files"][number - 1]["kind"] == "pdf" else ("auto", "ocr", "skip")
                    if not reading["image"] or mode not in allowed:
                        raise ValueError("読み取り方法を確認してください。")
                    current["mode"] = mode
                    current["reread"] = True
                    current["candidates"] = {k: v for k, v in current.get("candidates", {}).items() if k.startswith("face-")}
                    clear_checks(state)
                elif action in {"keyword", "keyword-remove", "categories"}:
                    options = state["options"]
                    if action == "categories":
                        options["categories"] = [category for category in CATEGORIES if category in form.getlist("categories")]
                    elif action == "keyword":
                        value = form.get("keyword", "")
                        options["keywords"] = validate_keywords([*options["keywords"], [form.get("kind"), value.strip()]])
                    else:
                        if not isinstance(target, str) or not re.fullmatch("[0-9]{1,2}", target) or int(target) >= len(options["keywords"]):
                            raise ValueError("削除するキーワードを選んでください。")
                        options["keywords"].pop(int(target))
                    clear_checks(state)
                else:
                    raise ValueError("確認画面の操作を確認してください。")
                current.pop("checked", None)
                save_json(item, "position", {"file": number, "page": page, "tab": tab})
                queue_process(services, conn, work, state)
        except (JobError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
    services.queue.wake.set()
    return RedirectResponse(f"/mask/{key.hex}?resume=true", status_code=303)


@router.get("/{key}/preview/{number}")
def preview(request: Request, key: UUID, number: int, page: int = 1):
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        file, data = output_file(services, work, number)
    if file["kind"] == "docx":
        return render(request, "mask/preview.html", key=key.hex, text=file.get("text_preview", ""))
    if file["kind"] in IMAGE_KINDS:
        with Image.open(BytesIO(data)) as raster:
            if not 1 <= page <= getattr(raster, "n_frames", 1):
                raise HTTPException(404, "ページが見つかりません。")
            raster.seek(page - 1)
            raster.thumbnail((1350, 1600))
            output = BytesIO()
            raster.convert("RGB").save(output, format="PNG")
        return Response(output.getvalue(), media_type="image/png")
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
        item = services.storage.expiring(work["id"])
        result = load_json(item, "results")
        if part == "replacements":
            data = json.dumps(result["replacements"], ensure_ascii=False, indent=2).encode("utf8")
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
