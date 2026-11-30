from collections import Counter
from contextlib import contextmanager
import re
import unicodedata

import sqlite_vec
from sudachipy import dictionary


class Search:
    def __init__(self):
        self.dictionary = dictionary.Dictionary()

    def tokens(self, text):
        tokenizer = self.dictionary.create()
        normalized = unicodedata.normalize("NFKC", text).lower()
        for token in tokenizer.tokenize(normalized):
            text = token.normalized_form().lower()
            if any(char.isalnum() for char in text):
                yield text

    @contextmanager
    def vectors(self, conn):
        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
        yield

    def retrieve(self, conn, notebook, question, vector, model, count):
        query = list(dict.fromkeys(self.tokens(question)))[:40]
        candidates = count * 4
        where = "s.notebook_id=? AND s.embedding_model=? AND j.status='done'"
        joins = "JOIN note_sources s ON s.id=c.source_id JOIN core_jobs j ON j.id=s.job_id"
        with self.vectors(conn):
            semantic = conn.execute(f"""
                SELECT c.id FROM note_chunks c {joins}
                WHERE {where} AND length(c.vector)=?
                ORDER BY vec_distance_cosine(c.vector, ?), c.id LIMIT ?
            """, (notebook, model, len(vector) * 4, sqlite_vec.serialize_float32(vector), candidates)).fetchall()
        lexical = []
        if query:
            escaped = ' OR '.join('"' + word.replace('"', '""') + '"' for word in query)
            lexical = conn.execute(f"""
                SELECT c.id FROM note_fts JOIN note_chunks c ON c.id=note_fts.rowid {joins}
                WHERE {where} AND note_fts MATCH ? ORDER BY bm25(note_fts), c.id LIMIT ?
            """, (notebook, model, escaped, candidates)).fetchall()
        # 順位だけを組み合わせ、異なる尺度の点数を直接比べない。
        scores = Counter()
        for matches in (semantic, lexical):
            for rank, row in enumerate(matches, 1):
                scores[row["id"]] += 1 / (60 + rank)
        ids = [chunk for chunk, _ in scores.most_common(count)]
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(f"SELECT c.*,s.title,s.kind AS source_kind FROM note_chunks c JOIN note_sources s ON s.id=c.source_id "
                            f"WHERE c.id IN ({marks})", ids)
        chunks = {row["id"]: dict(row) for row in rows}
        return [chunks[chunk_id] for chunk_id in ids]


def chunks_for(pages, kind):
    label = "ページ" if kind == "pdf" else "段落"
    for page in pages:
        text = page.text
        start = 0
        while start < len(text):
            end = min(start + 660, len(text))
            if end < len(text):
                boundaries = list(re.finditer(r"[。！？\n]", text[start + 500:end]))
                if boundaries:
                    end = start + 500 + boundaries[-1].end()
            excerpt = text[start:end]
            if excerpt.strip():
                yield page.number, page.label or f"{label} {page.number}", start, end, excerpt
            if end == len(text):
                break
            start = end - 80
