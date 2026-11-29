from dataclasses import dataclass
import hmac
from pathlib import Path
import secrets
import time

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from .modules import allowed


ROOT = Path(__file__).resolve().parents[1]
COOKIE = "hospital_ai_session"


@dataclass(frozen=True)
class User:
    uid: str
    name: str
    depts: tuple[str, ...]
    role: str = "user"


DEV_USERS = {
    "demo": User("demo", "開発用 職員A", ("事務部（見本）",), "admin"),
    "check": User("check", "開発用 職員B", ("検証部（見本）",)),
}


def get_services(request: Request):
    return request.app.state.services


def current_user(request):
    if hasattr(request.state, "user"):
        return request.state.user
    request.state.user = None
    services = get_services(request)
    token = request.cookies.get(COOKIE, "")
    if services.settings.development and len(token) == 43:
        now = time.time()
        with services.db.connect() as conn:
            row = conn.execute("SELECT * FROM core_sessions WHERE id=? AND created>? AND last_seen>?",
                               (token, now - 28800, now - 1800)).fetchone()
            if row and row["uid"] in DEV_USERS:
                request.state.user = DEV_USERS[row["uid"]]
                request.state.csrf = row["csrf"]
                if now - row["last_seen"] >= 60 and request.headers.get("HX-Request") != "true":
                    conn.execute("UPDATE core_sessions SET last_seen=? WHERE id=?", (now, token))
    return request.state.user


def require_user(request: Request):
    user = current_user(request)
    if user is None:
        raise HTTPException(401, "セッションを確認できません。入口から開き直してください。")
    return user


def require_module(key):
    def check(request: Request):
        user = require_user(request)
        if not allowed(get_services(request).settings, user, key):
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


def login(request, uid):
    now = time.time()
    token = secrets.token_urlsafe(32)
    with get_services(request).db.connect() as conn:
        conn.execute("DELETE FROM core_sessions WHERE id=? OR created<=? OR last_seen<=?",
                     (request.cookies.get(COOKIE, ""), now - 28800, now - 1800))
        conn.execute("INSERT INTO core_sessions VALUES(?,?,?,?,?)", (token, uid, secrets.token_urlsafe(32), now, now))
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(COOKIE, token, max_age=28800, httponly=True, samesite="lax", secure=request.url.scheme == "https")
    return response


templates = Jinja2Templates(directory=ROOT / "templates")


def render(request, template, *, status_code=200, **context):
    user = current_user(request)
    services = get_services(request)
    visible = [mod for mod in services.modules.values() if user and allowed(services.settings, user, mod.key)]
    return templates.TemplateResponse(request, template, {
        "user": user, "modules": visible, "csrf": getattr(request.state, "csrf", ""),
        "development": services.settings.development, **context,
    }, status_code=status_code)
