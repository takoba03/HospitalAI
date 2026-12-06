from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import time
from uuid import UUID, uuid4

from ...core.audit import record
from ...core.jobs import JobError, JobHandler
from ...core.modules import allowed
from ...core.storage import StorageClass
from ...core.web import stored_user
from .audio import Chunk, Tools, plan_chunks, transcript_text


PROMPTS = Path(__file__).with_name("prompts")
SCHEMA = """
CREATE TABLE IF NOT EXISTS minutes_works (
    id TEXT PRIMARY KEY REFERENCES core_storage_items(id),
    owner TEXT NOT NULL,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    expires REAL NOT NULL,
    size INTEGER NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    transcribed INTEGER NOT NULL DEFAULT 0,
    stage TEXT NOT NULL DEFAULT 'empty',
    job_id TEXT REFERENCES core_jobs(id),
    downloaded REAL
);
CREATE INDEX IF NOT EXISTS minutes_works_owner ON minutes_works(owner, expires);
"""
# empty → uploaded → prepared → transcribed（→ 議事録・マスキングは別の保管物として追加）
STAGES = {"empty": "音声待ち", "uploaded": "変換待ち", "prepared": "変換・分割済み", "transcribed": "文字起こし済み"}
PRIORITY = 40


def initialize(services):
    if not hasattr(services, "minutes_tools"):
        services.minutes_tools = Tools(services.settings)
    with services.db.connect() as conn:
        conn.executescript(SCHEMA)
    # 前回の処理が途中で止まったときの、作業用の平文ファイルを消す。
    base = services.storage.root / StorageClass.EXPIRING
    for directory in base.glob("*/work-*"):
        shutil.rmtree(directory, ignore_errors=True)


