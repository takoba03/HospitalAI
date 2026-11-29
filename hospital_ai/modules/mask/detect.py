from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
import re
import unicodedata

import regex
from sudachipy import dictionary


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
    ("住所", r"(?:住所|所在地)[ \t]*[:：][ \t]*([^\n\r\t、,。]{3,80})"),
    ("組織名", r"(?:所属|勤務先|組織名|会社名)[ \t]*[:：][ \t]*([^\n\r\t、,。]{2,60})"),
    ("生年月日", r"(?:生年月日|誕生日)[ \t]*[:：]?[ \t]*((?:19|20)\d{2}[-/.年][ \t]*\d{1,2}[-/.月][ \t]*\d{1,2}日?)"),
    ("郵便番号", r"(?<!\d)(?:〒[ \t]*)?\d{3}-\d{4}(?!\d)"),
)
DEFAULT_CATEGORIES = tuple(dict.fromkeys(category for category, _ in RULES[:8]))
CATEGORIES = (*DEFAULT_CATEGORIES, "住所", "組織名", "生年月日", "都市名・地域名", "郵便番号")
NUMERIC = {"電話番号", "カード番号", "マイナンバー", "運転免許証番号"}
OCR_DIGITS = str.maketrans("OoIl|ー", "00111-")
ORG_PREFIXES = ("株式会社", "有限会社", "合同会社", "医療法人", "学校法人", "社会福祉法人")
ORG_SUFFIXES = ("株式会社", "有限会社", "合同会社", "大学", "附属病院", "病院", "診療所", "クリニック")
ADDRESS = re.compile(r"(?:東京都|北海道|(?:大阪|京都)府|[一-龯]{2,3}県)[一-龯々ヶァ-ヶぁ-ん]{1,26}?"
                     r"[市区町村][一-龯々ヶァ-ヶぁ-ん]{1,24}?[0-9]+(?:丁目|番地?|号|[- ])"
                     r"(?:[0-9]+(?:丁目|番地?|号|[- ])?){0,4}")
ROLE_HEADER = re.compile(r"^[ \t]*(?:座長|司会(?:者)?|講師|演者|発表者)[ \t]*:[ \t]*", re.MULTILINE)
JAPANESE = r"[一-龯々〆ヶぁ-ゖァ-ヶ]"
ROLE_NAME = re.compile(rf"[ \t]*({JAPANESE}{{2,12}}(?:[ \t]+{JAPANESE}{{1,8}})?)[ \t]*(?=$|[、,(/／\r\n])")
ROLE_SEPARATOR = re.compile(r"(?:\([^)\r\n]*\)[ \t]*)?[、,/／]")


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


@lru_cache(maxsize=1)
def name_dictionary():
    return dictionary.Dictionary()


def discover_names(text):
    names = {match.key for match in find_matches(text) if match.category == "人名"}
    for part, _, words in entity_tokens(normalized(text)):
        for surname, given in zip(words, words[1:]):
            if surname.part_of_speech()[2:4] != ("人名", "姓") or given.part_of_speech()[2:4] != ("人名", "名"):
                continue
            if re.fullmatch(r"[ \t]{0,4}", part[surname.end():given.begin()]):
                names.add(surname.surface() + given.surface())
    return names


def entity_tokens(text):
    tokenizer = name_dictionary().create()
    for line in re.finditer(r"[^\r\n]+", text):
        if not re.search(r"[一-龯]", line[0]):
            continue
        for start in range(0, len(line[0]), 4000):
            offset = max(0, start - 16)
            part = line[0][offset:start + 4000]
            words = [word for word in tokenizer.tokenize(part, "A") if not word.surface().isspace()]
            yield part, line.start() + offset, words


def keyword_pattern(phrase):
    chunks = re.split(r"([^\S\r\n]+)", normalized(phrase))
    parts = []
    for index, chunk in enumerate(chunks):
        if not chunk:
            continue
        if chunk.isspace():
            between_japanese = (index > 0 and index + 1 < len(chunks)
                                and re.search(JAPANESE + "$", chunks[index - 1])
                                and re.match(JAPANESE, chunks[index + 1]))
            parts.append(r"[^\S\r\n]*" if between_japanese else r"[^\S\r\n]+")
        else:
            gap = rf"(?<={JAPANESE})(?={JAPANESE})"
            parts.append(r"[^\S\r\n]*".join(re.escape(piece) for piece in re.split(gap, chunk)))
    return "".join(parts)


def role_names(text):
    for header in ROLE_HEADER.finditer(text):
        start = header.end()
        while match := ROLE_NAME.match(text, start):
            yield match
            separator = ROLE_SEPARATOR.match(text, match.end())
            if separator is None:
                break
            start = separator.end()


def covered_by_name_list(text, start, end, names):
    index = bisect_left(names, start, key=lambda match: match.start)
    cursor, count = start, 0
    for pos in range(index, len(names)):
        name = names[pos]
        if name.end > end or re.search(r"[^\s、,/／]", text[cursor:name.start]):
            break
        cursor = name.end
        count += 1
    return count >= 2 and re.fullmatch(r"[\s、,/／]*", text[cursor:end]) is not None


