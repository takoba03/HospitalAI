from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from filelock import FileLock
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .core.db import Database
from .core import diagnostics
from .core.jobs import Queue, STATES
from .core.llm import Ollama
from .core.modules import allowed, discover
from .core.storage import Storage
from .core.ocr.service import discover_environment
from .core.web import (COOKIE, DEV_USERS, ROOT, current_user, login, render, require_module,
                       require_user, verify_csrf)


def create_app(settings, *, llm=None, start_worker=True, environment=None):
    modules = discover(settings.modules)
    if settings.data_dir.resolve().is_relative_to(ROOT / "static"):
        raise ValueError("data_dir には画面の公開フォルダ以外を指定してください。")
    storage = Storage(settings.data_dir)
    db = Database(settings.data_dir / "hospital.sqlite3")
    environment = environment or discover_environment(settings)
    handlers = {}
    queue = Queue(db, handlers)
    services = SimpleNamespace(settings=settings, modules=modules, db=db, queue=queue,
                               storage=storage, environment=environment, llm=llm or Ollama(settings))
    handlers["core", "diagnostics"] = diagnostics.diagnostics_job(services)

    @asynccontextmanager
    async def lifespan(app):
        with FileLock(settings.data_dir / "app.lock", timeout=0):
            db.initialize()
            diagnostics.initialize(db)
            for module in modules.values():
                if module.initialize:
                    module.initialize(services)
                if (settings.module_access or {}).get(module.key, {}).get("mode") != "disabled":
                    for factory in module.jobs:
                        handler = factory(services)
                        handlers[module.key, handler.kind] = handler
            if start_worker:
                queue.start()
            try:
                yield
            finally:
                if start_worker:
                    queue.stop()
                environment.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.services = services
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"], www_redirect=False)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    for module in modules.values():
        app.include_router(module.router, prefix=module.prefix, dependencies=[Depends(require_module(module.key))])
    if settings.development:
        app.include_router(diagnostics.router)

    @app.middleware("http")
    async def protect(request, call_next):
        try:
            if request.method == "POST":
                origin = request.headers.get("origin")
                expected = f"{request.url.scheme}://{request.url.netloc}"
                if origin not in (None, expected) or request.headers.get("sec-fetch-site") == "cross-site":
                    return render(request, "error.html", status_code=403, message="入口から開き直してください。")
                length = request.headers.get("content-length", "")
                if not length.isascii() or not length.isdecimal() or len(length) > 10 or int(length) > settings.upload_mb * 1024**2 + 65536:
                    return render(request, "error.html", status_code=413, message="送信する資料を小さくしてやり直してください。")
            response = await call_next(request)
        except Exception:
            # 客先ファイルのパスや本文が例外メッセージに含まれても外へ出さない。
            response = render(request, "error.html", status_code=500, message="処理できませんでした。管理担当者に連絡してください。")
        response.headers.update({
            "Cache-Control": "no-store", "Referrer-Policy": "same-origin", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        })
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return render(request, "error.html", status_code=exc.status_code, message=exc.detail)

    @app.exception_handler(404)
    async def missing(request, exc):
        return render(request, "error.html", status_code=404, message="ページが見つかりません。入口から開き直してください。")

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return render(request, "error.html", status_code=400, message="入力内容を確認してください。")

    @app.get("/")
    def portal(request: Request):
        user = current_user(request)
        if user is None:
            return render(request, "login.html", users=DEV_USERS.values())
        with db.connect() as conn:
            pending = conn.execute("SELECT module,count(*) AS total FROM core_jobs WHERE uid=? "
                                   "AND status IN ('queued','running') GROUP BY module", (user.uid,))
            counts = {row["module"]: row["total"] for row in pending}
        return render(request, "portal.html", counts=counts)

    if settings.development:
        @app.post("/auth/development")
        async def dev_login(request: Request):
            if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
                raise HTTPException(403, "入口から開き直してください。")
            async with request.form(max_files=0, max_fields=2) as form:
                uid = form.get("uid")
                if not isinstance(uid, str) or uid not in DEV_USERS:
                    raise HTTPException(400, "開発用の利用者を選んでください。")
            return login(request, uid)

    @app.post("/auth/logout")
    async def logout(request: Request, user=Depends(require_user)):
        async with request.form(max_files=0, max_fields=2) as form:
            verify_csrf(request, form)
        with db.connect() as conn:
            conn.execute("DELETE FROM core_sessions WHERE id=?", (request.cookies.get(COOKIE, ""),))
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/jobs")
    def jobs(request: Request, user=Depends(require_user)):
        with db.connect() as conn:
            rows = conn.execute("SELECT j.*,p.completed,p.total,p.phase FROM core_jobs j LEFT JOIN core_job_progress p ON p.job_id=j.id "
                                "WHERE uid=? ORDER BY created DESC LIMIT 100", (user.uid,)).fetchall()
            positions = queue.positions(conn)
        visible = [row for row in rows if (row["module"] == "core" and user.role == "admin") or
                   (row["module"] in modules and allowed(settings, user, row["module"]))]
        labels = {key: handler.label for key, handler in handlers.items()}
        return render(request, "jobs.html", jobs=visible, registry=modules, labels=labels, states=STATES, positions=positions)

    return app
