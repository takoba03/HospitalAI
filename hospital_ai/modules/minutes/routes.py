import csv
from io import StringIO
import time
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ...core.audit import record, timestamp
from ...core.jobs import JobError
from ...core.web import current_user, get_services, render, verify_csrf
from ..mask.detect import CATEGORIES
from .audio import AUDIO_KINDS, clock, transcript_text
from .masking import EXTERNAL_PROMPT, MINUTES_CATEGORIES, SURNAME_CHOICES, mask_text, parse_lines, restore_text
from .service import OUTPUTS, STAGES, enqueue, load_json, read_optional, remove, save_json


router = APIRouter()
admin_router = APIRouter()
WORKS = """
SELECT w.*, j.status, j.kind, j.error, p.completed, p.total, p.phase
FROM minutes_works w LEFT JOIN core_jobs j ON j.id=w.job_id
LEFT JOIN core_job_progress p ON p.job_id=j.id
"""
HINT_LIMIT = 400
TEXT_LIMIT = 400_000
SOURCES = {"transcript": "文字起こし", **{name: output["label"] for name, output in OUTPUTS.items()}}
DOCUMENTS = ("transcript", *OUTPUTS)


def owned_work(conn, request, key):
    work = conn.execute(WORKS + "WHERE w.id=? AND w.owner=? AND w.expires>?",
                        (key.hex, current_user(request).uid, time.time())).fetchone()
    if work is None:
        raise HTTPException(404, "作業が見つかりません。")
    return work


def busy(work):
    return work["status"] in {"queued", "running"}


def work_view(services, work):
    item = services.storage.expiring(work["id"])
    hours = max(0, (work["expires"] - time.time()) / 3600)
    chunks = read_optional(item, "chunks") or []
    return dict(work, name=load_json(item, "name"), hours=hours, stage_name=STAGES.get(work["stage"], ""),
                busy=busy(work), options=read_optional(item, "options") or {},
                chunks=[dict(chunk, label=f"{clock(chunk['start'])}〜{clock(chunk['end'])}") for chunk in chunks],
                transcript=read_optional(item, "transcript"),
                outputs={name: read_optional(item, name) for name in OUTPUTS},
                request=read_optional(item, "minutes-request") or {}, masked=read_optional(item, "masked"), length=clock(work["duration"]),
                pausing=bool(read_optional(item, "pause")), partial=partial_transcript(item, work),
                draft=read_optional(item, "cleaned-draft"))


def partial_transcript(item, work):
    """中断中・処理中に、終わった区間までの文字起こしを確認できるようにする。"""
    if work["stage"] != "prepared" or not work["transcribed"]:
        return None
    return transcript_text([segment for number in range(work["transcribed"])
                            for segment in read_optional(item, f"segments-{number:03d}") or []])


@router.get("")
def index(request: Request):
    services = get_services(request)
    with services.db.connect() as conn:
        rows = conn.execute(WORKS + "WHERE w.owner=? AND w.expires>? ORDER BY w.updated DESC",
                            (current_user(request).uid, time.time())).fetchall()
        works = [dict(row, name=load_json(services.storage.expiring(row["id"]), "name"),
                      stage_name=STAGES.get(row["stage"], ""), length=clock(row["duration"]),
                      hours=max(0, (row["expires"] - time.time()) / 3600)) for row in rows]
    return render(request, "minutes/index.html", works=works, settings=services.settings,
                  tools=services.minutes_tools.status())


@router.post("")
async def create(request: Request):
    services = get_services(request)
    user = current_user(request)
    async with request.form(max_files=0, max_fields=2) as form:
        verify_csrf(request, form)
        name = form.get("name", "")
    if not isinstance(name, str) or len(name) > 80:
        raise HTTPException(400, "作業名は80文字以内で入力してください。")
    now, key = time.time(), uuid4().hex
    item = services.storage.expiring(key)
    try:
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT count(*) FROM minutes_works WHERE owner=? AND expires>?",
                            (user.uid, now)).fetchone()[0] >= services.settings.minutes_work_limit:
                raise HTTPException(409, "作業が上限に達しました。不要な作業を削除してください。")
            item.create()
            save_json(item, "name", name.strip() or f"会議 {timestamp(now)}")
            conn.execute("INSERT INTO core_storage_items VALUES(?,?,?,?,?)", (key, "minutes", user.uid, "expiring", now))
            conn.execute("INSERT INTO minutes_works(id,owner,created,updated,expires) VALUES(?,?,?,?,?)",
                         (key, user.uid, now, now, now + services.settings.minutes_hours * 3600))
            record(conn, "minutes", "minutes_created", request=request, uid=user.uid, target=key)
    except BaseException:
        item.erase()
        raise
    return RedirectResponse(f"/minutes/{key}", status_code=303)


