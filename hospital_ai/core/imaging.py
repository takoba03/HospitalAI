from collections import Counter
from dataclasses import replace
from io import BytesIO
import math
import re
from statistics import median
import unicodedata

from PIL import Image, ImageOps

from .document_types import Page, TextRegion
from .hardware import Region
from .jobs import JobError


def normalized(text):
    return "".join(ch for ch in unicodedata.normalize("NFKC", text).casefold() if ch.isalnum())


def agreement(expected, observed):
    a, b = normalized(expected), normalized(observed)
    if len(a) < 3:
        return float(bool(a and a in b))
    reference = Counter(zip(a, a[1:]))
    actual = Counter(zip(b, b[1:]))
    return sum((reference & actual).values()) / sum(reference.values())


def text_and_regions(lines):
    parts, regions, cursor = [], [], 0
    for line in lines:
        previous = ""
        for token in line:
            if not token.text:
                continue
            if previous and previous[-1].isascii() and previous[-1].isalnum() and token.text[0].isascii() and token.text[0].isalnum():
                # 単語単位の結果だけに空白を補う。文字単位の結果は座標間隔を見る。
                box = regions[-1].bounds
                letter_width = max(1.0, (box[2] - box[0]) / len(previous))
                if token.bounds[0] - box[2] > letter_width * 0.30:
                    parts.append(" ")
                    cursor += 1
            parts.append(token.text)
            regions.append(TextRegion(cursor, cursor + len(token.text), token.bounds, token.confidence))
            cursor += len(token.text)
            previous = token.text
        if previous:
            parts.append("\n")
            cursor += 1
    return "".join(parts), tuple(regions)


def ocr_lines(image, recognize, *, orient=False):
    import cv2
    import numpy as np

    gray = np.asarray(ImageOps.autocontrast(ImageOps.grayscale(image), cutoff=0.4))
    if gray.size == 0 or int(gray.max()) - int(gray.min()) < 12:
        return [], None
    height, width = gray.shape
    analysis = Image.fromarray(gray)
    analysis.thumbnail((850, 850))
    sample = np.asarray(analysis)
    edges = cv2.Canny(sample, 75, 175)
    lines = cv2.HoughLinesP(edges, 1, math.pi / 1800, 38, minLineLength=max(35, sample.shape[1] // 14), maxLineGap=10)
    angles = []
    for x0, y0, x1, y1 in (() if lines is None else lines.reshape(-1, 4)):
        angle = math.degrees(math.atan2(y1 - y0, x1 - x0))
        if 0.6 <= abs(angle) <= 12:
            angles.append(angle)
    rotation = median(angles) if len(angles) > 4 else 0
    if angles and median(abs(angle - rotation) for angle in angles) > 1.5:
        rotation = 0
    gray = cv2.medianBlur(gray, 3) if min(width, height) >= 650 else gray

    def read_at(angle):
        matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1)
        c, s = abs(matrix[0, 0]), abs(matrix[0, 1])
        out_width, out_height = int(round(width * c + height * s)), int(round(width * s + height * c))
        matrix[:, 2] += ((out_width - width) / 2, (out_height - height) / 2)
        raster = cv2.warpAffine(gray, matrix, (out_width, out_height), borderValue=255) if angle else gray
        found, engine = recognize(Image.fromarray(raster).convert("RGB"))
        inverse = cv2.invertAffineTransform(matrix)

        def restore(token):
            x0, y0, x1, y1 = token.bounds
            points = np.array([[x0, y0, 1], [x1, y0, 1], [x1, y1, 1], [x0, y1, 1]]) @ inverse.T
            xs, ys = np.clip(points[:, 0], 0, width), np.clip(points[:, 1], 0, height)
            return Region(token.text, (float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max())), token.confidence)

        score = sum(len(normalized(token.text)) * (token.confidence if token.confidence is not None else 0.75)
                    for line in found for token in line)
        return score, [[restore(token) for token in line] for line in found], engine

    best = read_at(rotation)
    if orient and best[0] < 10:
        for angle in (90, -90, 180):
            candidate = read_at(angle + rotation)
            if candidate[0] > max(2, best[0] * 1.15):
                best = candidate
    return best[1], best[2]


def encode_preview(image):
    width, height = image.size
    thumbnail = image.copy()
    thumbnail.thumbnail((1350, 1600), Image.Resampling.LANCZOS)
    sx, sy = thumbnail.width / width, thumbnail.height / height
    output = BytesIO()
    thumbnail.convert("RGB").save(output, format="JPEG", quality=84)
    return output.getvalue(), (sx, sy)


def scaled_regions(regions, scale):
    sx, sy = scale
    return tuple(TextRegion(item.start, item.end, (item.bounds[0] * sx, item.bounds[1] * sy,
                                                  item.bounds[2] * sx, item.bounds[3] * sy), item.confidence)
                 for item in regions)


