import asyncio
from contextlib import asynccontextmanager, suppress
import sqlite3
import time
from types import SimpleNamespace

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from filelock import FileLock
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .core.db import Database
from .core import admin, audit, auth, diagnostics
from .core.filemaker import read_keys
from .core.jobs import Queue, STATES
from .core.llm import Ollama
from .core.modules import allowed, discover, policy_for
from .core.operation_log import running_log
from .core.storage import Storage
from .core.ocr.service import discover_environment
from .core.web import DEV_USERS, ROOT, current_user, render, require_admin, require_module, require_user


def create_app(settings, *, llm=None, start_worker=True, environment=None):
    modules = discover(settings.modules)
    if settings.data_dir.resolve().is_relative_to(ROOT / "static"):
        raise ValueError("data_dir には画面の公開フォルダ以外を指定してください。")
    storage = Storage(settings.data_dir)
    db = Database(settings.data_dir / "hospital.sqlite3")
    filemaker_keys = read_keys(settings.filemaker_keys)
    environment = environment or discover_environment(settings)
    handlers = {}
    queue = Queue(db, handlers, lambda conn, key: key == "core" or policy_for(conn, settings, key)[0] != "disabled")
    services = SimpleNamespace(settings=settings, modules=modules, db=db, queue=queue,
                               storage=storage, environment=environment, llm=llm or Ollama(settings, db), filemaker_keys=filemaker_keys)
    handlers["core", "diagnostics"] = diagnostics.diagnostics_job(services)

    def cleanup_expired():
        for module in modules.values():
            if module.maintain:
                count = module.maintain(services)
                if count and queue.logger:
                    queue.logger.info("expired module=%s count=%d", module.key, count)
        storage.cleanup(db)

    async def maintenance():
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(audit.prune, db, settings.audit_days)
                await asyncio.to_thread(cleanup_expired)
            except (OSError, sqlite3.Error, ValueError):
                queue.logger.error("maintenance failed")

    @asynccontextmanager
    async def lifespan(app):
        with FileLock(settings.data_dir / "app.lock", timeout=0), running_log(settings.data_dir / "operations.log", settings.operation_days) as logger:
            db.initialize()
            audit.prune(db, settings.audit_days)
            storage.cleanup(db)
            if settings.development:
                auth.seed_departments(db)
            diagnostics.initialize(db)
            for module in modules.values():
                if module.initialize:
                    module.initialize(services)
                for factory in module.jobs:
                    handler = factory(services)
                    handlers[module.key, handler.kind] = handler
            queue.logger = logger
            cleanup_expired()
            cleanup = asyncio.create_task(maintenance())
            if start_worker:
                queue.start()
            try:
                yield
            finally:
                cleanup.cancel()
                with suppress(asyncio.CancelledError):
                    await cleanup
                if start_worker:
                    queue.stop()
                environment.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.services = services
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"], www_redirect=False)
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    for module in modules.values():
        app.include_router(module.router, prefix=module.prefix, dependencies=[Depends(require_module(module.key))])
        if module.admin_router:
            app.include_router(module.admin_router, prefix=f"/admin{module.prefix}",
                               dependencies=[Depends(require_admin), Depends(require_module(module.key))])
    app.include_router(auth.routes(settings.development))
    app.include_router(admin.router)
    app.include_router(diagnostics.router)

    @app.middleware("http")
    async def protect(request, call_next):
        try:
            response = None
            if request.method == "POST":
                origin = request.headers.get("origin")
                expected = f"{request.url.scheme}://{request.url.netloc}"
                if origin not in (None, expected) or request.headers.get("sec-fetch-site") == "cross-site":
                    response = render(request, "error.html", status_code=403, message="入口から開き直してください。")
                length = request.headers.get("content-length", "")
                if response is None and (not length.isascii() or not length.isdecimal() or len(length) > 10
                                         or int(length) > settings.request_mb * 1024**2 + 65536):
                    response = render(request, "error.html", status_code=413, message="送信する資料を小さくしてやり直してください。")
            if response is None:
                response = await call_next(request)
        except Exception:
            # 客先ファイルのパスや本文が例外メッセージに含まれても外へ出さない。
            if queue.logger:
                queue.logger.error("web request failed")
            response = render(request, "error.html", status_code=500, message="処理できませんでした。管理担当者に連絡してください。")
        response.headers.update({
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" if request.url.path == "/auth/fm" else "same-origin",
            "X-Content-Type-Options": "nosniff",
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
            notices = conn.execute("SELECT body FROM core_notices WHERE begins<=? AND (ends IS NULL OR ends>?) ORDER BY begins DESC LIMIT 20",
                                   (time.time(), time.time())).fetchall()
        return render(request, "portal.html", counts=counts, notices=notices)

    @app.get("/jobs")
    def jobs(request: Request, user=Depends(require_user)):
        with db.connect() as conn:
            rows = conn.execute("SELECT j.*,p.completed,p.total,p.phase FROM core_jobs j LEFT JOIN core_job_progress p ON p.job_id=j.id "
                                "WHERE uid=? ORDER BY created DESC LIMIT 100", (user.uid,)).fetchall()
            positions = queue.positions(conn)
            visible = [row for row in rows if (row["module"] == "core" and user.role == "admin") or
                       (row["module"] in modules and allowed(conn, settings, user, row["module"]))]
        labels = {key: handler.label for key, handler in handlers.items()}
        return render(request, "jobs.html", jobs=visible, registry=modules, labels=labels, states=STATES, positions=positions)

    return app
