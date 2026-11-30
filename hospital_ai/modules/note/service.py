import json
from dataclasses import asdict
from itertools import islice
from pathlib import Path
import re
import time
from uuid import uuid4

import sqlite_vec

from ...core.documents import read_document
from ...core.document_types import Page, TextRegion
from ...core.jobs import JobError, JobHandler
from ...core.modules import allowed
from ...core.storage import StorageClass
from ...core.web import stored_user
from .access import can_access
from .evidence import highlights, parse_answer
from .search import Search, chunks_for
from .tables import compact, coordinate_tables, csv_tables, excel_tables, patient_rows


HERE = Path(__file__).parent
NO_ANSWER = "登録された資料には該当する記載が見つかりませんでした。"
CITATION = re.compile(r"\[([0-9]{1,9})\]")
PATIENT_QUESTION = re.compile(r"患者(?:数|実績)|(?:入院|外来).{0,12}(?:何人|人数|件数|実績|何件)|入院.{0,8}外来|外来.{0,8}入院")


def initialize(services):
    services.note_search = Search()
    with services.db.connect() as conn:
        conn.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))
        with services.note_search.vectors(conn):
            conn.execute("SELECT vec_version()")
        conn.execute("BEGIN IMMEDIATE")
        if not any(row["name"] == "page_number" for row in conn.execute("PRAGMA table_info(note_chunks)")):
            conn.execute("ALTER TABLE note_chunks ADD COLUMN page_number INTEGER")
        if not any(row["name"] == "visibility" for row in conn.execute("PRAGMA table_info(note_notebooks)")):
            conn.execute("ALTER TABLE note_notebooks ADD COLUMN visibility TEXT NOT NULL DEFAULT 'private'")
            conn.execute("ALTER TABLE note_notebooks ADD COLUMN department TEXT")
            conn.execute("ALTER TABLE note_notebooks ADD COLUMN updated REAL")
        if not conn.execute("SELECT 1 FROM note_migrations WHERE version=2").fetchone():
            migrate_sources(conn)
            conn.execute("INSERT INTO note_migrations VALUES(2)")


def migrate_sources(conn):
    """第1段階の出典を保持し、表示用ページを既存ファイルから作り直す。"""
    for row in conn.execute("SELECT id,citations FROM note_messages WHERE citations IS NOT NULL").fetchall():
        references = json.loads(row["citations"])
        for reference in references:
            page = re.fullmatch(r"(?:ページ|段落) ([0-9]+)", reference["location"])
            if page:
                reference["page"] = int(page[1])
            original = conn.execute("SELECT text FROM note_chunks WHERE source_id=? AND location=? AND offset_start=? LIMIT 1",
                                    (reference["source_id"], reference["location"], reference["start"])).fetchone()
            if original:
                reference["quote"] = original["text"][:reference["end"] - reference["start"]]
        conn.execute("UPDATE note_messages SET citations=? WHERE id=?", (json.dumps(references, ensure_ascii=False), row["id"]))
    sources = conn.execute("""
        SELECT s.id,n.owner FROM note_sources s JOIN note_notebooks n ON n.id=s.notebook_id
        JOIN core_jobs j ON j.id=s.job_id WHERE j.status='done'
    """).fetchall()
    for source in sources:
        job_id = uuid4().hex
        conn.execute("INSERT INTO core_jobs(id,module,kind,uid,target,priority,created) VALUES(?,?,?,?,?,?,?)",
                     (job_id, "note", "ingest", source["owner"], source["id"], 25, time.time()))
        conn.execute("UPDATE note_sources SET job_id=? WHERE id=?", (job_id, source["id"]))


def verify_job_access(conn, services, uid, notebook_id, action):
    user = stored_user(conn, services.settings, uid)
    notebook = conn.execute("SELECT * FROM note_notebooks WHERE id=?", (notebook_id,)).fetchone()
    if user is None or not allowed(conn, services.settings, user, "note") or not can_access(conn, user, notebook, action):
        raise JobError("資料の利用権限を確認できません。ノートブックの公開範囲を確認してください。")


