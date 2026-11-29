import hashlib
import json
from pathlib import PurePosixPath
import time
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from ...core.audit import record
from ...core.jobs import JobError, STATES
from ...core.documents import DOCUMENT_KINDS
from ...core.storage import StorageClass
from ...core.web import current_user, get_services, render, verify_csrf
from . import manage, viewer
from .access import SCOPES, authorized_user, can_access, field, open_notebook, scope_fields
from .service import CITATION


router = APIRouter()


def section_data(conn, request, key, *, audit_view=False):
    notebook = open_notebook(conn, request, key)
    user = current_user(request)
    if audit_view:
        record(conn, "note", "notebook_viewed", request=request, uid=user.uid, target=key.hex, notebook=key.hex)
    data = (key.hex,)
    sources = conn.execute("SELECT s.*,j.status,j.error,j.uid AS submitted_by,p.completed,p.total,p.phase, "
                           "(SELECT COUNT(*) FROM note_chunks c WHERE c.source_id=s.id) AS chunk_count "
                           "FROM note_sources s JOIN core_jobs j ON j.id=s.job_id LEFT JOIN core_job_progress p ON p.job_id=j.id "
                           "WHERE s.notebook_id=? ORDER BY s.created DESC", data).fetchall()
    messages = conn.execute("SELECT m.*,j.status,j.error FROM note_messages m JOIN core_jobs j ON j.id=m.job_id "
                            "WHERE m.notebook_id=? AND m.uid=? ORDER BY m.created DESC LIMIT 50",
                            (key.hex, user.uid)).fetchall()
    messages = [answer_links(row, key.hex) for row in reversed(messages)]
    model = get_services(request).settings.embedding_model
    ready = any(row["status"] == "done" and row["embedding_model"] == model and row["chunk_count"] for row in sources)
    active = any(row["status"] in {"queued", "running"} for row in [*sources, *messages])
    return dict(book=notebook, sources=sources, messages=messages, ready=ready, active=active, states=STATES,
                embedding_model=model, positions=get_services(request).queue.positions(conn), scopes=SCOPES,
                can_edit=can_access(conn, user, notebook, "edit"), can_contribute=can_access(conn, user, notebook, "contribute"))


def answer_links(row, notebook):
    references = json.loads(row["citations"] or "[]")
    by_number = {}
    for reference in references:
        number = reference["number"]
        url = f"/note/{notebook}/sources/{reference['source_id']}?message={row['id']}&citation={number}"
        if reference.get("page"):
            url += f"&page={reference['page']}"
        reference["url"] = url + "#evidence"
        by_number[number] = reference["url"]
    answer = row["answer"] or ""
    segments, start = [], 0
    for match in CITATION.finditer(answer):
        segments.extend(((answer[start:match.start()], None), (match[0], by_number.get(int(match[1])))))
        start = match.end()
    segments.append((answer[start:], None))
    return dict(row, references=references, segments=segments)


@router.get("")
def notebooks(request: Request, scope: str = "", q: str = ""):
    services = get_services(request)
    if scope and scope not in SCOPES or len(q) > 120:
        raise HTTPException(400, "ノートブックの検索条件を確認してください。")
    with services.db.connect() as conn:
        user = authorized_user(conn, request)
        rows = conn.execute("SELECT n.*,(SELECT count(*) FROM note_sources s WHERE s.notebook_id=n.id) AS total "
                            "FROM note_notebooks n WHERE (?='' OR visibility=?) AND (?='' OR instr(lower(title),lower(?))>0) "
                            "ORDER BY coalesce(updated,created) DESC", (scope, scope, q, q)).fetchall()
        books = [row for row in rows if can_access(conn, user, row)]
    return render(request, "note/list.html", notebooks=books, scopes=SCOPES, selected_scope=scope, search=q)


