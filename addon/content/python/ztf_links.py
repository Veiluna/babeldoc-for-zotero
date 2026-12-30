"""Restore hyperlinks in a BabelDOC monolingual PDF.

BabelDOC rebuilds pages with show_pdf_page and never copies link annotations.
This helper reads every source link, locates the corresponding citation text
on the re-typeset page, inserts a new annotation at the actual translated
text, and writes a mapping file that the future bilingual output (#19) can
reuse.  It depends only on PyMuPDF and the standard library.
"""

from __future__ import annotations

import json
import math
import os
import re
import struct
import sys
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable

import pymupdf

_DIRECTORY = str(Path(__file__).resolve().parent)
if _DIRECTORY not in sys.path:
    sys.path.insert(0, _DIRECTORY)
import ztf_timing as timing


MAPPING_VERSION = 1

KIND_NONE = 0
KIND_GOTO = 1
KIND_URI = 2
KIND_LAUNCH = 3
KIND_NAMED = 4
KIND_GOTOR = 5
_KIND_NAMES = {0: "none", 1: "goto", 2: "uri", 3: "launch", 4: "named", 5: "gotor"}

_BRACKET_RE = re.compile(r"\[\s*(\d{1,4})\s*\]")
_PAREN_RE = re.compile(r"\(\s*(\d{1,4}[a-zA-Z]?)\s*\)")
_LABELLED_NUMBER_RE = re.compile(
    r"(?i)\b(Fig(?:ure)?|Table|Tab|Eq(?:uation)?|Sec(?:tion)?)\.?\s*"
    r"\(?(\d{1,4}[a-zA-Z]?(?:\([a-zA-Z0-9]+\))?)\)?"
)
_NUMBER_RE = re.compile(r"(?<![\w.])(\d{1,4}(?:\([a-zA-Z0-9]+\))?[a-zA-Z]?)(?![\w])")
# 复合编号（3.1、3.4.2、12.1）；链接矩形有时只覆盖其中一段（".1" 或 "3"）。
_COMPOUND_NUMBER_RE = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){1,3})(?![\w.])")
# 引用簇（[4, 7, 18] / (4, 7, 18)），用于按同段顺序配对数字引用。
_CITATION_GROUP_RE = re.compile(r"[\[［(（]\s*\d{1,4}(?:\s*[,;，；]\s*\d{1,4})+\s*[\]］)）]")
_SQUARE_CITATION_RE = re.compile(r"[\[［]\s*\d{1,4}(?:\s*[,;，；]\s*\d{1,4})*\s*[\]］]")
_ROMAN_RE = re.compile(r"(?<![\w.])([IVXLCDM]{1,7})(?![\w])")
_ORCID_RE = re.compile(r"^https?://orcid\.org/", re.I)
_MEANINGFUL_TEXT_RE = re.compile(r"[0-9A-Za-z\u00C0-\u024F]")
_SENTENCE_PUNCTUATION = ".,;:)]}、，。；：）】》"
_AUTHOR_YEAR_RE = re.compile(
    r"\b([A-Z][A-Za-zÀ-ž'’-]+)(?:\s+(?:et\s+al\.?|(?:and|&)\s+[A-Z][A-Za-zÀ-ž'’-]+)"
    r"\s*,?\s*\(?|\s*[,（(]\s*)((?:19|20)\d{2}[a-z]?)\b")


class _PageCache:
    """One restore_links document lifetime; only link annotations may change.

    Textbox uses the default flags=0 TextPage, NOT TEXTFLAGS_RAWDICT. Cache the
    native JM_copy_rectangle character/bbox inputs, including zero-width spans
    that extractRAWDICT can omit, then keep its overlap and original line order.
    Clipped rawdict remains a native extraction, memoized only for identical clips.
    """

    def __init__(self):
        self.pages = {}

    def get(self, page, name, *args):
        data = self.pages.setdefault(page.number, {})
        if name == 'get_textbox':
            if 'textbox' not in data:
                textpage = page.get_textpage()
                lines = []
                # These are the same native inputs/helpers used by PyMuPDF
                # 1.28.2 JM_copy_rectangle; do not pass through RAWDICT's filters.
                for block in textpage.this:
                    if block.m_internal.type != pymupdf.mupdf.FZ_STEXT_BLOCK_TEXT:
                        continue
                    for line in block:
                        chars = []
                        for char in line:
                            box = pymupdf.JM_char_bbox(line, char)
                            value = pymupdf.PyUnicode_DecodeRawUnicodeEscape(
                                pymupdf.make_escape(char.m_internal.c))
                            chars.append((value, (box.x0, box.y0, box.x1, box.y1)))
                        lines.append(chars)
                data['textbox'] = lines
            lines = data['textbox']
            rect = pymupdf.Rect(args[0])
            # JM_rect_from_py converts query coordinates to MuPDF float32.
            x0, y0, x1, y1 = struct.unpack('4f', struct.pack('4f', *rect))
            result = []
            for line in lines:
                text = ''.join(value
                               for value, (a, b, c, d) in line
                               if not (x0 >= c or y0 >= d or x1 <= a or y1 <= b))
                if text:
                    result.append(text)
            return '\n'.join(result)
        if name == 'get_text':
            option, region = args
            key = (name, option, tuple(region))
            if key not in data:
                data[key] = page.get_text(option, clip=region)
        else:
            key = name
            if key not in data:
                data[key] = getattr(page, name)()
        return data[key]


def _page_extract(page, name, *args):
    cache = getattr(page.parent, '_ztf_link_cache', None)
    if cache is not None:
        return cache.get(page, name, *args)
    if name == 'get_text':
        return page.get_text(args[0], clip=args[1])
    return getattr(page, name)(*args)


def _as_rect(value: Any) -> pymupdf.Rect:
    if isinstance(value, pymupdf.Rect):
        return pymupdf.Rect(value)
    return pymupdf.Rect(*[float(part) for part in value])


def _rect_list(rect: Any) -> list[float]:
    rect = pymupdf.Rect(rect)
    return [round(float(rect.x0), 3), round(float(rect.y0), 3),
            round(float(rect.x1), 3), round(float(rect.y1), 3)]


def _point_list(point: Any) -> list[float]:
    point = pymupdf.Point(point)
    return [round(float(point.x), 3), round(float(point.y), 3)]


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _valid_point(value: Any) -> bool:
    try:
        point = pymupdf.Point(value)
    except (TypeError, ValueError, IndexError):
        return False
    return _finite(point.x) and _finite(point.y)


def _page_text_rect(page: Any) -> pymupdf.Rect:
    """Unrotated CropBox-relative text area (text/link insertion space)."""
    crop = page.cropbox
    return pymupdf.Rect(0.0, 0.0, float(crop.width), float(crop.height))


def _visible_rect_to_unrotated(rect: Any, page: Any) -> pymupdf.Rect:
    """Convert a Page.get_links() rectangle to text coordinates.

    get_links returns the visible page space (rotation applied); text
    extraction, paragraph boxes and insert_link use unrotated space.
    CropBox offsets are already common to both coordinate systems.
    """
    return pymupdf.Rect(rect) * page.derotation_matrix


def _visible_point_to_unrotated(point: Any, page: Any) -> pymupdf.Point:
    return pymupdf.Point(point) * page.derotation_matrix


def _unrotated_rect_to_pdf(rect: Any, page: Any) -> pymupdf.Rect:
    """Unrotated CropBox-relative text rect -> PDF annotation user space."""
    rect = pymupdf.Rect(rect)
    crop = page.cropbox
    media = page.mediabox
    x0 = rect.x0 + crop.x0
    x1 = rect.x1 + crop.x0
    y0 = media.y1 - (rect.y1 + crop.y0)
    y1 = media.y1 - (rect.y0 + crop.y0)
    return pymupdf.Rect(x0, y0, x1, y1)


def _unrotated_point_to_pdf(point: Any, page: Any) -> pymupdf.Point:
    point = pymupdf.Point(point)
    crop = page.cropbox
    media = page.mediabox
    return pymupdf.Point(point.x + crop.x0, media.y1 - (point.y + crop.y0))


def _number_text(value: float) -> str:
    return ("%.4f" % float(value)).rstrip("0").rstrip(".") or "0"


def _pdf_rect_string(rect: Any) -> str:
    rect = pymupdf.Rect(rect)
    return "[{} {} {} {}]".format(*[_number_text(value) for value in
                                    (rect.x0, rect.y0, rect.x1, rect.y1)])


def _normalized_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text or "").split())


def _preview(text: str, limit: int = 60) -> str:
    return _normalized_text(text)[:limit]


def _is_citation_number(text: str) -> bool:
    return bool(re.fullmatch(r"\d{1,4}(?:\([a-zA-Z0-9]+\))?[a-zA-Z]?", text or ""))


def _label_from_line(line: str) -> str:
    labelled = _LABELLED_NUMBER_RE.search(line or "")
    if not labelled:
        return ""
    label = labelled.group(1).lower()
    if label.startswith("fig"):
        return "figure"
    if label.startswith("tab"):
        return "table"
    if label.startswith("eq"):
        return "equation"
    if label.startswith("sec"):
        return "section"
    return ""


def _compound_from_under_or_line(under: str, line: str) -> str:
    """Recover a full compound number (3.1) even when the link rect clips it ('.1')."""
    match = _COMPOUND_NUMBER_RE.search(under or "")
    if match:
        return match.group(1)
    fragment = re.sub(r"\D", "", under or "")
    if not fragment:
        return ""
    for candidate in _COMPOUND_NUMBER_RE.finditer(line or ""):
        digits = candidate.group(1).replace(".", "")
        if fragment in digits and len(digits) <= len(fragment) + 2:
            return candidate.group(1)
    return ""


def _anchor_from_text(under: str, line: str) -> dict[str, Any]:
    """Describe the source clickable anchor from the text under/around it.

    The complete text under the link rect wins.  Compound numbers are recovered
    from the surrounding line when the rectangle only covers a fragment
    ( ".1" or "3" of "3.1"), and citation groups keep the number order.
    """
    under = _normalized_text(under)
    line = _normalized_text(line)
    bare = under.strip(_SENTENCE_PUNCTUATION).strip()

    # "Figure 3" names the same number as its clickable text even when the
    # same line band also mentions "Sect. 3.1"; it must not become "3.1".
    labelled_near = _LABELLED_NUMBER_RE.search(line)
    bare_number = re.fullmatch(r"(\d{1,4})", bare or "")
    if (
        labelled_near
        and bare_number
        and labelled_near.group(2).split("(")[0] == bare_number.group(1)
        # "Section 3.1" keeps its compound tail right after the captured "3".
        and line[labelled_near.end():labelled_near.end() + 1] != "."
    ):
        number = labelled_near.group(2)
        return {"type": "number", "text": number, "number": number,
                "label": _label_from_line(line), "context": line[:160]}

    compound = _compound_from_under_or_line(under, line)
    if compound and not _english_prose_around(under, compound):
        return {"type": "number", "text": compound, "number": compound,
                "label": _label_from_line(line), "context": line[:160]}

    bracket = _BRACKET_RE.search(under)
    if bracket and not _MEANINGFUL_TEXT_RE.search(
            under.replace(bracket.group(0), "").strip(_SENTENCE_PUNCTUATION)):
        return {"type": "bracket", "text": "[%s]" % bracket.group(1),
                "number": bracket.group(1), "label": "reference"}

    paren = _PAREN_RE.search(under)
    if paren and not _MEANINGFUL_TEXT_RE.search(
            under.replace(paren.group(0), "").strip(_SENTENCE_PUNCTUATION)):
        return {"type": "paren", "text": "(%s)" % paren.group(1),
                "number": paren.group(1), "label": "equation"}

    if bare and _is_citation_number(bare):
        return {"type": "number", "text": bare, "number": bare,
                "label": _label_from_line(line)}

    labelled = _LABELLED_NUMBER_RE.search(line)
    if labelled:
        token = labelled.group(2)
        if re.fullmatch(r"(?:Fig(?:ure)?|Tab(?:le)?|Eq(?:uation)?|Sec(?:tion)?)\.?", under, re.I):
            return {"type": "label", "text": under, "number": token,
                    "label": _label_from_line(line)}
        number = _NUMBER_RE.search(under)
        if number and _is_citation_number(number.group(1)):
            token = number.group(1)
        return {"type": "number", "text": token, "number": token,
                "label": _label_from_line(line)}

    roman = _ROMAN_RE.search(under)
    if roman:
        return {"type": "roman", "text": roman.group(1), "number": roman.group(1),
                "label": "section"}

    number = _NUMBER_RE.search(under)
    if not number:
        # A superscript citation rect can clip the preceding letter, so the
        # extracted text reads "t10" for "strategy 10".  Accept a trailing
        # digit run in that case, but only for short clickable text.
        if len(under) <= 12:
            number = re.search(r"(?<![0-9])(\d{1,4})\s*$", under)
    if number:
        return {"type": "number", "text": number.group(1), "number": number.group(1),
                "label": ""}

    text = bare or under.strip()
    if text:
        return {"type": "text", "text": text, "number": "", "label": "",
                "context": line[:160]}
    return {"type": "graphics", "text": "", "number": "", "label": ""}


def _english_prose_around(under: str, compound: str) -> bool:
    """Whether the link rect holds English prose besides the compound number.

    A clipped fragment such as ".1" or a Chinese prefix such as "第3.1节" is
    not prose; it still belongs to the compound number anchor.
    """
    remainder = under.replace(compound, " ", 1)
    remainder = re.sub(r"[\d\s.]+", " ", remainder).strip(_SENTENCE_PUNCTUATION).strip()
    return bool(re.search(r"[A-Za-z]{2,}", remainder))


def _anchor_from_uri(under: str, uri: str) -> dict[str, Any]:
    under = _normalized_text(under)
    # 窄行距脚注的链接框常碰到上下行。必须实际看到完整地址，才按地址找。
    if (uri.startswith(("https://", "http://")) and uri in under
            and re.search(re.escape(uri) + r"(?=$|\s|[)）])", under)):
        under = uri
    bracket = _BRACKET_RE.fullmatch(under)
    if bracket:
        return {"type": "bracket", "text": "[%s]" % bracket.group(1),
                "number": bracket.group(1), "label": "reference"}
    paren = _PAREN_RE.fullmatch(under)
    if paren:
        return {"type": "paren", "text": "(%s)" % paren.group(1),
                "number": paren.group(1), "label": "equation"}
    if _ORCID_RE.match(uri) or not _MEANINGFUL_TEXT_RE.search(under):
        return {"type": "graphics", "text": "", "number": "", "label": "graphics"}
    text = under.strip().rstrip(_SENTENCE_PUNCTUATION)
    if not text or len(text) < 4:
        return {"type": "graphics", "text": "", "number": "", "label": "graphics"}
    return {"type": "text", "text": text, "number": "", "label": "url"}


def _line_context(page: Any, rect: pymupdf.Rect) -> str:
    band = pymupdf.Rect(max(0.0, rect.x0 - 160), rect.y0 - 2,
                        min(_page_text_rect(page).x1, rect.x1 + 160), rect.y1 + 2)
    try:
        return _page_extract(page, 'get_textbox', band)
    except Exception:
        return ""


