from io import BytesIO
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring
from PIL import Image, UnidentifiedImageError

from .document_types import Page
from .imaging import read_image
from .jobs import JobError


PARTS = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _word_pages(path, archive, environment):
    from docx import Document

    main = str(Document(path).part.partname).lstrip("/")
    tagged = [(main, "本文")]
    for name in archive.namelist():
        if name.startswith(("word/header", "word/footer", "word/comments", "word/footnotes", "word/endnotes")) and name.endswith(".xml"):
            prefix = name.split("/")[1]
            label = next(label for tag, label in (("header", "ヘッダー"), ("footer", "フッター"),
                                                 ("comments", "コメント"), ("footnotes", "脚注"), ("endnotes", "文末脚注")) if prefix.startswith(tag))
            if prefix.startswith("comments") and prefix != "comments.xml":
                continue
            tagged.append((name, label))

    def character_nodes(node):
        for child in node:
            if child.tag in {WORD + "p", DRAWING + "p"}:
                continue
            if child.tag in {WORD + "t", DRAWING + "t"}:
                yield child.text or ""
            elif child.tag == WORD + "delText":
                yield f"[変更前: {child.text or ''}]"
            elif child.tag in {WORD + "tab", WORD + "br"}:
                yield "\t" if child.tag.endswith("tab") else "\n"
            else:
                yield from character_nodes(child)

    number = 0
    heading = None
    for path_name, label in tagged:
        root = fromstring(archive.read(path_name))
        for paragraph in root.iter():
            if paragraph.tag not in {WORD + "p", DRAWING + "p"}:
                continue
            text = "".join(character_nodes(paragraph))
            if not text.strip():
                continue
            number += 1
            style = paragraph.find(f"{WORD}pPr/{WORD}pStyle")
            if label == "本文" and style is not None and style.get(WORD + "val", "").startswith("Heading"):
                heading = text.strip()[:160]
            location = f"{label}・段落 {number}"
            if label == "本文" and heading:
                location += f"（{heading}）"
            yield Page(number, text, "text", location)
    images = (name for name in archive.namelist() if name.startswith("word/media/") and not name.endswith("/"))
    for count, name in enumerate(images, 1):
        number += 1
        label = f"埋め込み画像 {count}"
        if environment is None or not environment.hardware.primary:
            yield Page(number, "", "unread", label, evidence={"reason": "埋め込み画像用のOCRを設定してください"})
            continue
        try:
            with Image.open(BytesIO(archive.read(name))) as image:
                yield read_image(image, number, environment, "auto", label=label)
        except (OSError, UnidentifiedImageError, Image.DecompressionBombError):
            yield Page(number, "", "unread", label, evidence={"reason": "埋め込み画像の形式を読み取れませんでした"})


def _excel_pages(path):
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    with path.open("rb") as file:
        book = load_workbook(file, read_only=True, data_only=False, keep_links=False)
        try:
            number = 0
            for sheet in book.worksheets:
                if (sheet.max_row or 0) > 100_000 or (sheet.max_column or 0) > 500:
                    raise JobError("表の範囲が大きすぎます。使用しているセルだけを別のファイルに保存してください。")
                rows, first, last, column = [], 0, 0, 0
                for index, row in enumerate(sheet.iter_rows(values_only=True), 1):
                    values = [(col, str(value)) for col, value in enumerate(row, 1) if value is not None]
                    if not values:
                        continue
                    if not rows:
                        first = index
                    last = index
                    column = max(column, values[-1][0])
                    rows.append(" | ".join(f"{get_column_letter(col)}{index}: {value}" for col, value in values))
                    if len(rows) == 25:
                        number += 1
                        yield Page(number, "\n".join(rows), "text", f"{sheet.title}・A{first}:{get_column_letter(column)}{last}")
                        rows, column = [], 0
                if rows:
                    number += 1
                    yield Page(number, "\n".join(rows), "text", f"{sheet.title}・A{first}:{get_column_letter(column)}{last}")
        finally:
            book.close()


def _powerpoint_pages(path):
    from pptx import Presentation

    def shape_text(shapes):
        for shape in shapes:
            if getattr(shape, "has_text_frame", False):
                yield shape.text
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    yield " | ".join(cell.text for cell in row.cells if not cell.is_spanned)
            if hasattr(shape, "shapes"):
                yield from shape_text(shape.shapes)

    with path.open("rb") as file:
        doc = Presentation(file)
        for number, slide in enumerate(doc.slides, 1):
            text = "\n".join(shape_text(slide.shapes))
            yield Page(number, text, "text" if text.strip() else "unread", f"スライド {number}")


def office_pages(path, kind, environment):
    try:
        with ZipFile(path) as archive:
            contents = archive.infolist()
            if len(contents) > 6000 or sum(item.file_size for item in contents) > 512 * 1024**2 or any(
                item.file_size > 48 * 1024**2 or item.flag_bits & 1 for item in contents
            ):
                raise JobError("文書が大きすぎるか暗号化されています。分割または解除して登録してください。")
            names = set(archive.namelist())
            if PARTS[kind] not in names or "[Content_Types].xml" not in names:
                raise JobError("選んだ形式のOffice文書として読み取れません。ファイル形式を確認してください。")
            if kind == "docx":
                yield from _word_pages(path, archive, environment)
            elif kind == "xlsx":
                yield from _excel_pages(path)
            else:
                yield from _powerpoint_pages(path)
    except JobError:
        raise
    except Exception:
        raise JobError("Office文書を読み取れません。パスワードや破損の有無を確認してください。") from None
