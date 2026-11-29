import time
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from ...core.audit import local_datetime, record
from ...core.filemaker import valid_text
from ...core.web import current_user, get_services, render, verify_csrf
from .access import SCOPES, can_access, open_notebook
from .manage import ensure_idle, remove_notebook


router = APIRouter()


def look_up(conn, key):
    found = conn.execute("SELECT * FROM note_notebooks WHERE id=?", (key.hex,)).fetchone()
    if found is None:
        raise HTTPException(404, "ノートブックが見つかりません。")
    return found


def user_list(conn):
    return conn.execute("SELECT uid,name FROM core_users ORDER BY name,uid LIMIT 1000").fetchall()


@router.get("/notebooks")
def admin_notebooks(request: Request):
    user = current_user(request)
    with get_services(request).db.connect() as conn:
        rows = conn.execute("""
            SELECT n.*,u.name AS owner_name,(SELECT count(*) FROM note_sources s WHERE s.notebook_id=n.id) AS sources
            FROM note_notebooks n LEFT JOIN core_users u ON u.uid=n.owner ORDER BY coalesce(n.updated,n.created) DESC LIMIT 500
        """).fetchall()
        books = [dict(row, can_view=can_access(conn, user, row), can_edit=can_access(conn, user, row, "edit")) for row in rows]
        users = user_list(conn)
    return render(request, "note/admin_notebooks.html", title="ノートブック一覧", section="note-notebooks", books=books, users=users, scopes=SCOPES)


@router.get("/grants")
def grants(request: Request, notebook: UUID | None = None):
    with get_services(request).db.connect() as conn:
        if notebook:
            look_up(conn, notebook)
        rows = conn.execute("""
            SELECT g.*,n.title,u.name FROM note_grants g JOIN note_notebooks n ON n.id=g.notebook_id
            LEFT JOIN core_users u ON u.uid=g.uid WHERE (? IS NULL OR g.notebook_id=?) ORDER BY g.created DESC LIMIT 500
        """, ((notebook.hex if notebook else None),) * 2).fetchall()
        books = conn.execute("SELECT id,title FROM note_notebooks ORDER BY title,id LIMIT 500").fetchall()
        users = user_list(conn)
    return render(request, "note/admin_grants.html", title="個別閲覧許可", section="note-grants", rows=rows, books=books,
                  selected=notebook.hex if notebook else None, users=users, now=time.time())


@router.post("/grants")
async def change_grant(request: Request):
    async with request.form(max_files=0, max_fields=5) as form:
        verify_csrf(request, form)
        notebook, uid, ends, action = (form.get(field, "") for field in ("notebook", "uid", "expires", "action"))
    if not isinstance(notebook, str) or not valid_text(uid, 128) or action not in ("add", "remove"):
        raise HTTPException(400, "対象のノートブック、利用者と操作を選んでください。")
    now = time.time()
    try:
        key = UUID(notebook)
        expires = local_datetime(ends) if ends and action == "add" else None
        if expires is not None and expires <= now:
            raise ValueError()
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(400, "ノートブックと、有効期限の日時を確認してください。") from None
    actor = current_user(request)
    with get_services(request).db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        look_up(conn, key)
        if action == "add":
            if not conn.execute("SELECT 1 FROM core_users WHERE uid=?", (uid,)).fetchone():
                raise HTTPException(400, "一度ログインした利用者から対象者を選んでください。")
            conn.execute("INSERT OR REPLACE INTO note_grants VALUES(?,?,?,?,?)", (key.hex, uid, expires, actor.uid, now))
        else:
            if not conn.execute("DELETE FROM note_grants WHERE notebook_id=? AND uid=?", (key.hex, uid)).rowcount:
                raise HTTPException(404, "取り消せる個別閲覧許可が見つかりません。")
        record(conn, "note", "grant_added" if action == "add" else "grant_removed", request=request, uid=actor.uid,
               target=key.hex, notebook=key.hex, details={"grantee": uid, "expires": expires})
    return RedirectResponse(f"/admin/note/grants?notebook={key.hex}", status_code=303)


@router.post("/notebooks/{key}/recover")
async def recover_private(request: Request, key: UUID):
    services = get_services(request)
    async with request.form(max_files=0, max_fields=4) as form:
        verify_csrf(request, form)
        action, target = form.get("action"), form.get("owner")
        if form.get("confirmed") != "yes" or action not in ("transfer", "delete"):
            raise HTTPException(400, "対象と操作を確認してください。")
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        book = open_notebook(conn, request, key, "private_recovery")
        if action == "transfer":
            if not valid_text(target, 128) or target == book["owner"] or not conn.execute("SELECT 1 FROM core_users WHERE uid=?", (target,)).fetchone():
                raise HTTPException(400, "引き継ぎ先として、一度ログインした別の利用者を選んでください。")
            ensure_idle(conn, key.hex)
            conn.execute("UPDATE note_notebooks SET owner=?,updated=? WHERE id=?", (target, time.time(), key.hex))
            conn.execute("UPDATE core_storage_items SET owner=? WHERE id IN (SELECT storage_id FROM note_sources WHERE notebook_id=?)",
                         (target, key.hex))
            count = conn.execute("DELETE FROM note_grants WHERE notebook_id=?", (key.hex,)).rowcount
            details = {"previous_owner": book["owner"], "owner": target, "revoked_grants": count}
        else:
            remove_notebook(conn, services.storage, key.hex)
            details = {"previous_owner": book["owner"], "managed_private": True}
        record(conn, "note", "notebook_transferred" if action == "transfer" else "notebook_deleted", request=request,
               uid=current_user(request).uid, target=key.hex, notebook=key.hex, details=details)
    if action == "delete":
        services.storage.cleanup(services.db)
    return RedirectResponse("/admin/note/notebooks", status_code=303)