@router.get("/{key}")
def view(request: Request, key: UUID):
    services = get_services(request)
    with services.db.connect() as conn:
        work = work_view(services, owned_work(conn, request, key))
    return render(request, "minutes/work.html", work=work, settings=services.settings, kinds=AUDIO_KINDS,
                  tools=services.minutes_tools.status(), categories=CATEGORIES, defaults=MINUTES_CATEGORIES,
                  surname_choices=SURNAME_CHOICES, sources=SOURCES, output_types=OUTPUTS)


@router.get("/{key}/status")
def status(request: Request, key: UUID):
    services = get_services(request)
    with services.db.connect() as conn:
        work = work_view(services, owned_work(conn, request, key))
    if not work["busy"]:
        # 処理が終わったら画面全体を読み直して、次の操作を表示する。
        anchor = "#organize" if work["kind"] == "summarize" else ""
        return Response(status_code=200, headers={"HX-Redirect": f"/minutes/{work['id']}{anchor}"})
    return render(request, "minutes/status.html", work=work)


def store_audio(request, key, upload, transcribe, hint):
    services = get_services(request)
    settings = services.settings
    item = services.storage.expiring(key.hex)
    raw = upload.file.read(settings.minutes_upload_mb * 1024**2 + 1)
    if not raw:
        raise HTTPException(400, "空のファイルは登録できません。")
    if len(raw) > settings.minutes_upload_mb * 1024**2:
        raise HTTPException(413, f"音声ファイルは{settings.minutes_upload_mb}MB以内にしてください。")
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        if work["stage"] != "empty":
            raise HTTPException(409, "この作業には音声を登録済みです。")
        item.write("input", raw)
        save_json(item, "options", {"kind": audio_kind(upload.filename), "transcribe": transcribe, "hint": hint})
        conn.execute("UPDATE minutes_works SET stage='uploaded',size=?,updated=? WHERE id=?", (len(raw), time.time(), key.hex))
        enqueue(services, conn, work, "prepare")
    services.queue.wake.set()


def audio_kind(filename):
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


@router.post("/{key}/audio")
async def upload(request: Request, key: UUID):
    services = get_services(request)
    with services.db.connect() as conn:
        owned_work(conn, request, key)
    parser = MultiPartParser(request.headers, request.stream(), max_files=1, max_fields=4, max_part_size=4096)
    # 受信中の平文を一時ファイルに書かない。全体の上限は共通ミドルウェアで確認する。
    parser.spool_max_size = services.settings.request_mb * 1024**2 + 65536
    try:
        form = await parser.parse()
    except MultiPartException:
        raise HTTPException(400, "音声ファイルを1件選んでください。") from None
    try:
        verify_csrf(request, form)
        file = form.get("file")
        if not isinstance(file, UploadFile) or not file.filename or audio_kind(file.filename) not in AUDIO_KINDS:
            raise HTTPException(400, "対応している音声・動画ファイル（" + "・".join(AUDIO_KINDS) + "）を選んでください。")
        hint = form.get("hint", "")
        if not isinstance(hint, str) or len(hint) > HINT_LIMIT:
            raise HTTPException(400, f"用語のヒントは{HINT_LIMIT}文字以内で入力してください。")
        try:
            await run_in_threadpool(store_audio, request, key, file, form.get("transcribe") == "yes",
                                    " ".join(hint.split()))
        except JobError as exc:
            raise HTTPException(409, str(exc)) from None
    finally:
        await form.close()
    return RedirectResponse(f"/minutes/{key.hex}", status_code=303)


async def simple_form(request, fields=4, part=4096):
    async with request.form(max_files=0, max_fields=fields, max_part_size=part) as form:
        verify_csrf(request, form)
        return {name: form.getlist(name) if name == "categories" else form.get(name) for name in form.keys()}


def start_job(request, key, kind, check, anchor=""):
    services = get_services(request)
    try:
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            work = owned_work(conn, request, key)
            if busy(work):
                raise HTTPException(409, "処理が終わってから操作してください。")
            check(work, services.storage.expiring(work["id"]))
            enqueue(services, conn, work, kind)
    except JobError as exc:
        raise HTTPException(409, str(exc)) from None
    services.queue.wake.set()
    return RedirectResponse(f"/minutes/{key.hex}{anchor}", status_code=303)


@router.post("/{key}/transcribe")
async def transcribe(request: Request, key: UUID):
    await simple_form(request)

    def check(work, item):
        if work["stage"] != "prepared":
            raise HTTPException(409, "変換・分割が終わってから文字起こしを始めてください。")
        save_json(item, "pause", False)
    return start_job(request, key, "transcribe", check)