def _centered_link_text(page, rect):
    """Read only glyphs whose centres lie in a single printed line of the link."""
    raw = _page_extract(page, "get_text", "rawdict", _page_text_rect(page))
    hit = None
    for block in raw.get("blocks", ()):
        for line in block.get("lines", ()):
            if not rect.intersects(line["bbox"]):
                continue
            chars = [c for span in line["spans"] for c in span["chars"]]
            inside = [i for i, ch in enumerate(chars)
                      for x, y, x2, y2 in (ch["bbox"],)
                      if rect.x0 <= (x+x2)/2 <= rect.x1 and rect.y0 <= (y+y2)/2 <= rect.y1]
            if not inside:
                continue
            under = "".join(c["c"] for c in chars[inside[0]:inside[-1]+1]).strip(" \t,.()[];:")
            if not under:
                continue
            if hit is not None:
                return None
            line_text = "".join(c["c"] for c in chars)
            preceding = "".join(c["c"] for c in chars[:inside[0]])
            label = re.search(r"\b(Fig(?:ure)?|Tab(?:le)?|Sec(?:tion)?|Appendix|Proposition)s?\.?"
                              r"\s*(?:[A-Z\d.]+(?:,\s*|\s+and\s+))*$", preceding, re.I)
            kind = ""
            if label:
                kind = {"fig": "figure", "tab": "table", "sec": "section",
                        "app": "section", "pro": "proposition"}[label[1][:3].lower()]
            cluster = None
            if under.isdigit():
                cursor = len(preceding)
                stop = cursor + sum(len(c["c"]) for c in chars[inside[0]:inside[-1]+1])
                for group in _SQUARE_CITATION_RE.finditer(line_text):
                    if not (cursor < group.end() and group.start() < stop):
                        continue
                    digits = list(re.finditer(r"\d+", group[0]))
                    selected = [i for i, d in enumerate(digits) if d[0] == under
                                and cursor <= group.start()+d.start() and group.start()+d.end() <= stop]
                    if len(selected) == 1:
                        cluster = {"numbers": [int(d[0]) for d in digits],
                                   "index": selected[0], "text": group[0], "square": True}
                    break
            hit = _normalized_text(under), _normalized_text(line_text), kind, cluster
    return hit


def horizontal_destination(doc, name, page, x, y):
    """Return true only for a real /FitH top on the independently resolved page."""
    if (type(page) is not int or page < 0 or _finite(x) or not _finite(y)
            or not isinstance(name, str)):
        return False
    try:
        target = doc[page]
        if target.rotation or not 0 <= y <= target.rect.height:
            return False
        mu = pymupdf.mupdf
        entry = mu.pdf_lookup_dest(mu.pdf_document_from_fz_document(doc.this), mu.pdf_new_text_string(name))
        if mu.pdf_is_dict(entry):
            entry = mu.pdf_dict_gets(entry, "D")
        if (not mu.pdf_is_array(entry) or mu.pdf_array_len(entry) != 3
                or mu.pdf_to_num(mu.pdf_array_get(entry, 0)) != target.xref
                or mu.pdf_to_name(mu.pdf_array_get(entry, 1)) != "FitH"):
            return False
        top = mu.pdf_array_get(entry, 2)
        if not mu.pdf_is_number(top):
            return False
        point = pymupdf.Point(0, mu.pdf_to_real(top)) * target.transformation_matrix
        return abs(point.y-y) < .1
    except (AttributeError, IndexError, TypeError, ValueError, RuntimeError):
        return False


def _resolve_destination(doc: Any, link: dict[str, Any]) -> dict[str, Any]:
    """Resolve a source destination without trusting named-dest coordinates."""
    kind = int(link.get("kind", KIND_NONE))
    if kind == KIND_URI:
        uri = str(link.get("uri") or "")
        if not uri:
            return {"type": "invalid", "reason": "empty_uri"}
        return {"type": "uri", "uri": uri}
    if kind == KIND_GOTOR:
        return {"type": "unsupported", "reason": "external_file_link"}
    if kind == KIND_LAUNCH:
        return {"type": "unsupported", "reason": "launch_link"}
    if kind not in (KIND_GOTO, KIND_NAMED):
        return {"type": "unsupported", "reason": "link_kind_%s" % _KIND_NAMES.get(kind, kind)}

    nameddest = link.get("nameddest")
    if not nameddest and kind == KIND_NAMED:
        raw_to = link.get("to")
        if isinstance(raw_to, str):
            nameddest = raw_to
    if nameddest:
        try:
            pno, x, y = doc.resolve_link("#nameddest=%s" % nameddest)
        except Exception:
            pno, x, y = -1, float("nan"), float("nan")
        if isinstance(pno, int) and pno >= 0 and _finite(x) and _finite(y):
            return {"type": "goto", "page": pno, "point": [float(x), float(y)],
                    "nameddest": str(nameddest)}
        if horizontal_destination(doc, nameddest, pno, x, y):
            return {"type": "goto", "page": pno, "point": [0.0, float(y)],
                    "nameddest": nameddest, "fit_width": True}
        return {"type": "invalid", "reason": "named_destination_unresolved",
                "nameddest": str(nameddest)}

    pno = link.get("page", -1)
    point = link.get("to")
    if isinstance(pno, int) and pno >= 0 and _valid_point(point):
        try:
            target_page = doc[pno]
            unrotated = _visible_point_to_unrotated(point, target_page)
        except Exception:
            return {"type": "invalid", "reason": "target_page_unavailable"}
        return {"type": "goto", "page": pno, "point": _point_list(unrotated)}
    return {"type": "invalid", "reason": "missing_destination"}


def _paragraph_box(paragraph: dict[str, Any]) -> pymupdf.Rect | None:
    box = paragraph.get("source_box") or paragraph.get("output_box")
    if not box:
        return None
    try:
        return _as_rect(box)
    except (TypeError, ValueError):
        return None


def _find_source_paragraph(rect: pymupdf.Rect, page_index: int,
                           paragraphs: list[dict[str, Any]]) -> dict[str, Any] | None:
    best = None
    best_score = 0.0
    center = pymupdf.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)
    for paragraph in paragraphs:
        if paragraph.get("source_page") != page_index:
            continue
        box = _paragraph_box(paragraph)
        if box is None:
            continue
        inter = pymupdf.Rect(rect) & box
        area = max(0.0, inter.width) * max(0.0, inter.height)
        if area <= 0:
            continue
        score = area / max(1.0, rect.width * rect.height)
        if box.contains(center):
            score += 1.0
        if score > best_score:
            best_score = score
            best = paragraph
    return best if best_score >= 0.35 else None