def find_matches(text, names=(), categories=DEFAULT_CATEGORIES, keywords=(), *, ocr=False,
                 keyword_timeouts=None, keyword_hits=None):
    transformed, offsets = [], []
    for offset, char in enumerate(text):
        part = normalized(char)
        transformed.append(part)
        offsets.extend([offset] * len(part))
    flat = "".join(transformed)
    found = []
    occupied = set()

    def add(category, left, right, value):
        if left == right or not valid(category, value):
            return
        start, end = offsets[left], offsets[right - 1] + 1
        span = range(start, end)
        if occupied.isdisjoint(span):
            key = re.sub(r"\s+", "", value)
            if category in NUMERIC:
                key = re.sub(r"\D", "", key)
            occupied.update(span)
            found.append(Match(start, end, category, text[start:end], key.casefold()))

    for category, pattern in RULES:
        if category not in categories:
            continue
        scan = flat
        if ocr and category in NUMERIC:
            scan = re.sub(r"(?<![A-Z0-9])[0-9OoIl|][0-9OoIl| \nー-]{5,29}(?![A-Z0-9])",
                          lambda part: part[0].translate(OCR_DIGITS).replace("\n", " ")
                          if sum(char.isdecimal() for char in part[0]) >= 6 else part[0], flat)
        if ocr and category == "メールアドレス":
            pattern = r"[A-Z0-9._%+-]+[ \t]*\n?[ \t]*@[ \t]*\n?[ \t]*[A-Z0-9.-]+\.[ \t]*\n?[ \t]*[A-Z]{2,63}"
        for match in re.finditer(pattern, scan, re.IGNORECASE | re.ASCII):
            group = int(bool(match.lastindex))
            add(category, *match.span(group), match[group])
    if "人名" in categories:
        for match in role_names(flat):
            add("人名", *match.span(1), match[1])
    if "人名" in categories and names:
        patterns = [r"\s*".join(re.escape(char) for char in name) for name in sorted(names, key=lambda value: (-len(value), value))]
        for match in re.finditer("|".join(patterns), flat, re.IGNORECASE):
            add("人名", *match.span(), match[0])
    if "住所" in categories:
        for match in ADDRESS.finditer(flat):
            add("住所", *match.span(), match[0])
    if {"組織名", "都市名・地域名"} & set(categories):
        for part, offset, words in entity_tokens(flat):
            if "組織名" in categories:
                nouns = []
                for word in words:
                    noun = word.part_of_speech()[0] in {"名詞", "接頭辞", "接尾辞"}
                    if nouns and (not noun or nouns[-1].end() != word.begin()):
                        add_organization(add, part, offset, nouns)
                        nouns = []
                    if noun:
                        nouns.append(word)
                if nouns:
                    add_organization(add, part, offset, nouns)
            for index, word in enumerate(words):
                tags = word.part_of_speech()
                category = {"組織": "組織名", "地名": "都市名・地域名"}.get(tags[2])
                if category in categories:
                    end = word.end()
                    if category == "都市名・地域名" and index + 1 < len(words):
                        following = words[index + 1]
                        if following.begin() == end and following.surface() in {"都", "道", "府", "県", "市", "区", "町", "村"}:
                            end = following.end()
                    add(category, offset + word.begin(), offset + end, part[word.begin():end])
    keyword_spans = []
    for index, (kind, phrase) in enumerate(keywords):
        pattern = phrase if kind == "regex" else keyword_pattern(phrase)
        try:
            spans = [(offsets[match.start()], offsets[match.end() - 1] + 1)
                     for match in regex.finditer(pattern, flat, regex.IGNORECASE, timeout=0.06) if match[0].strip()]
            keyword_spans.extend(spans)
            if keyword_hits is not None:
                keyword_hits[index] += len(spans)
        except TimeoutError:
            if keyword_timeouts is None:
                raise
            keyword_timeouts.append(phrase)
    if not keyword_spans:
        return sorted(found, key=lambda match: match.start)

    # キーワードが既存の候補と部分的に重なっても、両方の範囲を覆う。
    known_people = sorted((match for match in found if match.category == "人名"), key=lambda row: row.start)
    standalone = [Match(left, right, "任意キーワード", text[left:right],
                        re.sub(r"\s+", "", normalized(text[left:right])).casefold())
                  for left, right in keyword_spans if not covered_by_name_list(text, left, right, known_people)]
    merged = []
    for match in sorted(found + standalone, key=lambda row: (row.start, -row.end, row.category == "任意キーワード")):
        if not merged or match.start >= merged[-1].end:
            merged.append(match)
        elif match.end > merged[-1].end:
            previous = merged[-1]
            value = text[previous.start:match.end]
            merged[-1] = Match(previous.start, match.end, "任意キーワード", value,
                               re.sub(r"\s+", "", normalized(value)).casefold())
    return merged


def add_organization(add, part, offset, words):
    start, end = words[0].begin(), words[-1].end()
    value = part[start:end]
    if len(value) >= 4 and (any(value.startswith(name) and len(value) > len(name) for name in ORG_PREFIXES)
                            or any(value.endswith(name) and len(value) > len(name) for name in ORG_SUFFIXES)):
        add("組織名", offset + start, offset + end, value)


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
