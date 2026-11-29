from dataclasses import dataclass
from pathlib import Path
import re
import unicodedata

import pymupdf

from .jobs import JobError


@dataclass(frozen=True)
class Page:
    number: int
    text: str
    method: str


def read_document(path: Path, kind: str) -> list[Page]:
    if kind == "pdf":
        return _read_pdf(path)
    if kind not in {"txt", "md", "csv", "paste"}:
        raise JobError("第1段階で読み取れる形式を選んでください。")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("cp932")
        except UnicodeDecodeError:
            raise JobError("テキストを UTF-8 または Shift-JIS で保存し直してください。") from None
    if any(unicodedata.category(char) == "Cc" and char not in "\t\n\r\f" for char in text):
        raise JobError("ファイルをテキストとして読み取れません。ファイル形式を確認してください。")
    if not text.strip():
        raise JobError("読み取れる文字がありません。別の資料を登録してください。")
    paragraphs = re.split(r"\n[^\S\n]*\n+", text.replace("\r\n", "\n").replace("\r", "\n"))
    return [Page(i, part, "text") for i, part in enumerate(paragraphs, 1) if part.strip()]


def _read_pdf(path):
    try:
        with path.open("rb") as file:
            if b"%PDF-" not in file.read(1024):
                raise JobError("PDF として読み取れません。ファイル形式を確認してください。")
        with pymupdf.open(path, filetype="pdf") as document:
            if document.needs_pass:
                raise JobError("パスワード付き PDF は読み取れません。解除したファイルを登録してください。")
            if not document.is_pdf:
                raise JobError("PDF として読み取れません。ファイル形式を確認してください。")
            pages = []
            for page in document:
                text = page.get_text(sort=True)
                pages.append(Page(page.number + 1, text, "text" if text.strip() else "unread"))
    except (ValueError, RuntimeError, OSError):
        raise JobError("PDF を読み取れません。ファイルが開けることを確認して登録し直してください。") from None
    if not any(page.text.strip() for page in pages):
        raise JobError("PDF に読み取れる文字がありません。文字を選択できる PDF を登録してください。")
    return pages
