"""外部AIに渡す文字起こし・議事録のマスキングと、外部AIの回答の復元。

氏名の検出は情報マスキング機能と同じ規則（Sudachi と定型の規則）を使う。
"""
from collections import Counter
import re

from ..mask.detect import (CATEGORIES, DEFAULT_CATEGORIES, Match, discover_names, entity_tokens, find_matches,
                           name_dictionary, normalized)


MINUTES_CATEGORIES = (*DEFAULT_CATEGORIES, "住所", "生年月日", "郵便番号")
SURNAME_CHOICES = {"keep": "苗字だけの呼び方は残す", "mask": "苗字だけの呼び方もマスキングする"}
LINE_KEYWORDS = 50


def split_full_name(name):
    """姓と名に分ける。分けられなければ None。"""
    words = [word for word in name_dictionary().create().tokenize(name, "A") if not word.surface().isspace()]
    if len(words) >= 2 and words[0].part_of_speech()[2:4] == ("人名", "姓"):
        return words[0].surface()
    return None


def is_surname(text):
    words = [word for word in name_dictionary().create().tokenize(normalized(text), "A") if not word.surface().isspace()]
    return len(words) == 1 and words[0].part_of_speech()[2:4] == ("人名", "姓")


def surname_matches(text, occupied):
    """「田中さん」「田中から」のように、苗字だけで現れる箇所。"""
    found = []
    for part, offset, words in entity_tokens(normalized(text)):
        for word in words:
            if word.part_of_speech()[2:4] != ("人名", "姓"):
                continue
            start, end = offset + word.begin(), offset + word.end()
            if any(start < right and left < end for left, right in occupied):
                continue
            surface = text[start:end]
            if surface:
                found.append(Match(start, end, "人名", surface, re.sub(r"\s+", "", normalized(surface)).casefold()))
    return found


def parse_lines(value, limit=LINE_KEYWORDS):
    lines = []
    for line in (value or "").splitlines():
        line = line.strip()
        if line and line not in lines:
            if len(line) > 120:
                raise ValueError("語句は1行120文字以内で入力してください。")
            lines.append(line)
    if len(lines) > limit:
        raise ValueError(f"語句は{limit}件以内で入力してください。")
    return lines


def mask_text(text, *, categories=MINUTES_CATEGORIES, surnames="keep", extra=(), exclude=()):
    """マスキング後の本文と置換リスト、置換した箇所の数を返す。"""
    categories = [category for category in CATEGORIES if category in categories]
    names = discover_names(text) if "人名" in categories else set()
    excluded = {re.sub(r"\s+", "", normalized(word)).casefold() for word in exclude}
    names = {name for name in names if name.casefold() not in excluded}
    matches = find_matches(text, names, categories, [("literal", word) for word in extra])
    matches = [match for match in matches if match.key not in excluded]
    if "人名" in categories:
        if surnames == "keep":
            # 「田中先生」の規則などで拾った苗字だけの候補を外す。追加語句で指定したものは残す。
            matches = [match for match in matches if not (match.category == "人名" and is_surname(match.original))]
        else:
            occupied = [(match.start, match.end) for match in matches]
            extra_surnames = [match for match in surname_matches(text, occupied) if match.key not in excluded]
            matches = sorted(matches + extra_surnames, key=lambda match: match.start)

    # 苗字が1人のフルネームとだけ一致するときは、同じ代替テキストにそろえる（例：田中太郎＝人名A、田中先生＝人名A先生）。
    surname_owner = {}
    if surnames == "mask":
        owners = {}
        for name in names:
            surname = split_full_name(name)
            if surname:
                owners.setdefault(surname.casefold(), set()).add(name.casefold())
        surname_owner = {surname: next(iter(full)) for surname, full in owners.items() if len(full) == 1}

    counts, labels, mapping = Counter(), {}, {}
    parts, offset = [], 0
    for match in matches:
        key = surname_owner.get(match.key, match.key) if match.category == "人名" else match.key
        label_key = (match.category, key)
        if label_key not in labels:
            counts[match.category] += 1
            number = counts[match.category]
            labels[label_key] = match.category + (chr(64 + number) if number <= 26 else str(number))
        label = labels[label_key]
        entry = mapping.setdefault((match.original, label), {"元の語": match.original, "代替テキスト": label,
                                                             "種類": match.category, "件数": 0})
        entry["件数"] += 1
        parts.extend((text[offset:match.start], label))
        offset = match.end
    parts.append(text[offset:])
    return "".join(parts), list(mapping.values()), len(matches)


def restore_text(text, replacements):
    """外部AIの回答にある代替テキストを元の語に戻す。同じ代替テキストに複数の語がある場合は最初の語を使う。"""
    originals = {}
    for entry in replacements:
        originals.setdefault(entry["代替テキスト"], entry["元の語"])
    if not originals:
        return text, 0
    pattern = re.compile("|".join(re.escape(label) for label in sorted(originals, key=len, reverse=True)) + r"(?![A-Z0-9])")
    count = 0

    def put_back(match):
        nonlocal count
        count += 1
        return originals[match[0]]

    return pattern.sub(put_back, text), count


EXTERNAL_PROMPT = """以下は院内の会議の文字起こしです。個人情報は「人名A」「電話番号A」などの代替テキストに置き換えてあります。
次の条件で議事録を作成してください。
- 代替テキストはそのまま使い、元の氏名などを推測して補わないこと。
- 文字起こしにない内容を付け加えないこと。聞き取れない・不明な箇所は「（不明）」と書くこと。
- 構成：会議の概要／議題ごとの議論の要旨／決定事項／今後の対応（担当・期限）／保留・継続検討事項。
- 文字起こしの誤変換と思われる語は、文脈から明らかな場合だけ直し、直した語には「※」を付けること。

---- 文字起こし ----
"""