def _image_evidence(image, bands, threshold):
    coverage = min(1, sum(max(0, x1 - x0) * max(0, y1 - y0) for x0, y0, x1, y1 in bands) / (image.width * image.height))
    aligned = len(bands) >= 3 and max(box[0] for box in bands) - min(box[0] for box in bands) < image.width * 0.18
    sample = image.convert("L").resize((64, 64))
    light_background = sum(sample.histogram()[205:]) / 4096 >= 0.60
    if not bands:
        classification = "none"
    elif coverage >= threshold or (aligned and light_background):
        classification = "document"
    else:
        classification = "partial"
    return {"classification": classification, "coverage": round(coverage, 3), "aligned": aligned,
            "light_background": light_background}


def _read_sign_regions(image, bands, environment):
    lines, last_engine = [], None
    for left, top, right, bottom in sorted(bands, key=lambda box: (box[1], box[0])):
        margin = max(8, int((bottom - top) * 0.20))
        x0, y0 = max(0, int(left) - margin), max(0, int(top) - margin)
        x1, y1 = min(image.width, math.ceil(right) + margin), min(image.height, math.ceil(bottom) + margin)
        if x0 >= x1 or y0 >= y1:
            continue
        found, engine = ocr_lines(image.crop((x0, y0, x1, y1)), environment.recognize, orient=True)
        last_engine = engine or last_engine
        for line in found:
            lines.append([Region(token.text, (token.bounds[0] + x0, token.bounds[1] + y0,
                                              token.bounds[2] + x0, token.bounds[3] + y0), token.confidence) for token in line])
    return lines, last_engine


def _retry_split_latin_letters(image, lines, recognize):
    # 装飾された英字が「l<」のように分割された場合だけ、周辺を含めて読み直す。
    attempts = 0
    for line in lines:
        for index, token in enumerate(line):
            match = re.fullmatch(r"[Il|]<([A-Za-z]{3,})", token.text)
            if match is None:
                continue
            if attempts == 8:
                return
            attempts += 1
            left, top, right, bottom = token.bounds
            margin = max(8, round((bottom - top) * 0.23))
            box = (max(0, math.floor(left) - margin), max(0, math.floor(top) - margin),
                   min(image.width, math.ceil(right) + margin), min(image.height, math.ceil(bottom) + margin))
            if box[0] >= box[2] or box[1] >= box[3]:
                continue
            try:
                reread, _ = recognize(image.crop(box))
            except JobError:
                continue
            words = [word.text for row in reread for word in row if word.text]
            if len(words) == 1 and re.fullmatch(r"[A-Za-z]" + match[1], words[0], re.IGNORECASE):
                line[index] = replace(token, text=words[0])


def prepare_image(image):
    image = ImageOps.exif_transpose(image)
    if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
        foreground = image.convert("RGBA")
        background = Image.new("RGBA", foreground.size, "white")
        image = Image.alpha_composite(background, foreground).convert("RGB")
    else:
        image = image.convert("RGB")
    image.thumbnail((3700, 3700), Image.Resampling.LANCZOS)
    return image


def read_image(image, number, environment, mode, *, label=None, prepared=False):
    if not prepared:
        image = prepare_image(image)
    preview, scale = encode_preview(image)
    label = label or f"ページ {number}"
    if mode == "skip":
        return Page(number, "", "skip", label, evidence={"reason": "利用者がOCRしない方式を指定"}, preview=preview)
    area_threshold = environment.settings.image_document_area
    detected = environment.detect_text(image) if mode == "auto" else None
    found_evidence = _image_evidence(image, detected, area_threshold) if detected is not None else None
    if detected == []:
        return Page(number, "", "skip", label, evidence=found_evidence, preview=preview)
    if found_evidence and found_evidence["classification"] == "partial" and len(detected) <= 12:
        lines, engine = _read_sign_regions(image, detected, environment)
    else:
        lines, engine = ocr_lines(image, environment.recognize, orient=True)
    if engine == "windows":
        _retry_split_latin_letters(image, lines, environment.recognize)
    threshold = environment.settings.image_min_confidence
    clear = [[item for item in line if normalized(item.text) and (item.confidence is None or item.confidence >= threshold)]
             for line in lines]
    bands = [(min(item.bounds[0] for item in line), min(item.bounds[1] for item in line),
              max(item.bounds[2] for item in line), max(item.bounds[3] for item in line)) for line in clear if line]
    evidence = found_evidence or _image_evidence(image, bands, area_threshold)
    if mode == "ocr" or evidence["classification"] != "none":
        text, regions = text_and_regions(lines)
        method = "ocr" if text.strip() else "unread"
    else:
        text, regions, method = "", (), "skip"
    evidence["engine"] = engine
    return Page(number, text, method, label, scaled_regions(regions, scale), evidence, preview)
