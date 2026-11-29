from bisect import bisect_right
from dataclasses import asdict
from hashlib import sha256
import json
import re

import regex

from ...core.jobs import JobError
from .detect import CATEGORIES, DEFAULT_CATEGORIES, find_matches, replacements


METHODS = {"label": "代替テキスト", "black": "墨消し", "white": "白塗り", "stars": "アスタリスク", "blur": "ぼかし"}
FACE_METHODS = ("blur", "black", "white")
METHOD_NAMES = {"text": "テキスト層", "ocr": "OCR", "mixed": "混在", "skip": "OCRなし",
                "unread": "読み取りなし", "broken": "読み取り失敗"}
CLASSES = {"document": "文書画像", "partial": "文字が一部に写った写真", "none": "文字のない画像"}


def default_preferences():
    return {"categories": list(DEFAULT_CATEGORIES), "methods": {}, "keywords": []}


def preferences(conn, owner):
    row = conn.execute("SELECT options FROM mask_preferences WHERE owner=?", (owner,)).fetchone()
    return json.loads(row["options"]) if row else default_preferences()


def validate_keywords(values):
    if not isinstance(values, list) or len(values) > 50:
        raise ValueError("キーワードは50件以内で登録してください。")
    seen = []
    for entry in values:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise ValueError("キーワード一覧の形式を確認してください。")
        kind, value = entry
        if kind not in ("literal", "regex") or not isinstance(value, str) or not value.strip() or len(value) > 120:
            raise ValueError("各キーワードを1〜120文字で入力してください。")
        if kind == "regex":
            try:
                regex.compile(value, regex.IGNORECASE)
            except (regex.error, RecursionError):
                raise ValueError("正規表現の書式を確認してください。") from None
        if [kind, value] not in seen:
            seen.append([kind, value])
    return seen


def new_state(options):
    return {"options": options, "pages": {}, "groups": {}}


def page_key(file, number):
    return f"{file}-{number}"


def digest(value):
    return sha256(value.encode("utf-8")).hexdigest()[:24]


def span_boxes(match, reading):
    boxes = {}
    line_starts = [m.end() for m in re.finditer("\n", reading["text"][match.start:match.end])]
    regions = reading["regions"]
    first = bisect_right(regions, match.start, key=lambda region: region["end"])
    for index in range(first, len(regions)):
        region = regions[index]
        if region["start"] >= match.end:
            break
        if region["end"] <= match.start:
            continue
        x0, y0, x1, y1 = region["box"]
        if x0 >= x1 or y0 >= y1:
            continue
        line = bisect_right(line_starts, region["start"] - match.start)
        if line in boxes:
            a, b, c, d = boxes[line]
            boxes[line] = [min(a, x0), min(b, y0), max(c, x1), max(d, y1)]
        else:
            boxes[line] = [x0, y0, x1, y1]
    return list(boxes.values())


def build_review(readings, names, state):
    options = state["options"]
    keyword_hits = [0] * len(options["keywords"])
    assign = replacements()
    mapping, groups, reviewed = {}, {}, []
    for index, file in enumerate(readings, 1):
        versions = []
        reviewed.append(versions)
        for reading in file:
            page = state["pages"].get(page_key(index, reading["number"]), {})
            timeouts = []
            candidates = []
            for match in find_matches(reading["text"], names, options["categories"], options["keywords"],
                                      ocr=reading["method"] in {"ocr", "mixed"}, keyword_timeouts=timeouts,
                                      keyword_hits=keyword_hits):
                group = digest(f"{match.category}\0{match.key}")
                candidate_id = digest(f"{group}:{match.start}:{match.end}")
                setting = page.get("candidates", {}).get(candidate_id, {})
                boxes = span_boxes(match, reading) if reading["image"] else []
                label = assign(match)
                group_enabled = state["groups"].get(group, True)
                default = options["methods"].get(match.category, "label")
                if reading["image"] and default == "stars":
                    default = "label"
                if not reading["image"] and default in {"white", "black"}:
                    default = "stars"
                method = setting.get("method") or default
                enabled = setting.get("enabled", group_enabled)
                candidate = dict(asdict(match), id=candidate_id, group=group, boxes=boxes, label=label,
                                 enabled=enabled, method=method)
                candidates.append(candidate)
                total = groups.setdefault(group, {"id": group, "text": match.original, "category": match.category,
                                                  "label": label, "total": 0, "active": 0, "enabled": group_enabled,
                                                  "file": index, "page": reading["number"]})
                total["total"] += 1
                if enabled and (boxes or not reading["image"]):
                    total["active"] += 1
                    if method == "label":
                        mapping.setdefault((match.original, label), {"元の語": match.original, "代替テキスト": label, "種類": match.category})

            for number, box in enumerate(reading["faces"], 1):
                candidate_id = f"face-{number}"
                setting = page.get("candidates", {}).get(candidate_id, {})
                candidates.append({"id": candidate_id, "category": "顔", "original": f"顔 {number}", "boxes": [box],
                                   "enabled": setting.get("enabled", False), "method": setting.get("method") or "blur",
                                   "start": None, "label": ""})
            candidates.extend(page.get("manual", {}).values())
            reading["keyword_timeouts"] = len(timeouts)
            versions.append((reading, candidates))
    return reviewed, list(mapping.values()), list(groups.values()), keyword_hits


def editable_methods(candidate, image):
    if candidate["category"] in {"顔", "手動範囲"}:
        return FACE_METHODS
    return ("label", "black", "white") if image else ("label", "stars")


def validate_box(form):
    try:
        x0, y0, x1, y1 = (float(form[name]) for name in ("x0", "y0", "x1", "y1"))
        if 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1 and x1 - x0 >= .003 and y1 - y0 >= .003:
            return [x0, y0, x1, y1]
    except (KeyError, TypeError, ValueError):
        pass
    raise JobError("ページ上で範囲を指定してください。")
