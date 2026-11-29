from contextlib import contextmanager
from io import BytesIO
import math

from PIL import Image, ImageDraw, ImageFont
import pymupdf

from ...core.jobs import JobError
from ...core.pdf import native_text
from ...core.web import ROOT
from .detect import find_matches, substitute


FORMATS = {"pdf": "application/pdf", "txt": "text/plain", "md": "text/markdown", "csv": "text/csv"}
FONT = ROOT / "assets" / "fonts" / "NotoSansCJKjp-Regular.otf"


def decode_text(raw):
    if b"\0" in raw:
        raise JobError("テキスト形式を確認してください。")
    for encoding in ("utf-8-sig", "cp932"):
        try:
            value = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if value.strip() and all(char.isprintable() or char in "\r\n\t\f" for char in value):
            return value
    raise JobError("読み取れるテキストをUTF-8またはShift-JISで保存してください。")


@contextmanager
def open_pdf(raw):
    if b"%PDF-" not in raw[:1024]:
        raise JobError("PDFのファイル形式を確認してください。")
    try:
        with pymupdf.open(stream=raw, filetype="pdf") as doc:
            if doc.needs_pass or not doc.is_pdf or not len(doc):
                raise JobError("パスワード付き、または空のPDFは処理できません。")
            yield doc
    except (RuntimeError, ValueError, OSError):
        raise JobError("PDFを読み取れません。ファイルを確認してください。") from None


def check_native_page(page):
    text, regions = native_text(page, 1)
    if not text.strip() or "\ufffd" in text or page.get_image_info():
        raise JobError("第6段階では文字を選択できるPDFを処理できます。画像やスキャンを含むPDFは次の段階で対応します。")
    return text, regions


def known_names(raw, kind, remaining):
    if remaining < 1:
        raise JobError("作業のページ数が上限を超えています。")
    if kind != "pdf":
        return 1, {match.key for match in find_matches(decode_text(raw)) if match.category == "人名"}
    with open_pdf(raw) as doc:
        if len(doc) > remaining:
            raise JobError("作業のページ数が上限を超えています。")
        names = set()
        for page in doc:
            text, _ = check_native_page(page)
            names.update(match.key for match in find_matches(text) if match.category == "人名")
        return len(doc), names


def draw_page(page, dpi, names, replace_value):
    factor = min(dpi / 72, 3700 / max(page.rect.width, page.rect.height))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(factor, factor), colorspace=pymupdf.csRGB, annots=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    draw = ImageDraw.Draw(image)
    text, regions = native_text(page, factor)
    pending_labels = []
    for match in find_matches(text, names):
        boxes = {}
        for region in regions:
            if region.start >= match.end:
                break
            if region.end <= match.start or not text[region.start:region.end].strip():
                continue
            line = text.count("\n", match.start, region.start)
            rect = pymupdf.Rect(region.bounds)
            boxes[line] = (boxes[line] | rect) if line in boxes else rect
        if not boxes or any(rect.is_empty or not rect.is_valid for rect in boxes.values()):
            raise JobError("ページ上の置換範囲を特定できませんでした。")
        label = replace_value(match)
        for index, rect in enumerate(boxes.values()):
            pad = max(2, round(factor))
            box = (max(0, math.floor(rect.x0) - pad), max(0, math.floor(rect.y0) - pad),
                   min(pix.width - 1, math.ceil(rect.x1) + pad), min(pix.height - 1, math.ceil(rect.y1) + pad))
            if box[0] >= box[2] or box[1] >= box[3]:
                raise JobError("ページ上の置換範囲が表示領域の外にあります。")
            draw.rectangle(box, fill="white")
            if index == 0:
                pending_labels.append((box, label))
    for (left, top, right, bottom), label in pending_labels:
        size = max(1, min(bottom - top - 2, 144))
        while size > 0:
            font = ImageFont.truetype(str(FONT), size)
            x0, y0, x1, y1 = font.getbbox(label)
            if x1 - x0 <= right - left - 2 and y1 - y0 <= bottom - top - 2:
                draw.text((left + 1 - x0, top + (bottom - top - y1 + y0) // 2 - y0), label, font=font, fill="black")
                break
            size -= 1
        if size == 0:
            raise JobError("代替テキストを描画する範囲が小さすぎます。")
    return image


def make_output(raw, kind, dpi, names, replace_value):
    if kind != "pdf":
        text = decode_text(raw)
        return substitute(text, find_matches(text, names), replace_value).encode("utf-8-sig")
    with open_pdf(raw) as original, pymupdf.open() as output:
        for page in original:
            image = draw_page(page, dpi, names, replace_value)
            with BytesIO() as stream:
                image.save(stream, format="PNG")
                fresh = output.new_page(width=page.rect.width, height=page.rect.height)
                fresh.insert_image(fresh.rect, stream=stream.getvalue())
        content = output.tobytes(garbage=4, deflate=True)
    with open_pdf(content) as verify:
        if verify.embfile_count() or verify.get_xml_metadata() or any(
            page.get_text().strip() or list(page.annots()) or list(page.widgets()) or page.get_links() for page in verify
        ):
            raise JobError("出力PDFの構造を確認できませんでした。")
    return content