@router.post("")
async def create_notebook(request: Request):
    async with request.form(max_files=0, max_fields=5) as form:
        verify_csrf(request, form)
        title = field(form, "title", 120, "ノートブック名を1〜120文字で入力してください。")
        key, now = uuid4().hex, time.time()
        with get_services(request).db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            user = authorized_user(conn, request)
            scope, department = scope_fields(conn, user, form)
            conn.execute("INSERT INTO note_notebooks(id,owner,title,created,visibility,department,updated) VALUES(?,?,?,?,?,?,?)",
                         (key, user.uid, title, now, scope, department, now))
            record(conn, "note", "notebook_created", request=request, uid=user.uid, target=key, notebook=key,
                   details={"visibility": scope, "department": department})
    return RedirectResponse(f"/note/{key}", status_code=303)


@router.get("/{key}")
def notebook(request: Request, key: UUID):
    with get_services(request).db.connect() as conn:
        context = section_data(conn, request, key, audit_view=True)
    return render(request, "note/book.html", **context)


@router.get("/{key}/status")
def status(request: Request, key: UUID):
    with get_services(request).db.connect() as conn:
        context = section_data(conn, request, key)
    return render(request, "note/status.html", **context)


def store_source(request, key, title, kind, blocks):
    services = get_services(request)
    uid = current_user(request).uid
    item, source_id = uuid4().hex, uuid4().hex
    dest = services.storage.path(StorageClass.LONG_TERM, item)
    hash_value = hashlib.sha256()
    size = 0
    try:
        with dest.open("xb") as output:
            for block in blocks:
                size += len(block)
                if size > services.settings.upload_mb * 1024**2:
                    raise HTTPException(413, "資料の容量が上限を超えています。分割して登録してください。")
                hash_value.update(block)
                output.write(block)
        if not size:
            raise HTTPException(400, "文字を含む資料を選んでください。")
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            open_notebook(conn, request, key, "contribute")
            digest = hash_value.hexdigest()
            if conn.execute("SELECT 1 FROM note_sources WHERE notebook_id=? AND digest=?", (key.hex, digest)).fetchone():
                raise HTTPException(409, "同じ内容の資料が登録済みです。資料の一覧を確認してください。")
            count = conn.execute("SELECT count(*) FROM note_sources WHERE notebook_id=?", (key.hex,)).fetchone()[0]
            if count >= services.settings.source_limit:
                raise HTTPException(409, "資料の件数が上限に達しました。別のノートブックに登録してください。")
            job = services.queue.enqueue(conn, "note", "ingest", uid, source_id, priority=20)
            conn.execute("INSERT INTO core_storage_items VALUES(?,?,?,?,?)", (item, "note", uid, StorageClass.LONG_TERM, time.time()))
            conn.execute("INSERT INTO note_sources(id,notebook_id,storage_id,title,kind,digest,job_id,created) VALUES(?,?,?,?,?,?,?,?)",
                         (source_id, key.hex, item, title, kind, digest, job, time.time()))
            conn.execute("UPDATE note_notebooks SET updated=? WHERE id=?", (time.time(), key.hex))
            record(conn, "note", "source_added", request=request, uid=uid, target=source_id, notebook=key.hex)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    services.queue.wake.set()


@router.post("/{key}/sources")
async def add_source(request: Request, key: UUID):
    services = get_services(request)
    with services.db.connect() as conn:
        open_notebook(conn, request, key, "contribute")
    async with request.form(max_files=1, max_fields=3, max_part_size=512_000) as form:
        verify_csrf(request, form)
        file = form.get("file")
        if isinstance(file, UploadFile) and file.filename:
            title = PurePosixPath(file.filename.replace("\\", "/")).name
            kind = PurePosixPath(title).suffix.lower().lstrip(".")
            if kind not in DOCUMENT_KINDS - {"paste"} or len(title) > 240:
                raise HTTPException(400, "PDF、画像、Office文書、テキストのいずれかを選んでください。")
            blocks = iter(lambda: file.file.read(1024 * 1024), b"")
        else:
            title = field(form, "title", 120, "資料のタイトルを1〜120文字で入力してください。")
            body = field(form, "text", 100_000, "貼り付ける文章を1〜100,000文字で入力してください。")
            kind, blocks = "paste", [body.encode("utf-8")]
        try:
            await run_in_threadpool(store_source, request, key, title, kind, blocks)
        except JobError as exc:
            raise HTTPException(409, str(exc)) from None
    return RedirectResponse(f"/note/{key.hex}", status_code=303)


