from collections import Counter
from dataclasses import dataclass
import re
import unicodedata


@dataclass(frozen=True)
class Match:
    start: int
    end: int
    category: str
    original: str
    key: str


RULES = (
    ("メールアドレス", r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,63}"),
    ("人名", r"(?:氏名|患者名|担当者名)\s*[:：]\s*([一-龯々〆ヶぁ-ゖァ-ヶ]{1,12}(?:[ \t　][一-龯々〆ヶぁ-ゖァ-ヶ]{1,12})?)"),
    ("人名", r"([一-龯々〆ヶ]{2,8}(?:[ \t　][一-龯々〆ヶ]{1,8})?)[ \t　]*(?:様|殿|先生)"),
    ("運転免許証番号", r"(?:運転免許証番号|免許証番号)\s*[:：]?\s*(\d{12})(?!\d)"),
    ("マイナンバー", r"(?<!\d)(?<!\d[ -])\d{4}[ -]?\d{4}[ -]?\d{4}(?![ -]?\d)"),
    ("カード番号", r"(?<!\d)(?<!\d[ -])\d(?:[ -]?\d){12,18}(?![ -]?\d)"),
    ("電話番号", r"(?<![\d-])(?:0\d{1,4}|\+81[ -]?\d{1,4})[- ]\d{1,4}[- ]\d{3,4}(?![\d-])"),
    ("電話番号", r"(?:電話(?:番号)?|TEL)\s*[:：]?\s*(0\d{9,10})(?!\d)"),
)


def valid(category, value):
    digits = [int(char) for char in value if char in "0123456789"]
    if category == "マイナンバー":
        remainder = 11 - sum(digit * (2 + index % 6) for index, digit in enumerate(reversed(digits[:-1]))) % 11
        return digits[-1] == (remainder if remainder < 10 else 0)
    if category == "カード番号":
        return len(set(digits)) > 1 and sum(
            (digit * 2 - 9 if digit > 4 else digit * 2) if index % 2 else digit
            for index, digit in enumerate(reversed(digits))
        ) % 10 == 0
    if category == "電話番号":
        return len(digits) in (11, 12) if value.startswith("+81") else len(digits) in (10, 11)
    return True


def normalized(text):
    return unicodedata.normalize("NFKC", text).translate(str.maketrans("‐‑‒–—−", "------"))


def find_matches(text, names=()):
    transformed, offsets = [], []
    for offset, char in enumerate(text):
        part = normalized(char)
        transformed.append(part)
        offsets.extend([offset] * len(part))
    flat = "".join(transformed)
    found = []
    occupied = set()

    def add(category, match):
        group = int(bool(match.lastindex))
        value = match[group]
        if not valid(category, value):
            return
        start, end = offsets[match.start(group)], offsets[match.end(group) - 1] + 1
        span = range(start, end)
        if occupied.isdisjoint(span):
            key = re.sub(r"\s+", "", value)
            if category in {"電話番号", "カード番号", "マイナンバー", "運転免許証番号"}:
                key = re.sub(r"\D", "", key)
            occupied.update(span)
            found.append(Match(start, end, category, text[start:end], key.casefold()))

    for category, pattern in RULES:
        for match in re.finditer(pattern, flat, re.IGNORECASE | re.ASCII):
            add(category, match)
    for name in sorted(names, key=lambda value: (-len(value), value)):
        pattern = r"\s*".join(re.escape(char) for char in name)
        for match in re.finditer(pattern, flat, re.IGNORECASE):
            add("人名", match)
    return sorted(found, key=lambda match: match.start)


def replacements():
    counts = Counter()
    labels = {}

    def assign(match):
        key = (match.category, match.key)
        if key not in labels:
            counts[match.category] += 1
            number = counts[match.category]
            label = chr(64 + number) if number <= 26 else str(number)
            labels[key] = match.category + label
        return labels[key]

    return assign


def substitute(text, matches, labels):
    parts, offset = [], 0
    for match in matches:
        parts.extend((text[offset:match.start], labels(match)))
        offset = match.end
    parts.append(text[offset:])
    return "".join(parts)
