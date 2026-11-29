from difflib import SequenceMatcher
import json
import re
import unicodedata


EVIDENCE_PREFIX = "根拠JSON:"
MAX_QUOTE = 96
CITATIONS = re.compile(r"(?:\[[0-9]{1,9}\][ \t]*)+")
SENTENCES = re.compile(r"(?:[^。！？!?\n.]|\.(?!\s|$))+(?:[。！？!?]|\.(?=\s|$))?")
WRAPPED_SENTENCES = re.compile(r"[^。！？!?]+[。！？!?]?")


def parse_answer(response):
    answer, marker, raw = response.partition("\n" + EVIDENCE_PREFIX)
    if not marker:
        return response, {}
    try:
        items = json.loads(raw.strip())
    except (ValueError, RecursionError):
        return answer.strip(), {}
    suggestions = {}
    if isinstance(items, list):
        for item in items[:12]:
            if not isinstance(item, dict):
                continue
            number, quote = item.get("番号"), item.get("引用")
            if (type(number) is int and isinstance(quote, str) and 1 <= len(quote.strip()) <= MAX_QUOTE
                    and len(SENTENCES.findall(quote)) == 1):
                suggestions.setdefault(number, []).append(quote.strip())
    return answer.strip(), suggestions


def find_quote(text, quote, expected=None):
    if not quote:
        return None
    if expected is not None and text[expected:expected + len(quote)] == quote:
        return expected, expected + len(quote)
    start = text.find(quote)
    if start >= 0 and text.find(quote, start + 1) == -1:
        return start, start + len(quote)
    visible = [(index, char) for index, char in enumerate(text) if not char.isspace()]
    compact = "".join(char for _, char in visible)
    target = "".join(quote.split())
    start = compact.find(target)
    if target and start >= 0 and compact.find(target, start + 1) == -1:
        return visible[start][0], visible[start + len(target) - 1][0] + 1
    return None


def _normalized(text):
    return [(i, char) for i, original in enumerate(text)
            for char in unicodedata.normalize("NFKC", original).casefold() if char.isalnum()]


def _claims(answer, number):
    previous = 0
    for citation in CITATIONS.finditer(answer):
        if f"[{number}]" in citation[0]:
            before = answer[previous:citation.start()].strip()
            sentences = list(SENTENCES.finditer(before))
            if sentences:
                yield sentences[-1][0].strip()
        previous = citation.end()


def _closest_phrase(passage, claim):
    normalized = "".join(char for _, char in _normalized(claim))
    if len(normalized) < 4:
        return None
    numbers = set(re.findall(r"\d+", normalized, flags=re.ASCII))
    ranked = {}
    for sentence in [*SENTENCES.finditer(passage), *WRAPPED_SENTENCES.finditer(passage)]:
        visible = _normalized(sentence[0])
        candidate = "".join(char for _, char in visible)
        if numbers and not numbers.intersection(re.findall(r"\d+", candidate, flags=re.ASCII)):
            continue
        blocks = [block for block in SequenceMatcher(None, normalized, candidate, autojunk=False).get_matching_blocks()
                  if block.size >= 4 or block.size >= 2 and any(char.isdigit() for char in candidate[block.b:block.b + block.size])]
        if not blocks:
            continue
        score = sum(block.size for block in blocks)
        start = sentence.start() + visible[blocks[0].b][0]
        end = sentence.start() + visible[blocks[-1].b + blocks[-1].size - 1][0] + 1
        if score >= max(4, len(normalized) * 0.30) and end - start <= MAX_QUOTE and score >= (end - start) * 0.40:
            ranked[start, end] = score
    best = sorted(ranked, key=ranked.get, reverse=True)
    if best and (len(best) == 1 or ranked[best[0]] > ranked[best[1]]):
        return best[0]
    return None


def highlights(reference, answer, suggestions=()):
    quote = reference.get("quote") or ""
    if not quote.strip():
        return []
    ranges = [found for excerpt in suggestions if (found := find_quote(quote, excerpt)) is not None]
    claims = list(_claims(answer, reference["number"]))
    if not ranges:
        ranges = [found for claim in claims if (found := _closest_phrase(quote, claim)) is not None]
    if not ranges:
        sentences = list(SENTENCES.finditer(quote.strip()))
        digits = set(re.findall(r"[0-9]+", unicodedata.normalize("NFKC", " ".join(claims))))
        quote_digits = re.findall(r"[0-9]+", unicodedata.normalize("NFKC", quote))
        if claims and len(sentences) == 1 and len(quote.strip()) <= MAX_QUOTE and digits.issubset(quote_digits):
            left = len(quote) - len(quote.lstrip())
            ranges = [(left, left + len(quote.strip()))]
    return [{"start": reference["start"] + left, "quote": quote[left:right]}
            for left, right in sorted(set(ranges))[:4]]


def locate_highlights(text, reference):
    if not reference:
        return []
    context = find_quote(text, reference.get("quote"), reference["start"])
    spans = []
    for item in reference["highlights"]:
        if context:
            left, right = context
            relative = item["start"] - reference["start"]
            found = find_quote(text[left:right], item["quote"], relative)
            if found:
                spans.append((left + found[0], left + found[1]))
        else:
            found = find_quote(text, item["quote"])
            if found:
                spans.append(found)
    merged = []
    for left, right in sorted(spans):
        if merged and left <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(right, merged[-1][1])
        else:
            merged.append((left, right))
    return merged


def preview_annotations(regions, spans, context):
    selected = {}
    for start, end in spans:
        exact = [i for i, part in enumerate(regions) if start <= part["start"] and part["end"] <= end]
        if exact:
            selected.update(dict.fromkeys(exact, "quote"))
        else:
            for i, part in enumerate(regions):
                if start < part["end"] and part["start"] < end:
                    selected.setdefault(i, "quote-coarse")
    if context:
        start, end = context
        selected.update({i: "context" for i, part in enumerate(regions) if start < part["end"] and part["start"] < end})

    annotations = []
    for i, part in enumerate(regions):
        kind = selected.get(i)
        if not kind and part["confidence"] is not None and part["confidence"] < 0.7:
            kind = "low"
        if not kind:
            continue
        box = part["bounds"]
        if kind == "context" and annotations and annotations[-1]["kind"] == "context":
            left, top, right, bottom = annotations[-1]["bounds"]
            x0, y0, x1, y1 = box
            height = min(bottom - top, y1 - y0)
            if height > 0 and min(bottom, y1) - max(top, y0) >= height * .6 and left <= x0 <= right + height:
                annotations[-1]["bounds"] = [left, min(top, y0), max(right, x1), max(bottom, y1)]
                continue
        annotations.append({"bounds": box, "kind": kind})
    return annotations
