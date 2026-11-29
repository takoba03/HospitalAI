import csv
from datetime import date, timedelta
from io import StringIO
import json
import shutil
import time
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from starlette.datastructures import UploadFile

from .audit import ACTION_NAMES, AUTH_REASONS, local_datetime, record, timestamp
from .filemaker import valid_text
from .jobs import STATES
from .modules import allowed, policy_for
from .storage import StorageClass
from .web import current_user, get_services, render, require_admin, verify_csrf


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
MODES = {"all": "全職員", "departments": "指定部署", "disabled": "停止中"}
SECTIONS = {
    "users": "利用者一覧", "departments": "部署マスタ", "access": "機能の利用許可", "environment": "動作環境・モデル設定",
    "jobs": "処理待ちの状況", "storage": "保管の状況", "audit": "監査ログ", "notices": "お知らせ",
}


def redirect(page):
    return RedirectResponse(f"/admin/{page}", status_code=303)


def page(request, key, **context):
    return render(request, f"admin/{key}.html", section=key, sections=SECTIONS, title=SECTIONS.get(key, "管理"), **context)


@router.get("")
def index(request: Request):
    services = get_services(request)
    with services.db.connect() as conn:
        links = [(module.name, f"/admin/{key}/{path}", label) for key, module in services.modules.items()
                 if allowed(conn, services.settings, current_user(request), key) for label, path in module.admin_items]
    return page(request, "index", module_links=links)


@router.get("/users")
def users(request: Request):
    with get_services(request).db.connect() as conn:
        rows = [dict(row, departments=json.loads(row["depts"])) for row in conn.execute(
            "SELECT * FROM core_users ORDER BY last_login DESC,uid LIMIT 1000")]
    return page(request, "users", rows=rows)


@router.get("/departments")
def departments(request: Request):
    with get_services(request).db.connect() as conn:
        rows = conn.execute("SELECT * FROM core_departments ORDER BY code").fetchall()
    return page(request, "departments", rows=rows)


def parse_departments(raw):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp932")
    columns = csv.DictReader(StringIO(text, newline=""), strict=True)
    if columns.fieldnames not in (["code", "name"], ["code", "name", "active"]):
        raise ValueError()
    rows, codes = [], set()
    for row in columns:
        code, name, active = row["code"], row["name"], row.get("active", "1")
        if (None in row or not valid_text(code, 64) or not valid_text(name, 160) or active not in ("0", "1")
                or code in codes or len(rows) >= 2000):
            raise ValueError()
        rows.append((code, name, int(active)))
        codes.add(code)
    if not rows:
        raise ValueError()
    return rows


@router.post("/departments")
async def import_departments(request: Request):
    async with request.form(max_files=1, max_fields=1) as form:
        verify_csrf(request, form)
        data = form.get("file")
        if not isinstance(data, UploadFile):
            raise HTTPException(400, "CSVファイルを選んでください。")
        raw = await data.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise HTTPException(413, "CSVを1MB以下に分けて登録してください。")
    try:
        rows = parse_departments(raw)
    except (ValueError, csv.Error):
        raise HTTPException(400, "CSVの見出し、部署コードの重複、有効欄の値を確認してください。") from None
    with get_services(request).db.connect() as conn:
        conn.executemany("""
            INSERT INTO core_departments VALUES(?,?,?) ON CONFLICT(code) DO UPDATE SET name=excluded.name,active=excluded.active
        """, rows)
        record(conn, "core", "departments_imported", request=request, uid=current_user(request).uid,
               details={"count": len(rows), "codes": [row[0] for row in rows]})
    return redirect("departments")


@router.get("/access")
def access(request: Request):
    services = get_services(request)
    with services.db.connect() as conn:
        rows = [(module, *policy_for(conn, services.settings, key)) for key, module in services.modules.items()]
        departments = conn.execute("SELECT * FROM core_departments ORDER BY code").fetchall()
    return page(request, "access", rows=rows, departments=departments, modes=MODES)


@router.post("/access/{key}")
async def update_access(request: Request, key: str):
    services = get_services(request)
    if key not in services.modules:
        raise HTTPException(404, "機能が見つかりません。")
    async with request.form(max_files=0, max_fields=202) as form:
        verify_csrf(request, form)
        mode, targets = form.get("mode"), form.getlist("department")
    if not isinstance(mode, str) or mode not in MODES or len(targets) > 200 or any(not valid_text(item, 64) for item in targets):
        raise HTTPException(400, "利用許可の設定を確認してください。")
    targets = sorted(set(targets)) if mode == "departments" else []
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        active = {row["code"] for row in conn.execute("SELECT code FROM core_departments WHERE active=1")}
        if mode == "departments" and (not targets or not set(targets) <= active):
            raise HTTPException(400, "有効な部署を1つ以上指定してください。未登録の部署は先に部署マスタに登録します。")
        old_mode, old_targets = policy_for(conn, services.settings, key)
        if (old_mode, set(old_targets)) != (mode, set(targets)):
            conn.execute("INSERT OR REPLACE INTO core_module_access VALUES(?,?,?)", (key, mode, json.dumps(targets)))
            record(conn, "core", "module_access_changed", request=request, uid=current_user(request).uid, target=key,
                   details={"before": old_mode, "before_departments": old_targets, "after": mode, "departments": targets})
    services.queue.wake.set()
    return redirect("access")