def _find_target_paragraph(point: list[float] | None, page_index: int,
                           paragraphs: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not point:
        return None
    x, y = float(point[0]), float(point[1])
    best = None
    best_area = float("inf")
    for paragraph in paragraphs:
        if paragraph.get("source_page") != page_index:
            continue
        box = _paragraph_box(paragraph)
        if box is None:
            continue
        if box.x0 - 3 <= x <= box.x1 + 3 and box.y0 - 8 <= y <= box.y1 + 3:
            area = max(0.0, box.width) * max(0.0, box.height)
            if area < best_area:
                best_area = area
                best = paragraph
    return best


def _paragraph_text_bbox(paragraph: dict[str, Any]) -> pymupdf.Rect | None:
    box = paragraph.get("output_text_bbox") or paragraph.get("output_box")
    if not box:
        return None
    try:
        return _as_rect(box)
    except (TypeError, ValueError):
        return None


def _region_for_link(paragraph: dict[str, Any] | None, page: Any) -> pymupdf.Rect:
    if paragraph is not None:
        box = _paragraph_text_bbox(paragraph)
        if box is not None and box.width > 0 and box.height > 0:
            return pymupdf.Rect(box.x0 - 2, box.y0 - 2, box.x1 + 2, box.y1 + 2) & _page_text_rect(page)
    return _page_text_rect(page)


def _text_chars(page: Any, region: pymupdf.Rect) -> list[tuple[str, pymupdf.Rect]]:
    # Reference targets repeatedly search the same full bibliography page.
    # Reuse the decoded glyph rectangles within this read-only document.
    # Matching routines take a copy before expanding a rectangle.
    cache = getattr(getattr(page, "parent", None), "_ztf_link_cache", None)
    data = cache.pages.setdefault(page.number, {}) if cache is not None else None
    key = ("text_chars", tuple(region))
    if data is not None and key in data:
        return data[key]
    chars: list[tuple[str, pymupdf.Rect]] = []
    try:
        raw = _page_extract(page, 'get_text', 'rawdict', region)
    except Exception:
        return chars
    for block in raw.get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for char in span.get("chars", []):
                    value = char.get("c", "")
                    box = char.get("bbox")
                    if not value or not box:
                        continue
                    try:
                        chars.append((value, pymupdf.Rect(box)))
                    except (TypeError, ValueError):
                        continue
    if data is not None:
        data[key] = chars
    return chars


def _token_pattern(token: str) -> re.Pattern[str]:
    token = unicodedata.normalize("NFKC", token or "")
    parts = []
    for char in token:
        if char.isspace():
            continue
        if char == "[":
            parts.append(r"[\[\uFF3B]")
        elif char == "]":
            parts.append(r"[\]\uFF3D]")
        elif char == "(":
            parts.append(r"[(（]")
        elif char == ")":
            parts.append(r"[)）]")
        else:
            parts.append(re.escape(char))
    body = r"\s*".join(parts)
    if not body:
        return re.compile(r"(?!x)x")
    if _is_citation_number(token) and not token.startswith(("[", "(")):
        # A leading dot is part of a longer number ("3.1"); matching its tail
        # would let a citation for "1" steal the "1" of "3.1".
        return re.compile(r"(?<![0-9A-Za-z._])" + body + r"(?![0-9A-Za-z_])")
    return re.compile(body, re.I)


def _match_rects(chars: list[tuple[str, pymupdf.Rect]], pattern: re.Pattern[str],
                 limit: int = 40) -> list[dict[str, Any]]:
    if not chars:
        return []
    text = "".join(value for value, _ in chars)
    matches = []
    for match in pattern.finditer(text):
        boxes = [chars[index][1] for index in range(match.start(), match.end())]
        if not boxes:
            continue
        rect = pymupdf.Rect(boxes[0])
        for box in boxes[1:]:
            rect |= box
        if rect.width <= 0.2 or rect.height <= 0.2:
            continue
        matches.append({"rect": rect, "start": match.start(), "end": match.end()})
        if len(matches) >= limit:
            break
    return matches


def _reading_order(matches: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(matches, key=lambda item: (round(item["rect"].y0, 1), item["rect"].x0))


def _find_cluster_rect(page: Any, region: pymupdf.Rect,
                       cluster: dict[str, Any]) -> pymupdf.Rect | None:
    """Locate the Nth number inside a citation cluster such as [4, 7, 18]."""
    numbers = [int(value) for value in (cluster.get("numbers") or [])]
    index = int(cluster.get("index") or 0)
    if not numbers or index >= len(numbers):
        return None
    chars = _text_chars(page, region)
    if not chars:
        return None
    text = "".join(value for value, _ in chars)
    found = None
    pattern = _SQUARE_CITATION_RE if cluster.get("square") else _CITATION_GROUP_RE
    for match in pattern.finditer(text):
        group_numbers = [int(value) for value in re.findall(r"\d{1,4}", match.group(0))]
        if group_numbers != numbers:
            continue
        digits = list(re.finditer(r"\d{1,4}", text[match.start():match.end()]))
        if index >= len(digits):
            continue
        number_match = digits[index]
        start = match.start() + number_match.start()
        end = match.start() + number_match.end()
        boxes = [chars[i][1] for i in range(start, min(end, len(chars)))]
        if not boxes:
            continue
        rect = pymupdf.Rect(boxes[0])
        for box in boxes[1:]:
            rect |= box
        if rect.width > 0.2 and rect.height > 0.2:
            if found is not None:
                # 同一文献组出现了两次，交给逐编号的阅读顺序消歧。
                return None
            found = rect
    return found


def _latin_letters(value):
    # PDF producers may put the accent before its letter or use a
    # standalone diaeresis / cedilla. Keep each glyph's original box.
    return (c for c in unicodedata.normalize("NFKD", value)
            if not "\u02b0" <= c <= "\u036f")


def _anchor_match_candidates(page: Any, anchor: dict[str, Any],
                             region: pymupdf.Rect) -> list[dict[str, Any]]:
    if anchor.get("type") == "graphics":
        return []
    token = str(anchor.get("text") or "")
    if not token:
        return []
    chars = _text_chars(page, region)
    if anchor.get("type") == "label":
        labels = {"figure": r"Fig(?:ure)?\.?|图", "table": r"Tab(?:le)?\.?|表",
                  "equation": r"Eq(?:uation)?\.?|公式|式", "section": r"Sec(?:tion)?\.?|节"}
        label = labels.get(anchor.get("label"))
        if not label:
            return []
        # 只返回标签自身的字符框；相邻数字由独立的源链接负责。
        pattern = re.compile(r"(?P<label>" + label + r")\s*" +
                             _token_pattern(str(anchor.get("number") or "")).pattern, re.I)
        text = "".join(value for value, _ in chars)
        matches = []
        for match in pattern.finditer(text):
            boxes = [chars[i][1] for i in range(*match.span("label"))]
            rect = pymupdf.Rect(boxes[0])
            for box in boxes[1:]:
                rect |= box
            matches.append({"rect": rect, "start": match.start(), "end": match.end("label")})
        return _reading_order(matches)
    matches = _match_rects(chars, _token_pattern(token))
    if not matches and anchor.get("type") == "text" and "&" in token:
        names = ["".join("".join(_latin_letters(name)).split()) for name in token.split("&")]
        if len(names) == 2 and all(re.fullmatch(r"[A-Za-z]{3,}", name) for name in names):
            first, last = (_token_pattern(name).pattern for name in names)
            pair = re.compile(r"(?<![A-Za-z])" + first + r"\s*(?:&|和|与|and)\s*"
                              + last + r"(?![A-Za-z])", re.I)
            plain = [(c, box) for value, box in chars for c in _latin_letters(value)]
            hits = _match_rects(plain, pair, limit=2)
            return hits if len(hits) == 1 else []
    if (not matches and anchor.get("type") == "text" and len(token) >= 5
            and re.fullmatch(r"[A-Za-zÀ-ž\u02b0-\u036f]+", token)
            and re.search(r"[\u02b0-\u036f]", token)):
        # 某些 PDF 独立绘制人名上的重音。只接受唯一的完整拉丁词，保留字符原框。
        word = "".join(_latin_letters(token))
        if len(word) >= 5:
            plain = [(c, box) for value, box in chars for c in _latin_letters(value)]
            pattern = re.compile(r"(?<![A-Za-z])" + _token_pattern(word).pattern + r"(?![A-Za-z])", re.I)
            hits = _match_rects(plain, pattern, limit=2)
            if len(hits) == 1:
                matches = hits
    if not matches and anchor.get("type") == "text":
        words = token.split()
        if len(words) > 3:
            token = " ".join(words[:3])
            matches = _match_rects(chars, _token_pattern(token))
    return _reading_order(matches)


def _relative_position(rect: pymupdf.Rect, box: pymupdf.Rect) -> tuple[float, float]:
    width = max(1e-6, box.width)
    height = max(1e-6, box.height)
    return (((rect.x0 + rect.x1) / 2 - box.x0) / width,
            ((rect.y0 + rect.y1) / 2 - box.y0) / height)


def _expected_output_point(source_rect: pymupdf.Rect, source_box: pymupdf.Rect | None,
                           output_box: pymupdf.Rect | None) -> pymupdf.Point | None:
    if source_box is None or output_box is None:
        return None
    rel_x, rel_y = _relative_position(source_rect, source_box)
    return pymupdf.Point(output_box.x0 + rel_x * output_box.width,
                         output_box.y0 + rel_y * output_box.height)


def _distance(point: pymupdf.Point, rect: pymupdf.Rect) -> float:
    dx = max(rect.x0 - point.x, 0.0, point.x - rect.x1)
    dy = max(rect.y0 - point.y, 0.0, point.y - rect.y1)
    return math.hypot(dx, dy)


def _fallback_anchor_rect(
    output_paragraph: dict[str, Any] | None,
    source_rect: pymupdf.Rect,
    expected: pymupdf.Point | None,
    anchor: dict[str, Any],
    page: Any,
) -> tuple[pymupdf.Rect | None, str]:
    """Locate a citation whose glyphs did not survive text extraction.

    BabelDOC renders some standalone numbers and roman section numbers as
    formula glyphs.  The translated page then has no extractable text for the
    citation even though it is visible.  Prefer the nearest formula box in the
    mapped paragraph; otherwise place a small rectangle at the paragraph
    relative position and record that it is a geometry fallback.
    """
    if output_paragraph is not None:
        boxes = output_paragraph.get("output_formula_boxes") or []
        if boxes and expected is not None:
            candidates = []
            for raw in boxes:
                try:
                    candidates.append(_as_rect(raw))
                except (TypeError, ValueError):
                    continue
            if candidates:
                nearest = min(candidates, key=lambda rect: _distance(expected, rect))
                if _distance(expected, nearest) <= 36:
                    return nearest, "formula_box"
    if expected is not None:
        half_width = min(30.0, max(3.0, source_rect.width / 2))
        half_height = min(20.0, max(3.0, source_rect.height / 2))
        page_rect = _page_text_rect(page)
        rect = pymupdf.Rect(
            max(page_rect.x0, expected.x - half_width),
            max(page_rect.y0, expected.y - half_height),
            min(page_rect.x1, expected.x + half_width),
            min(page_rect.y1, expected.y + half_height),
        )
        if rect.width > 0.5 and rect.height > 0.5:
            return rect, "geometry"
    return None, "anchor_not_found"


_GUIDE_EN_RE = re.compile(
    r"(?:Equation|Eq\.?|Figure|Fig\.?|Table|Section|Sect\.?|Appendix)\s*$",
    re.I,
)
_GUIDE_CJK_SUFFIX = ("式", "图", "表", "节", "录")


def _anchor_guide_score(text: str, start: int) -> int:
    """Prefer a number that follows its "Eq./Fig./表/公式" guide word.

    The source anchor line is not always mapped to the right output paragraph,
    so a bare number such as the "1" of "Eq. 1" competes with numbers elsewhere
    on the page.  The guide word directly before the number is a strong signal.
    """
    prefix = text[max(0, start - 16):start]
    if _GUIDE_EN_RE.search(prefix):
        return 2
    stripped = prefix.rstrip()
    if stripped:
        # "第4 节" is a chapter/section number and outranks a bare "图4"/"表4"
        # when both appear in the same paragraph.
        if stripped[-1] == "第":
            return 3
        if stripped[-1] in _GUIDE_CJK_SUFFIX:
            return 2
    return 0


def _guided_candidate_rect(
    page: Any, anchor: dict[str, Any], region: pymupdf.Rect,
    candidates: list[dict[str, Any]],
    ordinal=None, group_size=None,
) -> pymupdf.Rect | None:
    """Return the uniquely guided number candidate; never guess between ties."""
    if anchor.get("type") != "number" or len(candidates) < 2:
        return None
    chars = _text_chars(page, region)
    if not chars:
        return None
    text = "".join(value for value, _ in chars)
    printed = anchor.get("printed_label") or (anchor.get("label") if ordinal is not None else None)
    if printed:
        guide = {"figure": r"Fig(?:ure)?s?\.?|图", "table": r"Tab(?:le)?s?\.?|表",
                 "section": r"Sec(?:tion)?s?\.?|Appendix|附录|第|节",
                 "proposition": r"Proposition|命题"}.get(printed)
        if guide:
            pattern = re.compile(r"(?:" + guide + r")\s*(?:\d+(?:\s*[,、和及与]\s*|\s+and\s+))?$", re.I)
            labelled = [item for item in candidates
                        if pattern.search(text[max(0, item["start"]-30):item["start"]])]
            if ordinal is not None and len(labelled)==group_size and 0<=ordinal<len(labelled):
                return labelled[ordinal]["rect"]
            if len(labelled) == 1 and anchor.get("printed_label"):
                return labelled[0]["rect"]
            # The generic guide treats figure/table/section numbers as
            # interchangeable. A known label must never be outvoted by it.
            return None
    scored = [
        (_anchor_guide_score(text, candidate["start"]), candidate)
        for candidate in candidates
    ]
    best = max(score for score, _ in scored)
    if best <= 0:
        return None
    winners = [candidate for score, candidate in scored if score == best]
    if len(winners) != 1:
        return None
    return winners[0]["rect"]


def _find_anchor_rect(page: Any, anchor: dict[str, Any], region: pymupdf.Rect,
                      expected: pymupdf.Point | None, ordinal: int | None,
                      group_size: int | None) -> tuple[pymupdf.Rect | None, str]:
    candidates = _anchor_match_candidates(page, anchor, region)
    if not candidates:
        return None, "anchor_not_found_region"
    if ordinal is not None and group_size is not None and len(candidates) == group_size:
        return candidates[ordinal]["rect"], ""
    guided = _guided_candidate_rect(page, anchor, region, candidates, ordinal, group_size)
    if guided is not None:
        return guided, ""
    if expected is not None:
        ranked = sorted(candidates, key=lambda item: _distance(expected, item["rect"]))
        if len(ranked) == 1:
            return ranked[0]["rect"], ""
        first = _distance(expected, ranked[0]["rect"])
        second = _distance(expected, ranked[1]["rect"])
        if abs(second - first) < 0.5:
            return None, "anchor_ambiguous"
        return ranked[0]["rect"], ""
    if len(candidates) == 1:
        return candidates[0]["rect"], ""
    return None, "anchor_ambiguous"


def _same_uri_ink(source, output, rect):
    """Confirm an unchanged, visible URI fragment at its actual coordinates."""
    if (source.rotation or output.rotation or source.rect != output.rect
            or rect.is_empty or not source.rect.contains(rect)
            or rect.get_area() > .1*source.rect.get_area()):
        return False
    try:
        text = _normalized_text(_page_extract(source, "get_textbox", rect))
        if (not _MEANINGFUL_TEXT_RE.search(text)
                or text != _normalized_text(_page_extract(output, "get_textbox", rect))):
            return False
        # A repeated label can be reassigned after translation. The entire
        # line, including the text outside this fragment, must be unique.
        focused = _centered_link_text(source, rect)
        if not focused:
            return False
        for page in (source, output):
            lines = _page_extract(page, "get_text", "dict", _page_text_rect(page))["blocks"]
            found = [line for block in lines for line in block.get("lines", ())
                     if _normalized_text("".join(s["text"] for s in line["spans"])) == focused[1]]
            if len(found) != 1 or not rect.intersects(found[0]["bbox"]):
                return False

        def ink(page):
            return page.get_pixmap(clip=rect, matrix=pymupdf.Matrix(2,2),
                                   colorspace=pymupdf.csGRAY, annots=False).samples
        before = ink(source)
        return bool(before and max(before)-min(before)>50 and before == ink(output))
    except (RuntimeError, ValueError):
        return False


def _graphics_region_preserved(page: Any, rect: pymupdf.Rect) -> bool:
    """True when the output page still paints a drawing or image in rect.

    Used only for text-free clickable areas (ORCID icons, a table rendered as
    vector graphics).  Copying the source rectangle blindly is not acceptable;
    the rectangle must correspond to preserved non-text artwork.
    """
    try:
        for drawing in _page_extract(page, 'get_drawings'):
            drawing_rect = drawing.get("rect")
            if drawing_rect is not None and pymupdf.Rect(drawing_rect).intersects(rect):
                return True
    except Exception:
        pass
    try:
        for image in _page_extract(page, 'get_image_info'):
            if pymupdf.Rect(image["bbox"]).intersects(rect):
                return True
    except Exception:
        pass
    return False


def _graphics_rect(source_rect: pymupdf.Rect, output_page: Any,
                   source_page: Any) -> tuple[pymupdf.Rect | None, str]:
    if abs(source_page.rect.width - output_page.rect.width) > 1 or abs(
        source_page.rect.height - output_page.rect.height
    ) > 1:
        return None, "page_geometry_changed"
    rect = pymupdf.Rect(source_rect)
    if not _page_text_rect(output_page).contains(rect):
        return None, "graphics_outside_page"
    if not _graphics_region_preserved(output_page, rect):
        return None, "graphics_not_preserved"
    return rect, ""


def _page_map(source_doc: Any, output_doc: Any) -> dict[int, int]:
    return {index: index for index in range(min(len(source_doc), len(output_doc)))}


def _target_anchor_text(source_doc: Any, destination: dict[str, Any]) -> dict[str, Any] | None:
    """Describe the text at a resolved destination point on the source page."""
    point = destination.get("point")
    if not point:
        return None
    try:
        page = source_doc[int(destination["page"])]
    except (KeyError, TypeError, IndexError):
        return None
    # 目的地身份取目标点相邻的完整文本行，不把参考文献中的第一个
    # 年份/数字当成锚。源坐标已经过 resolve_link 转换，不能再次翻转。
    x, y = map(float, point)
    lines = []
    for block in _page_extract(page, 'get_text', 'dict', _page_text_rect(page)).get("blocks", []):
        for line in block.get("lines", []):
            rect = _as_rect(line["bbox"])
            text = _normalized_text("".join(span.get("text", "") for span in line.get("spans", [])))
            # A Type 1 delimiter without a Unicode mapping can appear as a
            # standalone control character. It is not a stable text anchor,
            # especially after the translated PDF repairs its ToUnicode map.
            if not any(c.isprintable() and c != "\ufffd" for c in text):
                continue
            if text and rect.y1 >= y - 8 and rect.y0 <= y + 24 and x - 8 <= rect.x0 <= x + 220:
                lines.append((abs(rect.y0 - y), abs(rect.x0 - x), text, rect))
    if not lines:
        return None
    _, _, text, rect = min(lines, key=lambda item: item[:2])
    # dict 的整行框与 rawdict 字形框可能采用不同字体度量；两侧用同一
    # 字形范围比较，避免未移动的条目因版本差异被误判为重新排版。
    glyph_matches = _target_text_candidates(page, text, rect + (-1, -1, 1, 1))
    if len(glyph_matches) == 1:
        rect = glyph_matches[0]["rect"]
    return {"type": "text", "text": text, "number": "", "label": "",
            "source_bbox": _rect_list(rect)}


def _target_anchor_point(output_page: Any, target_paragraph: dict[str, Any] | None,
                         anchor: dict[str, Any] | None,
                         destination: dict[str, Any]) -> list[float] | None:
    """Find the destination text on the output page and return its top-left."""
    if anchor is None:
        return None
    region = _page_text_rect(output_page)
    if target_paragraph is not None:
        paragraph_region = _region_for_link(target_paragraph, output_page)
        if paragraph_region.width > 1 and paragraph_region.height > 1:
            region = paragraph_region
    candidates = _anchor_match_candidates(output_page, anchor, region)
    if not candidates and target_paragraph is None and anchor.get("type") in (
            "bracket", "paren"):
        # A page-wide search is only safe for citation/equation tokens when
        # the destination paragraph itself was not captured.  Bare figure
        # numbers must never jump to an unrelated occurrence on the page.
        candidates = _anchor_match_candidates(
            output_page, anchor, _page_text_rect(output_page))
    if not candidates:
        return None
    expected = None
    if target_paragraph is not None:
        source_box = _paragraph_box(target_paragraph)
        output_box = _paragraph_text_bbox(target_paragraph)
        point = destination.get("point")
        if source_box is not None and output_box is not None and point:
            anchor_rect = pymupdf.Rect(
                float(point[0]), float(point[1]),
                float(point[0]) + 1, float(point[1]) + 1,
            )
            expected = _expected_output_point(anchor_rect, source_box, output_box)
    if expected is not None:
        nearest = min(candidates, key=lambda item: _distance(expected, item["rect"]))
        return [nearest["rect"].x0, nearest["rect"].y0]
    if len(candidates) == 1:
        return [candidates[0]["rect"].x0, candidates[0]["rect"].y0]
    return None


def _target_text_candidates(output_page: Any, text: str,
                            region: pymupdf.Rect, limit: int = 20) -> list[dict[str, Any]]:
    token = str(text or "").strip()
    if not token:
        return []
    # 源见证经过 NFKC（例如数学斜体 𝑤 -> w）；候选字形也须同样归一化。
    # 展开后的字符仍携带原字形框，不能用归一化后的下标索引原数组。
    chars = [(normalized, rect) for value, rect in _text_chars(output_page, region)
             for normalized in unicodedata.normalize("NFKC", value)]
    if not chars:
        return []
    return _reading_order(_match_rects(chars, _token_pattern(token), limit=limit))


def _reference_candidates(page: Any, identity: tuple[str, str]) -> list[pymupdf.Rect]:
    """同时核对作者与紧邻年份，返回参考文献首作者的字符框。"""
    author, year = identity
    chars = _text_chars(page, _page_text_rect(page))
    text = "".join(value for value, _ in chars)
    author_pattern = re.compile(re.escape(author) + r"(?=\s*,)", re.I)
    starts = []
    for block in _page_extract(page, 'get_text', 'dict', _page_text_rect(page)).get("blocks", []):
        for line in block.get("lines", []):
            line_text = _normalized_text("".join(s.get("text", "") for s in line.get("spans", [])))
            first_author, comma, _ = line_text.partition(",")
            if comma and re.search(r"\b" + re.escape(author) + r"$", first_author.strip(), re.I):
                starts.append(_as_rect(line["bbox"]))
    result = []
    for match in author_pattern.finditer(text):
        rect = pymupdf.Rect(chars[match.start()][1])
        for _, box in chars[match.start() + 1:match.end()]:
            rect |= box
        start = next((line for line in starts if 0 <= rect.x0 - line.x0 < 80 and
                      line.y0 <= (rect.y0 + rect.y1) / 2 <= line.y1), None)
        if start is None:
            continue
        tail = text[match.end():match.end() + 180]
        # 作者后的参考文献作者表可以跨行，但不能跨列或跨到下一条文献。
        first_year = re.search(r"\b(?:19|20)\d{2}[a-z]?\b", tail, re.I)
        if first_year is None:
            # A long author list can place the date beyond the text window.
            # Stay within the hanging indent and stop at the next entry.
            extra = _hanging_reference_tail(page, start, initial_year=True)
            if extra and re.search(r"\b" + re.escape(year) + r"\b", extra[-1][1], re.I):
                result.append(rect)
            continue
        if first_year.group(0).casefold() != year.casefold():
            continue
        year_box = chars[match.end() + first_year.start()][1]
        if (abs(year_box.y0 - rect.y0) <= 60 and
                rect.x0 - 6 <= year_box.x0 <= rect.x0 + min(280, page.rect.width * .52)):
            result.append(rect)
    return result


def _caption_point(page, destination, token, paragraphs):
    """LaTeX 命名目标常指向图表左上角，题注可能在图表下方。须双向核实编号。"""
    name = str(destination.get("nameddest") or "")
    kind = re.match(r"^(figure|table)\.caption\.", name, re.I)
    point = destination.get("point")
    if not kind or not _valid_point(point) or not re.fullmatch(r"\d{1,4}[a-z]?", token, re.I):
        return None
    label = r"(?:Fig(?:ure)?\.?|图)" if kind[1].lower() == "figure" else r"(?:Tab(?:le)?\.?|表)"
    pattern = re.compile(r"^\s*" + label + r"\s*" + re.escape(token) + r"(?![a-z0-9])", re.I)
    hits = [p for p in paragraphs if p.get("source_page") == destination["page"]
            and p.get("output_page") == page.number and pattern.match(p.get("source_text") or "")]
    if len(hits) > 1:
        # 正文也可能以“Table 3 shows …”开头。题注常在编号后紧接分隔符。
        hits = [p for p in hits if re.match(r"\s*[:：.]", pattern.sub("", p["source_text"], count=1))]
    if len(hits) != 1:
        return None
    p = hits[0]
    source, output = _paragraph_box(p), _paragraph_text_bbox(p)
    if not source or not output or point[1] > source.y1 + 4:
        return None
    visible = "".join(c for c, _box in _text_chars(page, _region_for_link(p, page)))
    if not pattern.match(visible):
        return None
    # 图本身按原页坐标封存，跳到图上方；题注提前时也让题注可见。
    return [min(point[0], output.x0), min(point[1], output.y0)]


def _publisher_caption(source, output, destination, token, printed_label=""):
    """Publisher IDs such as fig8320 denote a caption, not its printed number."""
    name = re.fullmatch(r"(fig(?:ure)?|tab(?:le)?)[.:-]?\d+", destination.get("nameddest") or "", re.I)
    point = destination.get("point")
    if not _valid_point(point) or not re.fullmatch(r"\d{1,4}", token):
        return None
    if name:
        figure = name[1].lower().startswith("fig")
    elif (destination.get("nameddest") or "").startswith("PAX@") and printed_label in ("figure", "table"):
        figure = printed_label == "figure"
    else:
        return None
    label = r"(?:Fig(?:ure)?\.?|图)" if figure else r"(?:Tab(?:le)?\.?|表)"
    prefix = re.compile(r"^\s*" + label + r"\s*" + token + r"(?!\d)", re.I)

    def nearby(page, y, original):
        entries = []
        for block in _page_extract(page, "get_text", "dict", _page_text_rect(page)).get("blocks", ()):
            for line in block.get("lines", ()):
                box = pymupdf.Rect(line["bbox"])
                if abs(box.y0 - y) > 32 or abs(box.x0 - point[0]) > page.rect.width * .45:
                    continue
                text = _normalized_text("".join(s["text"] for s in line["spans"]))
                match = prefix.match(text)
                if not match:
                    continue
                suffix = text[match.end():].strip()
                if original and suffix and suffix[0] not in ".:：":
                    continue
                entries.append(box)
        return entries

    before = nearby(source, point[1], True)
    if len(before) != 1:
        return None
    after = nearby(output, before[0].y0, False)
    if len(after) == 1:
        return [after[0].x0, max(0.0, after[0].y0 - 3)]
    return None


def _publisher_heading(source, output, destination, token, label):
    """Verify opaque cross-references using the exact section or proposition number."""
    point = destination.get("point")
    if not (destination.get("nameddest") or "").startswith("PAX@") or not _valid_point(point):
        return None
    if label == "section" and re.fullmatch(r"(?:[A-Z]|\d{1,3})(?:\.\d{1,3}){0,3}", token):
        prefix = re.compile(r"^" + re.escape(token) + r"(?=\s|$|[\u3400-\u9fff])")
    elif label == "proposition" and re.fullmatch(r"\d{1,3}", token):
        prefix = re.compile(r"^(?:Proposition|命题)\s*" + token + r"(?!\d|\.\d)(?:[.:：。\s]|$)")
    else:
        return None
    return _heading_pair(source, output, point, prefix, 24, 12)


def _numbered_heading(source, output, destination, token):
    """Match a centered Roman heading or a nested section below a float."""
    # LaTeX's caption counter is shared by figures and tables. The printed
    # numeral beside the anchor, not the internal counter, identifies this one.
    caption = re.fullmatch(r"(table|figure)\.caption\.\d+", destination.get("nameddest") or "", re.I)
    if (caption and _valid_point(destination.get("point"))
            and re.fullmatch(r"(?:[IVXLCDM]+|\d{1,3})",token or "")):
        kind = r"(?:Tab(?:le)?\.?|表)" if caption[1].lower()=="table" else r"(?:Fig(?:ure)?\.?|图)"
        prefix = re.compile(r"^"+kind+r"\s*"+token+r"(?![a-z0-9])",re.I)
        return _heading_pair(source, output, destination["point"],prefix,None,24)
    name = re.fullmatch(r"(figure|table|(?:sub){0,2}section)\.(\d{1,3}(?:\.\d{1,3}){0,2})",
                        destination.get("nameddest") or "", re.I)
    point = destination.get("point")
    if not name or not _valid_point(point) or not token:
        return None
    kind, num = name[1].lower(), name[2]
    nested = kind.startswith("sub")
    if kind=="section" and num.isdigit() and token==num:
        # The named destination can be at the left text margin even for a
        # centered heading. Require the same number with title text on both
        # pages, not an isolated digit, decimal, or subsection.
        prefix = re.compile(r"^"+re.escape(num)+r"(?:[.。](?!\d)|\s)\s*[^\W\d_]")
        return _heading_pair(source, output, point, prefix, None, 18)
    if nested:
        if token != num or num.count(".") != kind.count("sub"):
            return None
        prefix = re.compile(r"^" + re.escape(token) + r"(?!\d|\.\d)(?:\s|$|[.:、\u3400-\u9fff])")
    else:
        if not num.isdigit() or not 0 < int(num) < 100:
            return None
        tens, ones = divmod(int(num), 10)
        roman = (("","X","XX","XXX","XL","L","LX","LXX","LXXX","XC")[tens] +
                 ("","I","II","III","IV","V","VI","VII","VIII","IX")[ones])
        if token != roman:
            return None
        if kind == "section":
            prefix = re.compile(r"^" + token + r"\.\s*\S")
        else:
            label = r"(?:Fig(?:ure)?\.?|图)" if kind == "figure" else r"(?:Tab(?:le)?\.?|表)"
            prefix = re.compile(r"^" + label + r"\s*" + token + r"(?![a-z0-9])", re.I)

    return _heading_pair(source, output, point, prefix, 24 if nested else None, 112 if nested else 18)


def _heading_pair(source, output, point, prefix, horizontal_limit, vertical_limit):
    def near(page, original=None):
        entries = []
        for block in _page_extract(page, "get_text", "dict", _page_text_rect(page)).get("blocks", ()):
            for line in block.get("lines", ()):
                box = pymupdf.Rect(line["bbox"])
                if not point[0] - 12 <= box.x0 <= point[0] + (horizontal_limit or page.rect.width * .5):
                    continue
                if original is None:
                    if not -18 <= box.y0 - point[1] <= vertical_limit:
                        continue
                elif abs(box.y0 - original.y0) > 26 or box.x0 > original.x1 + 16 or box.x1 < original.x0 - 16:
                    continue
                text = _normalized_text("".join(s["text"] for s in line["spans"]))
                if prefix.match(text):
                    entries.append(box)
        return entries[0] if len(entries) == 1 else None

    original = near(source)
    if original is not None:
        translated = near(output, original)
        if translated is not None:
            return [translated.x0, max(0.0, translated.y0 - 3)]
    return None


def _equation_label(source, output, destination, token):
    """AMS destination counters can differ from the printed equation label."""
    plain = token.strip().strip("()（）")
    point = destination.get("point")
    name = destination.get("nameddest") or ""
    if not _valid_point(point) or not re.fullmatch(r"\d{1,3}(?:\.\d+)?[a-z]?", plain):
        return None
    ams = re.fullmatch(r"AMS\.\d+", name)
    if not ams and not re.fullmatch(r"equation\.(?:\d+\.)*"+re.escape(plain),name):
        return None
    def tags(page):
        words = _page_extract(page,"get_text","words",_page_text_rect(page))
        labels = [pymupdf.Rect(w[:4]) for w in words if _normalized_text(w[4]) == "("+plain+")"]
        if ams:
            return [r for r in labels if _distance(pymupdf.Point(point),r) <= 15]
        # In LaTeX the destination may identify the beginning of the
        # equation while its printed tag is flush with the right margin.
        return [r for r in labels if _distance(pymupdf.Point(point),r)<=15 or (
                point[0]<r.x0<point[0]+.6*page.rect.width and -5<=r.y0-point[1]<=17 and any(
                    "=" in w[4] and point[0]-4<=w[0]<min(r.x0,point[0]+90) and abs(w[1]-r.y0)<4
                    for w in words))]
    a, b = tags(source), tags(output)
    if len(a)==len(b)==1 and max(abs(x-y) for x,y in zip(a[0],b[0])) < 1:
        return list(point)
    return None


def _subtable_point(source, output, destination, token):
    name=re.fullmatch(r"subtable\.(\d+)\.(\d+)",destination.get("nameddest") or "")
    point=destination.get("point")
    if not name or not _valid_point(point) or not 1<=int(name[2])<=26:
        return None
    label=f"({chr(96+int(name[2]))})"
    if _normalized_text(token).replace(" ","")!=name[1]+label:
        return None
    title=re.compile(r"^(?:Table|表)\s*"+re.escape(name[1])+r"(?!\d)(?:\s|[.:。：])",re.I)
    def pair(page):
        panels, captions = [], []
        for block in _page_extract(page,"get_text","dict",_page_text_rect(page))["blocks"]:
            for line in block.get("lines",()):
                box=pymupdf.Rect(line["bbox"])
                if not point[1]-5<=box.y0<=point[1]+page.rect.height*.35:
                    continue
                text=_normalized_text("".join(s["text"]for s in line["spans"]))
                if text.startswith(label) and point[0]-4<=box.x0<=point[0]+.43*page.rect.width:
                    panels.append(box)
                if title.match(text):
                    captions.append(box)
        if len(panels)==len(captions)==1 and panels[0].y0<captions[0].y0:
            return panels[0],captions[0]
    a,b=pair(source),pair(output)
    if (a and b and abs(a[0].x0-b[0].x0)<10 and abs(a[0].y0-b[0].y0)<10
            and abs(a[1].y0-b[1].y0)<20):
        return list(point)
    return None


def _publisher_figure(source, output, destination, token):
    """Verify a numbered graphic in both layouts before retaining its top."""
    name = re.fullmatch(r"(?:temp:)?intralink-f(\d+)", destination.get("nameddest") or "", re.I)
    point = destination.get("point")
    if not name or token.strip()!=name[1] or not _valid_point(point):
        return None
    prefix = re.compile(r"^\s*(?:Fig(?:ure)?\.?|图)\s*"+name[1]+r"(?:\s*[.:。]|$)",re.I)
    def captions(page):
        return [pymupdf.Rect(line["bbox"]) for block in
                _page_extract(page,"get_text","dict",_page_text_rect(page)).get("blocks",())
                for line in block.get("lines",())
                if point[0]-10 <= line["bbox"][0] < point[0]+.44*page.rect.width
                and line["bbox"][1] >= point[1]-12
                and prefix.match(_normalized_text("".join(s["text"] for s in line["spans"])))]
    old,new=captions(source),captions(output)
    if len(old)==len(new)==1 and abs(old[0].y0-new[0].y0)<28 and old[0].y0-point[1]>24:
        return list(point)
    return None


def _split_bibliography_line(source,output,rect,identity):
    """A justified reference line can consist of several independent text spans."""
    clip = rect + (-1,-2,min(220,source.rect.width*.4),2)
    def read(page):
        return [w[:5] for w in _page_extract(page,"get_text","words",clip) if abs(w[1]-rect.y0)<2.5]
    before = read(source)
    line = " ".join(w[4] for w in before)
    if not re.search(r"\b"+re.escape(identity[0])+r"\b.{0,28}\b"+re.escape(identity[1])+r"\b",line,re.I):
        return False
    after = read(output)
    return len(before)==len(after) and all(
        a[4]==b[4] and max(abs(x-y) for x,y in zip(a[:4],b[:4]))<1 for a,b in zip(before,after))


def _hanging_reference_tail(page, first, *, initial_year=False):
    """Read only the indented continuation, stopping at a new entry or column."""
    lines = []
    for block in _page_extract(page, "get_text", "dict", _page_text_rect(page)).get("blocks", ()):
        for line in block.get("lines", ()):
            box = pymupdf.Rect(line["bbox"])
            if (first.y0 + first.height * .5 < box.y0 <= first.y0 + 160
                    and first.x0 - 3 <= box.x0 <= first.x0 + 26):
                text = _normalized_text("".join(s["text"] for s in line["spans"]))
                if text:
                    lines.append((box, text))
    tail = []
    previous = first
    for box, text in sorted(lines, key=lambda q: q[0].y0):
        if box.x0 <= first.x0 + 2 or box.y0 - previous.y0 > first.height * 1.95:
            break
        tail.append((box, text))
        if ((initial_year and re.search(r"\b(?:19|20)\d{2}[a-z]?\b", text, re.I))
                or re.search(r"(?<![\w/])(?:19|20)\d{2}[a-z]?\)?\.?$", text, re.I)):
            return tail
        previous = box
    return []


def _reference_unchanged(source, output, destination, identity=None):
    """Verify a named reference against the actual first line at the original coordinates.

    Citation rectangles often point into a hanging indent. Author-year styles
    with given names before surnames need not contain the usual "Smith,".
    Never infer a target from the name of a PDF destination alone.
    """
    name = str(destination.get("nameddest") or "")
    point = destination.get("point")
    numbered = re.fullmatch(r"(?:temp:)?intralink-c(\d{1,4})",name,re.I)
    publisher = name.startswith("PAX@") and identity is not None
    if not (name.lower().startswith("cite.") or numbered or publisher) or not _valid_point(point):
        return False
    cache = getattr(output.parent, "_ztf_link_cache", None)
    memo = cache.pages.setdefault(output.number,{}) if cache is not None else {}
    key = ("reference_in_place", source.number, name, tuple(point), identity)
    if key in memo:
        return memo[key]
    memo[key] = False
    anchor = _target_anchor_text(source.parent, destination)
    if not anchor:
        return False
    rect = _as_rect(anchor["source_bbox"])
    dx,dy = rect.x0-point[0],rect.y0-point[1]
    text = anchor["text"]
    if not (-6 <= dx <= 44 and -5 <= dy <= 12):
        return False
    # Short organization references can have an entire first line such as
    # "IEEE. 2023.". They still require a matching year and an unchanged line.
    short = len(text) < 14 and not (publisher and re.fullmatch(
        re.escape(identity[0]) + r"\.?\s+" + re.escape(identity[1]) + r"\.?", text, re.I))
    if short and (not identity or text.casefold() != identity[0].casefold() + ","):
        if (identity and len(text) >= 3 and re.fullmatch(r"[A-Za-zÀ-ž'’-]+",text)
                and _split_bibliography_line(source,output,rect,identity)):
            memo[key] = True
        return memo[key]
    # An explicit author-year key can disambiguate a row with several
    # citations. Other keys require both fields on the visible line.
    named = re.match(r"cite\.([A-Za-z]{2,})[^\d]{0,52}((?:19|20)\d{2})",name,re.I)
    first = re.split(r",|\band\b|\b(?:19|20)\d{2}", text, maxsplit=1, flags=re.I)[0]
    author_year = re.search(r"\b(?:19|20)\d{2}[a-z]?\b", text, re.I)
    if numbered:
        if not re.match(r"^\[\s*" + numbered[1] + r"\s*\]", text):
            return False
    elif not short and named and re.search(r"\b"+re.escape(named[1])+r"\b",first,re.I):
        if author_year and not author_year[0].startswith(named[2]):
            return False
    elif not (identity and author_year and author_year[0].casefold()==identity[1].casefold()
              and re.search(r"\b"+re.escape(identity[0])+r"\b",text[:author_year.start()],re.I)):
        if not identity or author_year:
            return False
        if publisher:
            if not re.search(r"\b"+re.escape(identity[0])+r"\b", first, re.I):
                return False
        elif not re.match(re.escape(identity[0]) + r"\s*,", text, re.I):
            return False
        before = _hanging_reference_tail(source, rect, initial_year=publisher)
        ending = r"\b" if publisher else r"\)?\.?$"
        if not before or not re.search(r"(?<![\w/])" + re.escape(identity[1]) + ending, before[-1][1], re.I):
            return False
        after = _hanging_reference_tail(output, rect, initial_year=publisher)
        if len(before) != len(after) or any(
                t != u or max(abs(x-y) for x,y in zip(a,b)) > 1
                for (a,t),(b,u) in zip(before, after)):
            return False
    # The same document coordinates must still carry the full, unique line,
    # including the reference's distinguishing text, after export.
    hits = _target_text_candidates(output, text, rect + (-1,-1,1,1))
    if len(hits) == 1 and all(abs(a-b)<=1 for a,b in zip(hits[0]["rect"],rect)):
        memo[key] = True
    return memo[key]


def _target_point_for_link(destination: dict[str, Any],
                           paragraphs: list[dict[str, Any]], output_doc: Any,
                           page_mapping: dict[int, int], source_doc: Any,
                           anchor_text: str = "",
                           reference_identity: tuple[str, str] | None = None,
                           unchanged_pages: frozenset[int] = frozenset(),
                           printed_label: str = ""
                           ) -> tuple[int | None, list[float] | None, str]:
    if destination.get("type") != "goto":
        return None, None, ""
    source_target_page = int(destination["page"])
    output_target_page = page_mapping.get(source_target_page)
    if output_target_page is None:
        return None, None, "target_page_missing"
    output_target_page_obj = output_doc[output_target_page]
    point = destination.get("point")
    if source_target_page in unchanged_pages and _valid_point(point):
        return output_target_page, list(point), "target_page_preserved"
    if (destination.get("fit_width") and _valid_point(point)
            and source_doc[source_target_page].rect == output_target_page_obj.rect):
        return output_target_page, list(point), "target_horizontal_fit"

    page_name = re.fullmatch(r"page\.(\d+)", destination.get("nameddest") or "")
    if page_name and _valid_point(point) and 0 <= point[1] < source_doc[source_target_page].rect.height*.08:
        label = source_doc[source_target_page].get_label() or str(source_target_page+1)
        if label == page_name[1] == anchor_text.strip():
            return output_target_page, [point[0], 0.0], "target_page_start"

    if _reference_unchanged(source_doc[source_target_page], output_target_page_obj,
                            destination, reference_identity):
        return output_target_page, list(point), "target_reference_preserved"

    if reference_identity is not None:
        source_candidates = _reference_candidates(source_doc[source_target_page], reference_identity)
        candidates = _reference_candidates(output_target_page_obj, reference_identity)
        if point:
            nearby = [box for box in source_candidates if _distance(pymupdf.Point(point), box) <= 16]
            if len(nearby) == 1:
                # 同姓同年仍可用原目标的完整条目见证核验；错误落点不能走此分支。
                witness = _target_anchor_text(source_doc, destination)
                if witness is not None:
                    full = _target_text_candidates(output_target_page_obj, witness["text"],
                                                   _page_text_rect(output_target_page_obj))
                    if len(full) == 1:
                        rect = full[0]["rect"]
                        source_box = _as_rect(witness["source_bbox"])
                        if all(abs(a - b) <= 1 for a, b in zip(source_box, rect)):
                            return output_target_page, list(point), "target_reference_preserved"
                        return output_target_page, [rect.x0, rect.y0], "target_reference_unique"
        if len(source_candidates) > 1 or len(candidates) > 1:
            return None, None, "target_anchor_ambiguous"
        if len(source_candidates) != 1 or len(candidates) != 1:
            return None, None, "target_anchor_not_found"
        source_box, rect = source_candidates[0], candidates[0]
        if (point and _distance(pymupdf.Point(point), source_box) <= 16 and
                all(abs(a - b) <= 1 for a, b in zip(source_box, rect))):
            return output_target_page, list(point), "target_reference_preserved"
        return output_target_page, [rect.x0, rect.y0], "target_reference_unique"

    # 同一命名目的地的作者/年份与分开的图标签/数字必须共用目标解析。
    # 先验证已知坐标旁的整行文本，原位保留的参考文献不再重找数字。
    if destination.get("nameddest"):
        equation = _equation_label(source_doc[source_target_page],output_target_page_obj,
                                   destination,anchor_text)
        if equation:
            return output_target_page,equation,"target_equation_preserved"
        subtable = _subtable_point(source_doc[source_target_page],output_target_page_obj,
                                   destination,anchor_text)
        if subtable:
            return output_target_page,subtable,"target_caption_verified"
        chart = _publisher_figure(source_doc[source_target_page],output_target_page_obj,
                                  destination,anchor_text)
        if chart:
            return output_target_page,chart,"target_caption_verified"
        heading = _numbered_heading(source_doc[source_target_page], output_target_page_obj,
                                    destination, anchor_text) or _publisher_heading(
            source_doc[source_target_page], output_target_page_obj, destination, anchor_text, printed_label)
        if heading:
            return output_target_page, heading, "target_number_verified"
        caption = _publisher_caption(source_doc[source_target_page], output_target_page_obj,
                                     destination, anchor_text, printed_label)
        if caption:
            return output_target_page, caption, "target_caption_verified"
        caption = _caption_point(output_target_page_obj, destination, anchor_text, paragraphs)
        if caption:
            return output_target_page, caption, "target_caption_verified"
        witness = _target_anchor_text(source_doc, destination)
        target_paragraph = _find_target_paragraph(point, source_target_page, paragraphs)
        if witness is not None:
            region = _region_for_link(target_paragraph, output_target_page_obj)
            candidates = _target_text_candidates(output_target_page_obj, witness["text"], region)
            source_box = _as_rect(witness["source_bbox"])
            unchanged = [candidate for candidate in candidates if all(
                abs(a - b) <= 1.0 for a, b in zip(candidate["rect"], source_box))]
            if len(unchanged) == 1:
                return output_target_page, list(point), "target_text_preserved"
            if len(candidates) == 1:
                rect = candidates[0]["rect"]
                return output_target_page, [rect.x0, rect.y0], "target_text_unique"
            if len(candidates) > 1:
                return None, None, "target_anchor_ambiguous"
        if target_paragraph is None:
            return None, None, "target_anchor_not_found"

    # 目标页上的近似位置：源/输出页面的相对坐标。用于在重排后的页面里
    # 选最近的编号候选，也用于没有可用锚文本时的兜底。
    approx = None
    if point:
        source_page = source_doc[source_target_page]
        output_page = output_doc[output_target_page]
        sx = float(point[0]) / max(1e-6, source_page.cropbox.width)
        sy = float(point[1]) / max(1e-6, source_page.cropbox.height)
        approx = pymupdf.Point(
            max(0.0, min(output_page.cropbox.width, sx * output_page.cropbox.width)),
            max(0.0, min(output_page.cropbox.height, sy * output_page.cropbox.height)),
        )

    token = "" if destination.get("nameddest") else str(anchor_text or "").strip()
    numbered = bool(token) and (
        bool(_COMPOUND_NUMBER_RE.fullmatch(token)) or _is_citation_number(token)
    )
    if numbered:
        candidates = _target_text_candidates(
            output_target_page_obj, token, _page_text_rect(output_target_page_obj))
        if candidates:
            if approx is not None:
                nearest = min(candidates, key=lambda item: _distance(approx, item["rect"]))
                if _distance(approx, nearest["rect"]) <= max(
                        72.0, output_target_page_obj.rect.height * 0.35):
                    return output_target_page, [nearest["rect"].x0, nearest["rect"].y0], "target_anchor_search"
            elif len(candidates) == 1:
                return output_target_page, [
                    candidates[0]["rect"].x0, candidates[0]["rect"].y0
                ], "target_anchor_search"

    target_paragraph = _find_target_paragraph(point, source_target_page, paragraphs)
    target_anchor = _target_anchor_text(source_doc, destination)
    anchor_point = _target_anchor_point(
        output_target_page_obj, target_paragraph, target_anchor, destination)
    if anchor_point is not None:
        return output_target_page, anchor_point, ""
    if target_paragraph is not None:
        out_box = target_paragraph.get("output_text_bbox") or target_paragraph.get("output_box")
        if out_box:
            try:
                out_rect = _as_rect(out_box)
                return output_target_page, [out_rect.x0, out_rect.y0], ""
            except (TypeError, ValueError):
                pass
    if approx is not None:
        return output_target_page, [approx.x, approx.y], "target_point_approximate"
    return output_target_page, [0.0, 0.0], "target_point_missing"


def _link_xrefs(page: Any) -> set[int]:
    try:
        return {
            int(xref) for xref, kind, _name in page.annot_xrefs()
            if kind == pymupdf.PDF_ANNOT_LINK
        }
    except Exception:
        return set()


def _new_link_xref(page: Any, before: set[int]) -> int:
    added = sorted(_link_xrefs(page) - before)
    if added:
        return added[-1]
    try:
        xrefs = [int(xref) for xref, kind, _name in page.annot_xrefs()
                 if kind == pymupdf.PDF_ANNOT_LINK]
    except Exception:
        return 0
    return xrefs[-1] if xrefs else 0


def _insert_link(doc: Any, page: Any, rect: pymupdf.Rect, destination: dict[str, Any],
                 target_page: int | None, target_point: list[float] | None) -> int:
    link: dict[str, Any] = {
        "kind": KIND_GOTO if destination.get("type") == "goto" else KIND_URI,
        "from": rect,
    }
    if destination.get("type") == "uri":
        link["uri"] = destination["uri"]
    else:
        link["page"] = int(target_page)
        link["to"] = pymupdf.Point(target_point)
        link["zoom"] = 0
    before = _link_xrefs(page)
    page.insert_link(link)
    xref = _new_link_xref(page, before)
    if xref <= 0:
        return xref
    doc.xref_set_key(xref, "Rect", _pdf_rect_string(_unrotated_rect_to_pdf(rect, page)))
    if destination.get("type") == "goto":
        target_xref = doc.page_xref(int(target_page))
        target_page_obj = doc[int(target_page)]
        pdf_point = _unrotated_point_to_pdf(target_point, target_page_obj)
        left, top = _number_text(pdf_point.x), _number_text(pdf_point.y)
        doc.xref_set_key(
            xref, "A", "<</S /GoTo /D [%d 0 R /XYZ %s %s 0]>>" %
            (target_xref, left, top))
    return xref


def _wrapped_citation_fragments(page: Any) -> list[tuple[pymupdf.Rect, tuple[str, str]]]:
    """按同一文本块的相邻行提取跨行引用，并分别保留两行实际字形的位置。"""
    fragments = []
    raw = _page_extract(page, 'get_text', 'rawdict', _page_text_rect(page))
    for block in raw.get("blocks", []):
        lines = block.get("lines", [])
        for first, second in zip(lines, lines[1:]):
            upper, lower = pymupdf.Rect(first["bbox"]), pymupdf.Rect(second["bbox"])
            if (not 0 < lower.y0 - upper.y0 <= 2 * upper.height or
                    lower.x0 >= upper.x1 or upper.x0 >= lower.x1):
                continue
            before = [c for span in first["spans"] for c in span["chars"]]
            after = [c for span in second["spans"] for c in span["chars"]]
            text = "".join(c["c"] for c in before) + "\n" + "".join(c["c"] for c in after)
            boundary = len(before)
            for match in _AUTHOR_YEAR_RE.finditer(text):
                if not match.start() < boundary < match.end() - 1:
                    continue
                for part in (before[match.start():], after[:match.end() - boundary - 1]):
                    box = pymupdf.Rect(part[0]["bbox"])
                    for char in part[1:]:
                        box |= pymupdf.Rect(char["bbox"])
                    fragments.append((box, match.groups()))
    return fragments


def _unchanged_pages(source, output, ranges) -> frozenset[int]:
    """仅核验显式未选页。段落映射为空既可能是图片也可能是解析失败。"""
    if not ranges or len(source) != len(output):
        return frozenset()
    result = set()
    for i in range(len(source)):
        if any(start <= i + 1 and (end == -1 or i + 1 <= end) for start, end in ranges):
            continue
        try:
            a, b = source[i], output[i]
            if a.rotation != b.rotation or a.cropbox != b.cropbox or a.mediabox != b.mediabox:
                continue
            before = a.get_text("words")
            after = b.get_text("words")
            if (before and len(before) == len(after)
                    and all(x[4] == y[4] and all(abs(u - v) <= 0.25 for u, v in zip(x[:4], y[:4]))
                            for x, y in zip(before, after))):
                result.add(i)
        except Exception:
            # 无法证实页序和文本位置时走正常的重定位流程。
            continue
    return frozenset(result)


def _colored_spans(page):
    """每页只提取一次小型文字数据，不解码整页图像。"""
    cache = getattr(page.parent, "_ztf_link_cache", None)
    data = cache.pages.setdefault(page.number, {}) if cache else {}
    if "colored" not in data:
        try:
            blocks = page.get_text("dict", flags=0)["blocks"]
            data["colored"] = [
                (_normalized_text(s["text"]), s["color"], s["size"], pymupdf.Rect(s["bbox"]))
                for b in blocks for line in b.get("lines", []) for s in line["spans"]
                if s.get("color") and s.get("text", "").strip()
            ]
        except Exception:
            data["colored"] = []
    return data["colored"]


def _printed_uri_parts(page, region, uri, text):
    """Follow a printed URL across line breaks, including black caption text.

    Source PDFs often use a different annotation for each line. Preserve each
    fragment's offsets within the verified address even if the break moved.
    """
    if not uri.startswith(("http://", "https://")):
        return []
    text = "".join(text.split()).lstrip("([{<（【")
    if uri in text:
        text = uri
    if len(text) < 4 or uri.count(text) != 1:
        return []
    chars = [(c, box) for c, box in _text_chars(page, region) if not c.isspace()]
    visible = "".join(c for c, _ in chars)
    if len(visible) != len(chars) or visible.count(uri) != 1:
        return []
    start = visible.index(uri) + uri.index(text)
    rows = []
    for _, box in chars[start:start+len(text)]:
        if box.is_empty:
            continue
        # Digits and letters may use fonts with different ascent metrics
        # even on a single baseline. Compare their common vertical span.
        if (not rows or min(box.y1, rows[-1].y1) - max(box.y0, rows[-1].y0)
                < .45 * min(box.height, rows[-1].height)):
            rows.append(pymupdf.Rect(box))
        elif box.x0 < rows[-1].x0 - box.height or box.x0 > rows[-1].x1 + box.height:
            return []
        else:
            rows[-1] |= box
    return rows


def _source_style(page, rect):
    # 文本框“擦到”上下行时，颜色独立且大部分在热点内的字形能区分上标和正文。
    hits = [(text, color, size) for text, color, size, box in _colored_spans(page)
            if box.get_area() > 0 and (box & rect).get_area() >= 0.65 * box.get_area()
            and box.width >= rect.width * 0.38]
    return hits[0] if len(hits) == 1 else None


def _styled_hotspot(page, style, region):
    if not style:
        return None
    token, color, size = style
    hits = [box for text, shade, height, box in _colored_spans(page)
            if text == token and shade == color and abs(size - height) <= size * 0.10
            and region.intersects(box)]
    return hits[0] if len(hits) == 1 else None


def _citation_tail_rect(page, region, identity, expected):
    """Only the suffix of a verified wrapped reference gets this hotspot."""
    author, year = identity
    chars = _text_chars(page, region)
    text = "".join(value for value, _ in chars)
    pattern = re.compile(
        r"(?<![A-Za-zÀ-ž'’-])" + _token_pattern(author).pattern +
        r"\s*(?:et\s*(?P<latin>al\.?)|(?P<zh>等))\s*[,，(（]?\s*" +
        re.escape(year) + r"(?![0-9a-zA-Z])", re.I)
    boxes = []
    for match in pattern.finditer(text):
        start, end = match.span("latin" if match["latin"] else "zh")
        rect = pymupdf.Rect(chars[start][1])
        for i in range(start+1, end):
            rect |= chars[i][1]
        if rect.width <= 3 * rect.height:
            boxes.append(rect)
    if len(boxes) == 1:
        return boxes[0]
    if boxes and expected is not None:
        boxes.sort(key=lambda box: _distance(expected, box))
        if _distance(expected, boxes[1]) - _distance(expected, boxes[0]) > .5:
            return boxes[0]
    return None


def _translated_label(page, region, style, chunks):
    """同段只有一个带颜色的外链时，用保留的颜色核实译后链接文字。

    原来分两行的链接可能合并到一行。仅在后半段开头有可核对的独立标识
    （如版本号）时分段，不把同一个矩形重复贴给两个源链接。
    """
    texts, index = chunks
    _, color, size = style
    spans = sorted(((box.x0, text, box) for text, shade, height, box in _colored_spans(page)
                    if color == shade and abs(size - height) < size * .1
                    and region.contains((box.tl+box.br)/2)),
                   key=lambda item: item[0])
    if not spans:
        return None
    # 只允许同一基线连续的文字，跨行、其它链接和有大空隙的多段都不猜。
    for (_, _, a), (_, _, b) in zip(spans, spans[1:]):
        if abs(a.y0 - b.y0) > size * .35 or not -1 <= b.x0 - a.x1 <= size:
            return None
    starts = [0]
    for text in texts[1:]:
        token = text.split()[0]
        matches = [i for i, (_, value, _) in enumerate(spans) if value == token]
        if len(token) < 2 or len(matches) != 1 or matches[0] <= starts[-1]:
            return None
        starts.append(matches[0])
    starts.append(len(spans))
    box = pymupdf.Rect()
    for _, _, part in spans[starts[index]:starts[index + 1]]:
        box |= part
    return box


def _nonempty_link_records(records):
    """Keep every real hotspot. Some PDFs also encode empty line-break
    fragments pointing to the same destination as a visible link on that page.
    An isolated broken annotation is still reported to the caller.
    """
    def key(record):
        dest = record["destination"]
        if dest.get("type") == "uri" and dest.get("uri"):
            return record["source_page"], "uri", dest["uri"]
        if dest.get("type") == "goto" and dest.get("nameddest"):
            return record["source_page"], "goto", dest["nameddest"], dest.get("page")
        return None

    actual = {key(r) for r in records if not _as_rect(r["source_from_unrotated"]).is_empty}
    actual.discard(None)
    return [r for r in records if not _as_rect(r["source_from_unrotated"]).is_empty or key(r) not in actual]


def _author_list(text):
    if "," not in text:
        return ()
    parts = re.split(r",?\s+(?:and|&)\s+", text)
    if len(parts) != 2:
        return ()
    names = (*re.split(r",\s*",parts[0]),parts[1])
    if 3<=len(names)<=8 and all(re.fullmatch(r"[A-ZÀ-Þ][A-Za-zÀ-ž'’-]{1,36}",n)for n in names):
        return names
    return ()


def _associate_printed_pairs(group):
    """Bind two neighboring links on a single printed reference to each other."""
    identities = set()
    for left, right in zip(group, group[1:]):
        if left["source_page"] != right["source_page"]:
            continue
        year = right["source_text"].strip(" \t,.()[];")
        author = left["source_text"].strip(" \t,.()[];")
        multiple = _author_list(author)
        if (not re.fullmatch(r"(?:19|20)\d{2}[a-z]?", year) or
                not (multiple or _AUTHOR_YEAR_RE.fullmatch(author+", "+year))):
            continue
        a, b = (_as_rect(r["source_from_unrotated"]) for r in (left,right))
        if not a or not b:
            continue
        limit = max(a.height, b.height)
        inline = abs(a.y0-b.y0) <= .5*limit and -3 <= b.x0-a.x1 <= 1.45*limit
        wrapped = .5*limit < b.y0-a.y0 <= 1.8*limit and b.x0 < a.x0
        if inline or wrapped:
            left["_printed_pair"] = (author, year, "author")
            right["_printed_pair"] = (author, year, "year")
            if multiple:
                identities.add((multiple[0],year))
    identities.update(_wrapped_surnames(group))
    for head, tail, date in zip(group, group[1:], group[2:]):
        if not head["source_page"] == tail["source_page"] == date["source_page"]:
            continue
        name = head["source_text"].strip(" \t,.()[];")
        year = date["source_text"].strip(" \t,.()[];")
        if (not re.fullmatch(r"et\s+al", tail["source_text"].strip(" \t,.()[];"), re.I)
                or not re.fullmatch(r"[A-Z][A-Za-zÀ-ž'’-]+", name)
                or not re.fullmatch(r"(?:19|20)\d{2}[a-z]?", year)):
            continue
        a, b, c = (_as_rect(r["source_from_unrotated"]) for r in (head, tail, date))
        if (a.x0 > b.x0 and .5*a.height < b.y0-a.y0 <= 1.85*a.height
                and abs(b.y0-c.y0) < .35*b.height and -3 <= c.x0-b.x1 <= b.height):
            identities.add((name, year))
            head["_printed_pair"] = (name, year, "author")
            tail["_citation_tail"] = (name, year)
            date["_printed_pair"] = (name + " et al", year, "year")
    return identities


def _printed_pair_rect(page, region, pair, ordinal=None, *, continuations=None):
    """Resolve a year using the adjacent name, even when that year occurs many times."""
    author, year, part = pair
    chars = _text_chars(page, region)
    names = re.split(r"\s+(?:and|&)\s+",author)
    multiple = _author_list(author)
    if multiple:
        tokens = [_token_pattern(n).pattern for n in multiple]
        name = (r"\s*[,，、]\s*".join(tokens[:-1])+
                r"\s*[,，、]?\s*(?:and|和|与|及|&)\s*"+tokens[-1])
    elif author.lower().endswith(" et al"):
        name = _token_pattern(author[:-6]).pattern + r"\s*(?:et\s*al|等人?)"
    elif len(names) == 2:
        name = r"\s*(?:and|和|与|及|&)\s*".join(_token_pattern(n).pattern for n in names)
    else:
        name = _token_pattern(author).pattern
        if part == "year":
            name += (r"(?:\s*(?:et\s*al|等人?)|"
                     r"\s*(?:and|和|与|及|&)\s*[A-Za-zÀ-ž'’-]{2,40})?")
    pattern = re.compile(
        r"(?P<author>" + name + r")\.?\s*[,，(（]?\s*"
        r"(?:(?:19|20)\d{2}[a-z]?\s*[,，]\s*){0,3}(?P<year>" + re.escape(year) + r")", re.I)
    text = "".join(value for value, _ in chars)
    if len(text) != len(chars):
        return None
    def adjacent(index):
        if not 0 < index < len(chars):
            return False
        a, b = chars[index-1][1], chars[index][1]
        return abs(a.y0-b.y0) < .4*a.height and -2 <= b.x0-a.x1 < .35*a.height

    matches = [m for m in pattern.finditer(text)
               if not (adjacent(m.start()) and re.fullmatch(r"[A-Za-zÀ-ž'’-]", text[m.start()-1]))
               and not (adjacent(m.end()) and re.fullmatch(r"[0-9a-zA-Z]", text[m.end()]))]
    if ordinal is not None and ordinal[1] == len(matches) and 0 <= ordinal[0] < len(matches):
        match = matches[ordinal[0]]
    elif len(matches) == 1 and ordinal is None:
        match = matches[0]
    else:
        return None
    if isinstance(part,tuple):
        start, stop = match.span("author")
        cut = re.search(_token_pattern(part[1]).pattern, text[start:stop], re.I)
        if not cut or not cut.start():
            return None
        if part[0] == "head":
            stop = start+cut.start()
        else:
            start += cut.start()
    else:
        start, stop = match.span(part)
    box = pymupdf.Rect(chars[start][1])
    height = box.height
    lines = []
    for _, rect in chars[start+1:stop]:
        if multiple and .65*height<rect.y0-box.y0<=1.9*height and rect.x0<box.x0:
            lines.append(box)
            box = pymupdf.Rect(rect)
            continue
        box |= rect
    lines.append(box)
    if any(r.height>1.65*height for r in lines) or len(lines)>1 and continuations is None:
        return None
    if continuations is not None:
        continuations.extend(lines[1:])
    return lines[0]


def _wrapped_surnames(group):
    """Recover first-author names split by hyphenation across two print lines."""
    found = set()
    for head, middle, year in zip(group, group[1:], group[2:]):
        if (not head["source_text"].endswith("-")
                or not head["source_page"] == middle["source_page"] == year["source_page"]):
            continue
        a, b, c = (_as_rect(r["source_from_unrotated"]) for r in (head,middle,year))
        if not (a.x0 > b.x0 and .55*a.height < b.y0-a.y0 <= 1.85*a.height
                and abs(b.y0-c.y0) < .35*b.height and -3 <= c.x0-b.x1 <= b.height):
            continue
        name = (head["source_text"][:-1] + middle["source_text"]).strip(" \t,.()[];")
        joined = name + " " + year["source_text"]
        match = _AUTHOR_YEAR_RE.fullmatch(joined.strip(" ();,"))
        names = _author_list(name)
        date = year["source_text"].strip(" \t,.()[];")
        if match or (names and re.fullmatch(r"(?:19|20)\d{2}[a-z]?",date)):
            identity = match.groups() if match else (names[0],date)
            found.add(identity)
            suffix = re.match(r"[A-Za-zÀ-ž'’]+", middle["source_text"])
            if suffix:
                head["_printed_pair"] = (name, identity[1], ("head", suffix[0]))
                middle["_printed_pair"] = (name, identity[1], ("tail", suffix[0]))
                year["_printed_pair"] = (name, identity[1], "year")
    return found


def _footnote_number(page, rect, destination):
    """Superscript links can include the edge of a neighboring letter."""
    if not re.fullmatch(r"Hfootnote\.\d+",destination.get("nameddest") or ""):
        return None
    inside = [(c,b) for c,b in _text_chars(page, rect+(-5,-4,5,4))
              if c.strip() and rect.contains((b.tl+b.br)/2)]
    code = "".join(c for c,_ in inside)
    if not re.fullmatch(r"\d{1,3}",code) or max(b.height for _,b in inside) > rect.height*.9:
        return None
    anchor = _target_anchor_text(page.parent,destination)
    if anchor and re.match(r"^"+code+r"(?!\d)", anchor["text"]):
        return code
    return None


def _whole_label(paragraph,text,source_rect):
    """Only an entire single-line URI label can become one translated hotspot."""
    source = _paragraph_box(paragraph)
    output = _paragraph_text_bbox(paragraph)
    if (not source or not output or not paragraph.get("output_text_bbox")
            or min(output.width,output.height,source.width,source.height)<=0
            or output.height > 1.65*source_rect.height or source.height>1.65*source_rect.height
            or (source & source_rect).width < source.width*.94):
        return None
    before = re.sub(r"\s+","",_normalized_text(paragraph.get("source_text") or ""))
    actual = re.sub(r"\s+","",_normalized_text(text))
    return output if len(actual)>=9 and before==actual else None


def obscuring_citations(links, width):
    """Identify erroneous full lines between two ends of a split citation.

    TeX can extend one reference from the bottom of the left column through
    every line on the right, obscuring unrelated references. Keep both ends
    and all genuine links inside the affected column.
    """
    groups = {}
    for i,link in enumerate(links):
        name = link.get("nameddest")
        if (isinstance(name,str) and name.lower().startswith("cite.")
                and isinstance(link.get("from"),pymupdf.Rect) and not link["from"].is_empty):
            groups.setdefault(name,[]).append((i,link["from"]))
    hidden = set()
    for name,entries in groups.items():
        if len(entries)<6:
            continue
        rows = sorted(((i,b) for i,b in entries if b.x0 >= .48*width and b.width>=.25*width),
                      key=lambda item:item[1].y0)
        if len(rows)<4:
            continue
        last = rows[-1][1]
        if (any(max(abs(r.x0-last.x0),abs(r.x1-last.x1))>.01*width for _,r in rows)
                or any(not 0 < b.y0-a.y0 <= 1.8*max(a.height,b.height)
                       for (_,a),(_,b) in zip(rows,rows[1:]))):
            continue
        narrow = [r for _,r in entries if r.width<.18*width and
                  abs(r.y0-last.y1)<2*max(r.height,last.height)]
        if not (any(r.x1<=width/2 for r in narrow)
                and any(abs(r.x0-last.x0)<.02*width for r in narrow)):
            continue
        covered = {key for key,items in groups.items() if key!=name
                   for _,r in items if r.width < .18*width
                   and any((r.tl+r.br)/2 in box for _,box in rows)}
        if len(covered)>=2:
            hidden.update(i for i,_ in rows)
    return hidden


def _source_links(source_doc: Any, paragraphs: list[dict[str, Any]],
                  unchanged_pages: frozenset[int] = frozenset()) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for page_index, page in enumerate(source_doc):
        links = page.get_links()
        obscuring = obscuring_citations(links,page.rect.width)
        for idx,link in enumerate(links):
            if idx in obscuring:
                continue
            rect = _visible_rect_to_unrotated(link.get("from"), page)
            destination = _resolve_destination(source_doc, link)
            style = None
            cluster = None
            if page_index in unchanged_pages and (
                    destination.get("type") != "goto" or destination["page"] in unchanged_pages):
                under = line = ""
                anchor = {"type": "geometry", "text": ""}
                paragraph = None
            else:
                try:
                    under = _page_extract(page, 'get_textbox', rect)
                except Exception:
                    under = ""
                line = _line_context(page, rect)
                style = _source_style(page, rect)
                if style and style[0] in _normalized_text(under):
                    under = style[0]
                if destination.get("type") == "uri":
                    if "\n" in under and not style:
                        visible = _centered_link_text(page, rect)
                        if (visible and len(visible[0]) >= 4
                                and (visible[0] in destination.get("uri", "")
                                     or not re.search(r"https?://", under, re.I))):
                            under = visible[0]
                    anchor = _anchor_from_uri(under, destination.get("uri", ""))
                else:
                    name = destination.get("nameddest") or ""
                    citation = name.lower().startswith("cite.")
                    number = under.strip(" \r\n\t,.[];").isdigit()
                    focused = (_centered_link_text(page, rect)
                               if destination.get("type") == "goto" and
                               (name.startswith("PAX@") or citation or number) else None)
                    if focused:
                        token, printed_line, label, cluster = focused
                        if name.startswith("PAX@") or citation or cluster:
                            under, line = token, printed_line
                    footnote = _footnote_number(page,rect,destination)
                    anchor = _anchor_from_text(footnote or under, footnote or (under if citation else line))
                    if cluster:
                        anchor.update(type="number", text=under, number=under, label="reference")
                    elif focused and label and not citation and re.fullmatch(r"(?:\d+|[A-Z])(?:\.\d+)*", under):
                        anchor.update(text=under, number=under, type="number", label=label, printed_label=label)
                paragraph = _find_source_paragraph(rect, page_index, paragraphs)
            records.append({
                "kind": _KIND_NAMES.get(int(link.get("kind", KIND_NONE)), "unknown"),
                "kind_number": int(link.get("kind", KIND_NONE)),
                "source_page": page_index,
                "source_from": _rect_list(link.get("from")),
                "source_from_unrotated": _rect_list(rect),
                "source_text": _preview(under, 120),
                "source_line": _preview(line, 200),
                "_cluster": cluster,
                "anchor": anchor,
                "_style": style,
                "destination": destination,
                "source_paragraph": paragraph,
                "link": link,
            })
    # 同一目标的作者与年份共用身份见证。仅接受源正文确实带有的作者年份对，
    # 不从目的地名称猜作者，也不把任意同年份文献当成目标。
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    labels = {}
    for record in records:
        destination = record["destination"]
        paragraph = record["source_paragraph"]
        if destination.get("type") == "uri" and paragraph:
            labels.setdefault((record["source_page"], paragraph["id"]), []).append(record)
        if destination.get("type") == "goto":
            name = destination.get("nameddest")
            point = tuple(destination.get("point") or ())
            # A PAX-generated name serializes the annotation, even when
            # author and year point at the very same reference. Only group
            # annotations with a matching page, point and publisher prefix.
            if point and name and name.startswith("PAX@"):
                name = re.sub(r"(?<=\.pax)@\d+$","",name)
            key = (destination.get("page"),name,point)
            groups.setdefault(key, []).append(record)
    for group in labels.values():
        if len(group)==1:
            r=group[0]
            r["_whole_label"] = _whole_label(r["source_paragraph"],r["source_text"],
                                            _as_rect(r["source_from_unrotated"]))
        if (len({r["destination"]["uri"] for r in group}) == 1
                and all(r["_style"] and r["anchor"]["type"] == "text"
                        and not re.search(r"https?:|www\.|//", r["source_text"], re.I) for r in group)
                and len({r["_style"][1] for r in group}) == 1):
            chunks = [r["_style"][0] for r in group]
            for index, r in enumerate(group):
                r["_label_chunks"] = (chunks, index)
    wrapped = {}
    for group in groups.values():
        name = group[0]["destination"].get("nameddest") or ""
        wrapped_names = (_associate_printed_pairs(group)
                         if name.lower().startswith(("cite.", "pax@")) else set())
        publisher = re.fullmatch(r"(fig(?:ure)?|tab(?:le)?)[.:-]?\d+", name, re.I)
        if publisher:
            numbers = {r["source_text"].strip(" \t.,()") for r in group
                       if re.fullmatch(r"\d{1,4}", r["source_text"].strip(" \t.,()"))}
            if len(numbers) == 1:
                number = next(iter(numbers))
                label = "figure" if publisher[1].lower().startswith("fig") else "table"
                for record in group:
                    record["_caption_number"] = number
                    if re.fullmatch(r"(?:Figs?|Figures?|Tab(?:le)?s?)\.?", record["source_text"], re.I):
                        record["anchor"].update(type="label", number=number, label=label)
            continue
        author_votes, year_votes = [], []
        for index, record in enumerate(group):
            under = record["source_text"]
            if not record.get("_citation_tail") and re.fullmatch(r"(?:et\s+)?al\.?", under, re.I):
                # A line starting with "et al." does not contain its author's
                # name. Check the original line break, not the destination ID.
                page_index = record["source_page"]
                if page_index not in wrapped:
                    wrapped[page_index] = _wrapped_citation_fragments(source_doc[page_index])
                rect = _as_rect(record["source_from_unrotated"])
                center = (rect.tl + rect.br) / 2
                local = {pair for box, pair in wrapped[page_index] if box.contains(center)}
                if len(local) == 1:
                    record["_citation_tail"] = next(iter(local))
            for match in _AUTHOR_YEAR_RE.finditer(record["source_line"]):
                if match.group(1).casefold() in under.casefold():
                    author_votes.append((index, match.groups()))
                elif under.strip(_SENTENCE_PUNCTUATION).strip() == match.group(2):
                    year_votes.append((index, match.groups()))
        votes = author_votes or year_votes
        identities = {identity for _, identity in votes}
        if len(identities) > 1 or any(re.search(r"\band\s*$", r["source_text"], re.I) for r in group):
            # A wrapped "Mason and / Reed, 2020" may have a single, wrong
            # first-author vote. Verify the glyphs spanning that line break
            # even in the absence of a second vote.
            identities.clear()
            for index, identity in votes:
                record = group[index]
                page_index = record["source_page"]
                if page_index not in wrapped:
                    wrapped[page_index] = _wrapped_citation_fragments(source_doc[page_index])
                rect = _as_rect(record["source_from_unrotated"])
                center = (rect.tl + rect.br) / 2
                local = {pair for box, pair in wrapped[page_index] if box.contains(center)}
                identities.update(local or {identity})
        if wrapped_names and {p[1] for p in identities} <= {p[1] for p in wrapped_names}:
            identities = wrapped_names
        if len(identities) == 1:
            identity = next(iter(identities))
            for record in group:
                record["_reference_identity"] = identity
        elif len(identities) > 1:
            for record in group:
                record["_reference_ambiguous"] = True
        occurrences = {}
        for record in group:
            pair = record.get("_printed_pair")
            identity = record.get("_reference_identity")
            if not pair and identity and record["source_text"].strip(" \t,.()[];") == identity[1]:
                pair = (*identity, "year")
                record["_printed_pair"] = pair
            if pair:
                occurrences.setdefault((record["source_page"],pair),[]).append(record)
        for siblings in occurrences.values():
            if len(siblings)>1:
                for index, record in enumerate(siblings):
                    record["_pair_ordinal"] = (index,len(siblings))
    return records


def _citation_numbers(line: str) -> tuple[str, list[int]]:
    for match in _CITATION_GROUP_RE.finditer(line or ""):
        numbers = [int(value) for value in re.findall(r"\d{1,4}", match.group(0))]
        if len(numbers) >= 2:
            return match.group(0), numbers
    return "", []


def _assign_group_ordinals(records: list[dict[str, Any]]) -> dict[int, tuple[int, int]]:
    """Assign source-order ordinals for duplicate anchors and citation clusters."""
    groups: dict[tuple[int, str], list[int]] = {}
    mentions: dict[tuple[int, str], list[int]] = {}
    for index, record in enumerate(records):
        paragraph = record.get("source_paragraph")
        anchor = record.get("anchor") or {}
        text = str(anchor.get("text") or "")
        if paragraph is None or not text:
            continue
        key = (int(paragraph["id"]), text)
        if anchor.get("type") == "label" and anchor.get("label") and anchor.get("number"):
            # Fig. 3 and Figs. 3/4 yield the same translated label; Fig. 4
            # must not consume an ordinal for Fig. 3.
            key = (int(paragraph["id"]), f"label:{anchor['label']}:{anchor['number']}")
        # [4, 7, 18] 里的每个数字链接属于同一个簇：按括号列表分组、
        # 按源阅读顺序配对译文中的数字，避免 4 被 7/18 挤掉或错位。
        if anchor.get("type") == "number" and text.isdigit():
            # 同一段的 [7] 与 [4, 7] 各占一次 7。跨组计数，否则孤立的
            # [7] 也会抢占已定位到 [4, 7] 的那个数字。
            mentions.setdefault(key, []).append(index)
            if not record.get("_cluster"):
                group_text, numbers = _citation_numbers(record.get("source_line", ""))
                if numbers and int(text) in numbers:
                    record["_cluster"] = {
                        "text": group_text,
                        "numbers": numbers,
                        "index": numbers.index(int(text)),
                    }
            if record.get("_cluster"):
                key = (int(paragraph["id"]), "cluster:" + record["_cluster"]["text"])
        groups.setdefault(key, []).append(index)
    result: dict[int, tuple[int, int]] = {}
    for indexes in (*groups.values(), *mentions.values()):
        if len(indexes) < 2:
            continue
        ordered = sorted(indexes, key=lambda index: (
            records[index].get("source_from_unrotated", [0, 0, 0, 0])[1],
            records[index].get("source_from_unrotated", [0, 0, 0, 0])[0]))
        for ordinal, index in enumerate(ordered):
            result[index] = (ordinal, len(ordered))
    return result


def _restore_one(record: dict[str, Any], output_doc: Any, source_doc: Any,
                 paragraphs: list[dict[str, Any]], page_mapping: dict[int, int],
                 ordinals: dict[int, tuple[int, int]], output_record_index: int,
                 unchanged_pages: frozenset[int] = frozenset()
                 ) -> dict[str, Any]:
    destination = record["destination"]
    source_page_index = int(record["source_page"])
    output_page_index = page_mapping.get(source_page_index)
    record = dict(record)
    record["output"] = {}
    if record.get("_reference_ambiguous"):
        original = destination.get("page")
        if (original not in page_mapping or
                not _reference_unchanged(source_doc[original], output_doc[page_mapping[original]], destination)):
            record["status"] = "unresolved"
            record["reason"] = "target_anchor_ambiguous"
            return record
    if destination.get("type") == "unsupported":
        record["status"] = "unsupported"
        record["reason"] = destination.get("reason", "unsupported")
        return record
    if destination.get("type") == "invalid":
        record["status"] = "unresolved"
        record["reason"] = destination.get("reason", "invalid_destination")
        return record
    if output_page_index is None:
        record["status"] = "unresolved"
        record["reason"] = "output_page_missing"
        return record

    output_page = output_doc[output_page_index]
    source_page = source_doc[source_page_index]
    paragraph = record.get("source_paragraph")
    output_paragraph = None
    if paragraph is not None:
        for candidate in paragraphs:
            if candidate.get("id") == paragraph.get("id"):
                output_paragraph = candidate
                break
    if (output_paragraph is not None and
            output_paragraph.get("output_page") != output_page_index):
        output_paragraph = None

    region = _region_for_link(output_paragraph, output_page)
    anchor = record.get("anchor") or {}
    ordinal_pair = ordinals.get(output_record_index)
    ordinal = ordinal_pair[0] if ordinal_pair else None
    group_size = ordinal_pair[1] if ordinal_pair else None
    expected = _expected_output_point(
        _as_rect(record["source_from_unrotated"]),
        _paragraph_box(paragraph) if paragraph else None,
        _paragraph_text_bbox(output_paragraph) if output_paragraph else None)

    cluster_rect = None
    cluster = record.get("_cluster")
    if cluster and anchor.get("type") == "number":
        cluster_rect = _find_cluster_rect(output_page, region, cluster)

    tail = record.get("_citation_tail")
    colored = _styled_hotspot(output_page, record.get("_style"), region)
    pair = record.get("_printed_pair")
    paired = None
    continuations = []
    if pair:
        if record.get("_pair_ordinal"):
            paired = _printed_pair_rect(output_page, _page_text_rect(output_page), pair,
                                        record["_pair_ordinal"],continuations=continuations)
        if paired is None:
            paired = _printed_pair_rect(output_page, region, pair,continuations=continuations)
    uri_parts = []
    if (source_page_index not in unchanged_pages and destination.get("type") == "uri"
            and anchor.get("label") == "url"):
        uri_parts = _printed_uri_parts(output_page, region, destination["uri"], anchor["text"])
    if source_page_index in unchanged_pages:
        rect = _as_rect(record["source_from_unrotated"])
        record["mapped_by"] = "geometry"
    elif uri_parts:
        rect = uri_parts[0]
        record["anchor"]["mapped"] = "printed_url"
    elif (destination.get("type") == "uri" and
          (output_paragraph is None or anchor.get("type") == "graphics")
          and _same_uri_ink(source_page, output_page, _as_rect(record["source_from_unrotated"]))):
        rect = _as_rect(record["source_from_unrotated"])
        record["anchor"]["mapped"] = "preserved_link_text"
    elif tail:
        rect = _citation_tail_rect(output_page, region, tail, expected)
        if rect is None:
            record.update(status="unresolved", reason="citation_tail_not_verified")
            return record
        record["anchor"]["mapped"] = "citation_tail"
    elif paired is not None:
        rect = paired
        record["anchor"]["mapped"] = "author_year_pair"
    elif cluster_rect is not None:
        rect = cluster_rect
        record["mapped_by"] = "citation_cluster"
        record["anchor"]["mapped"] = "citation_cluster"
    elif colored is not None:
        rect = colored
        record["anchor"]["mapped"] = "styled_text"
    elif anchor.get("type") == "graphics" and (
            destination.get("type") == "uri"
            or (destination.get("type") == "goto"
                and output_paragraph is None and expected is None)):
        rect, reason = _graphics_rect(
            _as_rect(record["source_from_unrotated"]), output_page, source_page)
        if rect is None:
            record["status"] = "unresolved"
            record["reason"] = reason
            return record
        record["anchor"]["mapped"] = "graphics_geometry"
    else:
        rect, reason = _find_anchor_rect(
            output_page, anchor, region, expected, ordinal, group_size)
        if (rect is None and destination.get("type") == "uri" and output_paragraph
                and _same_uri_ink(source_page, output_page, _as_rect(record["source_from_unrotated"]))):
            rect = _as_rect(record["source_from_unrotated"])
            record["anchor"]["mapped"] = "preserved_link_text"
        if rect is None and output_paragraph and record.get("_whole_label"):
            box=record["_whole_label"]
            if _page_text_rect(output_page).contains(box) and _text_chars(output_page,region):
                rect,reason=box,""
                record["anchor"]["mapped"]="translated_whole_label"
        if rect is None and output_paragraph and record.get("_label_chunks"):
            rect = _translated_label(output_page, region, record["_style"], record["_label_chunks"])
            if rect:
                record["anchor"]["mapped"] = "translated_label"
        identity = record.get("_reference_identity")
        if rect is None and identity and anchor.get("type") == "text":
            author, year = identity
            if re.fullmatch(r"[(（]?\s*" + re.escape(author) + r"\s+et\s+al\.?",
                            record["source_text"], re.I):
                # “等”属于作者热区；用随后的同一年份核实引用，年份热区仍单独恢复。
                author_pattern = _token_pattern(author).pattern
                translated = re.compile(r"(?<![A-Za-zÀ-ž'’-])" + author_pattern +
                                        r"\s*等(?=\s*[,，]\s*" + re.escape(year) +
                                        r"(?![A-Za-z0-9]))", re.I)
                hits = _match_rects(_text_chars(output_page, region), translated)
                if len(hits) == 1:
                    rect, reason = hits[0]["rect"], ""
        if rect is None and region != _page_text_rect(output_page):
            if anchor.get("type") in ("bracket", "paren", "roman", "number") or (
                    anchor.get("type") == "text" and
                    len(str(anchor.get("text", ""))) >= 6):
                rect, reason = _find_anchor_rect(
                    output_page, anchor, _page_text_rect(output_page),
                    expected, ordinal, group_size)
                if rect is not None:
                    reason = ""
        if rect is None and anchor.get("type") in (
                "number", "roman", "graphics"):
            rect, fallback = _fallback_anchor_rect(
                output_paragraph,
                _as_rect(record["source_from_unrotated"]),
                expected,
                anchor,
                output_page,
            )
            if rect is not None:
                reason = ""
                record["mapped_by"] = fallback
                record["anchor"]["mapped"] = fallback
        if rect is None:
            record["status"] = "unresolved"
            record["reason"] = reason
            return record

    if destination.get("type") == "uri":
        boxes = uri_parts or [rect]
        xref = _insert_link(output_doc, output_page, boxes[0], destination, None, None)
        record["output"] = {"page": output_page_index, "from": _rect_list(boxes[0]),
                            "uri": destination["uri"], "xref": xref}
        for extra in boxes[1:]:
            _insert_link(output_doc, output_page, extra, destination, None, None)
            record["output"].setdefault("continuations", []).append(_rect_list(extra))
    else:
        target_page, target_point, target_reason = _target_point_for_link(
            destination, paragraphs, output_doc, page_mapping, source_doc,
            anchor_text=str(record.get("_caption_number") or (record.get("anchor") or {}).get("text") or ""),
            reference_identity=record.get("_reference_identity"),
            printed_label=anchor.get("printed_label", ""),
            unchanged_pages=unchanged_pages)
        if target_page is None or target_point is None:
            record["status"] = "unresolved"
            record["reason"] = target_reason or "target_missing"
            return record
        xref = _insert_link(output_doc, output_page, rect, destination,
                            target_page, target_point)
        record["output"] = {
            "page": output_page_index, "from": _rect_list(rect),
            "target_page": target_page, "target_to": _point_list(target_point),
            "xref": xref,
        }
        if record["anchor"].get("mapped")=="author_year_pair":
            for box in continuations:
                _insert_link(output_doc,output_page,box,destination,target_page,target_point)
                record["output"].setdefault("continuations",[]).append(_rect_list(box))
        if target_reason:
            record["target_note"] = target_reason
    record["status"] = "restored"
    record["reason"] = ""
    return record


def _mapping_payload(source_path: str, output_path: str, source_doc: Any,
                     output_doc: Any, records: list[dict[str, Any]],
                     stats: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": MAPPING_VERSION,
        "source": os.path.abspath(source_path),
        "output": os.path.abspath(output_path),
        "source_pages": len(source_doc),
        "output_pages": len(output_doc),
        "paragraphs": [
            {key: value for key, value in paragraph.items()
             if key in ("id", "source_page", "source_box", "source_text",
                        "output_page", "output_box", "output_text_bbox",
                        "output_formula_boxes")}
            for paragraph in paragraphs
        ] if (paragraphs := stats.get("_paragraphs") or []) else [],
        "stats": {key: value for key, value in stats.items()
                  if key not in ("records", "_paragraphs")},
        "links": [
            {key: value for key, value in record.items()
             if key not in ("link", "source_paragraph")}
            for record in records
        ],
    }


def _clear_owned_links(source_path: str, output_path: str, output_doc: Any,
                       records: list[dict[str, Any]], mapping_path: str,
                       log: Callable[[dict[str, Any]], None] | None) -> None:
    """仅删除源 Rect+目标或上次恢复映射可确认归属的 Link；其它注释保留。"""
    owned = [
        (record["source_page"], record["source_from_unrotated"], record["destination"])
        for record in records
    ]
    if os.path.isfile(mapping_path):
        try:
            with open(mapping_path, encoding="utf-8") as handle:
                previous = json.load(handle)
            if (os.path.normcase(os.path.abspath(previous.get("source", ""))) ==
                    os.path.normcase(os.path.abspath(source_path)) and
                    os.path.normcase(os.path.abspath(previous.get("output", ""))) ==
                    os.path.normcase(os.path.abspath(output_path))):
                for record in previous.get("links", []):
                    output = record.get("output") or {}
                    if record.get("status") != "restored" or not output:
                        continue
                    destination = ({"type": "uri", "uri": output["uri"]}
                                   if "uri" in output else {
                                       "type": "goto", "page": output.get("target_page"),
                                       "point": output.get("target_to")})
                    owned.append((output["page"], output["from"], destination))
                    for part in output.get("continuations", []):
                        owned.append((output["page"], part, destination))
        except (OSError, ValueError, TypeError, KeyError) as error:
            if log:
                log({"event": "link_cleanup_mapping_unavailable", "reason": type(error).__name__, "count": 1})
    for page in output_doc:
        for existing in page.get_links():
            rect = _visible_rect_to_unrotated(existing["from"], page)
            destination = _resolve_destination(output_doc, existing)
            for page_index, previous_rect, previous_destination in owned:
                if page_index != page.number or not all(abs(a - b) <= 1 for a, b in zip(rect, previous_rect)):
                    continue
                same = destination == previous_destination
                if destination.get("type") == previous_destination.get("type") == "goto":
                    same = (destination.get("page") == previous_destination.get("page") and
                            destination.get("point") is not None and previous_destination.get("point") is not None and
                            all(abs(a - b) <= 1 for a, b in zip(destination["point"], previous_destination["point"])))
                if same:
                    page.delete_link(existing)
                    break


def _failure_summary(item: dict[str, Any]) -> dict[str, Any]:
    """失败位置：物理页码及原 PDF 左上角点坐标 region；未知区域省略。"""
    result = {"page": item.get("source_page", -1) + 1,
              "text": item.get("anchor", {}).get("text", ""),
              "kind": item.get("kind", ""), "reason": item.get("reason", "")}
    raw = item.get("source_from_unrotated")
    if (isinstance(raw, (list, tuple)) and len(raw) == 4 and
            all(isinstance(v, (int, float)) and not isinstance(v, bool) and _finite(v) for v in raw) and
            raw[2] > raw[0] >= 0 and raw[3] > raw[1] >= 0):
        result["region"] = _rect_list(raw)
    return result


def restore_links(source_path: str, output_path: str,
                  paragraph_map: dict[str, Any] | list[dict[str, Any]] | None = None,
                  mapping_path: str | None = None,
                  log: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Restore all source links in output_path in place and write a mapping."""
    if isinstance(paragraph_map, dict):
        paragraphs = list(paragraph_map.get("paragraphs") or [])
    else:
        paragraphs = list(paragraph_map or [])

    source_doc = pymupdf.open(source_path)
    output_doc = pymupdf.open(output_path)
    try:
        if source_doc.is_encrypted:
            source_doc.authenticate("")
        if output_doc.is_encrypted:
            output_doc.authenticate("")
        # These documents are private to this call. From here until saveIncr,
        # only /Link annotations and their Rect/A dictionaries are modified;
        # they have no appearance stream and do not paint text, drawings or images.
        # Never attach caches to caller-owned documents or reuse across calls.
        source_doc._ztf_link_cache = _PageCache()
        output_doc._ztf_link_cache = _PageCache()
        ranges = paragraph_map.get("page_ranges") if isinstance(paragraph_map, dict) else None
        unchanged = _unchanged_pages(source_doc, output_doc, ranges)
        raw_records = _source_links(source_doc, paragraphs, unchanged)
        records = _nonempty_link_records(raw_records)
        _clear_owned_links(source_path, output_path, output_doc, records,
                           mapping_path or output_path + ".links.json", log)
        ordinals = _assign_group_ordinals(records)
        page_mapping = _page_map(source_doc, output_doc)
        restored_records = []
        for index, record in enumerate(records):
            try:
                restored = _restore_one(record, output_doc, source_doc, paragraphs,
                                        page_mapping, ordinals, index, unchanged)
            except Exception as error:
                restored = dict(record)
                restored["output"] = {}
                restored["status"] = "unresolved"
                restored["reason"] = "restore_error"
                restored["error"] = type(error).__name__
            restored_records.append(restored)
            if log:
                try:
                    log({"event": "link_record",
                         "page": restored.get("source_page", -1) + 1,
                         "text": restored.get("anchor", {}).get("text", ""),
                         "kind": restored.get("kind", ""),
                         "status": restored.get("status", ""),
                         "reason": restored.get("reason", "")})
                except Exception:
                    pass

        # 规格 T1：每个链接都记录 mapped_by（text / citation_cluster /
        # formula_box / geometry / unresolved）；前几类已在恢复过程中写入。
        for restored in restored_records:
            if restored.get("mapped_by"):
                continue
            if restored.get("status") == "restored":
                restored["mapped_by"] = "text"
            elif restored.get("status") == "unresolved":
                restored["mapped_by"] = "unresolved"

        if restored_records:
            timing.call('ztf_links.saveIncr[restore_links]', output_doc.saveIncr)
        stats = {
            "paragraphs": len(paragraphs),
            "source": len(restored_records),
            "empty_continuations": len(raw_records) - len(records),
            "restored": sum(1 for item in restored_records if item["status"] == "restored"),
            "unresolved": sum(1 for item in restored_records if item["status"] == "unresolved"),
            "unsupported": sum(1 for item in restored_records if item["status"] == "unsupported"),
            "by_kind": {name: sum(1 for item in restored_records if item.get("kind") == name)
                        for name in sorted({item.get("kind", "") for item in restored_records})},
            "unresolved_records": [
                _failure_summary(item)
                for item in restored_records if item["status"] == "unresolved"],
            "unsupported_records": [
                _failure_summary(item)
                for item in restored_records if item["status"] == "unsupported"],
        }
        if mapping_path is None:
            mapping_path = output_path + ".links.json"
        stats["_paragraphs"] = paragraphs
        payload = _mapping_payload(source_path, output_path, source_doc, output_doc,
                                   restored_records, stats)
        try:
            directory = os.path.dirname(os.path.abspath(mapping_path))
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(mapping_path, "w", encoding="utf-8", newline="\n") as handle:
                timing.call('ztf_links.mapping_json[restore_links]',
                            json.dump, payload, handle, ensure_ascii=False, indent=2, default=str)
            stats["mapping_path"] = mapping_path
        except OSError:
            stats["mapping_path"] = ""
            stats["mapping_error"] = "write_failed"
        stats["records"] = restored_records
        return stats
    finally:
        output_doc.close()
        source_doc.close()


def restore_dual_links(source_path: str, dual_path: str, mono_mapping_path: str,
                       mapping_path: str | None = None,
                       log: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Restore GOTO/URI links on both halves of a side-by-side dual PDF.

    The left half is the untouched source page, so source link rectangles apply.
    The right half is the translated page, so the monolingual mapping's output
    rectangles are shifted by one page width.  Each side keeps its own target
    side, matching the source link's intent.
    """
    with open(mono_mapping_path, encoding="utf-8") as handle:
        mono_payload = json.load(handle)
    mono_links = mono_payload.get("links") or []
    source_doc = pymupdf.open(source_path)
    dual_doc = pymupdf.open(dual_path)
    records: list[dict[str, Any]] = []
    try:
        if len(dual_doc) != len(source_doc):
            raise ValueError("双语文档页数与原文不一致")
        halves: list[float] = []
        for index in range(len(dual_doc)):
            source_width = float(source_doc[index].rect.width)
            dual_width = float(dual_doc[index].rect.width)
            # BabelDOC 的左半是原页，右半从原文页宽处开始；总宽可能
            # 因混合页面尺寸大于两倍，不能用总宽的一半做偏移。
            if dual_width < 2 * source_width - 1.5:
                raise ValueError("双语文档不是左右并排布局")
            halves.append(source_width)

        def insert(page_index: int, rect: Any, destination: dict[str, Any],
                   target_page: int | None, target_point: list[float] | None,
                   side: str, text: str) -> None:
            try:
                _insert_link(dual_doc, dual_doc[page_index], rect, destination,
                             target_page, target_point)
                records.append({"side": side, "page": page_index,
                                "from": _rect_list(rect), "text": text,
                                "status": "restored"})
            except Exception as error:
                records.append({"side": side, "page": page_index,
                                "from": _rect_list(rect), "text": text,
                                "status": "unresolved",
                                "error": type(error).__name__})

        for record in mono_links:
            if record.get("status") != "restored":
                records.append({"side": "both",
                                "status": record.get("status", "unresolved"),
                                "text": record.get("source_text", ""),
                                "reason": record.get("reason", "")})
                continue
            source_page = int(record.get("source_page", 0))
            if source_page >= len(dual_doc):
                continue
            if source_doc[source_page].rotation:
                # 旋转页左半坐标需要额外变换；记录为不支持，不猜造。
                records.append({"side": "both", "status": "unsupported",
                                "text": record.get("source_text", ""),
                                "reason": "rotated_source_page"})
                continue
            destination = record.get("destination") or {}
            text = str(record.get("source_text", ""))
            left_rect = pymupdf.Rect(record.get("source_from") or [0, 0, 0, 0])
            output = record.get("output") or {}
            if destination.get("type") == "uri":
                uri = destination.get("uri", "")
                if not uri:
                    continue
                insert(source_page, left_rect, {"type": "uri", "uri": uri},
                       None, None, "left", text)
                if output:
                    right_page = int(output.get("page", source_page))
                    offset = halves[right_page]
                    for box in [output["from"], *output.get("continuations", [])]:
                        rect = pymupdf.Rect(box) + (offset, 0, offset, 0)
                        insert(right_page, rect, {"type": "uri", "uri": uri},
                               None, None, "right", text)
                continue
            if not output:
                continue
            target_page = destination.get("page")
            target_point = destination.get("point")
            right_target_page = output.get("target_page")
            right_target_point = output.get("target_to")
            if target_page is None or target_point is None:
                continue
            insert(source_page, left_rect, {"type": "goto"},
                   int(target_page), list(target_point), "left", text)
            if right_target_page is None or right_target_point is None:
                continue
            right_page = int(output.get("page", source_page))
            offset = halves[right_page]
            rect = pymupdf.Rect(output.get("from") or [0, 0, 0, 0])
            rect = pymupdf.Rect(rect.x0 + offset, rect.y0,
                                rect.x1 + offset, rect.y1)
            insert(right_page, rect, {"type": "goto"},
                   int(right_target_page),
                   [float(right_target_point[0]) + offset,
                    float(right_target_point[1])],
                   "right", text)

        temp_path = dual_path + ".links.tmp"
        dual_doc.save(temp_path, garbage=0, deflate=True)
        dual_doc.close()
        os.replace(temp_path, dual_path)
        stats = {
            "source": len(mono_links),
            "restored": sum(1 for item in records if item.get("status") == "restored"),
            "unresolved": sum(1 for item in records if item.get("status") == "unresolved"),
            "unsupported": sum(1 for item in records if item.get("status") == "unsupported"),
            "left": sum(1 for item in records if item.get("side") == "left"),
            "right": sum(1 for item in records if item.get("side") == "right"),
        }
        if mapping_path is None:
            mapping_path = dual_path + ".links.json"
        payload = {"version": MAPPING_VERSION,
                   "source": os.path.abspath(source_path),
                   "output": os.path.abspath(dual_path),
                   "stats": stats, "links": records}
        try:
            directory = os.path.dirname(os.path.abspath(mapping_path))
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(mapping_path, "w", encoding="utf-8", newline="\n") as handle:
                timing.call('ztf_links.mapping_json[restore_dual_links]',
                            json.dump, payload, handle, ensure_ascii=False, indent=2, default=str)
            stats["mapping_path"] = mapping_path
        except OSError:
            stats["mapping_path"] = ""
        return stats
    finally:
        try:
            dual_doc.close()
        except Exception:
            pass
        source_doc.close()
