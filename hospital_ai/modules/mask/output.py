from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from io import BytesIO
import math
import unicodedata

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageSequence, TiffImagePlugin, UnidentifiedImageError
import pymupdf

from ...core.document_types import Page
from ...core.documents import IMAGE_KINDS
from ...core.imaging import encode_preview, prepare_image, read_image
from ...core.jobs import JobError
from ...core.pdf import read_pdf_page, render_page
from ...core.web import ROOT
from .word import make_word, read_word, word_image


FORMATS = {
    "pdf": "application/pdf", "txt": "text/plain", "md": "text/markdown", "csv": "text/csv",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    **{suffix: f"image/{kind.lower()}" for suffix, kind in IMAGE_KINDS.items()},
}
FORMATS.update(jpg="image/jpeg", jpeg="image/jpeg", tif="image/tiff", tiff="image/tiff", heic="image/heic")
FONT = ROOT / "assets" / "fonts" / "NotoSansCJKjp-Regular.otf"


@dataclass
class SourcePage:
    number: int
    label: str
    text: str = ""
    image: Image.Image | None = None
    pdf: object = None
    scale: float = 1
    omitted: bool = False


def decode_text(raw):
    if b"\0" in raw:
        raise JobError("テキスト形式を確認してください。")
    for encoding in ("utf-8-sig", "cp932"):
        try:
            value = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if value.strip() and all(char.isprintable() or char in "\r\n\t\f" or unicodedata.category(char) == "Zs" for char in value):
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


def page_limit(total, remaining):
    if total > remaining:
        raise JobError("作業のページ数が上限を超えています。")


def source_pages(raw, kind, dpi, remaining):
    if kind == "pdf":
        with open_pdf(raw) as doc:
            page_limit(len(doc), remaining)
            for number, page in enumerate(doc, 1):
                image, scale = render_page(page, dpi)
                yield SourcePage(number, f"ページ {number}", image=image, pdf=page, scale=scale)
    elif kind in IMAGE_KINDS:
        if kind == "heic":
            from pillow_heif import register_heif_opener
            register_heif_opener()
        try:
            with Image.open(BytesIO(raw)) as file:
                if file.format != IMAGE_KINDS[kind]:
                    raise JobError("拡張子と画像の形式が一致しません。")
                page_limit(getattr(file, "n_frames", 1), remaining)
                for number, frame in enumerate(ImageSequence.Iterator(file), 1):
                    if frame.width * frame.height > 55_000_000:
                        raise JobError("画像が大きすぎます。解像度を下げて登録してください。")
                    yield SourcePage(number, f"画像 {number}", image=prepare_image(frame))
        except (OSError, UnidentifiedImageError, Image.DecompressionBombError, ValueError):
            raise JobError("画像を読み取れません。ファイル形式と大きさを確認してください。") from None
    elif kind == "docx":
        count = 0
        for count, part in enumerate(read_word(raw, remaining), 1):
            page_limit(count, remaining)
            if part.name == "text":
                yield SourcePage(count, part.label, "\n".join(part.blocks))
            else:
                image = word_image(part.blocks[0]) if part.name == "image" else None
                yield SourcePage(count, part.label, image=prepare_image(image) if image else None, omitted=image is None)
        if not count:
            raise JobError("Word文書に読み取れる箇所がありません。")
    else:
        page_limit(1, remaining)
        yield SourcePage(1, "本文", decode_text(raw))


def read_page(source, environment, mode, previous=None):
    number, label, image = source.number, source.label, source.image
    if image is None:
        evidence = {"reason": "読み取れない埋め込み画像は出力から除外"} if source.omitted else {}
        page = Page(number, source.text, "unread" if source.omitted else "text", label, evidence=evidence)
    else:
        try:
            if source.pdf is not None:
                page = read_pdf_page(source.pdf, number, environment, mode, raster=(image, source.scale), prefer_native=True)
            else:
                page = read_image(image, number, environment, mode, label=label, prepared=True)
        except JobError as exc:
            preview, _ = encode_preview(image)
            page = Page(number, "", "broken", label, evidence={"reason": str(exc)}, preview=preview)
    faces, provider = [], None
    if image is not None:
        if previous is not None:
            faces, provider = previous["faces"], previous["face_device"]
        elif source.pdf is None or source.pdf.get_image_info():
            faces, provider = environment.faces(image)
    width, height = 1, 1
    if page.preview:
        with Image.open(BytesIO(page.preview)) as thumbnail:
            width, height = thumbnail.size
    regions = [
        {"start": region.start, "end": region.end, "confidence": region.confidence,
         "box": [max(0, min(1, v / dim)) for v, dim in zip(region.bounds, (width, height, width, height))]}
        for region in page.regions
        if region.bounds[0] < region.bounds[2] and region.bounds[1] < region.bounds[3]
    ]
    return {
        "number": number, "label": page.label, "method": page.method, "evidence": page.evidence,
        "mode": mode, "text": page.text, "regions": regions, "image": image is not None,
        "faces": faces, "face_device": provider, "face_checked": image is not None and (source.pdf is None or bool(source.pdf.get_image_info())),
    }, page.preview


