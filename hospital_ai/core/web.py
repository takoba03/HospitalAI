from hashlib import sha256
import hmac
import json
from pathlib import Path
import time

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates

from .audit import timestamp
from .filemaker import User
from .modules import allowed


ROOT = Path(__file__).resolve().parents[1]
COOKIE = "hospital_ai_session"


DEV_USERS = {
    "demo": User("demo", "開発用 職員A", ("DEMO-A", "DEMO-C"), "admin"),
    "check": User("check", "開発用 職員B", ("DEMO-B",)),
}
DEV_DEPARTMENTS = {"DEMO-A": "事務部（見本）", "DEMO-B": "検証部（見本）", "DEMO-C": "企画部（見本）"}


def get_services(request: Request):
    return request.app.state.services


def session_id(request):
    token = request.cookies.get(COOKIE, "")
    return digest(token) if len(token) == 43 and token.isascii() else None


def digest(token):
    return sha256(token.encode("ascii")).hexdigest()


def user_from_row(row):
    return User(row["uid"], row["name"], tuple(json.loads(row["depts"])), row["role"])


def stored_user(conn, settings, uid):
    if settings.development and uid in DEV_USERS:
        return DEV_USERS[uid]
    row = conn.execute("SELECT * FROM core_users WHERE uid=?", (uid,)).fetchone()
    return user_from_row(row) if row else None


def active_session(conn, request, now):
    settings = get_services(request).settings
    row = conn.execute("SELECT * FROM core_sessions WHERE id=? AND created>? AND last_seen>?",
                       (session_id(request), now - settings.session_hours * 3600, now - settings.idle_minutes * 60)).fetchone()
    return row if row and (row["method"] == "filemaker" or settings.development) else None


def current_user(request):
    if hasattr(request.state, "user"):
        return request.state.user
    request.state.user = None
    services = get_services(request)
    token = session_id(request)
    if token:
        now = time.time()
        with services.db.connect() as conn:
            row = active_session(conn, request, now)
            if row:
                request.state.user = user_from_row(row)
                request.state.csrf = row["csrf"]
                if request.headers.get("HX-Request") != "true" and now - row["last_seen"] >= 1:
                    conn.execute("UPDATE core_sessions SET last_seen=? WHERE id=?", (now, token))
    return request.state.user


def require_user(request: Request):
    user = current_user(request)
    if user is None:
        message = "入口から開き直してください。" if get_services(request).settings.development else "FileMakerから起動してください。"
        raise HTTPException(401, message)
    return user


def require_module(key):
    def check(request: Request):
        user = require_user(request)
        services = get_services(request)
        with services.db.connect() as conn:
            if not allowed(conn, services.settings, user, key):
                raise HTTPException(403, "この機能を使う権限がありません。管理担当者に連絡してください。")
    return check


def require_admin(request: Request):
    user = require_user(request)
    if user.role != "admin":
        raise HTTPException(403, "管理項目を使う権限がありません。")
    return user


def verify_csrf(request, form):
    token = form.get("csrf")
    if not isinstance(token, str) or not token.isascii() or not hmac.compare_digest(token, request.state.csrf):
        raise HTTPException(403, "操作を確認できません。ページを開き直してください。")


templates = Jinja2Templates(directory=ROOT / "templates")
templates.env.filters["jst"] = timestamp


def render(request, template, *, status_code=200, **context):
    user = current_user(request)
    services = get_services(request)
    visible, labels = [], {}
    if user:
        with services.db.connect() as conn:
            visible = [mod for mod in services.modules.values() if allowed(conn, services.settings, user, mod.key)]
            labels = {row["code"]: row["name"] for row in conn.execute("SELECT code,name FROM core_departments")}
        if services.settings.development:
            labels = {**DEV_DEPARTMENTS, **labels}
    return templates.TemplateResponse(request, template, {
        "user": user, "modules": visible, "csrf": getattr(request.state, "csrf", ""),
        "development": services.settings.development, "department_labels": labels, **context,
    }, status_code=status_code)
