import time

from fastapi import HTTPException

from ...core.modules import allowed
from ...core.web import active_session, current_user, get_services


SCOPES = {"private": "自分だけ", "dept": "部署内", "all": "全員"}


def can_access(conn, user, notebook, action="view"):
    if user is None or notebook is None:
        return False
    scope = notebook["visibility"]
    owner = notebook["owner"] == user.uid
    admin = user.role == "admin"
    if action == "private_recovery":
        return admin and scope == "private"
    member = scope == "dept" and notebook["department"] in user.depts and not conn.execute(
        "SELECT 1 FROM core_departments WHERE code=? AND active=0", (notebook["department"],)).fetchone()
    if action == "edit":
        return (owner if scope == "private" else (admin or (owner and member)) if scope == "dept" else (owner or admin))
    if action == "contribute":
        return owner if scope == "private" else bool(member) if scope == "dept" else (owner or admin)
    if action == "view":
        if (scope == "private" and owner) or member or scope == "all":
            return True
        return bool(conn.execute("SELECT 1 FROM note_grants WHERE notebook_id=? AND uid=? AND (expires IS NULL OR expires>?)",
                                 (notebook["id"], user.uid, time.time())).fetchone())
    return False


def authorized_user(conn, request):
    services = get_services(request)
    user = current_user(request)
    session = active_session(conn, request, time.time()) if user else None
    if session is None or session["uid"] != user.uid:
        raise HTTPException(401, "セッションを確認できません。入口から開き直してください。")
    if not allowed(conn, services.settings, user, "note"):
        raise HTTPException(403, "この機能を使う権限がありません。")
    return user


def open_notebook(conn, request, key, action="view"):
    user = authorized_user(conn, request)
    row = conn.execute("SELECT * FROM note_notebooks WHERE id=?", (key.hex,)).fetchone()
    if not can_access(conn, user, row, action):
        if action != "view" and can_access(conn, user, row):
            raise HTTPException(403, "このノートブックを変更する権限がありません。")
        raise HTTPException(404, "ノートブックが見つかりません。一覧から開き直してください。")
    return row


def scope_fields(conn, user, form, before=None):
    scope = form.get("visibility", "private")
    department = form.get("department", "")
    if not isinstance(scope, str) or scope not in SCOPES:
        raise HTTPException(400, "公開範囲を選んでください。")
    if scope == "dept":
        retained = before and before["visibility"] == "dept" and department == before["department"]
        if (not isinstance(department, str) or not department or
                (department not in user.depts and not (retained and user.role == "admin")) or
                (not retained and conn.execute("SELECT 1 FROM core_departments WHERE code=? AND active=0", (department,)).fetchone())):
            raise HTTPException(400, "所属している有効な部署を1つ選んでください。")
    else:
        department = None
    previous_scope = before["visibility"] if before else "private"
    wider = (scope == "all" and previous_scope != "all" or
             scope == "dept" and (previous_scope == "private" or previous_scope == "dept" and department != before["department"]))
    if wider and form.get("confirm_share") != "yes":
        raise HTTPException(400, "公開範囲を広げる操作を確認してから保存してください。")
    return scope, department


def field(form, name, limit, message):
    value = form.get(name, "")
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
        raise HTTPException(400, message)
    return value.strip()