def draw_masks(image, candidates):
    draw = ImageDraw.Draw(image)
    labels = []
    width, height = image.size
    for candidate in candidates:
        if not candidate["enabled"]:
            continue
        method = candidate["method"]
        for number, (x0, y0, x1, y1) in enumerate(candidate["boxes"]):
            pad = 0 if candidate["category"] in {"手動範囲", "顔"} else 3
            box = (max(0, math.floor(x0 * width) - pad), max(0, math.floor(y0 * height) - pad),
                   min(width, math.ceil(x1 * width) + pad), min(height, math.ceil(y1 * height) + pad))
            left, top, right, bottom = box
            if right <= left or bottom <= top:
                continue
            if method == "blur":
                image.paste(image.crop(box).filter(ImageFilter.GaussianBlur(max(right - left, bottom - top) / 5)), (left, top))
            else:
                draw.rectangle((left, top, right - 1, bottom - 1), fill="black" if method == "black" else "white")
                if not number and method == "label":
                    labels.append((box, candidate["label"]))
    for (left, top, right, bottom), label in labels:
        for size in range(min(bottom - top, 144), 0, -1):
            font = ImageFont.truetype(str(FONT), size)
            x0, y0, x1, y1 = font.getbbox(label)
            if x1 - x0 <= right - left - 2 and y1 - y0 <= bottom - top - 2:
                draw.text((left + 1 - x0, top + (bottom - top - y1 + y0) // 2 - y0), label, font=font, fill="black")
                break
    return image


def replace_text(text, candidates):
    pieces, offset = [], 0
    for candidate in candidates:
        if not candidate["enabled"] or candidate["start"] is None:
            continue
        start, end = candidate["start"], candidate["end"]
        pieces.append(text[offset:start])
        pieces.append(candidate["label"] if candidate["method"] == "label" else "*" * (end - start))
        offset = end
    pieces.append(text[offset:])
    return "".join(pieces)


def image_output(images, kind):
    output = BytesIO()
    format_name = IMAGE_KINDS[kind]
    # New pixel buffers carry none of the source image info, EXIF, ICC or comments.
    clean = [Image.frombytes("RGB", image.size, image.tobytes()) for image in images]
    options = {"quality": 94} if format_name in {"JPEG", "HEIF"} else {}
    if len(clean) > 1:
        options.update(save_all=True, append_images=clean[1:])
    clean[0].save(output, format=format_name, **options)
    return output.getvalue()


def make_output(raw, kind, dpi, reviewed, remaining):
    with ExitStack() as stack:
        pdf = stack.enter_context(pymupdf.open()) if kind == "pdf" else None
        tiff_stream = BytesIO() if kind in {"tif", "tiff"} else None
        tiff = stack.enter_context(TiffImagePlugin.AppendingTiffWriter(tiff_stream)) if tiff_stream is not None else None
        images, text, word = [], "", []
        for source, (reading, candidates) in zip(source_pages(raw, kind, dpi, remaining), reviewed, strict=True):
            image = draw_masks(source.image, candidates) if source.image is not None else None
            if pdf is not None:
                raster = BytesIO()
                image.save(raster, format="PNG")
                dimensions = source.pdf.rect
                fresh = pdf.new_page(width=dimensions.width, height=dimensions.height)
                fresh.insert_image(fresh.rect, stream=raster.getvalue())
            elif tiff is not None:
                Image.frombytes("RGB", image.size, image.tobytes()).save(tiff, format="TIFF", compression="tiff_deflate")
                tiff.newFrame()
            elif kind in IMAGE_KINDS:
                images.append(image)
            elif kind == "docx" and not source.omitted:
                content = replace_text(reading["text"], candidates)
                label = source.label.removesuffix("の画像")
                raster = None
                if image is not None:
                    stream = BytesIO()
                    image.save(stream, format="PNG")
                    stream.seek(0)
                    raster = (stream, image.width)
                word.append((label, content, raster))
            else:
                text = replace_text(reading["text"], candidates)
        if pdf is not None:
            content = pdf.tobytes(garbage=4, deflate=True)
            with open_pdf(content) as check:
                if check.embfile_count() or check.get_xml_metadata() or any(
                    page.get_text().strip() or list(page.annots()) or list(page.widgets()) or page.get_links() for page in check
                ):
                    raise JobError("出力PDFの構造を確認できませんでした。")
            return content
        if tiff_stream is not None:
            return tiff_stream.getvalue()
        if kind in IMAGE_KINDS:
            return image_output(images, kind)
        if kind == "docx":
            return make_word(word)
        return text.encode("utf-8-sig")