def ingest_handler(services):
    def cached_page(row):
        return Page(row["number"], row["text"], row["method"], row["label"],
                    tuple(TextRegion(**item) for item in json.loads(row["regions"])),
                    json.loads(row["evidence"]), row["preview"])

    def ingest(job):
        with services.db.connect() as conn:
            source = conn.execute("SELECT * FROM note_sources WHERE id=? AND job_id=?", (job["target"], job["id"])).fetchone()
            if source is None:
                raise JobError("資料を開けません。ノートブックから登録し直してください。")
            verify_job_access(conn, services, job["uid"], source["notebook_id"], "contribute")
            changed = conn.execute("SELECT page_number FROM note_read_tasks WHERE job_id=?", (job["id"],)).fetchone()
            overrides = {row["number"]: row["method"] for row in conn.execute(
                "SELECT number,method FROM note_read_overrides WHERE source_id=?", (source["id"],))}
            cached = {} if changed is None else {row["number"]: cached_page(row) for row in conn.execute(
                "SELECT * FROM note_pages WHERE source_id=? AND number<>?", (source["id"], changed["page_number"]))}
        file = services.storage.path(StorageClass.LONG_TERM, source["storage_id"])
        queue = services.queue
        pages = read_document(file, source["kind"], environment=services.environment, overrides=overrides, cached=cached,
                              progress=lambda done, total: queue.progress(job["id"], done, total, "読み取り"))
        search = services.note_search
        chunks = list(islice(chunks_for(pages, source["kind"]), 6001))
        if len(chunks) > 6000:
            raise JobError("資料の文章量が多すぎます。資料を分割して登録してください。")
        indexed = []
        for start in range(0, len(chunks), 24):
            queue.progress(job["id"], start, len(chunks), "検索データの作成")
            batch = chunks[start:start + 24]
            vectors = services.llm.embed([chunk[4] for chunk in batch])
            for chunk, vector in zip(batch, vectors, strict=True):
                indexed.append((*chunk, sqlite_vec.serialize_float32(vector), " ".join(search.tokens(chunk[4]))))
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            verify_job_access(conn, services, job["uid"], source["notebook_id"], "contribute")
            # 再実行でも既存の全文索引を二重に作らない。
            conn.execute("DELETE FROM note_fts WHERE rowid IN (SELECT id FROM note_chunks WHERE source_id=?)", (source["id"],))
            conn.execute("DELETE FROM note_chunks WHERE source_id=?", (source["id"],))
            for number, location, left, right, excerpt, vector, tokens in indexed:
                cursor = conn.execute("INSERT INTO note_chunks(source_id,location,offset_start,offset_end,text,vector,page_number) "
                                      "VALUES(?,?,?,?,?,?,?)", (source["id"], location, left, right, excerpt, vector, number))
                conn.execute("INSERT INTO note_fts(rowid,tokens) VALUES(?,?)", (cursor.lastrowid, tokens))
            conn.execute("DELETE FROM note_pages WHERE source_id=?", (source["id"],))
            conn.executemany("INSERT INTO note_pages VALUES(?,?,?,?,?,?,?,?)", (
                (source["id"], page.number, page.label, page.text, page.method,
                 json.dumps([asdict(item) for item in page.regions], ensure_ascii=False),
                 json.dumps(page.evidence, ensure_ascii=False), page.preview) for page in pages))
            conn.execute("UPDATE note_sources SET page_count=?,unread_count=?,embedding_model=? WHERE id=?",
                         (len(pages), sum(page.method in {"unread", "broken"} for page in pages), services.settings.embedding_model, source["id"]))
    return JobHandler("ingest", "資料の取り込み", ingest)


def table_passage(row, original, labels, cells, period=""):
    spans = sorted({(cell.start, cell.end) for cell in cells if cell})
    start, end = spans[0][0], max(right for _, right in spans)
    evidence = [{"start": left, "quote": original[left:right]} for left, right in spans]
    heading = f"集計期間: {period}\n" if period else ""
    values = (" ".join(cell.text.split()).replace("|", "｜") if cell else "（空欄）" for cell in cells)
    excerpt = heading + " | ".join(labels) + "\n" + " | ".join(values)
    return excerpt, dict(row, offset_start=start, offset_end=end), original[start:end], evidence


def page_tables(conn, row, page):
    original = page["text"]
    if row["source_kind"] == "csv":
        return csv_tables(original)
    if row["source_kind"] == "xlsx":
        sheet = page["label"].rsplit("・A", 1)[0] + "・A"
        first = conn.execute("SELECT number,text FROM note_pages WHERE source_id=? AND instr(label,?)=1 "
                             "AND substr(label,length(?) + 1) GLOB '[0-9]*' ORDER BY number LIMIT 1",
                             (row["source_id"], sheet, sheet)).fetchone()
        if first:
            return excel_tables(original, first["text"], page["number"] != first["number"])
    return coordinate_tables(original, json.loads(page["regions"]))


def prose_passages(row, excluded):
    first, last = row["offset_start"], row["offset_end"]
    cursor = first
    for start, end in [*excluded, (last, last)]:
        stop = min(start, last)
        text = row["text"][cursor - first:stop - first] if stop > cursor else ""
        if text.strip():
            yield text, dict(row, offset_start=cursor), text, None
        cursor = max(cursor, end)
        if cursor >= last:
            break


