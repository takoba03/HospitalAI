import csv
from dataclasses import dataclass
from itertools import accumulate
import re
from statistics import median
import unicodedata


HOSPITAL = re.compile(r".+(?:病院|医療センタ[ーｰ]?|診療所|クリニック)(?:\([^()]+\))?$")
FACILITY_SUFFIX = re.compile(r"(?:病院|医療センタ[ーｰ]?|診療所|クリニック)(?:\([^()]+\))?$")
COUNT = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)人?\Z")
METRIC = re.compile(r"(入院|外来)(?:患者数)?(?:\(人\))?\Z")
MONTH = re.compile(r"[0-9]{1,2}月分\Z")
EXCEL_CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]*): ")


def compact(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


@dataclass(frozen=True)
class Entry:
    text: str
    start: int
    end: int


@dataclass(frozen=True)
class Cell(Entry):
    left: float
    top: float
    right: float
    bottom: float

    @property
    def x(self):
        return (self.left + self.right) / 2

    @property
    def y(self):
        return (self.top + self.bottom) / 2


def _lines(cells, tolerance):
    lines = []
    for cell in sorted(cells, key=lambda value: value.y):
        if not lines or cell.y - lines[-1][0].y > tolerance:
            lines.append([])
        lines[-1].append(cell)
    return lines


def _cells(line, gap, source):
    groups = []
    for item in sorted(line, key=lambda value: value.left):
        if not groups or item.left - groups[-1][-1].right > gap:
            groups.append([])
        groups[-1].append(item)
    return [Cell(_cell_text(group, source), min(item.start for item in group),
                 max(item.end for item in group), group[0].left, min(item.top for item in group),
                 max(item.right for item in group), max(item.bottom for item in group)) for group in groups]


def _cell_text(group, source):
    parts = [group[0].text]
    for previous, item in zip(group, group[1:]):
        between = source[previous.end:item.start]
        if between and between.isspace() and "\n" not in between:
            parts.append(" ")
        parts.append(item.text)
    return "".join(parts)


def _layout(text, regions):
    tokens = [Cell(text[item["start"]:item["end"]], item["start"], item["end"], *item["bounds"])
              for item in regions if item["bounds"][3] > item["bounds"][1]
              and text[item["start"]:item["end"]].strip()]
    if not tokens:
        return [], 0, []
    height = median(item.bottom - item.top for item in tokens)
    lines = [_cells(line, height * 0.45, text) for line in _lines(tokens, height * 0.48)]
    return tokens, height, lines


def _count_at(cells, header, tolerance):
    candidates = [cell for cell in cells if abs(cell.x - header.x) <= tolerance]
    if len(candidates) == 1 and COUNT.fullmatch(compact(candidates[0].text)):
        return candidates[0]
    return None


def patient_rows(text, regions, question):
    """Return None for an unrecognized table, or the rows that can be read safely."""
    tokens, height, lines = _layout(text, regions)
    fields = [cell for line in lines for cell in line]
    inpatient = [cell for cell in fields if (match := METRIC.fullmatch(compact(cell.text))) and match[1] == "入院"]
    outpatient = [cell for cell in fields if (match := METRIC.fullmatch(compact(cell.text))) and match[1] == "外来"]
    pairs = [(left, right) for left in inpatient for right in outpatient
             if height * 1.5 < right.x - left.x < height * 22 and abs(left.y - right.y) <= height * 1.5
             and not any(left.x < other.x < right.x and abs(other.y - left.y) <= height * 1.5 for other in inpatient)]
    if not pairs:
        return None

    names = [cell for cell in fields if HOSPITAL.fullmatch(compact(cell.text))]
    name_headers = [cell for cell in fields if compact(cell.text) in {"病院名", "医療機関名"}]
    periods = [cell for cell in fields if MONTH.fullmatch(compact(cell.text))]
    rows = []
    for name in names:
        section_top = max((cell.y for cell in name_headers if cell.y < name.y and cell.left < name.right),
                          default=0)
        available = [(left, right) for left, right in pairs if name.right < left.left
                     and min(left.y, right.y) >= section_top - height * 1.5
                     and max(left.y, right.y) + height * 1.5 < name.y]
        if not available:
            continue
        latest = max(max(left.y, right.y) for left, right in available)
        # 同じ見出し帯に集計欄が並ぶ場合は、病院名に最も近い組を読む。
        left, right = min((pair for pair in available if latest - max(pair[0].y, pair[1].y) <= height * 1.5),
                          key=lambda pair: pair[0].x)
        band = _cells([cell for cell in tokens if abs(cell.y - name.y) <= height * 0.66], height * 0.45, text)
        tolerance = min(height * 2.25, (right.x - left.x) * 0.43)
        admitted, visited = _count_at(band, left, tolerance), _count_at(band, right, tolerance)
        if admitted and visited:
            period = next((compact(cell.text) for cell in periods if cell.x < left.x
                           and abs(cell.y - left.y) <= height * 2.2), "")
            rows.append((name, admitted, visited, period))

    # 略称も照合して、別の病院の行を同じ質問に渡さない。
    normalized_question = compact(question)
    matching_names = {name for name in names
                      if len(stem := FACILITY_SUFFIX.sub("", compact(name.text))) >= 2 and stem in normalized_question}
    if matching_names:
        rows = [row for row in rows if row[0] in matching_names]
    return rows


def _headings(cells):
    labels = tuple(cell.text.strip() if cell else "" for cell in cells)
    return (2 <= len(labels) <= 30 and all(0 < len(label) <= 40 for label in labels)
            and len(set(map(compact, labels))) == len(labels)
            and any(re.search(r"[^\W\d_]", label) for label in labels)
            and not any(re.search(r"[。！？\n]", label) for label in labels))


def _columns(headers, line, height):
    boundaries = [(left.right + right.left) / 2 for left, right in zip(headers, headers[1:])]
    columns = [None] * len(headers)
    for cell in line:
        index = sum(cell.x > boundary for boundary in boundaries)
        if columns[index] is not None or any(cell.left + height * 0.25 < boundary < cell.right - height * 0.25
                                             for boundary in boundaries):
            return None
        columns[index] = cell
    if columns[0] is None or abs(columns[0].left - headers[0].left) > height * 3 or len(line) < 2:
        return None
    return tuple(columns)


def coordinate_tables(text, regions):
    """Find tables with a single header line and repeated column alignment."""
    _, height, lines = _layout(text, regions)
    index = 0
    while index + 2 < len(lines):
        headers = lines[index]
        index += 1
        if not _headings(headers):
            continue
        rows, previous = [], headers[0].y
        labels = tuple(map(compact, (cell.text for cell in headers)))
        for line in lines[index:]:
            if not height * 0.75 <= line[0].y - previous <= height * 4:
                break
            row = _columns(headers, line, height)
            if row is None or tuple(compact(cell.text) for cell in line) == labels:
                break
            rows.append(row)
            previous = line[0].y
        if len(rows) >= 2:
            yield tuple(headers), rows
            index += len(rows)


def csv_tables(text):
    lines = text.splitlines(keepends=True)
    offsets = list(accumulate(map(len, lines), initial=0))
    rows, previous = [], 0
    reader = csv.reader(lines, strict=True)
    try:
        for values in reader:
            start, end = offsets[previous], offsets[reader.line_num]
            previous = reader.line_num
            if any(value.strip() for value in values):
                rows.append(tuple(Entry(value, start, end) if value.strip() else None for value in values))
    except csv.Error:
        return
    if len(rows) > 1 and _headings(rows[0]) and all(len(row) == len(rows[0]) for row in rows):
        yield rows[0], rows[1:]


def excel_rows(text):
    # 既存の抽出結果にあるセル番地を利用し、空欄で列を詰めない。
    for line in re.finditer(r"(?m)^[A-Z]{1,3}[1-9][0-9]*: .*?(?=\n[A-Z]{1,3}[1-9][0-9]*: |\Z)", text, re.DOTALL):
        first = EXCEL_CELL.match(line[0])
        fields = [first, *(match for match in EXCEL_CELL.finditer(line[0], first.end())
                           if match[2] == first[2] and line[0][match.start() - 3:match.start()] == " | ")]
        row = {}
        for index, field in enumerate(fields):
            start = field.end()
            end = fields[index + 1].start() - 3 if index + 1 < len(fields) else len(line[0])
            if start < end:
                row[field[1]] = Entry(line[0][start:end], line.start() + start, line.start() + end)
        if row:
            yield row


def excel_tables(text, first_page, continued):
    first_rows = list(excel_rows(first_page))
    for index, header in enumerate(first_rows):
        if len(header) < 2:
            continue
        if _headings(tuple(header.values())):
            rows = list(excel_rows(text)) if continued else first_rows[index + 1:]
            if rows and all(row.keys() <= header.keys() for row in rows):
                yield tuple(header.values()), [tuple(row.get(col) for col in header) for row in rows]
        break
