import json
import time
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from ...core.audit import ACTION_NAMES, record
from ...core.web import current_user, get_services, render, verify_csrf
from .access import SCOPES, field, open_notebook, scope_fields


router = APIRouter()


def ensure_idle(conn, key):
    active = conn.execute("""
        SELECT 1 FROM core_jobs j WHERE j.status IN ('queued','running') AND (
            EXISTS(SELECT 1 FROM note_sources s WHERE s.job_id=j.id AND s.notebook_id=?) OR
            EXISTS(SELECT 1 FROM note_messages m WHERE m.job_id=j.id AND m.notebook_id=?)
        ) LIMIT 1
    """, (key, key)).fetchone()
    if active:
        raise HTTPException(409, "資料の取り込みや回答が完了してから操作してください。")


def remove_source(conn, storage, source):
    key = source["id"]
    conn.execute("DELETE FROM note_fts WHERE rowid IN (SELECT id FROM note_chunks WHERE source_id=?)", (key,))
    conn.execute("DELETE FROM note_chunks WHERE source_id=?", (key,))
    conn.execute("DELETE FROM note_sources WHERE id=?", (key,))
    conn.execute("DELETE FROM core_jobs WHERE module='note' AND kind='ingest' AND target=?", (key,))
    storage.defer_delete(conn, source["storage_id"])


def remove_messages(conn, book_id, source_id=None):
    rows = conn.execute("SELECT id,citations FROM note_messages WHERE notebook_id=?", (book_id,)).fetchall()
    for row in rows:
        if source_id and not any(ref["source_id"] == source_id for ref in json.loads(row["citations"] or "[]")):
            continue
        conn.execute("DELETE FROM note_messages WHERE id=?", (row["id"],))
        conn.execute("DELETE FROM core_jobs WHERE module='note' AND kind='answer' AND target=?", (row["id"],))


def remove_notebook(conn, storage, book_id):
    ensure_idle(conn, book_id)
    for source in conn.execute("SELECT id,storage_id FROM note_sources WHERE notebook_id=?", (book_id,)).fetchall():
        remove_source(conn, storage, source)
    remove_messages(conn, book_id)
    conn.execute("DELETE FROM note_notebooks WHERE id=?", (book_id,))


@router.get("/{key}/settings")
def settings_page(request: Request, key: UUID):
    with get_services(request).db.connect() as conn:
        book = open_notebook(conn, request, key, "edit")
        history = []
        if book["visibility"] != "private":
            history = conn.execute("""
                SELECT a.uid,a.action,a.happened,u.name FROM core_audit_logs a LEFT JOIN core_users u ON u.uid=a.uid
                WHERE a.module='note' AND a.notebook=? AND a.action IN ('notebook_viewed','source_viewed','source_downloaded')
                ORDER BY a.happened DESC,a.id DESC LIMIT 150
            """, (key.hex,)).fetchall()
    user = current_user(request)
    departments = tuple(dict.fromkeys((*user.depts, book["department"]))) if book["department"] else user.depts
    return render(request, "note/settings.html", book=book, scopes=SCOPES, history=history, departments=departments, actions=ACTION_NAMES)


@router.post("/{key}/settings")
async def update_settings(request: Request, key: UUID):
    user = current_user(request)
    async with request.form(max_files=0, max_fields=5) as form:
        verify_csrf(request, form)
        title = field(form, "title", 120, "ノートブック名を1〜120文字で入力してください。")
        with get_services(request).db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            book = open_notebook(conn, request, key, "edit")
            scope, department = scope_fields(conn, user, form, book)
            if (title, scope, department) != (book["title"], book["visibility"], book["department"]):
                conn.execute("UPDATE note_notebooks SET title=?,visibility=?,department=?,updated=? WHERE id=?",
                             (title, scope, department, time.time(), key.hex))
                record(conn, "note", "notebook_changed", request=request, uid=user.uid, target=key.hex, notebook=key.hex,
                       details={"name_changed": title != book["title"], "before_visibility": book["visibility"],
                                "before_department": book["department"], "visibility": scope, "department": department})
    return RedirectResponse(f"/note/{key.hex}/settings", status_code=303)


@router.post("/{key}/delete")
async def delete_notebook(request: Request, key: UUID):
    services = get_services(request)
    async with request.form(max_files=0, max_fields=2) as form:
        verify_csrf(request, form)
        if form.get("confirmed") != "yes":
            raise HTTPException(400, "削除するノートブックを確認してください。")
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        open_notebook(conn, request, key, "edit")
        remove_notebook(conn, services.storage, key.hex)
        record(conn, "note", "notebook_deleted", request=request, uid=current_user(request).uid, target=key.hex, notebook=key.hex)
    services.storage.cleanup(services.db)
    return RedirectResponse("/note", status_code=303)


@router.post("/{key}/sources/{source_id}/delete")
async def delete_source(request: Request, key: UUID, source_id: UUID):
    services = get_services(request)
    async with request.form(max_files=0, max_fields=2) as form:
        verify_csrf(request, form)
        if form.get("confirmed") != "yes":
            raise HTTPException(400, "削除する資料を確認してください。")
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        open_notebook(conn, request, key, "contribute")
        source = conn.execute("SELECT id,storage_id FROM note_sources WHERE id=? AND notebook_id=?", (source_id.hex, key.hex)).fetchone()
        if source is None:
            raise HTTPException(404, "資料が見つかりません。")
        ensure_idle(conn, key.hex)
        remove_source(conn, services.storage, source)
        remove_messages(conn, key.hex, source_id.hex)
        conn.execute("UPDATE note_notebooks SET updated=? WHERE id=?", (time.time(), key.hex))
        record(conn, "note", "source_deleted", request=request, uid=current_user(request).uid, target=source_id.hex, notebook=key.hex)
    services.storage.cleanup(services.db)
    return RedirectResponse(f"/note/{key.hex}", status_code=303)