def answer_passages(conn, results, question, terms=()):
    tables, prose, checked = [], [], {}
    patient_question = PATIENT_QUESTION.search(question)
    target = compact(question).casefold()
    for row in results:
        key = row["source_id"], row["page_number"]
        if key not in checked:
            checked[key] = []
            page = conn.execute("SELECT number,label,text,regions FROM note_pages WHERE source_id=? AND number=?",
                                key).fetchone()
            if page:
                original = page["text"]
                patient = patient_rows(original, json.loads(page["regions"]), question) if patient_question else None
                if patient is not None:
                    checked[key] = [(0, len(original))]
                    for name, admitted, visited, period in patient:
                        passage = table_passage(row, original, ("病院名", "入院", "外来"),
                                                (name, admitted, visited), period)
                        tables.append(((len(target) + 1, 0), passage))
                else:
                    for headers, records in page_tables(conn, row, page):
                        labels = tuple(" ".join(cell.text.split()).replace("|", "｜") for cell in headers)
                        heading_match = any(len(label) >= 2 and compact(label).casefold() in target for label in labels)
                        for record in records:
                            keys = [compact(cell.text).casefold() for cell in record if cell]
                            exact = max((len(value) for value in keys if len(value) >= 2 and value in target), default=0)
                            related = heading_match + sum(any(term in value for value in keys) for term in terms)
                            tables.append(((exact, related), table_passage(row, original, labels, record)))
                        if row["source_kind"] in {"xlsx", "csv"}:
                            checked[key] = [(0, len(original))]
                        else:
                            checked[key].extend((cell.start, cell.end) for record in (headers, *records)
                                                for cell in record if cell)
                    checked[key].sort()
        prose.extend(prose_passages(row, checked[key]))
    tables.sort(key=lambda item: item[0], reverse=True)
    return ([passage for rank, passage in tables if any(rank)] + prose
            + [passage for rank, passage in tables if not any(rank)])


def answer_handler(services):
    instructions = (HERE / "prompts" / "answer.txt").read_text(encoding="utf-8")

    def answer(job):
        with services.db.connect() as conn:
            message = conn.execute("SELECT * FROM note_messages WHERE id=? AND uid=?", (job["target"], job["uid"])).fetchone()
            if message is None:
                raise JobError("質問を開けません。質問を入力し直してください。")
            verify_job_access(conn, services, job["uid"], message["notebook_id"], "view")
        question = message["question"]
        vector = services.llm.embed([question])[0]
        with services.db.connect() as conn:
            verify_job_access(conn, services, job["uid"], message["notebook_id"], "view")
            results = services.note_search.retrieve(conn, message["notebook_id"], question, vector,
                                                    services.settings.embedding_model, services.settings.retrieval_count)
            terms = {compact(term) for term in services.note_search.tokens(question) if len(term) >= 2}
            sources = answer_passages(conn, results, question, terms)
        passages = []
        metadata = {}
        # 日本語を含む場合の余裕を持たせ、長い資料で文脈を押し出さない。
        budget = max(240, (services.settings.context_length - 1300) // 2 - len(question))
        for text, row, quote, evidence in sources:
            if evidence and len(text) > budget - 36:
                continue
            excerpt = text[:max(0, budget - 36)]
            if not excerpt.strip():
                break
            budget -= len(excerpt) + 36
            number = len(passages) + 1
            passages.append({"番号": number, "本文": excerpt})
            metadata[number] = {"number": number, "source": row["title"], "source_id": row["source_id"],
                                "location": row["location"], "start": row["offset_start"],
                                "end": row["offset_end"] if evidence else row["offset_start"] + len(excerpt),
                                "page": row["page_number"], "quote": quote if evidence else excerpt}
            if evidence:
                metadata[number]["highlights"] = evidence

        response = services.llm.answer(instructions, question, passages) if passages else NO_ANSWER
        response, suggestions = parse_answer(response)
        used = set()

        def validate(match):
            number = int(match[1])
            if number not in metadata:
                return "（出典不明）"
            used.add(number)
            return f"[{number}]"

        cleaned = CITATION.sub(validate, response)
        if not used or NO_ANSWER in response:
            cleaned, used = NO_ANSWER, set()
        citations = [metadata[number] for number in sorted(used)]
        for reference in citations:
            if "highlights" not in reference:
                reference["highlights"] = highlights(reference, cleaned, suggestions.get(reference["number"], ()))
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            verify_job_access(conn, services, job["uid"], message["notebook_id"], "view")
            conn.execute("UPDATE note_messages SET answer=?,citations=? WHERE id=?",
                         (cleaned, json.dumps(citations, ensure_ascii=False), message["id"]))

    return JobHandler("answer", "質問への回答", answer)