def save_json(item, name, value):
    item.write(name, json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def load_json(item, name):
    return json.loads(item.read(name))


def read_optional(item, name):
    try:
        return load_json(item, name)
    except FileNotFoundError:
        return None


@contextmanager
def workspace(item):
    """FFmpeg・whisper.cpp に渡す平文の一時ファイルの置き場。処理が終われば必ず消す。"""
    directory = item.directory / f"work-{uuid4().hex}"
    directory.mkdir(mode=0o700)
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def remove(services, conn, work, reason, request=None):
    identifier = work["id"]
    record(conn, "minutes", "minutes_deleted", request=request, uid=work["owner"], target=identifier,
           details={"reason": reason, "duration": round(work["duration"]), "chunks": work["chunk_count"]})
    conn.execute("DELETE FROM minutes_works WHERE id=?", (identifier,))
    conn.execute("DELETE FROM core_jobs WHERE module='minutes' AND target=?", (identifier,))
    services.storage.defer_delete(conn, identifier)


def expire(services):
    with services.db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        expired = conn.execute("SELECT * FROM minutes_works WHERE expires<=?", (time.time(),)).fetchall()
        for work in expired:
            remove(services, conn, work, "expired")
    return len(expired)


def enqueue(services, conn, work, kind):
    job = services.queue.enqueue(conn, "minutes", kind, work["owner"], work["id"], priority=PRIORITY)
    conn.execute("UPDATE minutes_works SET job_id=?,updated=? WHERE id=?", (job, time.time(), work["id"]))
    return job


def check_job(conn, services, job):
    work = conn.execute("SELECT * FROM minutes_works WHERE id=? AND owner=? AND job_id=? AND expires>?",
                        (job["target"], job["uid"], job["id"], time.time())).fetchone()
    user = stored_user(conn, services.settings, job["uid"])
    if not work or not user or not allowed(conn, services.settings, user, "minutes"):
        raise JobError("作業が削除されたか、利用期限・利用許可が切れました。")
    return work


def prepare_audio(services):
    """音声をモノラル・16kHz・48kbps の MP3 に変換し、30分前後ごとに無音の位置で分割する。"""
    def run(job):
        tools = services.minutes_tools
        settings = services.settings
        item = services.storage.expiring(job["target"])
        with services.db.connect() as conn:
            check_job(conn, services, job)
            options = load_json(item, "options")
        with workspace(item) as directory:
            source = directory / f"source.{options['kind']}"
            source.write_bytes(item.read("input"))
            services.queue.progress(job["id"], 0, 1, "音声の長さを確認")
            duration = tools.duration(source)
            if duration > settings.minutes_max_hours * 3600:
                raise JobError(f"音声が長すぎます。{settings.minutes_max_hours}時間以内に分けて登録してください。")
            segment = settings.minutes_segment_minutes * 60
            silences = tools.silences(source, duration) if duration > segment * 1.1 else []
            chunks = plan_chunks(duration, segment, silences)
            size = 0
            for index, chunk in enumerate(chunks):
                services.queue.progress(job["id"], index, len(chunks), "MP3に変換・分割")
                target = directory / f"chunk-{index:03d}.mp3"
                tools.encode(source, chunk, target)
                data = target.read_bytes()
                target.unlink()
                with services.db.connect() as conn:
                    check_job(conn, services, job)
                    item.write(f"chunk-{index:03d}", data)
                size += len(data)
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            work = check_job(conn, services, job)
            save_json(item, "chunks", [{"start": chunk.start, "end": chunk.end} for chunk in chunks])
            # 変換後は元の音声を残さない（保管量と漏洩時の影響を減らす）。
            item.write("input", b"")
            conn.execute("UPDATE minutes_works SET stage='prepared',duration=?,chunk_count=?,transcribed=0,size=?,updated=? "
                         "WHERE id=?", (duration, len(chunks), size, time.time(), work["id"]))
            record(conn, "minutes", "minutes_prepared", uid=job["uid"], target=work["id"],
                   details={"duration": round(duration), "chunks": len(chunks)})
            if options.get("transcribe"):
                enqueue(services, conn, work, "transcribe")
                services.queue.wake.set()
    return JobHandler("prepare", "音声の変換・分割", run)


def transcribe_chunk(services):
    """分割した音声を1つずつ文字起こしする。1つ終わるごとに次を処理待ちに入れ、他の処理を割り込ませる。"""
    def run(job):
        tools = services.minutes_tools
        item = services.storage.expiring(job["target"])
        with services.db.connect() as conn:
            work = check_job(conn, services, job)
            options = load_json(item, "options")
        chunks = [Chunk(**entry) for entry in load_json(item, "chunks")]
        index = work["transcribed"]
        if index >= len(chunks):
            return
        services.queue.progress(job["id"], index, len(chunks), f"文字起こし（{index + 1}/{len(chunks)}）")
        with workspace(item) as directory:
            source = directory / "chunk.mp3"
            source.write_bytes(item.read(f"chunk-{index:03d}"))
            segments = tools.transcribe(source, directory, chunks[index].duration, options.get("hint", ""))
        offset = chunks[index].start
        segments = [dict(segment, start=segment["start"] + offset, end=segment["end"] + offset) for segment in segments]
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            work = check_job(conn, services, job)
            save_json(item, f"segments-{index:03d}", segments)
            done = index + 1
            conn.execute("UPDATE minutes_works SET transcribed=?,updated=? WHERE id=?", (done, time.time(), work["id"]))
            if done < len(chunks):
                enqueue(services, conn, work, "transcribe")
            else:
                text = transcript_text([segment for number in range(len(chunks))
                                        for segment in load_json(item, f"segments-{number:03d}")])
                save_json(item, "transcript", {"text": text, "edited": False})
                conn.execute("UPDATE minutes_works SET stage='transcribed' WHERE id=?", (work["id"],))
                record(conn, "minutes", "minutes_transcribed", uid=job["uid"], target=work["id"],
                       details={"duration": round(work["duration"]), "chunks": len(chunks)})
        services.queue.wake.set()
    return JobHandler("transcribe", "文字起こし（ローカル）", run)


def strip_times(text):
    return re.sub(r"^\[\d{2}:\d{2}:\d{2}\]\s*", "", text, flags=re.M)


def pieces(text, size):
    """行の途中で切らずに、モデルの文脈長に収まる長さに分ける。"""
    result, current = [], ""
    for line in text.splitlines():
        while len(line) > size:
            if current:
                result.append(current)
                current = ""
            result.append(line[:size])
            line = line[size:]
        if len(current) + len(line) + 1 > size and current:
            result.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    if current.strip():
        result.append(current)
    return result


def piece_size(settings):
    # 日本語は1文字あたり約1トークンとみなし、指示文と出力の分を残す。
    return max(1500, int(settings.context_length * 0.45))


def summarize(services):
    """ローカルAIで議事録を作る。長い文字起こしは区切ってメモにし、最後にまとめる。"""
    def run(job):
        item = services.storage.expiring(job["target"])
        with services.db.connect() as conn:
            check_job(conn, services, job)
        transcript = load_json(item, "transcript")["text"]
        request = read_optional(item, "minutes-request") or {}
        size = piece_size(services.settings)
        notes_prompt = (PROMPTS / "notes.txt").read_text("utf-8")
        final_prompt = (PROMPTS / "minutes.txt").read_text("utf-8")
        if request.get("guidance"):
            final_prompt += "\n作成者からの追加の指定（資料ではなく作成者の指定です）：\n" + request["guidance"]
        body = strip_times(transcript)
        parts = pieces(body, size)
        if len(parts) == 1:
            material = {"文字起こし": parts[0]}
        else:
            notes = []
            total = len(parts) + 1
            for number, part in enumerate(parts, 1):
                services.queue.progress(job["id"], number - 1, total, f"要点の整理（{number}/{len(parts)}）")
                notes.append(services.llm.write(notes_prompt, {"区間": f"{number}/{len(parts)}", "文字起こし": part},
                                                max_tokens=1024))
                with services.db.connect() as conn:
                    check_job(conn, services, job)
            # まとめた要点メモもなお長い場合は、さらにまとめる。
            while sum(len(note) for note in notes) > size and len(notes) > 1:
                merged = []
                for group in pieces("\n\n".join(notes), size):
                    merged.append(services.llm.write(notes_prompt, {"区間": "要点メモの統合", "文字起こし": group},
                                                     max_tokens=1024))
                if len(merged) >= len(notes):
                    break
                notes = merged
            material = {"区間ごとの要点メモ": notes}
        services.queue.progress(job["id"], 1, 1, "議事録の作成")
        minutes = services.llm.write(final_prompt, material, max_tokens=2048)
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            work = check_job(conn, services, job)
            save_json(item, "minutes", {"text": minutes, "edited": False, "created": time.time()})
            conn.execute("UPDATE minutes_works SET updated=? WHERE id=?", (time.time(), work["id"]))
            record(conn, "minutes", "minutes_summarized", uid=job["uid"], target=work["id"],
                   details={"pieces": len(parts)})
    return JobHandler("summarize", "議事録の作成（ローカルAI）", run)


def work_key(value):
    return UUID(value).hex
