from pathlib import Path

import pymupdf
from PIL import Image

from .document_types import Page, TextRegion
from .imaging import agreement, encode_preview, normalized, ocr_lines, scaled_regions, text_and_regions
from .jobs import JobError


# ライブラリがファイルの診断情報を標準出力へ書くのを防ぐ。
pymupdf.TOOLS.mupdf_display_errors(False)
pymupdf.TOOLS.mupdf_display_warnings(False)


def native_text(page, factor):
    parts, regions, cursor = [], [], 0
    flags = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    for block in page.get_text("rawdict", flags=flags, sort=True)["blocks"]:
        for line in block.get("lines", ()):
            for span in line["spans"]:
                for char in span["chars"]:
                    text = char["c"]
                    bounds = pymupdf.Rect(char["bbox"]) * page.rotation_matrix
                    parts.append(text)
                    regions.append(TextRegion(cursor, cursor + len(text), tuple(value * factor for value in bounds)))
                    cursor += len(text)
            parts.append("\n")
            cursor += 1
    return "".join(parts), tuple(regions)


def _overlap(box, area):
    rect = pymupdf.Rect(box)
    shared = (rect & area).get_area()
    return shared / rect.get_area() if rect.get_area() else 0


def render_page(page, dpi):
    factor = min(dpi / 72, 3700 / max(page.rect.width, page.rect.height))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(factor, factor), colorspace=pymupdf.csRGB, annots=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples), factor


def read_pdf_page(page, number, environment, mode, *, raster=None, prefer_native=False):
    label = f"ページ {number}"
    dpi = environment.settings.ocr_dpi if environment else 160
    image, factor = raster or render_page(page, dpi)
    preview, scale = encode_preview(image)
    text, regions = native_text(page, factor)
    native_exists = bool(normalized(text))
    if (mode == "auto" and prefer_native and native_exists and "\ufffd" not in text and not page.get_image_info()
            and all(trace["type"] == 0 for trace in page.get_texttrace())):
        return Page(number, text, "text", label, scaled_regions(regions, scale), {"reason": "表示される文字層があり、埋め込み画像なし"}, preview)
    if mode == "text" or (mode == "auto" and (not environment or not environment.hardware.primary)):
        method = "text" if native_exists else "unread"
        reason = "利用者がテキスト層を指定" if mode == "text" else "主OCRなし。テキスト層を使用"
        return Page(number, text, method, label, scaled_regions(regions, scale), {"reason": reason}, preview)
    if not environment:
        raise JobError("OCRを利用できません。動作環境を確認してください。")

    lines, engine = ocr_lines(image, environment.recognize, orient=True)
    recognized, read_regions = text_and_regions(lines)
    rate = agreement(text, recognized)
    evidence = {"agreement": round(rate, 3) if native_exists else None, "engine": engine}
    damaged = "\ufffd" in text or len(normalized(text)) < len(text.strip()) * 0.25
    agrees = rate >= environment.settings.pdf_agreement
    visual_blank = not normalized(recognized)
    if mode == "ocr" or not native_exists or damaged or (not agrees and not visual_blank):
        evidence["reason"] = ("利用者がOCRを指定" if mode == "ocr" else "文字層なし" if not native_exists else "見た目と文字層が一致しないか文字層が破損")
        method = "ocr" if recognized.strip() else ("unread" if not native_exists else "broken")
        return Page(number, recognized, method, label, scaled_regions(read_regions, scale), evidence, preview)

    # 画像内にのみ見つかった語を加える。本文に透明な文字層がある領域は重複させない。
    areas = [(pymupdf.Rect(item["bbox"]) * page.rotation_matrix) * factor for item in page.get_image_info()]
    areas = [area for area in areas if 0.006 <= area.get_area() / (image.width * image.height) < 0.95]
    evidence["image_regions"] = len(areas)
    if areas and not visual_blank:
        native_boxes = [pymupdf.Rect(item.bounds) for item in regions if text[item.start:item.end].strip()]
        extra = [[item for item in line if any(_overlap(item.bounds, area) >= 0.60 for area in areas)
                  and not any(_overlap(item.bounds, box) >= 0.22 for box in native_boxes
                              if abs(box.y0 - item.bounds[1]) < 50)] for line in lines]
        extra_text, extra_regions = text_and_regions(extra)
        if normalized(extra_text):
            offset = len(text)
            regions += tuple(TextRegion(item.start + offset, item.end + offset, item.bounds, item.confidence)
                             for item in extra_regions)
            return Page(number, text + extra_text, "mixed", label, scaled_regions(regions, scale), evidence, preview)
    if visual_blank:
        evidence["reason"] = "OCRに文字候補がなく、文字層を使用"
    return Page(number, text, "text", label, scaled_regions(regions, scale), evidence, preview)


def pdf_pages(path: Path, environment, overrides, cached, progress):
    with path.open("rb") as file:
        if b"%PDF-" not in file.read(1024):
            raise JobError("PDF として読み取れません。ファイル形式を確認してください。")
    try:
        with pymupdf.open(path, filetype="pdf") as document:
            if document.needs_pass:
                raise JobError("パスワード付き PDF は読み取れません。解除したファイルを登録してください。")
            if not document.is_pdf:
                raise JobError("PDF として読み取れません。ファイル形式を確認してください。")
            total = len(document)
            for number in range(1, total + 1):
                progress(number - 1, total)
                if number in cached:
                    yield cached[number]
                    continue
                try:
                    yield read_pdf_page(document[number - 1], number, environment, overrides.get(number, "auto"))
                except JobError:
                    raise
                except (ValueError, RuntimeError, OSError):
                    yield Page(number, "", "broken", f"ページ {number}", evidence={"reason": "ページを描画または読み取りできませんでした"})
            progress(total, total)
    except (ValueError, RuntimeError, OSError):
        raise JobError("PDF を読み取れません。ファイルが開けることを確認して登録し直してください。") from None
