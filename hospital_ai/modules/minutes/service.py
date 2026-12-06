from contextlib import contextmanager
import json
import math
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
            paused = bool(read_optional(item, "pause"))
            if paused:
                save_json(item, "pause", False)
            if done < len(chunks):
                # 中断を頼まれていたら次の区間を処理待ちに入れない。「再開」で続きから処理する。
                if not paused:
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


def piece_size(settings, ratio=0.45):
    # 日本語は1文字あたり約1トークンとみなし、指示文と出力の分を残す。
    return max(1200, int(settings.context_length * ratio))


# 出力の種類。スキル audio-transcription・meeting-minutes・action-item-extraction に対応する。
OUTPUTS = {
    "cleaned": {"label": "整文した文字起こし", "skill": "audio-transcription",
                "description": "発言を省略せず、順序を保ったまま読みやすい常体の文章に整え、話題ごとに見出しを付けます。"},
    "minutes": {"label": "議事録", "skill": "meeting-minutes",
                "description": "開催概要・要点・議題ごとの議事内容・決定事項・継続審議・アクションアイテムの形に整理します。"},
    "actions": {"label": "アクションアイテム", "skill": "action-item-extraction",
                "description": "誰が・何を・いつまでに行うかを、確定と候補・要確認に分けて一覧表にします。"},
}


def prompt(name, guidance=""):
    text = (PROMPTS / f"{name}.txt").read_text("utf-8")
    if guidance:
        text += "\n\n作成者からの追加の指定（資料ではなく作成者の指定です）：\n" + guidance
    return text


class Writer:
    """長い文字起こしを区切ってローカルAIに渡す。進捗の表示と、作業が消された場合の中断も行う。"""

    def __init__(self, services, job, total):
        self.services, self.job, self.total, self.done = services, job, total, 0
        self.started = time.monotonic()

    def write(self, phase, instructions, material, max_tokens):
        if self.done:
            # ここまでの1回あたりの時間から残りを見積もる（ローカルAIは1回に数十秒〜数分かかる）。
            average = (time.monotonic() - self.started) / self.done
            minutes = max(1, math.ceil(average * max(self.total - self.done, 1) / 60))
            phase += f"・残り約{minutes}分"
        self.services.queue.progress(self.job["id"], self.done, self.total, phase)
        text = self.services.llm.write(instructions, material, max_tokens=max_tokens)
        self.done += 1
        with self.services.db.connect() as conn:
            check_job(conn, self.services, self.job)
        return text


# 区間メモの出力上限。議論の多い30分前後の区間では1,200トークンを超えることがある（実録音で約1,250）。
NOTE_TOKENS = 2048


def note_limit(notes_prompt, size, count):
    """メモ全体が最後のまとめの1回に収まるよう、1件あたりの文字数の目安を指示に加える。"""
    # モデルは目安を1割ほど超えやすいため、余裕を持たせる。
    limit = max(400, min(1500, int(size * 0.8 / count)))
    return notes_prompt + f"\n- メモは全体で{limit}字以内にする。決定事項・対応事項・数値を優先して残し、経緯や意見は要点だけにする。"


def condense(writer, label, notes_prompt, body, size):
    """区間ごとのメモを作り、なお長ければさらにまとめる。"""
    parts = pieces(body, size)
    if len(parts) == 1:
        return {"文字起こし": parts[0]}
    notes = [writer.write(f"{label}：区間の整理（{number}/{len(parts)}）", note_limit(notes_prompt, size, len(parts)),
                          {"区間": f"{number}/{len(parts)}", "文字起こし": part}, NOTE_TOKENS)
             for number, part in enumerate(parts, 1)]
    while sum(len(note) for note in notes) > size and len(notes) > 1:
        groups = pieces("\n\n".join(notes), size)
        merged = [writer.write(f"{label}：メモの統合", note_limit(notes_prompt, size, len(groups)),
                               {"区間": "区間メモの統合", "文字起こし": group}, NOTE_TOKENS)
                  for group in groups]
        if len(merged) >= len(notes):
            break
        notes = merged
    return {"区間ごとのメモ": notes}