def audit_rows(request, limit):
    filters, where, args = {}, [], []
    for field in ("uid", "module", "action"):
        value = request.query_params.get(field, "").strip()
        if value and not valid_text(value, 160):
            raise HTTPException(400, "監査ログの検索条件を確認してください。")
        filters[field] = value
        if value:
            where.append(f"{field}=?")
            args.append(value)
    try:
        for field, operator in (("since", ">="), ("until", "<")):
            value = request.query_params.get(field, "")
            filters[field] = value
            if value:
                day = date.fromisoformat(value) + timedelta(days=field == "until")
                where.append(f"happened{operator}?")
                args.append(local_datetime(day.isoformat()))
        if filters["since"] and filters["until"] and filters["since"] > filters["until"]:
            raise ValueError()
    except (ValueError, OverflowError):
        raise HTTPException(400, "監査ログの開始日と終了日を確認してください。") from None
    condition = " WHERE " + " AND ".join(where) if where else ""
    with get_services(request).db.connect() as conn:
        rows = conn.execute(f"SELECT * FROM core_audit_logs{condition} ORDER BY happened DESC,id DESC LIMIT ?", (*args, limit)).fetchall()
    return filters, rows


@router.get("/audit")
def audit_log(request: Request):
    filters, rows = audit_rows(request, 301)
    return page(request, "audit", filters=filters, rows=rows[:300], truncated=len(rows) > 300, actions=ACTION_NAMES,
                reasons=AUTH_REASONS, registered=get_services(request).modules.values(),
                details={row["id"]: json.loads(row["details"]) for row in rows})


def spreadsheet_text(value):
    value = str(value or "")
    if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + value
    return value


@router.get("/audit.csv")
def export_audit(request: Request):
    _, rows = audit_rows(request, 10001)
    if len(rows) > 10000:
        raise HTTPException(400, "CSVは1万件まで出力できます。期間などを絞ってください。")
    out = StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(("日時（JST）", "利用者ID", "機能", "操作", "対象", "詳細（JSON）", "接続元IP"))
    for row in rows:
        writer.writerow(spreadsheet_text(item) for item in (timestamp(row["happened"]), row["uid"], row["module"],
                         ACTION_NAMES.get(row["action"], row["action"]), row["target"], row["details"], row["ip"]))
    return Response(out.getvalue().encode("utf-8-sig"), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="hospital-ai-audit.csv"'})


@router.get("/notices")
def notices(request: Request):
    with get_services(request).db.connect() as conn:
        rows = conn.execute("SELECT * FROM core_notices ORDER BY begins DESC LIMIT 100").fetchall()
    return page(request, "notices", rows=rows, now=time.time())


@router.post("/notices")
async def create_notice(request: Request):
    async with request.form(max_files=0, max_fields=4) as form:
        verify_csrf(request, form)
        body, start, end = (form.get(field, "") for field in ("body", "begins", "ends"))
    if not isinstance(body, str) or not 1 <= len(body.strip()) <= 1000:
        raise HTTPException(400, "お知らせを1〜1,000文字で入力してください。")
    try:
        begins = local_datetime(start) if start else time.time()
        ends = local_datetime(end) if end else None
        if ends is not None and ends <= begins:
            raise ValueError()
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(400, "表示の開始日時と終了日時を確認してください。") from None
    key = uuid4().hex
    with get_services(request).db.connect() as conn:
        conn.execute("INSERT INTO core_notices VALUES(?,?,?,?)", (key, body.strip(), begins, ends))
        record(conn, "core", "notice_created", request=request, uid=current_user(request).uid, target=key)
    return redirect("notices")


@router.post("/notices/{key}/close")
async def close_notice(request: Request, key: UUID):
    async with request.form(max_files=0, max_fields=1) as form:
        verify_csrf(request, form)
    with get_services(request).db.connect() as conn:
        now = time.time()
        changed = conn.execute("UPDATE core_notices SET ends=? WHERE id=? AND (ends IS NULL OR ends>?)", (now, key.hex, now))
        if not changed.rowcount:
            raise HTTPException(404, "終了できるお知らせが見つかりません。")
        record(conn, "core", "notice_closed", request=request, uid=current_user(request).uid, target=key.hex)
    return redirect("notices")


@router.get("/jobs")
def jobs(request: Request):
    services = get_services(request)
    with services.db.connect() as conn:
        rows = [dict(row, elapsed=round(max(0, (row["finished"] or time.time()) - row["created"]))) for row in conn.execute(
            "SELECT uid,module,kind,status,created,finished FROM core_jobs ORDER BY created DESC LIMIT 200")]
    labels = {key: handler.label for key, handler in services.queue.handlers.items()}
    return page(request, "jobs", rows=rows, states=STATES, registry=services.modules, labels=labels)


@router.get("/storage")
def storage(request: Request):
    services = get_services(request)
    rows = []
    for category in (StorageClass.LONG_TERM, StorageClass.TEMPORARY):
        paths = services.storage.root / category
        sizes = []
        for path in paths.rglob("*"):
            try:
                if path.is_file() and not path.is_symlink():
                    sizes.append(path.stat().st_size)
            except OSError:
                continue
        rows.append(("長期" if category == StorageClass.LONG_TERM else "一時", len(sizes), sum(sizes)))
    return page(request, "storage", rows=rows, disk=shutil.disk_usage(services.storage.root).free)
