import json
import time
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from ...core.audit import record
from ...core.documents import IMAGE_KINDS
from ...core.hardware import ENGINE_NAMES
from ...core.jobs import JobError, STATES
from ...core.storage import StorageClass
from ...core.web import current_user, get_services, render, verify_csrf
from .access import can_access, open_notebook
from .evidence import highlights, locate_highlights


router = APIRouter()
METHODS = {"text": "テキスト層", "ocr": "OCR", "mixed": "テキスト層とOCRの混在", "broken": "破損・読み取り不能",
           "unread": "読み取れる文字なし", "skip": "OCRなし"}
CLASSES = {"document": "文書画像", "partial": "文字が一部に写った画像", "none": "文字のない画像"}


def open_source(conn, request, book_id, source_id, action="view"):
    book = open_notebook(conn, request, book_id, action)
    source = conn.execute("SELECT s.*,j.status,j.error,j.uid AS submitted_by,p.completed,p.total,p.phase FROM note_sources s "
                          "JOIN core_jobs j ON j.id=s.job_id LEFT JOIN core_job_progress p ON p.job_id=j.id "
                          "WHERE s.id=? AND s.notebook_id=?", (source_id.hex, book_id.hex)).fetchone()
    if source is None:
        raise HTTPException(404, "資料が見つかりません。ノートブックから開き直してください。")
    return book, source


def read_reference(conn, user, book_id, source_id, message_id, citation, page):
    if message_id is None and citation is None:
        return None
    row = conn.execute("SELECT m.citations,m.answer FROM note_messages m JOIN core_jobs j ON j.id=m.job_id "
                       "WHERE m.id=? AND m.uid=? AND m.notebook_id=? AND j.status='done'",
                       (message_id.hex if message_id else "", user.uid, book_id.hex)).fetchone()
    if row:
        for item in json.loads(row["citations"] or "[]"):
            if item["number"] == citation and item["source_id"] == source_id.hex and (page is None or item.get("page") in {None, page}):
                if "highlights" not in item:
                    item["highlights"] = highlights(item, row["answer"] or "")
                return item
    raise HTTPException(404, "この出典は開けません。回答の出典リンクから開き直してください。")


@router.get("/{key}/sources/{source_id}")
def source_view(request: Request, key: UUID, source_id: UUID, page: int | None = None,
                message: UUID | None = None, citation: int | None = None):
    services = get_services(request)
    with services.db.connect() as conn:
        book, source = open_source(conn, request, key, source_id)
        reference = read_reference(conn, current_user(request), key, source_id, message, citation, page)
        wanted = page if page is not None else reference.get("page") if reference else None
        pages = conn.execute("SELECT number,label,method FROM note_pages WHERE source_id=? ORDER BY number", (source_id.hex,)).fetchall()
        selected = wanted if wanted is not None else pages[0]["number"] if pages else None
        if selected is not None and selected < 1:
            raise HTTPException(404, "該当するページが見つかりません。")
        current = conn.execute("SELECT number,label,text,method,regions,evidence,preview IS NOT NULL AS has_preview "
                               "FROM note_pages WHERE source_id=? AND number=?", (source_id.hex, selected)).fetchone()
        option = conn.execute("SELECT method FROM note_read_overrides WHERE source_id=? AND number=?",
                              (source_id.hex, selected)).fetchone()
        position = services.queue.positions(conn).get(source["job_id"])
        user = current_user(request)
        can_contribute = can_access(conn, user, book, "contribute")
        if (wanted is None or not pages or current is not None) and request.headers.get("HX-Request") != "true":
            record(conn, "note", "source_viewed", request=request, uid=user.uid, target=source_id.hex, notebook=key.hex,
                   details={"page": selected})
    if wanted is not None and pages and current is None:
        raise HTTPException(404, "該当するページが見つかりません。資料の一覧から選び直してください。")
    bounds, text_parts, evidence = [], [], {}
    if current:
        evidence = json.loads(current["evidence"])
        text = current["text"]
        spans = locate_highlights(text, reference)
        cursor = 0
        for start, end in spans:
            text_parts.extend(((text[cursor:start], False), (text[start:end], True)))
            cursor = end
        if spans:
            text_parts.append((text[cursor:], False))
        for item in json.loads(current["regions"]):
            # OCRで行全体の座標しかない場合、引用の外側まで画像を塗らない。
            is_quote = any(start <= item["start"] and item["end"] <= end for start, end in spans)
            low = item["confidence"] is not None and item["confidence"] < 0.7
            if is_quote or low:
                bounds.append({"bounds": item["bounds"], "kind": "quote" if is_quote else "low"})
    path = f"/note/{key.hex}/sources/{source_id.hex}"
    params = [f"page={wanted}"] if wanted else []
    if message and citation:
        params.extend((f"message={message.hex}", f"citation={citation}"))
    status_url = path + ("?" + "&".join(params) if params else "")
    options = [("auto", "自動判定"), ("ocr", "OCRで読む")]
    if not can_contribute:
        options = []
    elif source["kind"] == "pdf":
        options.append(("text", "テキスト層で読む"))
    elif source["kind"] in IMAGE_KINDS:
        options.append(("skip", "OCRしない"))
    else:
        options = []
    template = "note/source_content.html" if request.headers.get("HX-Request") == "true" else "note/source.html"
    return render(request, template, book=book, source=source, pages=pages, current=current, path=path, status_url=status_url,
                  methods=METHODS, classes=CLASSES, engines=ENGINE_NAMES, evidence=evidence, reference=reference, text_parts=text_parts,
                  bounds=bounds, has_quote_bounds=any(item["kind"] == "quote" for item in bounds),
                  has_low_bounds=any(item["kind"] == "low" for item in bounds),
                  options=options, mode=option["method"] if option else "auto", states=STATES, position=position,
                  can_contribute=can_contribute)