def summarize(services):
    """ローカルAIで、選んだ形式（整文・議事録・アクションアイテム）を作る。"""
    def run(job):
        settings = services.settings
        item = services.storage.expiring(job["target"])
        with services.db.connect() as conn:
            check_job(conn, services, job)
        stored = load_json(item, "transcript")
        transcript = strip_times(stored["text"])
        request = read_optional(item, "minutes-request") or {}
        outputs = [name for name in OUTPUTS if name in request.get("outputs", ["minutes"])]
        guidance = request.get("guidance", "")
        partial = stored.get("partial")
        if partial:
            # 途中で確定した文字起こしでは、後半がないことを資料の範囲として明記させる。
            note = (f"この文字起こしは録音の {partial['until']} までの途中分で、それ以降の発言は含まない。"
                    "対象範囲にそのことを明記し、含まれない部分の内容を推測しない。")
            guidance = note + ("\n" + guidance if guidance else "")
        clean_size, size = piece_size(settings, 0.3), piece_size(settings)
        total = len(pieces(transcript, clean_size)) if "cleaned" in outputs else 0
        total += sum(len(pieces(transcript, size)) + 1 for name in outputs if name != "cleaned")
        writer = Writer(services, job, max(total, 1))
        save_json(item, "cleaned-draft", None)

        def store(name, text):
            if partial:
                # ローカルAIが範囲を書き落としても分かるよう、冒頭に必ず注記する。
                text = (f"> 注：録音の {partial['until']} までの文字起こし（{partial['total']}区間のうち"
                        f"{partial['done']}区間）から作成しました。それ以降の発言は含みません。\n\n" + text)
            with services.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                work = check_job(conn, services, job)
                save_json(item, name, {"text": text, "edited": False, "created": time.time()})
                conn.execute("UPDATE minutes_works SET updated=? WHERE id=?", (time.time(), work["id"]))

        if "cleaned" in outputs:
            parts = pieces(transcript, clean_size)
            instructions = prompt("cleaned", guidance)
            # 整文は省略しない処理なので、区間ごとに整えた結果をそのままつなぐ。
            done = []
            for number, part in enumerate(parts, 1):
                done.append(writer.write(f"文字起こしの整文（{number}/{len(parts)}）", instructions,
                                         {"区間": f"{number}/{len(parts)}", "文字起こし": part},
                                         int(settings.context_length * 0.45)))
                # 全体に時間がかかるため、整えた区間から画面で読めるようにする。
                save_json(item, "cleaned-draft", {"text": "\n\n".join(done), "done": number, "total": len(parts)})
            store("cleaned", "\n\n".join(done))
            save_json(item, "cleaned-draft", None)
        # 整文済みのものがあれば、議事録とアクションアイテムはそれを元にする（スキルの推奨どおり）。
        cleaned = read_optional(item, "cleaned")
        source = cleaned["text"] if cleaned else transcript
        if "minutes" in outputs:
            material = condense(writer, "議事録", prompt("minutes_notes"), source, size)
            store("minutes", writer.write("議事録の作成", prompt("minutes", guidance), material, 3072))
        if "actions" in outputs:
            material = condense(writer, "アクションアイテム", prompt("actions_notes"), source, size)
            store("actions", writer.write("アクションアイテムの一覧化", prompt("actions", guidance), material, 2400))
        with services.db.connect() as conn:
            work = check_job(conn, services, job)
            record(conn, "minutes", "minutes_summarized", uid=job["uid"], target=work["id"],
                   details={"outputs": outputs, "steps": writer.done})
    return JobHandler("summarize", "文字起こしの整理（ローカルAI）", run)


def work_key(value):
    return UUID(value).hex
