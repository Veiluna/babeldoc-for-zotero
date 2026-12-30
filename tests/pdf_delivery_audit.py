"""Inspect the actual delivered PDF without changing either document.

python tests/pdf_delivery_audit.py source.pdf output.pdf report.json [--dual] [--log job.jsonl]
Reports retain page coordinates, counts and digests, never extracted prose or link URLs.
The score consumes these facts separately from live Zotero reader measurements.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import sha256
from itertools import pairwise
import json
import math
from pathlib import Path
import re
from statistics import median
import unicodedata

import numpy as np
import pymupdf as pdf

if __package__:
    from .pdf_delivery_benchmark import HAN, TAGS, checksum, layout_entry, target
else:
    from pdf_delivery_benchmark import HAN, TAGS, checksum, layout_entry, target


# Horizontal layout in points, measured relative to font size rather than page DPI.
CLOSE = re.compile(r"^[，。；！、：？）」】》]+(?=[\u3400-\u9fff])")
DOUBLED = re.compile(r"([，。；：、])\1|[图表]。\s*\d|图图\s*\d|表表\s*\d")
RELATION = re.compile(r"[=<>≥≤]\s*[-+−]?\d+(?:\.\d+)?\s*(?:为|等于|达到)\s*[-+−]?\d+")
MEASURE = re.compile(
    r"(?<!\d)(?<!\d\.)(?P<value>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d+)(?!\d)"
    r"(?:\s*(?P<scale>million(?![a-z])|billion(?![a-z])|百万|千万|十亿|万|亿|%|个?百分点|"
    r"point(?:s)?(?=\s+absolute\b)|(?<=\d)(?-i:[MBkK])(?![A-Za-z0-9_])|"
    r"(?-i:[MBkK])(?=\s*(?:(?:(?:additional\s+)?parameters|words|tokens|samples|records|images|flows|"
    r"(?:five-tuple\s+)?groups|sequences|steps|windows|(?:training|test)\s+windows)\b|"
    r"(?:个\s*)?(?:[参数词字样图步]|条(?:流|记录)|五元组|窗口|训练|测试|序列|规模)|[，。；,;.)）]|$))))?",
    re.I,
)
FACTORS = {"million": 1_000_000, "billion": 1_000_000_000, "万": 10_000, "亿": 100_000_000,
           "百万": 1_000_000, "千万": 10_000_000, "十亿": 1_000_000_000,
           "m": 1_000_000, "b": 1_000_000_000, "k": 1_000}
CHINESE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
PROSE_TERMS = frozenset(
    "an the of and on to by from with as for these than that into in at not while".split()
)
PROSE_VERBS = re.compile(r"\b(?:is|are|was|were|has|have|can|could|will|we|our|this|however)\b")


def normalize(text):
    return unicodedata.normalize("NFKC", text).replace("\u00ad", "")


def key_text(text):
    return "".join(CHINESE.findall(normalize(text)))


def measurements(text):
    numbers = Counter()
    text = re.sub(r"百\s*分\s*点", "百分点", text)
    text = re.sub(r"(19|20|21)\s*世纪\s*([1-9]0)\s*年\s*代",
                  lambda m:str((int(m[1])-1)*100+int(m[2]))+"s", text)
    # A Chinese sentence comma is not an ASCII thousands separator.
    for match in MEASURE.finditer(normalize(text.replace("，", "， "))):
        value, unit = match["value"], (match["scale"] or "").lower()
        if unit.endswith("百分点") or unit in ("point", "points"):
            unit = "%"
        if not unit and "." not in value and len(value.replace(",", "")) < 4:
            continue
        number = Decimal(value.replace(",", "")) * FACTORS.get(unit, 1)
        numbers[str(number.normalize()) + ("%" if unit == "%" else "")] += 1
    return numbers


_MONTH_NUMBERS = {v:i for i,v in enumerate(
    "January February March April May June July August September October November December".split(),1)}
_DATE_PAIR = re.compile(
    r"\b(\d{1,2})\s+([A-Z][a-z]+)\s+((?:19|20)\d{2})\s+(?:and|to)\s+"
    r"(\d{1,2})\s+([A-Z][a-z]+)\s+\3\b"
)


def paired_quantities(before, after):
    """Match explicitly distributed counts and ratios written without digits."""
    pairs = Counter()
    if "年" in after and "日" in after:
        # Chinese commonly prints the year once. Match *both* month/day
        # values in order and never reuse the same pair to excuse a loss.
        text = re.sub(r"\s+", "", normalize(after))
        dates = Counter(_DATE_PAIR.findall(before))
        for (day,month,year,end_day,end_month),occurrences in dates.items():
            if month not in _MONTH_NUMBERS or end_month not in _MONTH_NUMBERS:
                continue
            pattern = (rf"(?<!\d){year}年0?{_MONTH_NUMBERS[month]}月0?{int(day)}日"
                       rf"[和及与、至到]0?{_MONTH_NUMBERS[end_month]}月0?{int(end_day)}日")
            if repeated := len(re.findall(pattern,text)):
                pairs[str(Decimal(year).normalize())] += min(occurrences,repeated)
    ratios = len(re.findall(r"\b1\s+in\s+1,?000\b", before, re.I))
    if ratios and "千分之一" in after:
        pairs[str(Decimal(1000).normalize())] = min(ratios, after.count("千分之一"))
    for m in re.finditer(r"(?<![.\d])(\d{4,8})\s+(?:[A-Za-z-]+\s+){1,4}and\s+\1\s+[A-Za-z]",
                         before,re.I):
        if re.search(r"[\u3400-\u9fff]{1,12}[和与及、][\u3400-\u9fff]{1,12}"
                     r"(?:各|均)(?:为|有|含|约|包含){0,2}\s*"+m[1]+r"(?![.\d])",after):
            key=str(Decimal(m[1]).normalize())
            if measurements(before)[key]==2 and measurements(after)[key]==1:
                pairs[key]=1
    return pairs


def equivalent_decades(before, after):
    """Credit a shortened decade only with a matching dated source and local century."""
    result = Counter()
    for year in re.findall(r"\b((?:18|19|20)\d0)s\b", before):
        century = int(year[:2]) + 1
        if year.endswith("00"):
            if not re.search(r"\bearly\s+" + year + r"s\b", before, re.I):
                continue
            pattern = rf"{century}\s*世纪\s*初"
        else:
            pattern = (rf"{century}\s*世纪\s*\d0\s*年\s*代\s*(?:\[\s*\d+(?:[-,–]\d+)*\s*\])?"
                       rf"\s*(?:和|或|、|至|及|到|与)\s*{year[-2:]}\s*年\s*代")
        if re.search(pattern, after):
            result[str(Decimal(year).normalize())] = 1
    return result


def _unpainted_values(page, lost):
    """Ignore a hidden source value only when its entire word rectangle is flat."""
    if not lost:
        return Counter()
    removed = Counter()
    pixmap = None
    pixels = None
    for x0, y0, x1, y1, text, *_ in page.get_text("words", flags=pdf.TEXT_MEDIABOX_CLIP):
        check = measurements(text) & lost
        if not check:
            continue
        if pixmap is None:
            pixmap = page.get_pixmap(matrix=pdf.Matrix(2, 2), colorspace=pdf.csGRAY, annots=False)
            pixels = np.frombuffer(pixmap.samples_mv, dtype=np.uint8).reshape(pixmap.height, pixmap.width)
        box = pdf.Rect(x0, y0, x1, y1) * page.rotation_matrix
        area = pixels[max(0, int(2*box.y0)):math.ceil(2*box.y1),
                      max(0, int(2*box.x0)):math.ceil(2*box.x1)]
        if area.size and np.ptp(area) < 5:
            removed.update(check)
    return removed & lost


def inspect_unknown(indices, counts, source_unknown, issues):
    """A font defect can be inherited. Report where it appears in the delivered file."""
    expected = source_unknown * len(indices)
    for index in indices:
        actual = counts[index]
        increase = max(0, actual - expected)
        emit(issues, "new_unknown", "review", index + 1, count=increase)
        emit(issues, "font_copy", "note", index + 1, count=actual - increase)
        expected = max(0, expected - actual)


def box_tuple(rect):
    return [round(n, 2) for n in rect]


def emit(issues, code, severity, page=None, rect=None, count=1):
    if not count:
        return
    item = dict(code=code, severity=severity, page=page, count=count)
    if rect is not None:
        item["rect"] = box_tuple(rect)
    issues.append(item)


def combine(rects):
    if rects:
        rect = pdf.Rect(rects[0])
        for other in rects[1:]:
            rect.include_rect(other)
        return rect
    return None


def add_clusters(issues, code, number, boxes, *, block_at=None):
    """Keep nearby glyphs together so a line is one finding with a visible location."""
    clusters = []
    for box in sorted(boxes, key=lambda b: (b[1], b[0])):
        bounds = pdf.Rect(box)
        for i in range(len(clusters) - 1, -1, -1):
            region, count = clusters[i]
            if (region + (-4, -1, 4, 1)).intersects(bounds):
                clusters[i] = (region | bounds, count + 1)
                break
        else:
            clusters.append((bounds, 1))
    for rect, count in clusters:
        severity = "block" if block_at and count >= block_at else "review"
        emit(issues, code, severity, number, rect, count)


def number_order(lines, page, issues):
    """Compare physical number runs with the PDF's actual drawing order."""
    recovered = Counter()
    for line in lines.values():
        if not any(r[2] in ",." for r in line):
            continue
        groups = []
        for entry in sorted(line):
            if not groups or entry[0] - groups[-1][-1][3][2] > 0.21 * entry[4]:
                groups.append([])
            groups[-1].append(entry)
        for cells in groups:
            printed = "".join(c[2] for c in cells)
            extracted = "".join(c[2] for c in sorted(cells, key=lambda c: c[1]))
            if printed != extracted and re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+\.\d+)", printed):
                emit(issues, "numeric_copy", "review", page, combine([c[3] for c in cells]))
                recovered.update(measurements(printed))
    return recovered