@router.post("/{key}/pause")
async def pause(request: Request, key: UUID):
    """文字起こしを、いま処理している区間が終わった時点で止める。"""
    await simple_form(request)
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        if work["kind"] != "transcribe" or not busy(work):
            raise HTTPException(409, "文字起こしの処理中ではありません。")
        if work["status"] == "queued":
            # まだ始まっていない区間は、処理待ちから外してすぐに止める。
            conn.execute("UPDATE minutes_works SET job_id=NULL,updated=? WHERE id=?", (time.time(), work["id"]))
            conn.execute("DELETE FROM core_jobs WHERE id=? AND status='queued'", (work["job_id"],))
        else:
            save_json(services.storage.expiring(work["id"]), "pause", True)
    return RedirectResponse(f"/minutes/{key.hex}", status_code=303)


@router.post("/{key}/finalize")
async def finalize(request: Request, key: UUID):
    """中断中に、終わった区間までを文字起こしとして確定し、議事録の作成などへ進めるようにする。"""
    await simple_form(request)
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        if busy(work) or work["stage"] != "prepared" or not 0 < work["transcribed"] < work["chunk_count"]:
            raise HTTPException(409, "文字起こしを中断している作業だけ、途中で確定できます。")
        item = services.storage.expiring(work["id"])
        chunks = load_json(item, "chunks")
        done, total = work["transcribed"], work["chunk_count"]
        partial = {"done": done, "total": total, "until": clock(chunks[done - 1]["end"])}
        save_json(item, "transcript", {"text": partial_transcript(item, work), "edited": False, "partial": partial})
        save_json(item, "pause", False)
        conn.execute("UPDATE minutes_works SET stage='transcribed',updated=? WHERE id=?", (time.time(), work["id"]))
        record(conn, "minutes", "minutes_transcribed", uid=current_user(request).uid, target=work["id"],
               details={"duration": round(work["duration"]), "chunks": total, "partial": done})
    return RedirectResponse(f"/minutes/{key.hex}#transcript", status_code=303)


@router.post("/{key}/retry")
async def retry(request: Request, key: UUID):
    await simple_form(request)
    services = get_services(request)
    with services.db.connect() as conn:
        work = owned_work(conn, request, key)
    if work["status"] != "failed" or not work["kind"]:
        raise HTTPException(409, "やり直す処理がありません。")
    return start_job(request, key, work["kind"], lambda work, item: None)


@router.post("/{key}/minutes")
async def make_minutes(request: Request, key: UUID):
    async with request.form(max_files=0, max_fields=8, max_part_size=8192) as raw:
        verify_csrf(request, raw)
        outputs = [name for name in OUTPUTS if name in raw.getlist("outputs")]
        guidance = raw.get("guidance") or ""
    if not outputs:
        raise HTTPException(400, "作成する形式を1つ以上選んでください。")
    if not isinstance(guidance, str) or len(guidance) > 1000:
        raise HTTPException(400, "追加の指定は1000文字以内で入力してください。")

    def check(work, item):
        if work["stage"] != "transcribed":
            raise HTTPException(409, "文字起こしが終わってから整理してください。")
        save_json(item, "minutes-request", {"outputs": outputs, "guidance": guidance.strip()})
    return start_job(request, key, "summarize", check, "#organize")


def save_text(request, key, name, value):
    if not isinstance(value, str) or not value.strip() or len(value) > TEXT_LIMIT:
        raise HTTPException(400, "本文を入力してください。長すぎる場合は分けてください。")
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        if busy(work):
            raise HTTPException(409, "処理が終わってから保存してください。")
        item = services.storage.expiring(work["id"])
        current = read_optional(item, name)
        if current is None:
            raise HTTPException(409, "保存する本文がありません。")
        save_json(item, name, dict(current, text=value.replace("\r\n", "\n"), edited=True))
        conn.execute("UPDATE minutes_works SET updated=? WHERE id=?", (time.time(), work["id"]))
    return RedirectResponse(f"/minutes/{key.hex}#{name}", status_code=303)


@router.post("/{key}/transcript")
async def edit_transcript(request: Request, key: UUID):
    form = await simple_form(request, part=TEXT_LIMIT * 4)
    return save_text(request, key, "transcript", form.get("text"))


@router.post("/{key}/output/{name}/edit")
async def edit_output(request: Request, key: UUID, name: str):
    if name not in OUTPUTS:
        raise HTTPException(404, "ページが見つかりません。")
    form = await simple_form(request, part=TEXT_LIMIT * 4)
    return save_text(request, key, name, form.get("text"))


