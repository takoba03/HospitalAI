from pathlib import Path
import re
import unicodedata

from PIL import Image, ImageSequence, UnidentifiedImageError

from .document_types import Page
from .imaging import read_image
from .jobs import JobError
from .office import PARTS, office_pages
from .pdf import pdf_pages


IMAGE_KINDS = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "tif": "TIFF", "tiff": "TIFF", "bmp": "BMP", "heic": "HEIF"}
TEXT_KINDS = {"txt", "md", "csv", "paste"}
DOCUMENT_KINDS = set(IMAGE_KINDS) | TEXT_KINDS | set(PARTS) | {"pdf"}


def _text(path):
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
    return [Page(i, part, "text", f"段落 {i}") for i, part in enumerate(paragraphs, 1) if part.strip()]


def _images(path, kind, environment, overrides, cached, progress):
    if not environment:
        raise JobError("画像用のOCRを設定してください。動作環境を確認してください。")
    if kind == "heic":
        from pillow_heif import register_heif_opener
        register_heif_opener()
    try:
        with Image.open(path) as file:
            if file.format != IMAGE_KINDS[kind]:
                raise JobError("選んだ画像形式とファイルの中身が一致しません。")
            if file.width * file.height > 55_000_000:
                raise JobError("画像が大きすぎます。解像度を下げて登録してください。")
            total = getattr(file, "n_frames", 1)
            for number, frame in enumerate(ImageSequence.Iterator(file), 1):
                progress(number - 1, total)
                if frame.width * frame.height > 55_000_000:
                    raise JobError("画像が大きすぎます。解像度を下げて登録してください。")
                yield cached[number] if number in cached else read_image(frame.copy(), number, environment, overrides.get(number, "auto"))
            progress(total, total)
    except JobError:
        raise
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError, ValueError):
        raise JobError("画像を読み取れません。ファイル形式と大きさを確認してください。") from None


def read_document(path: Path, kind: str, *, environment=None, overrides=None, cached=None, progress=None) -> list[Page]:
    overrides, cached = overrides or {}, cached or {}
    progress = progress or (lambda done, total: None)
    if kind == "pdf":
        pages = list(pdf_pages(path, environment, overrides, cached, progress))
        if environment is None and not any(page.text.strip() for page in pages):
            raise JobError("PDF に読み取れる文字がありません。文字を選択できる PDF を登録してください。")
    elif kind in IMAGE_KINDS:
        pages = list(_images(path, kind, environment, overrides, cached, progress))
    elif kind in PARTS:
        pages = list(office_pages(path, kind, environment))
        progress(len(pages), len(pages))
    elif kind in TEXT_KINDS:
        pages = _text(path)
        progress(len(pages), len(pages))
    else:
        raise JobError("対応するファイル形式を選んでください。")
    if not pages:
        raise JobError("読み取れる箇所がありません。文書に文字があるか確認してください。")
    return pages