@router.get("/{key}/sources/{source_id}/preview/{page}")
def source_preview(request: Request, key: UUID, source_id: UUID, page: int):
    with get_services(request).db.connect() as conn:
        open_source(conn, request, key, source_id)
        row = conn.execute("SELECT preview FROM note_pages WHERE source_id=? AND number=? AND preview IS NOT NULL",
                           (source_id.hex, page)).fetchone()
        if row:
            record(conn, "note", "source_viewed", request=request, uid=current_user(request).uid, target=source_id.hex,
                   notebook=key.hex, details={"page": page, "preview": True})
    if not row:
        raise HTTPException(404, "プレビューが見つかりません。")
    return Response(row["preview"], media_type="image/jpeg")


@router.get("/{key}/sources/{source_id}/original")
def source_original(request: Request, key: UUID, source_id: UUID):
    services = get_services(request)
    with services.db.connect() as conn:
        _, source = open_source(conn, request, key, source_id)
        file = services.storage.path(StorageClass.LONG_TERM, source["storage_id"])
        if not file.is_file():
            raise HTTPException(404, "原本ファイルが見つかりません。")
        record(conn, "note", "source_downloaded", request=request, uid=current_user(request).uid, target=source_id.hex, notebook=key.hex)
    name = source["title"] + ".txt" if source["kind"] == "paste" else source["title"]
    return FileResponse(file, media_type="application/octet-stream", filename=name)


@router.post("/{key}/sources/{source_id}/reread/{page}")
async def reread_source(request: Request, key: UUID, source_id: UUID, page: int):
    services = get_services(request)
    with services.db.connect() as conn:
        open_source(conn, request, key, source_id, "contribute")
    async with request.form(max_files=0, max_fields=2) as form:
        verify_csrf(request, form)
        mode = form.get("mode")
    try:
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _, source = open_source(conn, request, key, source_id, "contribute")
            options = {"auto", "ocr", "text"} if source["kind"] == "pdf" else {"auto", "ocr", "skip"} if source["kind"] in IMAGE_KINDS else set()
            if not isinstance(mode, str) or mode not in options:
                raise HTTPException(400, "この資料で選べる読み取り方式を指定してください。")
            if source["status"] in {"queued", "running"}:
                raise HTTPException(409, "今の読み取りが完了してからやり直してください。")
            if not conn.execute("SELECT 1 FROM note_pages WHERE source_id=? AND number=?", (source_id.hex, page)).fetchone():
                raise HTTPException(404, "該当するページが見つかりません。")
            job = services.queue.enqueue(conn, "note", "ingest", current_user(request).uid, source_id.hex, priority=20)
            conn.execute("INSERT OR REPLACE INTO note_read_overrides VALUES(?,?,?)", (source_id.hex, page, mode))
            conn.execute("INSERT INTO note_read_tasks VALUES(?,?)", (job, page))
            conn.execute("UPDATE note_sources SET job_id=? WHERE id=?", (job, source_id.hex))
            conn.execute("UPDATE note_notebooks SET updated=? WHERE id=?", (time.time(), key.hex))
            record(conn, "note", "source_reread", request=request, uid=current_user(request).uid, target=source_id.hex,
                   notebook=key.hex, details={"page": page, "mode": mode})
    except JobError as exc:
        raise HTTPException(409, str(exc)) from None
    services.queue.wake.set()
    return RedirectResponse(f"/note/{key.hex}/sources/{source_id.hex}?page={page}", status_code=303)
