from dataclasses import dataclass
import re
from statistics import median
import unicodedata


HOSPITAL = re.compile(r".+(?:病院|医療センタ[ーｰ]?|診療所|クリニック)(?:\([^()]+\))?$")
FACILITY_SUFFIX = re.compile(r"(?:病院|医療センタ[ーｰ]?|診療所|クリニック)(?:\([^()]+\))?$")
COUNT = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)人?\Z")
METRIC = re.compile(r"(入院|外来)(?:患者数)?(?:\(人\))?\Z")
MONTH = re.compile(r"[0-9]{1,2}月分\Z")


def compact(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


@dataclass(frozen=True)
class Cell:
    text: str
    start: int
    end: int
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


def _cells(line, gap):
    groups = []
    for item in sorted(line, key=lambda value: value.left):
        if not groups or item.left - groups[-1][-1].right > gap:
            groups.append([])
        groups[-1].append(item)
    return [Cell("".join(item.text for item in group), min(item.start for item in group),
                 max(item.end for item in group), group[0].left, min(item.top for item in group),
                 max(item.right for item in group), max(item.bottom for item in group)) for group in groups]


def _count_at(cells, header, tolerance):
    candidates = [cell for cell in cells if abs(cell.x - header.x) <= tolerance]
    if len(candidates) == 1 and COUNT.fullmatch(compact(candidates[0].text)):
        return candidates[0]
    return None


def patient_rows(text, regions, question):
    """Return None for an unrecognized table, or the rows that can be read safely."""
    tokens = [Cell(text[item["start"]:item["end"]], item["start"], item["end"], *item["bounds"])
              for item in regions if item["bounds"][3] > item["bounds"][1]
              and text[item["start"]:item["end"]].strip()]
    if not tokens:
        return None
    height = median(item.bottom - item.top for item in tokens)
    lines = [_cells(line, height * 0.45) for line in _lines(tokens, height * 0.48)]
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
        band = _cells([cell for cell in tokens if abs(cell.y - name.y) <= height * 0.66], height * 0.45)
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
