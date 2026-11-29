import json
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from .audit import AUTH_REASONS, record
from .filemaker import MAX_TOKEN, TokenError, verify
from .modules import allowed
from .web import COOKIE, DEV_DEPARTMENTS, DEV_USERS, digest, get_services, render, require_user, session_id, verify_csrf


def seed_departments(db):
    with db.connect() as conn:
        conn.executemany("INSERT OR IGNORE INTO core_departments VALUES(?,?,1)", DEV_DEPARTMENTS.items())


def _login(conn, request, user, method, *, dest=None):
    services = get_services(request)
    settings, now = services.settings, time.time()
    depts = json.dumps(user.depts, ensure_ascii=False)
    previous = conn.execute("SELECT role,depts FROM core_users WHERE uid=?", (user.uid,)).fetchone()
    if previous and (previous["role"] != user.role or set(json.loads(previous["depts"])) != set(user.depts)):
        # 異動・管理権限の変更後は、同じ利用者の古いセッションも失効させる。
        conn.execute("DELETE FROM core_sessions WHERE uid=?", (user.uid,))
    conn.execute("""
        INSERT INTO core_users VALUES(?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET
        name=excluded.name,depts=excluded.depts,role=excluded.role,last_login=excluded.last_login
    """, (user.uid, user.name, depts, user.role, now))
    max_age = 3600 * settings.session_hours
    conn.execute("DELETE FROM core_sessions WHERE id=? OR created<=? OR last_seen<=?",
                 (session_id(request), now - max_age, now - settings.idle_minutes * 60))
    token = secrets.token_urlsafe(32)
    conn.execute("INSERT INTO core_sessions VALUES(?,?,?,?,?,?,?,?,?)",
                 (digest(token), user.uid, secrets.token_urlsafe(32), now, now, method, user.name, depts, user.role))
    record(conn, "core", "login_success", request=request, uid=user.uid, details={"method": method, "dest": dest})
    target = services.modules[dest].prefix if dest and allowed(conn, settings, user, dest) else "/"
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(COOKIE, token, max_age=max_age, httponly=True, samesite="lax",
                        secure=method == "filemaker" or request.url.scheme == "https")
    return response


def _inspect(conn, services, token, *, consume):
    settings = services.settings
    now = int(time.time())
    result = verify(token, services.filemaker_keys, services.modules, now, settings.token_ttl, settings.clock_skew)
    if result.user.uid in DEV_USERS:
        raise TokenError("format")
    # ログインと同じ書き込みトランザクションでnonceを消費し、二重ログインを防ぐ。
    if consume:
        conn.execute("DELETE FROM core_used_nonces WHERE expires<?", (now,))
        inserted = conn.execute("INSERT OR IGNORE INTO core_used_nonces VALUES(?,?)", (result.nonce, result.expires))
        if inserted.rowcount != 1:
            raise TokenError("used")
    elif conn.execute("SELECT 1 FROM core_used_nonces WHERE nonce=? AND expires>=?", (result.nonce, now)).fetchone():
        raise TokenError("used")
    return result


def routes(development):
    router = APIRouter(prefix="/auth")

    @router.get("/fm")
    def filemaker_login(request: Request):
        services = get_services(request)
        try:
            if not development and request.url.scheme != "https":
                raise TokenError("https")
            values = request.query_params.getlist("token")
            if len(values) > 1:
                raise TokenError("format")
            with services.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                result = _inspect(conn, services, values[0] if values else None, consume=True)
                return _login(conn, request, result.user, "filemaker", dest=result.dest)
        except TokenError as exc:
            with services.db.connect() as conn:
                record(conn, "core", "login_failed", request=request, details={"reason": exc.args[0], "method": "filemaker"})
            return render(request, "error.html", status_code=401, message="FileMakerから起動してください。")

    @router.post("/logout")
    async def logout(request: Request, user=Depends(require_user)):
        async with request.form(max_files=0, max_fields=2) as form:
            verify_csrf(request, form)
        with get_services(request).db.connect() as conn:
            conn.execute("DELETE FROM core_sessions WHERE id=?", (session_id(request),))
            record(conn, "core", "logout", request=request, uid=user.uid)
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(COOKIE, secure=request.url.scheme == "https", httponly=True, samesite="lax")
        return response

    if development:
        @router.post("/development")
        async def dev_login(request: Request):
            if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
                raise HTTPException(403, "入口から開き直してください。")
            async with request.form(max_files=0, max_fields=2) as form:
                uid = form.get("uid")
            with get_services(request).db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if isinstance(uid, str) and uid in DEV_USERS:
                    return _login(conn, request, DEV_USERS[uid], "development")
                record(conn, "core", "login_failed", request=request, details={"reason": "format", "method": "development"})
            raise HTTPException(400, "開発用の利用者を選んでください。")

        @router.get("/token-test")
        def token_form(request: Request):
            return render(request, "token_test.html", max_token=MAX_TOKEN)

        @router.post("/token-test")
        async def test_token(request: Request):
            if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
                raise HTTPException(403, "入口から開き直してください。")
            async with request.form(max_files=0, max_fields=1) as form:
                token = form.get("token")
            services = get_services(request)
            try:
                with services.db.connect() as conn:
                    _inspect(conn, services, token.strip() if isinstance(token, str) else None, consume=False)
                return render(request, "token_test.html", result="検証に成功しました。", max_token=MAX_TOKEN)
            except TokenError as exc:
                return render(request, "token_test.html", result=AUTH_REASONS[exc.args[0]], max_token=MAX_TOKEN)

    return router