@router.post("/{key}/questions")
async def ask(request: Request, key: UUID):
    services = get_services(request)
    with services.db.connect() as conn:
        open_notebook(conn, request, key)
    async with request.form(max_files=0, max_fields=2) as form:
        verify_csrf(request, form)
        question = field(form, "question", 500, "質問を1〜500文字で入力してください。")
    uid = current_user(request).uid
    message = uuid4().hex
    try:
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            open_notebook(conn, request, key)
            if not conn.execute("SELECT 1 FROM note_sources s JOIN core_jobs j ON j.id=s.job_id "
                                "WHERE s.notebook_id=? AND s.embedding_model=? AND j.status='done' "
                                "AND EXISTS (SELECT 1 FROM note_chunks c WHERE c.source_id=s.id) LIMIT 1",
                                (key.hex, services.settings.embedding_model)).fetchone():
                raise HTTPException(409, "取り込みが完了した資料を用意してから質問してください。")
            job = services.queue.enqueue(conn, "note", "answer", uid, message, priority=10)
            conn.execute("INSERT INTO note_messages(id,notebook_id,uid,question,job_id,created) VALUES(?,?,?,?,?,?)",
                         (message, key.hex, uid, question, job, time.time()))
            record(conn, "note", "question_asked", request=request, uid=uid, target=message, notebook=key.hex,
                   details={"question": question} if services.settings.audit_questions else None)
    except JobError as exc:
        raise HTTPException(409, str(exc)) from None
    services.queue.wake.set()
    return RedirectResponse(f"/note/{key.hex}#chat", status_code=303)


@router.post("/{key}/retry/{job_id}")
async def retry(request: Request, key: UUID, job_id: UUID):
    services = get_services(request)
    with services.db.connect() as conn:
        open_notebook(conn, request, key)
    async with request.form(max_files=0, max_fields=1) as form:
        verify_csrf(request, form)
    with services.db.connect() as conn:
        uid = current_user(request).uid
        conn.execute("BEGIN IMMEDIATE")
        source_job = conn.execute("SELECT 1 FROM note_sources WHERE job_id=? AND notebook_id=?", (job_id.hex, key.hex)).fetchone()
        open_notebook(conn, request, key, "contribute" if source_job else "view")
        active = conn.execute("SELECT count(*) FROM core_jobs WHERE uid=? AND status IN ('queued','running')", (uid,)).fetchone()[0]
        if active >= 10:
            raise HTTPException(409, "処理待ちが上限に達しました。処理が終わってからやり直してください。")
        changed = conn.execute("""
            UPDATE core_jobs SET status='queued', error=NULL, finished=NULL, created=?
            WHERE id=? AND uid=? AND module='note' AND status='failed' AND (
                EXISTS (SELECT 1 FROM note_sources WHERE job_id=core_jobs.id AND notebook_id=?) OR
                EXISTS (SELECT 1 FROM note_messages WHERE job_id=core_jobs.id AND notebook_id=? AND uid=?)
            )
        """, (time.time(), job_id.hex, uid, key.hex, key.hex, uid))
        if not changed.rowcount:
            raise HTTPException(404, "再実行できる処理が見つかりません。")
    services.queue.wake.set()
    return RedirectResponse(f"/note/{key.hex}", status_code=303)


router.include_router(viewer.router)
router.include_router(manage.router)