@router.post("/{key}/mask")
async def mask(request: Request, key: UUID):
    form = await simple_form(request, fields=len(CATEGORIES) + 8, part=16384)
    source = form.get("source")
    if source not in SOURCES or form.get("surnames") not in SURNAME_CHOICES:
        raise HTTPException(400, "マスキングの対象と苗字の扱いを選んでください。")
    try:
        extra, exclude = parse_lines(form.get("extra")), parse_lines(form.get("exclude"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    categories = [category for category in CATEGORIES if category in (form.get("categories") or [])]
    services = get_services(request)
    with services.db.connect() as conn:
        work = owned_work(conn, request, key)
        item = services.storage.expiring(work["id"])
        document = read_optional(item, source)
    if document is None:
        raise HTTPException(409, f"{SOURCES[source]}がまだありません。")
    masked, replacements, count = await run_in_threadpool(
        mask_text, document["text"], categories=categories, surnames=form["surnames"], extra=extra, exclude=exclude)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        save_json(item, "masked", {"text": masked, "replacements": replacements, "count": count, "source": source,
                                   "options": {"categories": categories, "surnames": form["surnames"],
                                               "extra": extra, "exclude": exclude}, "created": time.time()})
        conn.execute("UPDATE minutes_works SET updated=? WHERE id=?", (time.time(), work["id"]))
        record(conn, "minutes", "minutes_masked", request=request, uid=work["owner"], target=work["id"],
               details={"source": source, "replacements": count, "surnames": form["surnames"]})
    return RedirectResponse(f"/minutes/{key.hex}#masked", status_code=303)


def attachment(data, filename, media_type):
    return Response(data, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/{key}/download/{target}")
async def download(request: Request, key: UUID, target: str):
    form = await simple_form(request)
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        item = services.storage.expiring(work["id"])
        if target.startswith("chunk-") and target[6:].isdecimal():
            number = int(target[6:])
            if not 1 <= number <= work["chunk_count"]:
                raise HTTPException(404, "音声が見つかりません。")
            response = attachment(item.read(f"chunk-{number - 1:03d}"), f"audio-{number:02d}.mp3", "audio/mpeg")
        elif target in DOCUMENTS:
            document = read_optional(item, target)
            if document is None:
                raise HTTPException(404, "ファイルが見つかりません。")
            suffix = "txt" if target == "transcript" else "md"
            response = attachment(document["text"].encode("utf-8-sig"), f"{target}.{suffix}", "text/plain; charset=utf-8")
        elif target in {"masked", "replacements"}:
            masked = read_optional(item, "masked")
            if masked is None:
                raise HTTPException(404, "マスキングの結果がありません。")
            if form.get("confirmed") != "yes":
                raise HTTPException(400, "確認の印を付けてからダウンロードしてください。")
            if target == "masked":
                body = (EXTERNAL_PROMPT if form.get("prompt") == "yes" else "") + masked["text"]
                response = attachment(body.encode("utf-8-sig"), f"{masked['source']}_masked.txt", "text/plain; charset=utf-8")
            else:
                output = StringIO()
                writer = csv.writer(output)
                writer.writerow(["代替テキスト", "元の語", "種類", "件数"])
                for entry in masked["replacements"]:
                    writer.writerow([entry["代替テキスト"], safe_cell(entry["元の語"]), entry["種類"], entry["件数"]])
                response = attachment(output.getvalue().encode("utf-8-sig"), "replacements.csv", "text/csv; charset=utf-8")
        else:
            raise HTTPException(404, "ファイルが見つかりません。")
        conn.execute("UPDATE minutes_works SET downloaded=coalesce(downloaded, ?) WHERE id=?", (time.time(), work["id"]))
        record(conn, "minutes", "minutes_downloaded", request=request, uid=work["owner"], target=work["id"],
               details={"file": target})
    return response


def safe_cell(value):
    # Excel で開いたときに数式として解釈させない。
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


@router.post("/{key}/restore")
async def restore(request: Request, key: UUID):
    form = await simple_form(request, part=TEXT_LIMIT * 4)
    text = form.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > TEXT_LIMIT:
        raise HTTPException(400, "外部AIの回答を貼り付けてください。")
    services = get_services(request)
    with services.db.connect() as conn:
        work = work_view(services, owned_work(conn, request, key))
    if not work["masked"]:
        raise HTTPException(409, "マスキングの結果がありません。")
    restored, count = restore_text(text.replace("\r\n", "\n"), work["masked"]["replacements"])
    return render(request, "minutes/restored.html", work=work, restored=restored, count=count)


@router.post("/{key}/delete")
async def delete(request: Request, key: UUID):
    await simple_form(request)
    services = get_services(request)
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        work = owned_work(conn, request, key)
        remove(services, conn, work, "user", request)
    services.storage.cleanup(services.db)
    return RedirectResponse("/minutes", status_code=303)


@admin_router.get("/works")
def admin_works(request: Request):
    services = get_services(request)
    with services.db.connect() as conn:
        works = conn.execute(WORKS + "ORDER BY w.expires").fetchall()
    return render(request, "minutes/admin.html", title="音声作業の保管状況", works=works, stages=STAGES,
                  clock=clock, tools=services.minutes_tools.status(), settings=services.settings)