def _ink_gap(gray, first, second, sx, sy, em):
    """Find a clean horizontal gap through the overlapping glyph columns."""
    x0 = max(0, math.ceil(max(first[0],second[0])*sx))
    x1 = int(min(first[2],second[2])*sx)
    y0 = max(0, int(min(first[1],second[1])*sy))
    y1 = math.ceil(max(first[3],second[3])*sy)
    region = gray[y0:y1, x0:x1]
    if not region.size or x1 <= x0:
        return False
    rows = np.flatnonzero(region.min(axis=1) < 190)
    middle = (max(first[1],second[1])+min(first[3],second[3]))*.5*sy-y0
    return any(b-a-1 >= .18*em*sy and a <= middle+.15*em*sy and b >= middle-.15*em*sy
               for a,b in pairwise(rows))


def geometry(page, pixels, issues, regions=()):
    """Compare painted contrast and true glyph positions; avoid inflated span bboxes."""
    number = page.number + 1
    grid = defaultdict(list)
    suspicious = defaultdict(list)
    sizes = Counter()
    number_lines = defaultdict(list)
    chinese = unknown = 0
    width, height = page.rect.width, page.rect.height
    sx, sy = pixels.shape[1] / width, pixels.shape[0] / height
    visible = None

    def printed(key):
        # Text traces include operators outside a Form clip, whereas the
        # structured extractor honours clipping. Test only suspected pairs.
        nonlocal visible
        if visible is None:
            visible = {
                (ch["c"], *(round(n, 1) for n in ch["origin"]))
                for block in page.get_text("rawdict", flags=pdf.TEXT_MEDIABOX_CLIP)["blocks"]
                for line in block.get("lines", ())
                for span in line["spans"] for ch in span["chars"]
            }
        return key in visible

    for run in page.get_texttrace():
        horizontal = run["dir"][0] > 0.995 and not page.rotation
        size = run["size"]
        for code, glyph, (x, y), box in run["chars"]:
            unknown += int(code == 0xFFFD)
            is_han = 0x3400 <= code <= 0x9FFF
            if is_han:
                chinese += 1
                sizes[round(size, 1)] += 1
            if horizontal and (48 <= code <= 57 or code in (44, 46)):
                line = number_lines[round(y, 1)]
                line.append((x, len(line), chr(code), box, size))
            if (
                not horizontal
                or size < 1
                or not (is_han or 0 <= code <= 0x10FFFF and chr(code).isalnum())
            ):
                continue
            left, top, right, bottom = box
            if is_han:
                if left < -0.25 or top < -0.25 or right > width + 0.25 or bottom > height + 0.25:
                    suspicious["clipped"].append(box)
                else:
                    area = pixels[
                        max(0, int(top * sy)) : math.ceil(bottom * sy),
                        max(0, int(left * sx)) : math.ceil(right * sx),
                    ]
                    if (
                        run["type"] == 3
                        or run["opacity"] < 0.08
                        or glyph <= 0
                        or not area.size
                        or np.ptp(area) < 42
                    ):
                        suspicious["invisible"].append(box)
            w = right - left
            if w < 0.5:
                continue
            # Adjacent CJK ink cells can touch. Use advances and baseline distance
            # to distinguish normal kerning from two glyphs on top of each other.
            ix, iy = int(x // 16), int(y // 16)
            for a in (ix - 1, ix, ix + 1):
                for b0 in (iy - 1, iy, iy + 1):
                    for ox, oy, other_size, ow, ou, o_han, old in grid.get((a, b0), ()):
                        if not (is_han or o_han):
                            continue
                        if abs(y - oy) >= 0.69 * min(size, other_size):
                            continue
                        if min(x + w, ox + ow) - max(x, ox) <= 0.40 * min(w, ow):
                            continue
                        if code == ou and abs(y - oy) < 0.35 and abs(x - ox) < 0.35:
                            # Common fill/stroke and faux-bold text.
                            continue
                        if not (is_han and o_han) and not printed(
                                (chr(ou), round(ox, 1), round(oy, 1)) if is_han
                                else (chr(code), round(x, 1), round(y, 1))):
                            continue
                        if (is_han != o_han and abs(y-oy) > .45*min(size,other_size)
                                and _ink_gap(pixels, old, box, sx, sy, min(size,other_size))):
                            continue
                        key = "collision"
                        if is_han != o_han:
                            c,r = (ou,old) if is_han else (code,box)
                            cx,cy = (r[0]+r[2])/2,(r[1]+r[3])/2
                            if (48 <= c <= 57 and abs(cx-width/2) < .1*width
                                    and min(cy,height-cy) < .1*height
                                    and any(k=="hf" and (cx,cy) in area for k,area in regions)):
                                key = "folio_overlap"
                        suspicious[key].append(pdf.Rect(old) | pdf.Rect(box))
            grid[ix, iy].append((x, y, size, w, code, is_han, box))
    for code, boxes in suspicious.items():
        add_clusters(issues, code, number, boxes, block_at=1 if code=="folio_overlap" else 3)
    return chinese, sizes, unknown, number_order(number_lines, number, issues)


def prose(page):
    """Line objects in display coordinates, retaining native PDF reading order."""
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", []):
            spans = line["spans"]
            text = "".join(s["text"] for s in spans).strip()
            if not text or line["dir"][0] < 0.995:
                continue
            main = max(spans, key=lambda s: len(HAN.findall(s["text"])) or 0.01 * len(s["text"]))
            yield text, pdf.Rect(line["bbox"]), main["size"], main["origin"][1]


def body_size(page):
    sizes = Counter()
    for text, _, size, _ in prose(page):
        letters = sum(c.isalpha() for c in text)
        if letters >= 15 and size >= 5:
            sizes[round(size, 1)] += letters
    return sizes.most_common(1)[0][0] if sizes else None


def split_measurements(page, source_text, issues):
    """Distinguish a broken number from an omitted or substituted value."""
    recovered = Counter()
    before = normalize(source_text)
    notes = set(re.findall(r"(?<!\d)(\d{1,2})\s*(?:The|At|In|From|For)\s+"
                           r"(\d+(?:\.\d+)?%|(?:19|20)\d{2}\b)", before, re.I))
    if notes:
        for block in page.get_text("dict", flags=pdf.TEXT_MEDIABOX_CLIP)["blocks"]:
            for line in block.get("lines", ()):
                if len(line["spans"]) < 2:
                    continue
                marker, value = line["spans"][:2]
                if (marker["size"] >= .9*value["size"] or
                        value["origin"][1] - marker["origin"][1] < .18*value["size"]):
                    continue
                for number, amount in notes:
                    if marker["text"] == number and normalize(value["text"]).startswith(amount):
                        emit(issues, "footnote_join", "review", page.number+1, line["bbox"])
                        recovered.update(measurements(amount))
                        break
    for (a,box,size,y),(b,other,_,y2) in pairwise(prose(page)):
        if (not .65*size<y2-y<2.4*size or abs(box.x0-other.x0)>2*size
                or not (HAN.search(a) or HAN.search(b))):
            continue
        head = re.search(r"(?<![\d.])(\d{1,6}[,.])$",normalize(a))
        tail = re.match(r"(\d{1,6})([×%])",normalize(b))
        if not head or not tail:
            continue
        value = head[1]+tail[1]
        if ("," in value and len(tail[1])!=3) or not re.search(
                r"(?<![\d.])"+re.escape(value)+r"\s*"+re.escape(tail[2]),before):
            continue
        emit(issues,"split_measurement","review",page.number+1,box|other)
        recovered.update(measurements(value+tail[2]))
    return recovered


def _after_fraction(paths, ends, x, baseline, size):
    """A punctuation mark can continue a math run with no ink on its baseline."""
    for path in paths:
        if "rect" not in path:
            continue
        left, top, right, bottom = path["rect"]
        axis = (top + bottom) / 2
        if not (0 <= x-right <= .4*size and .1*size <= baseline-axis <= .42*size
                and bottom-top < .13*size and .25*size < right-left < 10*size):
            continue
        # A separator or underline is insufficient. Require non-space glyphs
        # both above and below the bar within the same inline expression.
        if (any(left < end <= right+.1*size and .08*size <= axis-y < .8*size for end,y in ends)
                and any(left < end <= right+.1*size and .38*size < y-axis < 1.1*size for end,y in ends)):
            return True
    return False


def _after_shifted_glyph(traces, operations, x, baseline, size):
    """For tall delimiters the PDF origin may sit above the prose baseline."""
    for run in traces:
        if (run["type"] == 3 or run["opacity"] < .08 or run["dir"][0] <= .995
                or len(run["chars"]) != 1 or not 0 <= run["seqno"] < len(operations)):
            continue
        code,glyph,(_,y),bounds = run["chars"][0]
        if (glyph <= 0 or code <= 32 or abs(y-baseline) < .3*size
                or not -.1*size <= x-bounds[2] <= .4*size):
            continue
        kind,box,*_ = operations[run["seqno"]]
        if (kind in ("fill-text","stroke-text") and 0 <= x-box[2] <= .45*size
                and box[1] < baseline-.5*size and box[3] >= baseline
                and box[2]-box[0] <= 1.5*size and box[3]-box[1] <= 2.5*size):
            return True
    return False


def typography(page, pixels, source_size, issues, source):
    """Flag wrapping and abnormal line distances without counting headers or formulas."""
    n = page.number + 1
    lines = []
    source_words = None
    ends = None
    paths = None
    operations = None
    starts, duplicates, tiny = [], [], []
    captions = defaultdict(list)
    for text, box, size, baseline in prose(page):
        count = len(HAN.findall(text))
        for debris in re.finditer(r"(?:ffi){5,}",normalize(text)):
            # A narrow repeated extension can be legitimate TeX. If a
            # normal text font paints 'ffi' at full width it becomes debris.
            if box.width > size*.62*(debris.end()-debris.start())/3:
                emit(issues,"expanded_glyph","block",n,box)
        mark = re.match(r"^\s*([图表])\s*(\d+[a-z]?)\s*[.:：。](?!\d)", normalize(text))
        if mark:
            captions[mark.groups()].append((baseline, box))
        if source.number < 2 and baseline < .36*page.rect.height and size >= 10:
            duplicate = re.match(r"^([A-Z][A-Za-z0-9+-]{1,20})\s*:\s*\1\s*:", normalize(text))
            if duplicate and duplicate[0] not in normalize(source.get_text(flags=0)):
                emit(issues, "title_duplicate", "block", n, box)
        # An isolated letter may be a legitimate variable. Only report a
        # suffix left at the exact end of a longer word in the source PDF.
        if re.fullmatch(r"[a-z]{1,3}[∗*†‡]?", text):
            if source_words is None:
                source_words = source.get_text("words")
            if any(
                len(w[4]) >= len(text) + 3
                and w[4].endswith(text)
                and abs(w[2] - box.x1) < 0.6
                and abs(w[3] - box.y1) < 0.6
                for w in source_words
            ):
                emit(issues, "orphan_suffix", "review", n, box)
        if TAGS.search(text):
            emit(issues, "placeholder", "block", n, box)
        if RELATION.search(normalize(text)):
            emit(issues, "repeated_relation", "review", n, box)
        for match in re.finditer(r"(?<![A-Za-z])([A-Z][A-Za-z]{1,20})\s*的\s*-\s*(\d{1,4})(?![\d%])",text):
            identifier = match[1]+"-"+match[2]
            if re.search(r"\b"+re.escape(identifier)+r"\b",normalize(source.get_text(flags=0))):
                emit(issues,"tech_identifier","review",n,box)
        if re.fullmatch(r"[=<>≈≤≥]\s*[-+−]?\d+(?:\.\d+)?\s*%?\s*[。；，]", normalize(text)):
            emit(issues, "orphan_result", "review", n, box)
        if not count:
            continue
        if CLOSE.search(text):
            # Native math fonts can make one visual line appear as several
            # text lines. Verify that the punctuation really starts a line.
            if ends is None:
                traces = page.get_texttrace()
                ends = [(r[2], y) for run in traces
                        if run["type"] != 3 and run["opacity"] >= .08 and run["dir"][0] > .995
                        for code, _, (_, y), r in run["chars"] if 32 < code <= 0x10ffff]
            if not any(-.1*size <= box.x0-x <= .38*size and abs(y-baseline) <= .25*size
                       for x,y in ends):
                if paths is None:
                    paths = page.get_cdrawings()
                if operations is None:
                    operations = page.get_bboxlog()
                if not (_after_fraction(paths, ends, box.x0, baseline, size)
                        or _after_shifted_glyph(traces, operations, box.x0, baseline, size)):
                    starts.append(box)
        if DOUBLED.search(text):
            duplicates.append(box)
        if count < 5 or not source_size:
            continue
        if size < source_size * 0.74 and size < 7.5:
            tiny.append(box)
        if 0.83 * source_size <= size <= 1.12 * source_size and box.width >= size * 9:
            lines.append((box, baseline, size))
    for rows in captions.values():
        rows.sort(key=lambda x:x[0])
        repeated = [b for i,(y,b) in enumerate(rows) if i and abs(y-rows[i-1][0])<5]
        if repeated:
            emit(issues, "caption_duplicate", "block", n, combine([b for _,b in rows]), len(repeated))
    for key, boxes in (("line_start", starts), ("punctuation", duplicates)):
        add_clusters(issues, key, n, boxes)
    if len(tiny) >= 3:
        emit(issues, "small_body", "review", n, combine(tiny), len(tiny))
    # Require a clear column and actual white space in the final render.
    tight = []
    heights = []
    sx, sy = pixels.shape[1] / page.rect.width, pixels.shape[0] / page.rect.height
    lines.sort(key=lambda entry: entry[1])
    for i, (box, baseline, size) in enumerate(lines):
        for prev, y, z in reversed(lines[:i]):
            dy = baseline - y
            if dy < 0.65 * size:
                continue
            if dy > 14 * size:
                break
            left, right = max(prev.x0, box.x0), min(prev.x1, box.x1)
            if right - left < 0.68 * min(prev.width, box.width):
                continue
            if 0.9 < size / z < 1.1:
                ratio = dy / max(size, z)
                if ratio < 0.99:
                    tight.append(prev | box)
                elif ratio <= 2.1:
                    heights.append(round(ratio, 2))
                elif ratio >= 4.2 and right - left >= 11 * size:
                    band = pixels[
                        math.ceil((y + 0.5 * size) * sy) : int((baseline - 1.15 * size) * sy),
                        math.ceil(left * sx) : int(right * sx),
                    ]
                    if band.size and np.mean(band < 205) < 0.001:
                        emit(issues, "paragraph_gap", "note", n, (left, y, right, baseline - size))
            break
    add_clusters(issues, "tight_lines", n, tight)
    return median(heights) if heights else None


def _side(regions, x, y, *, landing=False):
    kinds = {kind for kind, rect in regions if (x, y) in rect}
    if not kinds and landing:
        # Match the exporter's allowance for hanging indents and heading whitespace.
        kinds = {
            kind
            for kind, box in regions
            if box.x0 - 18 <= x <= box.x1 + 4 and box.y0 - 8 <= y <= box.y1 + 3
        }
    if kinds.intersection({"span", "hf"}):
        return "shared"
    return next(iter(kinds)) if len(kinds) == 1 else "unknown"


def _shared_ink_conflicts(page, regions, issues):
    """Test actual shared-layer ink behind independent prose on this sheet."""
    def layers(p):
        return [xref for xref in p.get_contents()
                if (p.parent.xref_stream(xref) or b"").lstrip().startswith(b"/ZTFSplit_span BMC")]

    if not regions or not layers(page):
        return
    candidates = []
    for text,box,size,baseline in prose(page):
        if (size < 7 or box.width < 10*size or
                len(HAN.findall(text))<7 and len(re.findall(r"[A-Za-z]{3,}",text))<4):
            continue
        role=_side(regions,(box.x0+box.x1)/2,(box.y0+box.y1)/2)
        if role in ("en","zh"):
            candidates.append((box,baseline,size,role))
    if len(candidates)<2:
        return
    # Copy one page for the diagnostic only. The page used for the visual,
    # text and link checks retains its exact original streams and annotations.
    with pdf.open() as isolated:
        isolated.insert_pdf(page.parent,from_page=page.number,to_page=page.number,
                            links=False,annots=False,widgets=False)
        p=isolated[0]
        refs=layers(p)
        if len(refs)!=1:
            return
        p.set_contents(refs[0])
        pix=p.get_pixmap(colorspace=pdf.csGRAY,alpha=True,annots=False)
        rgba=np.frombuffer(pix.samples_mv,np.uint8).reshape(pix.height,pix.width,2)
        ink=rgba[:,:,1].astype(np.int16)-rgba[:,:,0] > 35
    for role in ("en","zh"):
        covered=[]
        for box,y,em,k in candidates:
            if k!=role:
                continue
            area=ink[max(0,int(y-.75*em)):math.ceil(y+.1*em),
                     max(0,math.floor(box.x0)):math.ceil(box.x1)]
            if (area.size and area.mean()>.015 and area.any(axis=0).mean()>.14
                    and not any(abs(y-prev)<.5*em for prev,_ in covered)):
                covered.append((y,box))
        if len(covered)>=2:
            emit(issues,"cross_layer_ink","block" if len(covered)>=3 else "review",
                 page.number+1,combine([r for y,r in covered]),len(covered))


def _vertical_margins(page):
    """Reference printed strips directly, independently of production grouping."""
    examples = []
    for block in page.get_text("dict", flags=pdf.TEXT_MEDIABOX_CLIP)["blocks"]:
        for line in block.get("lines", ()):
            r = pdf.Rect(line["bbox"])
            if (abs(line["dir"][0]) < .1 and r.height > page.rect.height*.15
                    and (r.x1 < page.rect.width*.10 or r.x0 > page.rect.width*.90)):
                text = "".join(s["text"] for s in line["spans"])
                if len(text.strip()) >= 18 and re.search(
                        r"arxiv\s*:|\b(?:doi|issn|isbn)\b|©|copyright|licensed use", text, re.I):
                    examples.append("".join(normalize(text).split()))
    return examples


def _vertical_duplicates(page, examples, issues):
    if not examples:
        return
    horizontal, shifted = [], []
    for block in page.get_text("dict", flags=pdf.TEXT_MEDIABOX_CLIP)["blocks"]:
        for line in block.get("lines", ()):
            r = pdf.Rect(line["bbox"])
            if abs(line["dir"][0]) > .95:
                horizontal.append(r)
            elif (abs(line["dir"][0]) < .10 and r.height > page.rect.height*.10
                    and .12*page.rect.width < r.x0 < page.rect.width*.88):
                text = "".join(normalize(s["text"]) for s in line["spans"])
                token = "".join(text.split())
                if len(token) >= 14 and any(token in s or s in token for s in examples):
                    shifted.append(r)
    for r in shifted:
        clashes = any((r & b).get_area() >= .24*r.width*b.height for b in horizontal)
        emit(issues, "vertical_intrusion", "block" if clashes else "review", page.number+1, r)


def _quantity_issues(issues, code, page, lost, source):
    # Confirm ordinary fractional scores and explicit author-year references.
    # Standalone publication years and ambiguous unit conversions need review.
    if not lost:
        return
    scores = Counter(str(Decimal(n).normalize()) for n in re.findall(
        r"(?<![\w./])0\.\d{2,}(?![\dA-Za-z]|\.\d|\s*(?:%|million|billion|thousand))",source))
    for segment in re.findall(r"\(([^()]{3,600})\)", normalize(source)):
        for year in re.findall(r"\b[A-ZÀ-Þ][a-zÀ-ž'’-]{2,}(?: et al\.?)?,?\s+((?:19|20)\d{2})\b",segment):
            scores[str(Decimal(year).normalize())] += 1
    certain = sum((lost & scores).values())
    emit(issues, code, "block", page, count=certain)
    emit(issues, code, "review", page, count=sum(lost.values())-certain)


def _metric_roles(text, page, issues):
    if "数据集" not in text and "F1" not in text:
        return
    text = "".join(normalize(text).split())
    if re.search(r"(?:F1(?:得分|分数|值)?|准确率|精确率|召回率)(?:为|是|达到)"
                 r"[A-Z][A-Za-z_-]{1,24}(?:19|20)\d\d(?=[^A-Za-z0-9_]|$)", text):
        emit(issues, "metric_mismatch", "block", page)


def _side_text(page, regions):
    """Collect English and Chinese separately, excluding shared diagrams and headers."""
    by_side = {"en": [], "zh": []}
    for block in page.get_text("dict", flags=pdf.TEXT_MEDIABOX_CLIP)["blocks"]:
        for line in block.get("lines", ()):
            left, top, right, bottom = line["bbox"]
            side = _side(regions, (left+right)/2, (top+bottom)/2)
            if side in by_side:
                text = "".join(s["text"] for s in line["spans"])
                if (abs(line.get("dir", [1])[0]) < .1
                        and (right < page.rect.width*.1 or left > page.rect.width*.9)
                        and re.search(r"arxiv\s*:\s*\d{4}\.\d+|doi\s*:\s*10\.|97[89]-\d-\d{3,}",text,re.I)):
                    continue
                # A split sheet can carry the journal and DOI on opposite
                # pages. Still compare these in the whole-page quantity pass.
                if (bottom<page.rect.height*.1 or top>page.rect.height*.90) and re.search(
                        r"doi\.org/10\.|^\D{4,80}\d{1,3},\s*\d+\s*[-–]\s*\d+,\s*(?:19|20)\d{2}",
                        text,re.I):
                    continue
                by_side[side].append(text)
    return {key: "\n".join(lines) for key, lines in by_side.items()}


def _paired_loss(pages, notes=None):
    """Allow a sentence to cross the column break, never the source page boundary."""
    original, translated = [], []
    for page, regions in pages:
        values = _side_text(page, regions)
        original.append(values["en"])
        translated.append(values["zh"])
    before,after = "\n".join(original), "\n".join(translated)
    lost = measurements(before)-measurements(after)
    for key,check in (("equivalent_decade",equivalent_decades),("shared_quantity",paired_quantities)):
        if not lost:
            break
        recovered = check(before,after) & lost
        lost -= recovered
        if notes is not None:
            notes[key] = recovered
    return lost


def _route(regions, page, rect, dest, links, issues, pdf_rect):
    """Classify the actual destination, even if source and target page numbers match."""
    side = _side(regions[page], (rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)
    _, number, (x, y) = dest
    other = _side(regions[number - 1], x, y, landing=True)
    if abs(y) <= 1:
        key = "top"
        witness = dict(source=page + 1, target=number, side=side)
        if witness not in links["page_starts"]:
            links["page_starts"].append(witness)
        # Reader overlays use native bottom-left PDF coordinates. Keep
        # every qualifying hotspot, not every link to the same page.
        links["start_rects"].append(dict(witness,rect=[round(v,3) for v in pdf_rect]))
    elif "shared" in (side, other):
        key = "shared"
    elif "unknown" in (side, other):
        key = "unknown"
    elif side == other:
        key = "same"
    else:
        key = "opposite"
        emit(issues, "link_opposite", "review", page + 1, rect)
    links["routing"][key] += 1


def _covering_links(rows, width):
    """Use actual destinations to find a multi-line hotspot over other links."""
    groups = defaultdict(list)
    small = []
    for i,(box,dest) in enumerate(rows):
        if dest[0] != "goto" or box.is_empty:
            continue
        key = (dest[1],*dest[2])
        if box.width >= width*.25:
            groups[key].append((i,box))
        elif box.width < width*.18:
            small.append((key,(box.tl+box.br)/2))
    masked = set()
    for key,series in groups.items():
        if len(series)<4:
            continue
        series.sort(key=lambda pair:pair[1].y0)
        col = series[0][1]
        pitch = [(b.y0-a.y0)/max(a.height,b.height) for (_,a),(_,b) in pairwise(series)]
        if (any(abs(r.x0-col.x0)+abs(r.x1-col.x1) > .02*width for _,r in series)
                or not 0 < min(pitch) or max(pitch)>3 or median(pitch)>1.5):
            continue
        blocked = {target for target,point in small if target != key
                   and any(point in box for _,box in series)}
        if len(blocked)>=2:
            masked.update(i for i,_ in series)
    return masked


def _check_uri_text(page, addresses, issues, original=None):
    """Check a literal, uniquely printed URL. Hyperlinked titles are legitimate."""
    partial = {}
    if not addresses or page.rotation:
        return partial
    raw = page.get_text("rawdict", flags=pdf.TEXT_MEDIABOX_CLIP)
    glyphs = [(c["c"], (c["bbox"][0]+c["bbox"][2])/2, (c["bbox"][1]+c["bbox"][3])/2)
              for block in raw["blocks"] for line in block.get("lines", ())
              for span in line["spans"] for c in span["chars"] if not c["c"].isspace()]
    text = "".join(g[0] for g in glyphs)
    if len(text) != len(glyphs):
        return partial
    for address, boxes in addresses.items():
        if text.count(address) != 1:
            continue
        i = text.index(address)
        hits = set()
        wrong_area = False
        for rect in boxes:
            inside = {n for n, (_, x, y) in enumerate(glyphs)
                      if rect.x0 <= x <= rect.x1 and rect.y0 <= y <= rect.y1}
            correct = {n for n in inside if i <= n < i + len(address)}
            if correct:
                hits.update(correct)
                wrong_area |= len(inside) - len(correct) > 3
        if hits and (wrong_area or len(address) - len(hits) > max(2, len(address)*.04)):
            key = sha256(address.encode("utf8")).digest()
            mask = frozenset(n-i for n in hits)
            if not wrong_area:
                partial[key] = mask
            if issues is not None:
                # Some published DOIs deliberately activate only the suffix.
                # Require all previously clickable glyphs and no spill onto prose.
                if not wrong_area and original and key in original and mask >= original[key]:
                    emit(issues, "source_link_text", "note", page.number+1, combine(boxes))
                else:
                    emit(issues, "link_text", "review", page.number+1, combine(boxes))
    return partial


def _resolved_target(document, item):
    try:
        return target(document, item)
    except (RuntimeError, ValueError, TypeError, IndexError, KeyError):
        return ["invalid"]


def _shared_caption_links(source, doc, indices, regions, mapping):
    """Prove a replaced caption is clickable in the same place on both sheets."""
    if len(indices) != 2 or not regions:
        return []
    shared = []
    for j in indices:
        spots = set()
        for item in doc[j].get_links():
            r = item["from"]
            if r.is_empty or _side(regions[j], *(r.tl+r.br)/2) != "shared":
                continue
            dest = _resolved_target(doc, item)
            if dest[0] == "goto":
                key = ("goto",dest[1],*dest[2])
            elif dest[0] == "uri":
                key = ("uri",dest[1])
            else:
                continue
            spots.add((key,tuple(round(n,2) for n in r)))
        if not spots:
            return []
        shared.append(spots)
    common = shared[0] & shared[1]
    if not common:
        return []

    def ink(page):
        return [(c["c"],(c["bbox"][0]+c["bbox"][2])/2,(c["bbox"][1]+c["bbox"][3])/2)
                for b in page.get_text("rawdict",flags=pdf.TEXT_MEDIABOX_CLIP)["blocks"]
                for line in b.get("lines",()) for span in line["spans"] for c in span["chars"]]

    def token(chars, box):
        text = "".join(c for c,x,y in chars if box.x0<=x<=box.x1 and box.y0<=y<=box.y1)
        return "".join(normalize(text).split()).strip("()[]，。;,.、")

    copies = [ink(doc[j]) for j in indices]
    letters = ink(source)
    verified = []
    addresses = defaultdict(list)
    for key,coords in common:
        r = pdf.Rect(coords)
        a,b = [token(row,r) for row in copies]
        if not a or a != b:
            continue
        if key[0] == "uri":
            # Different fonts on one line can have unequal ascents. Follow
            # the actual glyph sequence, not the ratio of top to font height.
            order = next(n for n,(_,x,y) in enumerate(copies[0])
                         if r.x0<=x<=r.x1 and r.y0<=y<=r.y1)
            addresses[key[1]].append((order, a, r.y0))
        elif re.fullmatch(r"\d{1,4}|[IVXLCDM]{1,7}",a):
            verified.append((key,r,a))
    matches = []
    for i,item in enumerate(source.get_links()):
        spot = item["from"]
        printed = token(letters,spot)
        dest = _resolved_target(source.parent,item)
        if dest[0] == "goto":
            hits = [(key,r,v) for key,r,v in verified if printed==v and abs(spot.y0-r.y0)<=24
                    and mapping[key[1]-1]==dest[1]-1 and abs(key[-1]-dest[2][1])<=8]
            if len(hits) == 1:
                verified.remove(hits[0])
                matches.append(i)
        elif dest[0] == "uri" and len(printed) >= 4:
            parts = [p for p in addresses[dest[1]] if abs(p[2]-spot.y0)<=24]
            visible = "".join(p[1]for p in sorted(parts))
            if visible == item.get("uri") and printed in visible:
                matches.append(i)
    return matches


def _anchors(doc, page, mapping, issues=None, *, regions=None, links=None, source_notes=None,
             original_uris=None):
    result = Counter()
    duplicates = 0
    seen = set()
    rows = []
    addresses = defaultdict(list)
    for link in page.get_links():
        rect = link["from"]
        dest = _resolved_target(doc, link)
        invalid = rect.is_empty or not rect.intersects(page.rect) or dest[0] not in {"goto", "uri"}
        if not invalid and dest[0] == "goto":
            bounds = doc[dest[1] - 1].rect
            x, y = dest[2]
            invalid = not (-1 <= x <= bounds.width + 1 and -1 <= y <= bounds.height + 1)
        if invalid:
            if issues is not None:
                emit(issues, "link_invalid", "review", page.number + 1, rect)
            continue
        rows.append((rect,dest))
        if dest[0] == "uri" and link["uri"].startswith(("http://", "https://")):
            addresses[link["uri"]].append(rect)
    masks = _check_uri_text(page, addresses, issues, original_uris)
    if issues is None and original_uris is not None:
        original_uris.update(masks)
    covering = _covering_links(rows,page.rect.width)
    if covering and source_notes is not None:
        source_notes["covering"] = len(covering)
    if covering and issues is not None:
        emit(issues,"link_overlay","block",page.number+1,combine([rows[i][0] for i in covering]),len(covering))
    for i,(rect,dest) in enumerate(rows):
        if i in covering:
            continue
        identity = (dest[0], mapping[dest[1] - 1] if dest[0] == "goto" else dest[1])
        spot = tuple(round(x, 1) for x in rect)
        if spot in seen:
            duplicates += 1
            continue
        seen.add(spot)
        result[identity] += 1
        if links is not None and dest[0] == "goto":
            links["internal"] += 1
            if regions:
                _route(regions, page.number, rect, dest, links, issues, rect * ~page.transformation_matrix)
    if issues is not None and duplicates:
        emit(issues, "link_duplicate", "review", page.number + 1, count=duplicates)
    return result


def _structure(doc, source_pages, dual, issues):
    regions = []
    kind, encoded = layout_entry(doc)
    if (kind == "string") != dual:
        emit(issues, "mode", "block")
    expected = source_pages * (2 if dual else 1)
    if len(doc) != expected:
        emit(issues, "page_count", "block", count=abs(len(doc) - expected))
    if dual and kind == "string":
        try:
            meta = json.loads(encoded)
            if meta["v"] != 1 or len(meta["pages"]) != len(doc):
                raise ValueError()
            for i, row in enumerate(meta["pages"]):
                if (
                    row.get("src") != i // 2
                    or row.get("part") != "ab"[i % 2]
                    or abs(row["width"] - doc[i].rect.width) > 0.2
                    or abs(row["height"] - doc[i].rect.height) > 0.2
                    or not isinstance(row["regions"], list)
                ):
                    emit(issues, "split_order", "block", i + 1)
                if row.get("fallback"):
                    emit(issues, "split_fallback", "review", i + 1)
                matrix = doc[i].transformation_matrix
                boxes = []
                for value in row["regions"]:
                    rect = pdf.Rect(value["r"]) * matrix
                    if value["k"] not in {"en", "zh", "hf", "span"} or rect.is_empty or rect.is_infinite:
                        raise ValueError()
                    boxes.append((value["k"], rect))
                regions.append(boxes)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            emit(issues, "split_map", "block")
            regions = []
    return [j // 2 if dual else j for j in range(len(doc))], regions


def _rules(page, paths=None):
    """Horizontal rules long enough to separate columns of a table."""
    width = page.rect.width * 0.18
    return {
        (round(x), round(right), round((top + bottom) / 2, 1))
        for path in (paths if paths is not None else page.get_cdrawings())
        if "rect" in path
        for x, top, right, bottom in [path["rect"]]
        if bottom - top <= 1.5 and right - x >= width
    }


def _table_bands(page, paths=None):
    """Find multi-column headers and rows delimited by actual horizontal rules."""
    groups = defaultdict(list)
    for left, right, y in _rules(page, paths):
        groups[left, right].append(y)
    words = page.get_text("words", flags=0)
    for (left, right), lines in groups.items():
        lines.sort()
        if len(lines) < 3:
            continue

        def cells(y0, y1, left=left, right=right):
            return [
                w
                for w in words
                if left - 1 <= (w[0] + w[2]) / 2 <= right + 1
                and y0 < (w[1] + w[3]) / 2 < y1
                and any(c.isalnum() for c in w[4])
            ]

        headers = []
        for i in range(len(lines) - 2):
            top, bottom, following = lines[i : i + 3]
            if (i and top - lines[i - 1] < 32) or not (
                4 <= bottom - top <= 34 and following - bottom >= 4
            ):
                continue
            titles = cells(top, bottom)
            if len(titles) < 2 or len(cells(bottom, min(following, bottom + 40))) < 2:
                continue
            # A prose line between two horizontal dividers isn't a header.
            columns = sorted(titles, key=lambda w: w[0])
            if not any(b[0] - a[2] > 7 for a, b in pairwise(columns)):
                continue
            if sum(any(ch.isalpha() for ch in w[4]) for w in titles) < 2:
                continue
            yield left, right, top, "header", titles
            headers.append(i)
        if not headers:
            # Tables with vertical headers often have a rule only under the
            # header. Require a dense, wide grid before checking their rows.
            if len(lines) < 12 or lines[-1] - lines[0] < 100 or right - left < page.rect.width * 0.3:
                continue
            headers.append(-1)
        # Consecutive tables frequently share both margins. Stop each one
        # at its own last rule, leaving its translated caption out of the grid.
        for previous, following in pairwise([*headers, len(lines)]):
            rows = lines[previous+1:following]
            if len(rows) < 2:
                continue
            top, bottom = rows[:2]
            for y in rows[2:]:
                if y - bottom > 48:
                    break
                bottom = y
            data = cells(top, bottom)
            if len(data) >= 14 or sum(any(c.isdigit() for c in w[4]) for w in data) >= 2:
                yield left, right, top, "data", data


def _check_tables(bands, page, gray, issues, dual, detected, *, paired=False):
    if not bands:
        return 0, 0
    rules = _rules(page) if dual else ()
    # Count each physical cell location. A copy in another column cannot
    # substitute for a missing header on this side.
    size = page.rect
    sx, sy = gray.shape[1] / size.width, gray.shape[0] / size.height
    words = defaultdict(list)
    for w in page.get_text("words", flags=0):
        words[normalize(w[4]), round(w[1])].append(w)
    counts = Counter()
    seen = set()
    for n, (left, right, top, kind, titles) in enumerate(bands):
        # A clipped Form from the other source column can leave drawing
        # commands at the same height. Each column is checked on its own
        # sheet. Full-width tables and whole-page pairs still use both.
        if paired and (page.number % 2 == 1 and right <= size.width/2 or
                       page.number % 2 == 0 and left >= size.width/2):
            continue
        offsets = {(0, 0)}
        if dual:
            offsets = set()
            for start, end, y in rules:
                if abs(y - top) > 1.2 or abs((end - start) - (right - left)) > 1:
                    continue
                # A translated Form may contain a clipped copy of a wide
                # shared table. A visible part of its neighbor's rule is
                # not evidence for a second table outside the page.
                if start < -1 or end > size.width + 1:
                    continue
                # Clipped Form paths remain in the PDF drawing list. Count
                # only surfaces whose horizontal rule is actually painted.
                row = gray[
                    max(0, round(y * sy) - 2) : round(y * sy) + 3,
                    max(0, round(start * sx)) : round(end * sx),
                ]
                if row.size and np.max(np.mean(row < 245, axis=1)) > 0.8:
                    offsets.add((start - left, y - top))
        for dx, dy in offsets:
            detected.add(n)
            for w in titles:
                x0, y0, x1, y1 = rect = pdf.Rect(w[:4]) + (dx, dy, dx, dy)
                identity = tuple(round(x, 1) for x in rect)
                if identity in seen:
                    continue
                seen.add(identity)
                area = gray[
                    max(0, int(y0 * sy)) : math.ceil(y1 * sy), max(0, int(x0 * sx)) : math.ceil(x1 * sx)
                ]
                if not area.size or np.ptp(area) < 40:
                    emit(
                        issues,
                        "table_header" if kind == "header" else "table_cell",
                        "block",
                        page.number + 1,
                        rect,
                    )
                elif not any(
                    abs(a[0] - x0) < 1.6 and abs(a[1] - y0) < 1.6
                    for i in range(round(y0) - 2, round(y0) + 3)
                    for a in words.get((normalize(w[4]), i), ())
                ):
                    emit(
                        issues,
                        "header_text" if kind == "header" else "table_value",
                        "review",
                        page.number + 1,
                        rect,
                    )
                counts[kind] += 1
    return counts["header"], counts["data"]


def _images(doc, indices):
    """Count matching decoded images, not just their dimensions or page counts."""
    return Counter(
        image["digest"]
        for i in indices
        for image in doc[i].get_image_info(hashes=True)
        if min(image["width"], image["height"]) >= 60
        and pdf.Rect(image["bbox"]).get_area() >= doc[i].rect.get_area() * 0.012
    )


def _diagram_example(source, page, area, paths):
    """Require unchanged ink inside a diagram with separate nodes and a caption."""
    if source.rect != page.rect or source.rotation or page.rotation:
        return False
    nodes = []
    for path in paths:
        if not path.get("fill") or min(path["fill"]) > .98 or not path.get("rect"):
            continue
        rect = pdf.Rect(path["rect"])
        if rect.width < 18 or rect.height < 8 or rect.y0 > area.y1 or rect.y1 < area.y0:
            continue
        nodes.append(rect)
    if not any((a & area).get_area() >= .30 * area.get_area() and
               any(b.x1+4 <= a.x0 or a.x1+4 <= b.x0 for b in nodes) for a in nodes):
        return False
    if not any(area.y1 <= rect.y0 <= area.y1+145 and re.match(r"^Fig(?:ure)?\.?\s*\d+\b", text, re.I)
               for text, rect, _, _ in prose(source)):
        return False
    clip = area + (-.5, -.5, .5, .5)
    before = normalize(source.get_textbox(clip))
    if not before.strip() or before != normalize(page.get_textbox(clip)):
        return False

    def ink(p):
        pix = p.get_pixmap(clip=area, matrix=pdf.Matrix(2, 2), colorspace=pdf.csGRAY, annots=False)
        return np.frombuffer(pix.samples, dtype=np.uint8)

    # A previously rendered page can reuse subtly different antialiased
    # glyph edges. Test actual darkness as well as the identical text above.
    first, second = ink(source), ink(page)
    return (len(first) == len(second) and len(first) > 0
            and np.mean((first < 145) != (second < 145)) < .001
            and np.abs(first.astype(np.int16) - second).mean() < .35)


def _unchanged_prose(page, original, regions, issues, bands, source_page, paths):
    """Catch substantial English passages skipped before translation was logged."""
    source = re.sub("[^a-z]", "", normalize(original).lower())
    # The exporter deliberately keeps table bodies. These words already have
    # a separate visibility and content check. Never exempt nearby prose.
    tables = [
        pdf.Rect(left - 1, top - 1, right + 1, max(w[3] for w in words) + 1)
        for left, right, top, kind, words in bands
        if kind == "data" and words
    ]
    for x0, y0, x1, y1, block, *_ in page.get_text("blocks", flags=0):
        if len(block) < 90:
            continue
        if any(box.contains((x0, y0, x1, y1)) for box in tables):
            continue
        if regions and _side(regions[page.number], (x0 + x1) / 2, (y0 + y1) / 2) != "zh":
            continue
        for text in CHINESE.split(normalize(block).lower()):
            if len(text) < 90 or len(PROSE_VERBS.findall(text)) < 2:
                continue
            if re.search(r"^\s*\[\d+\]|\b(?:doi|arxiv|proceedings|conference|vol|isbn)\b", text):
                continue
            words = re.findall("[a-z]+", text)
            if (
                len(words) >= 22
                and len(PROSE_TERMS.intersection(words)) >= 4
                and "".join(words) in source
            ):
                rect = pdf.Rect(x0, y0, x1, y1)
                if not regions and _diagram_example(source_page, page, rect, paths):
                    emit(issues, "figure_example", "note", page.number + 1, rect)
                else:
                    emit(issues, "source_prose", "review", page.number + 1, rect)
                break


def _match_paragraphs(pages, mapping, records, issues):
    """Count each translated passage at most once, on its original source page."""
    if records is None:
        return None
    used = [set() for _ in pages]
    previous = {}
    matched = expected = out_of_order = 0
    locations = {n: [i for i, v in enumerate(mapping) if v == n] for n in set(mapping)}
    matches = {}
    translated = [(pos, row) for pos, row in enumerate(records) if row.get("decision") == "translated"]
    # A two-character heading may also occur inside a complete paragraph.
    # Assign the longest unique evidence first, then evaluate reading order
    # in source order. Never reuse the same glyph for two passages.
    for pos, row in sorted(translated, key=lambda pair: -(pair[1].get("han_count") or 0)):
        expected += 1
        source_index = int(row["page"]) - 1
        count = row.get("han_count")
        check = row.get("han_sha256")
        candidates = locations.get(source_index, [])
        first = candidates[0] + 1 if candidates else None
        if not count or not check:
            emit(issues, "no_han_check", "review", first)
            continue
        found = None
        for i in candidates:
            body = pages[i]
            for start in range(len(body) - count + 1):
                if start in used[i] or sha256(body[start : start + count].encode()).hexdigest() != check:
                    continue
                if not used[i].isdisjoint(range(start, start + count)):
                    continue
                found = (i, start)
                break
            if found:
                break
        if found is None:
            emit(issues, "missing_text", "block" if count >= 6 else "review", first)
            continue
        i, start = found
        used[i].update(range(start, start + count))
        matches[pos] = (source_index, i, start, count)
    for pos in sorted(matches):
        source_index, i, start, count = matches[pos]
        cursor = previous.get(source_index, (-1, 0))
        reversed_order = (i, start) < cursor
        previous[source_index] = max(cursor, (i, start + count))
        matched += 1
        out_of_order += int(reversed_order)
        if reversed_order:
            emit(issues, "text_order", "note", i + 1)
    return dict(expected=expected, matched=matched, reversed=out_of_order)


def _check_anchored_ink(original, page, paths, gray, issues):
    """Compare fixed callouts and short rules against painted source ink."""
    if original.rotation or page.rotation or original.rect != page.rect:
        return
    panels, bars = {}, {}
    for item in paths:
        if "rect" not in item:
            continue
        rect = pdf.Rect(item["rect"])
        color = item.get("fill")
        key = tuple(round(v) for v in rect)
        if (color and min(color) >= .69 and max(color) < .985 and rect.width > .32*page.rect.width
                and 16 < rect.height < .25*page.rect.height):
            panels[key] = rect
        elif (item.get("type") == "s" and len(item.get("items", ())) == 1 and
              5 < rect.width < 64 and rect.height < .2 and 0 < (item.get("width") or 0) < 1.25):
            bars[key] = rect
    if not bars and not panels:
        return
    if bars:
        fixed = {tuple(round(v) for v in item["rect"]) for item in page.get_cdrawings()
                 if "rect" in item and item.get("type") == "s"}
        bars = {key:rect for key,rect in bars.items() if key in fixed}
    if not bars and not panels:
        return
    pix = original.get_pixmap(matrix=pdf.Matrix(2, 2), colorspace=pdf.csGRAY, annots=False)
    source = np.frombuffer(pix.samples_mv, dtype=np.uint8).reshape(pix.height, pix.width)

    def dark(pixels, bounds):
        x, y, right, bottom = [round(2*v) for v in bounds]
        return int(np.count_nonzero(pixels[max(y,0):max(bottom,0),max(x,0):max(right,0)] < 145))

    for rect in panels.values():
        inner = rect + (2,2,-2,-2)
        text = original.get_textbox(rect)
        if len(re.findall(r"[A-Za-z]{2,}", text)) < 9:
            continue
        old = dark(source, inner)
        if old > 180 and dark(gray, inner) < .12 * old:
            emit(issues, "callout_empty", "block", page.number+1, rect)

    for x, y, right, _ in bars.values():
        upper = (x, y-7, right, y-1)
        lower = (x, y+1, right, y+7)
        if (min(dark(source, upper), dark(source, lower)) > .9*(right-x)
                and dark(gray, (x,y-1,right,y+1)) >= right-x
                and max(dark(gray, upper), dark(gray, lower)) < .2*(right-x)):
            emit(issues, "stranded_rule", "block", page.number+1, (x,y-7,right,y+7))


def _extract(source, doc, dual, issues, paragraphs):
    mapping, regions = _structure(doc, len(source), dual, issues)
    pages, normalized, raw = [], [], []
    links = dict(internal=0)
    if regions:
        links.update(routing=dict(same=0, opposite=0, shared=0, top=0, unknown=0),
                     page_starts=[],start_rects=[],shared_captions=[])
    expected_links, final_links, matched_links = 0, 0, 0
    raw_links, unresolved_source, occluding_source = 0, 0, 0
    source_map = list(range(len(source)))
    for i, original in enumerate(source):
        indices = [j for j in range(len(doc)) if mapping[j] == i]
        if not indices:
            continue
        size = body_size(original)
        paths = original.get_cdrawings()
        bands = list(_table_bands(original, paths))
        detected = set()
        before = original.get_text(flags=pdf.TEXT_MEDIABOX_CLIP)
        vertical = _vertical_margins(original) if dual else ()
        source_notes = Counter()
        original_uris = {}
        expected = _anchors(source, original, source_map, source_notes=source_notes, original_uris=original_uris)
        total = len(original.get_links())
        if total and regions:
            links["shared_captions"].extend(
                [i,n] for n in _shared_caption_links(original,doc,indices,regions,mapping))
        raw_links += total
        obscuring = source_notes["covering"]
        occluding_source += obscuring
        emit(issues,"source_link_overlay","note",indices[0]+1,count=obscuring)
        excluded = total - sum(expected.values()) - obscuring
        unresolved_source += excluded
        emit(issues, "source_link_unresolved", "note", indices[0]+1, count=excluded)
        expected = expected + expected if dual else expected
        delivered = Counter()
        copy_only = Counter()
        reconciled = {}
        paired_loss = _paired_loss(((doc[j], regions[j]) for j in indices),reconciled) if regions else Counter()
        for j in indices:
            page = doc[j]
            pix = page.get_pixmap(matrix=pdf.Matrix(2, 2), colorspace=pdf.csGRAY, annots=False)
            gray = np.frombuffer(pix.samples_mv, dtype=np.uint8).reshape(pix.height, pix.width)
            text = page.get_text(flags=pdf.TEXT_MEDIABOX_CLIP)
            _metric_roles(text, j+1, issues)
            if not dual:
                _check_anchored_ink(original, page, paths, gray, issues)
            for a, b in re.findall(r"(?<!\d)(\d+)。(\d+)(?!\d)", normalize(text)):
                if re.search(r"(?<!\d)" + a + r"\." + b + r"(?!\d)", before):
                    emit(issues, "decimal_mark", "block", j+1)
            _unchanged_prose(page, before, regions, issues, bands, original, paths)
            if (not gray.size or np.ptp(gray) < 10) and (before.strip() or original.get_images()):
                emit(issues, "blank", "block", j + 1)
            if (
                abs(page.rect.width - original.rect.width) > 1
                or page.rect.height + 1 < original.rect.height
            ):
                emit(issues, "page_geometry", "review", j + 1)
            if before.strip() and len(before) > 240 and not text.strip():
                emit(issues, "text_layer", "block", j + 1)
            han, sizes, unknown, reordered = geometry(page, gray, issues, regions[j] if regions else ())
            if regions:
                _shared_ink_conflicts(page,regions[j],issues)
                _vertical_duplicates(page,vertical,issues)
            # A text trace includes characters outside the clip of a reused
            # form. Compare the same bounded text extraction on both sides.
            unknown = text.count("\ufffd")
            copy_only.update(reordered)
            copy_only.update(split_measurements(page,before,issues))
            spacing = typography(page, gray, size, issues, original)
            paired = bool(regions and {"en", "zh"} <= {k for k, _ in regions[j]})
            cells, body_words = _check_tables(bands, page, gray, issues, dual, detected, paired=paired)
            delivered += _anchors(doc, page, mapping, issues, regions=regions, links=links,
                                  original_uris=original_uris)
            raw.append(text)
            normalized.append(key_text(text))
            pages.append(
                dict(
                    page=j + 1,
                    source=i + 1,
                    han=han,
                    unknown=unknown,
                    body=size,
                    headers=cells,
                    data_words=body_words,
                    font=sizes.most_common(1)[0][0] if sizes else None,
                    spacing=spacing,
                    size=box_tuple(page.rect),
                )
            )
        if (not any(pages[j]["han"] for j in indices) and
                any(i["code"]=="source_prose" and i["page"]-1 in indices for i in issues)):
            # Logged paragraphs cannot witness a chapter that was never sent.
            emit(issues, "page_untranslated", "block", indices[0]+1)
        if len(detected) < len(bands):
            emit(issues, "table_missing", "review", indices[0] + 1, count=len(bands) - len(detected))
        missing = sum((expected - delivered).values())
        paired = sum((expected & delivered).values())
        expected_links += sum(expected.values())
        final_links += sum(delivered.values())
        matched_links += paired
        emit(issues, "link_missing", "review", indices[0] + 1, count=missing)
        emit(issues, "link_extra", "note", indices[0] + 1, count=sum((delivered - expected).values()))
        missing_images = _images(source, [i]) - _images(doc, indices)
        emit(issues, "image_loss", "review", indices[0] + 1, count=sum(missing_images.values()))
        inspect_unknown(indices, [p["unknown"] for p in pages], before.count("\ufffd"), issues)
        numbers = measurements(before)
        delivered_text = "\n".join(raw[n] for n in indices)
        lost = numbers - measurements(delivered_text) - copy_only
        decades = equivalent_decades(before, delivered_text) & lost if lost else Counter()
        lost -= decades
        emit(issues, "equivalent_decade", "note", indices[0]+1,
             count=sum((decades | reconciled.get("equivalent_decade",Counter())).values()))
        distributed = paired_quantities(before,delivered_text) & lost if lost else Counter()
        lost -= distributed
        emit(issues,"shared_quantity","note",indices[0]+1,
             count=sum((distributed | reconciled.get("shared_quantity",Counter())).values()))
        unpainted = _unpainted_values(original, lost)
        lost -= unpainted
        emit(issues, "unpainted_source_value", "note", indices[0]+1, count=sum(unpainted.values()))
        _quantity_issues(issues, "numeric_loss", indices[0]+1, lost, before)
        side_only = (paired_loss & numbers) - lost - copy_only - unpainted
        _quantity_issues(issues, "translated_numeric_loss", indices[0]+1, side_only, before)

    def outline(document, order):
        return [
            (depth, name, order[dest - 1] if 0 < dest <= len(order) else None)
            for depth, name, dest in document.get_toc()
        ]

    if outline(source, source_map) != outline(doc, mapping):
        emit(issues, "outline", "review")
    if not dual and source.get_page_labels() != doc.get_page_labels():
        emit(issues, "labels", "review")
    if dual and any(i >= len(source) or doc[j].get_label() !=
                    (source[i].get_label() or str(i+1)) + "ab"[j % 2]
                    for j, i in enumerate(mapping)):
        emit(issues, "labels", "review")
    if doc.is_repaired:
        emit(issues, "repaired", "review")
    coverage = _match_paragraphs(normalized, mapping, paragraphs, issues)
    # This is a local heat map. Never average it to get the file score.
    for info in pages:
        flags = [a for a in issues if a["page"] == info["page"]]
        info["layout"] = max(
            0,
            100
            - sum(
                {"block": 65, "review": 18, "note": 3}[a["severity"]]
                for a in flags
                if a["code"] in LAYOUT
            ),
        )
    links.update(
        source_total=raw_links, source_unresolved=unresolved_source,source_overlay=occluding_source,
        expected=expected_links,
        matched=matched_links,
        missing=expected_links - matched_links,
        final=final_links,
    )
    if raw_links and not expected_links:
        emit(issues, "unverified_navigation", "block", count=raw_links)
    paired = [i + 1 for i, boxes in enumerate(regions) if {"en", "zh"} <= {kind for kind, _ in boxes}]
    return dict(
        pages=pages, source_pages=len(source), coverage=coverage, selection_pages=paired, links=links
    )


LAYOUT = {
    "title_duplicate",
    "expanded_glyph",
    "page_untranslated",
    "caption_duplicate",
    "stranded_rule",
    "callout_empty",
    "decimal_mark",
    "collision",
    "folio_overlap",
    "cross_layer_ink",
    "vertical_intrusion",
    "split_measurement",
    "tech_identifier",
    "clipped",
    "invisible",
    "blank",
    "line_start",
    "punctuation",
    "small_body",
    "paragraph_gap",
    "tight_lines",
    "split_order",
    "page_geometry",
    "placeholder",
    "text_layer",
    "orphan_suffix",
    "orphan_result",
    "table_header",
    "header_text",
    "table_cell",
    "table_value",
}


def inspect(source, output, *, dual=False, paragraphs=None):
    src, dst = Path(source), Path(output)
    if src.samefile(dst):
        raise ValueError("Source and output must be different files")
    issues = []
    result = dict(
        source=checksum(src),
        pdf=checksum(dst),
        source_bytes=src.stat().st_size,
        bytes=dst.stat().st_size,
        dual=dual,
        issues=issues,
        pages=[],
    )
    with pdf.open(src) as before:
        if not before.is_pdf or not len(before) or before.needs_pass:
            raise ValueError("Source is not an accessible PDF")
        try:
            with pdf.open(dst) as after:
                if not after.is_pdf or not len(after) or after.needs_pass:
                    emit(issues, "unreadable", "block")
                else:
                    result.update(_extract(before, after, dual, issues, paragraphs))
        except (pdf.FileDataError, pdf.EmptyFileError):
            emit(issues, "unreadable", "block")
    return result


def _retained_paragraphs(report, event):
    """Use the final distinct failure count, including post-typesetting rollbacks."""
    failed = event.get("failed_paragraphs")
    if not event.get("degraded") or type(failed) is not int or failed <= 0:
        return
    coverage = report.get("coverage")
    written = event.get("translated_paragraphs")
    if coverage is not None:
        coverage["retained"] = failed
        # Classification may already include paragraphs reverted at layout
        # time. Never add the same failure to the denominator twice.
        if type(written) is int and written >= 0:
            coverage["expected"] = max(coverage["expected"], written + failed)
            coverage["matched"] = min(coverage["matched"], written)
    located = set()
    for row in event.get("failures") or ():
        page, number = row.get("page"), row.get("paragraph")
        if (type(page) is not int or page < 1 or type(number) is not int or number < 1
                or (page, number) in located):
            continue
        located.add((page, number))
        emit(report["issues"], "retained_source", "block", 2*page - 1 if report["dual"] else page)
        report["issues"][-1].update(source_page=page, paragraph=number)
        if len(located) == failed:
            break
    # The job summary only lists the first twenty locations.
    emit(report["issues"], "retained_source", "block", count=failed-len(located))


def apply_log_warnings(report, events):
    """A shared caption can appear twice, masking a missing original hotspot."""
    names = {
        "split_navigation_unresolved": "anchor_unresolved",
        "split_navigation_fallback": "target_fallback",
    }
    for item in events:
        if item.get("event") == "job_finished":
            _retained_paragraphs(report, item)
            continue
        code = names.get(item.get("event"))
        if not code:
            continue
        index = item.get("source_index")
        page = 1 + index * (2 if report["dual"] else 1) if type(index) is int else None
        if (code == "anchor_unresolved" and item.get("side") == "en"
                and item.get("reason") == "anchor_unmapped" and report["dual"]
                and [index,item.get("link_index")] in report.get("links",{}).get("shared_captions",())):
            emit(report["issues"], "shared_caption_link", "note", page)
            continue
        emit(report["issues"], code, "review", page)


def logged_evidence(path):
    records = None
    navigation = []
    with Path(path).open(encoding="utf-8-sig") as src:
        for line in src:
            if line.strip():
                event = json.loads(line)
                if event.get("event") == "paragraph_classification":
                    records = event["paragraphs"]
                elif event.get("event") in ("split_navigation_unresolved", "split_navigation_fallback",
                                           "job_finished"):
                    navigation.append(event)
    if records is None:
        raise ValueError("Missing paragraph_classification")
    return records, navigation


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("report", type=Path)
    cli.add_argument("--dual", action="store_true")
    cli.add_argument("--log", type=Path)
    args = cli.parse_args(argv)
    if args.report.suffix.lower() != ".json" or any(
        f and (args.report.resolve() == f.resolve() or args.report.exists() and args.report.samefile(f))
        for f in (args.source, args.output, args.log)
    ):
        cli.error("Report must be a separate JSON file")
    records, navigation = logged_evidence(args.log) if args.log else (None, [])
    result = inspect(args.source, args.output, dual=args.dual, paragraphs=records)
    apply_log_warnings(result, navigation)
    args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(dict(pages=len(result["pages"]), issues=Counter(i["code"] for i in result["issues"])))
    )


if __name__ == "__main__":
    main()
