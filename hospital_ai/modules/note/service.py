import json
from pathlib import Path
import re

import sqlite_vec

from ...core.documents import read_document
from ...core.jobs import JobError, JobHandler
from ...core.storage import StorageClass
from .search import Search, chunks_for


HERE = Path(__file__).parent
NO_ANSWER = "登録された資料には該当する記載が見つかりませんでした。"
CITATION = re.compile(r"\[([0-9]{1,9})\]")


def initialize(services):
    services.note_search = Search()
    with services.db.connect() as conn:
        conn.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))
        with services.note_search.vectors(conn):
            conn.execute("SELECT vec_version()")


def can_view(user, notebook):
    # 第1段階は本人用。部署共有・個別閲覧許可もこの関数に集約する。
    return notebook is not None and notebook["owner"] == user.uid


def ingest_handler(services):
    def ingest(job):
        with services.db.connect() as conn:
            source = conn.execute("SELECT s.* FROM note_sources s JOIN note_notebooks n ON n.id=s.notebook_id "
                                  "WHERE s.id=? AND n.owner=?", (job["target"], job["uid"])).fetchone()
        if source is None:
            raise JobError("資料を開けません。ノートブックから登録し直してください。")
        file = services.storage.path(StorageClass.LONG_TERM, source["storage_id"])
        pages = read_document(file, source["kind"])
        search = services.note_search
        chunks = list(chunks_for(pages, source["kind"]))
        if len(chunks) > 6000:
            raise JobError("資料の文章量が多すぎます。資料を分割して登録してください。")
        indexed = []
        for start in range(0, len(chunks), 24):
            batch = chunks[start:start + 24]
            vectors = services.llm.embed([chunk[3] for chunk in batch])
            for chunk, vector in zip(batch, vectors, strict=True):
                indexed.append((*chunk, sqlite_vec.serialize_float32(vector), " ".join(search.tokens(chunk[3]))))
        with services.db.connect() as conn:
            # 再実行でも既存の全文索引を二重に作らない。
            conn.execute("DELETE FROM note_fts WHERE rowid IN (SELECT id FROM note_chunks WHERE source_id=?)", (source["id"],))
            conn.execute("DELETE FROM note_chunks WHERE source_id=?", (source["id"],))
            for location, left, right, excerpt, vector, tokens in indexed:
                cursor = conn.execute("INSERT INTO note_chunks(source_id,location,offset_start,offset_end,text,vector) "
                                      "VALUES(?,?,?,?,?,?)", (source["id"], location, left, right, excerpt, vector))
                conn.execute("INSERT INTO note_fts(rowid,tokens) VALUES(?,?)", (cursor.lastrowid, tokens))
            conn.execute("UPDATE note_sources SET page_count=?,unread_count=?,embedding_model=? WHERE id=?",
                         (len(pages), sum(page.method == "unread" for page in pages), services.settings.embedding_model, source["id"]))
    return JobHandler("ingest", "資料の取り込み", ingest)


def answer_handler(services):
    instructions = (HERE / "prompts" / "answer.txt").read_text(encoding="utf-8")

    def answer(job):
        with services.db.connect() as conn:
            message = conn.execute("SELECT m.* FROM note_messages m JOIN note_notebooks n ON n.id=m.notebook_id "
                                   "WHERE m.id=? AND m.uid=? AND n.owner=?", (job["target"], job["uid"], job["uid"])).fetchone()
        if message is None:
            raise JobError("質問を開けません。質問を入力し直してください。")
        question = message["question"]
        vector = services.llm.embed([question])[0]
        with services.db.connect() as conn:
            results = services.note_search.retrieve(conn, message["notebook_id"], question, vector,
                                                    services.settings.embedding_model, services.settings.retrieval_count)
        passages = []
        metadata = {}
        # 日本語を含む場合の余裕を持たせ、長い資料で文脈を押し出さない。
        budget = max(240, (services.settings.context_length - 850) // 2 - len(question))
        for number, row in enumerate(results, 1):
            excerpt = row["text"][:max(0, budget - 36)]
            if not excerpt.strip():
                break
            budget -= len(excerpt) + 36
            passages.append({"番号": number, "本文": excerpt})
            metadata[number] = {"number": number, "source": row["title"], "source_id": row["source_id"],
                                "location": row["location"], "start": row["offset_start"],
                                "end": row["offset_start"] + len(excerpt)}

        response = services.llm.answer(instructions, question, passages) if passages else NO_ANSWER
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
        with services.db.connect() as conn:
            conn.execute("UPDATE note_messages SET answer=?,citations=? WHERE id=?",
                         (cleaned, json.dumps(citations, ensure_ascii=False), message["id"]))

    return JobHandler("answer", "質問への回答", answer)
