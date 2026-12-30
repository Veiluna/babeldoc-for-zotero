"""中文正文排版。只规划断行和位置，公式与字形仍由 BabelDOC 的原单元输出。"""
from __future__ import annotations

import copy
import functools
import itertools
import json
import logging
import math
import re
from collections import Counter, defaultdict
from typing import Any, NamedTuple

_OPEN = "（([【《“‘〈「『〔〖"
_CLOSE = "，。！？；：、,.!?;:）)]】》”’〉」』〕〗％%"
_PUNCTUATION = frozenset(_OPEN + _CLOSE)
_SEPARATORS = "/?.&#=_-;；"
_TOKEN = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\u3400-\u9fff，。；（）]+|"
    r"(?:图|表|式)\s*[（(]?\d+(?:\.\d+)*[）)]?|"
    r"[A-Za-z][A-Za-z0-9_-]*\d(?:\.\d+)+|"
    r"\d*[A-Za-z_][A-Za-z0-9_\-]*|\d+(?:[.,]\d+)*%?"
)
_CITATION = re.compile(r"[（(]([^()（）]+)[）)]")
_EPS = 0.001


def clean_citation_boundaries(paragraph):
    """仅修整已译正文里数字引文或区间外侧的英文逗号。

    这些字形来自原文的公式占位符。先复制当前组合，避免改动用于回退、
    对齐链接和记录原文的快照。括号内的千位分隔符及分数不参与处理。
    """
    parts = paragraph.pdf_paragraph_composition
    for i, (left, right) in enumerate(itertools.pairwise(parts)):
        formula = getattr(left, "pdf_formula", None)
        run = getattr(right, "pdf_same_style_unicode_characters", None)
        if not formula or not run or formula.pdf_curve or formula.pdf_form:
            continue
        following = (run.unicode or "").lstrip()
        if not following or following[0] not in "，；。！？、：内":
            continue
        chars = formula.pdf_character
        content = "".join(c.char_unicode or "" for c in chars)
        if not re.fullmatch(r"\[\s*\d+(?:\s*[,–−-]\s*\d+)*\s*\]\s*,\s*", content):
            continue
        closing = next((j for j, c in enumerate(chars) if c.char_unicode == "]"), None)
        if closing is None or closing + 1 >= len(chars):
            continue
        kept = chars[:closing+1]
        if not formula.box or not all(_visible_box(c) for c in kept):
            continue
        short = copy.copy(formula)
        short.pdf_character = kept
        short.box = copy.copy(formula.box)
        short.box.x2 = max(_visible_box(c).x2 for c in kept)
        parts[i] = copy.copy(left)
        parts[i].pdf_formula = short


def fit_small_caption(paragraph):
    """Use a small-caps caption's spare space for readable Chinese type."""
    if getattr(paragraph,"layout_label",None) not in {"table_caption","figure_caption","table_title"}:
        return
    style, box = getattr(paragraph,"pdf_style",None),getattr(paragraph,"box",None)
    size = getattr(style,"font_size",0) or 0
    if not box or not 5.8 <= size < 7.4:
        return
    text = getattr(paragraph,"unicode","") or ""
    if not re.search(r"[\u3400-\u9fff]", text):
        return
    target = min(7.6, size*1.2)
    # Leave the final fitting decision to the native caption renderer. Do
    # not enlarge dense legends, single line slots or chart annotations.
    width, height = box.x2-box.x, box.y2-box.y
    estimate = target*sum(.58 if c.isascii() else 1 for c in text)
    if height < 1.85*target or estimate > width*(1.75 if height > 2.85*target else .98):
        return
    changed = False
    for part in paragraph.pdf_paragraph_composition:
        run = getattr(part,"pdf_same_style_unicode_characters",None)
        face = getattr(run,"pdf_style",None)
        if face and abs((face.font_size or 0)-size)<.15:
            run.pdf_style = copy.copy(face)
            run.pdf_style.font_size = target
            changed = True
    if changed:
        paragraph.pdf_style = copy.copy(style)
        paragraph.pdf_style.font_size = target


def extend_prose_edges(page):
    """Reconcile a continuous physical row with a slightly narrower text region."""
    regions = [r for r in getattr(page, "page_layout", ()) if getattr(r, "box", None)]
    lines = [r.box for r in regions if r.class_name=="fallback_line"]
    real = [r for r in regions if r.class_name!="fallback_line"]
    changed = 0
    for area in real:
        if area.class_name not in ("plain text", "paragraph", "text", "abandon"):
            continue
        b = area.box
        width = b.x2-b.x
        if width < 90:
            continue
        for line in lines:
            height = line.y2-line.y
            if (not 3<=height<=24 or not b.y<=(line.y+line.y2)/2<=b.y2
                    or min(line.x2,b.x2)-max(line.x,b.x) < .42*width):
                continue
            left = max(0,b.x-line.x)
            right = max(0,line.x2-b.x2)
            if not left+right:
                continue
            if area.class_name=="abandon":
                # A short inset detection may cover the middle of a single
                # footnote. Never turn two adjacent columns into one row.
                if (not left*right or b.y2-b.y>1.65*height or left+right>width
                        or min(left,right) < height):
                    continue
            elif max(left,right)>min(2.4*height, .11*width):
                continue
            if any(other is not area and other.box.y < b.y2 and other.box.y2 > b.y
                   and ((left and other.box.x< b.x and other.box.x2>line.x)
                        or (right and other.box.x2>b.x2 and other.box.x<line.x2))
                   for other in real):
                continue
            b.x,b.x2 = min(b.x,line.x),max(b.x2,line.x2)
            changed += 1
    return changed


def expand_heading(page: Any, paragraph: Any, source_boxes: dict) -> None:
    """只借用紧随标题的同栏正文宽度。页内其他内容、图表与栏界优先。"""
    if (getattr(paragraph, "layout_label", None) != "title"
            or (getattr(paragraph, "optimal_scale", None) or 1) >= .99
            or getattr(paragraph, "vertical", False)):
        return
    box = paragraph.box
    source = source_boxes.get(id(paragraph))
    bounds = getattr(getattr(page, "cropbox", None), "box", None)
    size = getattr(getattr(paragraph, "pdf_style", None), "font_size", 0) or 0
    if not box or not source or not bounds or size <= 0 or source.y2-source.y > 1.7*size:
        return
    aligned = []
    for p in page.pdf_paragraph:
        if (p is paragraph or getattr(p, "layout_label", "") not in {"plain text", "text", "paragraph", "paragraph_hybrid"}
                or getattr(p, "xobj_id", None) != getattr(paragraph, "xobj_id", None)):
            continue
        body = source_boxes.get(id(p))
        if (body and abs(body.x - source.x) <= size and 0 <= source.y - body.y2 <= 2.5*size
                and body.x2 > source.x2 + size):
            aligned.append(body.x2)
    if not aligned:
        return
    right = min(min(aligned), bounds.x2)
    middle = (bounds.x + bounds.x2) / 2
    if source.x2 < middle and right > middle:
        # 可能是接在标题下面的通栏摘要，不能以此横跨两栏。
        right = middle - size
    # 整页 Form 可能正是这段文字的容器。与正文共用归属验证，不能忽略整页图片。
    containers = page_text_containers(page, (bounds.x, bounds.y, bounds.x2, bounds.y2))
    for group in ("pdf_paragraph", "page_layout", "pdf_form", "pdf_figure", "pdf_curve"):
        for item in getattr(page, group, ()) or ():
            if item is paragraph or id(item) in containers or (group == "page_layout" and
                    item.class_name not in {"figure", "table", "isolate_formula"}):
                continue
            other = getattr(item, "box", None)
            if (other and other.y < box.y2 and other.y2 > box.y
                    and other.x2 > box.x2 and other.x < right):
                right = min(right, other.x - .4*size)
                if right <= box.x2:
                    return
    if right > box.x2 + size:
        paragraph.box = copy.copy(box)
        paragraph.box.x2 = right
        paragraph.optimal_scale = 1.0


_NUMBERED_CAPTION = re.compile(r"^\s*(?:fig(?:ure)?\.?|table)\s*\d+[a-z]?\s*(?:[:：]|\.(?!\d))", re.I)
_BREAK_MARKS = {"-", "‐", "\u00ad"}


def _join_edge_runs(parts, *, number=False):
    """Keep the original styles, except for artificial boundaries inside a word."""
    def face(run):
        style = getattr(run, "pdf_style", None)
        if not getattr(style, "font_id", None) or not getattr(style, "font_size", None):
            return None
        paint = getattr(style, "graphic_state", None)
        return (style.font_id, style.font_size,
                getattr(paint, "passthrough_per_char_instruction", None))

    result = []
    for part in parts:
        runs = list(part.pdf_paragraph_composition)
        if result and runs:
            a = getattr(result[-1], "pdf_same_style_characters", None)
            b = getattr(runs[0], "pdf_same_style_characters", None)
            if (a and b and a.pdf_character and b.pdf_character
                    and face(a) and face(a) == face(b)
                    and (number or (a.pdf_character[-1].char_unicode or "").isalpha()
                         or a.pdf_character[-1].char_unicode in _BREAK_MARKS)
                    and (number or (b.pdf_character[0].char_unicode or "").isalpha()
                         or b.pdf_character[0].char_unicode in _BREAK_MARKS
                         or b.pdf_character[0].char_unicode == ".")):
                left = copy.copy(result[-1])
                run = left.pdf_same_style_characters = copy.copy(a)
                run.pdf_character = [*a.pdf_character, *b.pdf_character]
                if getattr(a, "box", None) and getattr(b, "box", None):
                    run.box = copy.copy(a.box)
                    run.box.x = min(a.box.x, b.box.x)
                    run.box.x2 = max(a.box.x2, b.box.x2)
                    run.box.y, run.box.y2 = min(a.box.y, b.box.y), max(a.box.y2, b.box.y2)
                result[-1] = left
                runs.pop(0)
        result.extend(runs)
    return result


def _join_numeric_parts(left, mark, right):
    """Recover a number split by a layout edge through its decimal point."""
    prose = {"text", "plain text", "paragraph", "paragraph_hybrid"}
    if (left.layout_label not in prose or right.layout_label not in prose
            or mark.layout_label not in prose | {"title", "fallback_line"}
            or getattr(left, "layout_id", None) is None
            or left.layout_id != getattr(right, "layout_id", None)
            or not (left.unicode or "")[-1:].isdigit()
            or not (right.unicode or "")[:1].isdigit()
            or (mark.unicode == "," and not re.match(r"\d{3}(?!\d)", right.unicode))
            or not left.xobj_id == mark.xobj_id == right.xobj_id):
        return None
    parts = (left, mark, right)
    if (len(mark.pdf_paragraph_composition) != 1 or any(
            getattr(p, "vertical", False) or not p.box or not p.pdf_paragraph_composition for p in parts)):
        return None
    runs = [getattr(p.pdf_paragraph_composition[i], "pdf_same_style_characters", None)
            for p, i in zip(parts, (-1, 0, 0), strict=True)]
    if any(not run or not run.pdf_character for run in runs) or len(runs[1].pdf_character) != 1:
        return None
    chars = (runs[0].pdf_character[-1], runs[1].pdf_character[0], runs[2].pdf_character[0])
    em = getattr(runs[0].pdf_style, "font_size", 0) or 0
    if (em <= 0 or any(not c.box for c in chars)
            or "".join(c.char_unicode or "" for c in chars) != left.unicode[-1]+mark.unicode+right.unicode[0]
            or any(abs(a.box.y-b.box.y) > .08*em or abs(a.box.x2-b.box.x) > .16*em
                   for a, b in itertools.pairwise(chars))):
        return None
    joined = _join_edge_runs(parts, number=True)
    if len(joined) != sum(len(p.pdf_paragraph_composition) for p in parts)-2:
        return None
    paragraph = copy.copy(left)
    paragraph.unicode = "".join(p.unicode for p in parts)
    paragraph.pdf_paragraph_composition = joined
    paragraph.box = copy.copy(left.box)
    paragraph.box.x = min(p.box.x for p in parts)
    paragraph.box.y = min(p.box.y for p in parts)
    paragraph.box.x2 = max(p.box.x2 for p in parts)
    paragraph.box.y2 = max(p.box.y2 for p in parts)
    return paragraph


def join_detached_stops(page: Any) -> int:
    """Rejoin isolated sentence stops and numeric separators before translation."""
    paragraphs = getattr(page, "pdf_paragraph", ()) or ()
    result = []
    for p in paragraphs:
        if len(result) >= 2 and getattr(result[-1], "unicode", "") in (".", ","):
            merged = _join_numeric_parts(result[-2], result[-1], p)
            if merged:
                result[-2:] = [merged]
                continue
        left = result[-1] if result else None
        if (left is None or getattr(p, "layout_label", "") not in {"fallback_line", "plain text", "text"}
                or getattr(p, "unicode", "") != "."
                or left.layout_label not in {"plain text", "text", "paragraph", "paragraph_hybrid"}
                or not re.search(r"[A-Za-z]{3,}$", left.unicode or "")
                or left.xobj_id != p.xobj_id or getattr(left, "vertical", False)
                or not left.pdf_paragraph_composition or len(p.pdf_paragraph_composition) != 1):
            result.append(p)
            continue
        a = getattr(left.pdf_paragraph_composition[-1], "pdf_same_style_characters", None)
        b = getattr(p.pdf_paragraph_composition[0], "pdf_same_style_characters", None)
        if not a or not b or not a.pdf_character or len(b.pdf_character) != 1:
            result.append(p)
            continue
        x, y = a.pdf_character[-1].box, b.pdf_character[0].box
        em = getattr(a.pdf_style, "font_size", 0) or 0
        if (not x or not y or em <= 0 or abs(x.y-y.y) > .15*em
                or abs(x.x2-y.x) > .3*em):
            result.append(p)
            continue
        runs = _join_edge_runs((left, p))
        if len(runs) != len(left.pdf_paragraph_composition):
            result.append(p)
            continue
        merged = copy.copy(left)
        merged.pdf_paragraph_composition = runs
        merged.unicode += "."
        merged.box = copy.copy(left.box)
        merged.box.x2 = max(left.box.x2, p.box.x2)
        result[-1] = merged
    count = len(paragraphs) - len(result)
    if count:
        paragraphs[:] = result
    return count


def join_caption_edges(page: Any) -> int:
    """A layout boundary can separate 'Fi' from 'g. 3.' and split a final word.

    Require the numbered caption itself and contiguous source glyph runs on
    the same line. Never infer missing words from a page or document ID.
    """
    paragraphs = getattr(page, "pdf_paragraph", ()) or ()
    # Some publishers place all numbered titles below a table. The detector
    # calls them footnotes, which would otherwise skip the whole caption.
    for p in paragraphs:
        if getattr(p, "layout_label", "") in {"table_footnote", "table_footnotes"}:
            mark = re.match(r"^\s*(Table|Algorithm|Fig(?:ure)?\.?)\s+\d{1,3}[.:]\s+[A-Za-z]",
                            getattr(p, "unicode", "") or "", re.I)
            if mark:
                p.layout_label = "figure_caption" if mark[1].lower().startswith("fig") else "table_caption"
    if len(paragraphs) < 2:
        return 0

    def touches(a, b):
        x, y = getattr(a, "box", None), getattr(b, "box", None)
        if (not x or not y or getattr(a, "vertical", False) or getattr(b, "vertical", False)
                or getattr(a, "xobj_id", None) != getattr(b, "xobj_id", None)
                or not getattr(a, "pdf_paragraph_composition", None)
                or not getattr(b, "pdf_paragraph_composition", None)
                or any(getattr(p, "layout_label", "") in {"table", "table_body", "table_header"}
                       for p in (a, b))):
            return False
        height = min(x.y2-x.y, y.y2-y.y)
        return (height > 0 and min(x.y2, y.y2)-max(x.y, y.y) > .5*height
                and -.4*height <= y.x-x.x2 <= .4*height and y.x > x.x)

    result = []
    i = 0
    while i < len(paragraphs):
        head = paragraphs[i]
        start = getattr(head, "unicode", "") or ""
        i += 1
        if (getattr(head, "layout_label", "") in {"table_caption", "figure_caption"}
                and _NUMBERED_CAPTION.match(start)):
            # The detector can split the same centered caption at both
            # column boundaries. The lead fragment already has the number.
            parts = [head]
            text = start
            while i < len(paragraphs) and touches(parts[-1], paragraphs[i]):
                nxt = paragraphs[i]
                tail = getattr(nxt, "unicode", "") or ""
                if (nxt.layout_label != head.layout_label or _NUMBERED_CAPTION.match(tail)
                        or not re.search(r"[A-Za-z]$", text) or not re.match(r"[a-z]", tail)):
                    break
                prev = getattr(parts[-1].pdf_paragraph_composition[-1], "pdf_same_style_characters", None)
                after = getattr(nxt.pdf_paragraph_composition[0], "pdf_same_style_characters", None)
                if not (prev and after and prev.pdf_character and after.pdf_character):
                    break
                last, first = prev.pdf_character[-1], after.pdf_character[0]
                em = prev.pdf_style.font_size
                if (not em or not last.box or not first.box or last.render_order is None
                        or first.render_order != last.render_order+1
                        or not -.12*em <= first.box.x-last.box.x2 <= .38*em
                        or abs(last.box.y-first.box.y) > .1*em):
                    break
                text += (" " if first.box.x-last.box.x2 > .14*em else "") + tail
                parts.append(nxt)
                i += 1
            if len(parts) > 1:
                head = copy.copy(head)
                head.unicode = text
                head.pdf_paragraph_composition = _join_edge_runs(parts)
                head.box = _envelope([p.box for p in parts])
            result.append(head)
            continue
        if (i >= len(paragraphs) or not re.fullmatch(r"F(?:i(?:g\.?)?)?|T(?:a(?:b(?:l(?:e)?)?)?)?", start.strip(), re.I)
                or not touches(head, paragraphs[i])):
            result.append(head)
            continue
        body = paragraphs[i]
        text = start + (body.unicode or "")
        if not _NUMBERED_CAPTION.match(text):
            result.append(head)
            continue
        i += 1
        parts = [head, body]
        if i < len(paragraphs) and touches(body, paragraphs[i]):
            end = paragraphs[i].unicode or ""
            if re.search(r"[a-zA-Z]$", text) and re.fullmatch(r"[a-z]{1,18}[.!?]", end):
                parts.append(paragraphs[i])
                text += end
                i += 1
        merged = copy.copy(body)
        merged.unicode = text
        merged.pdf_paragraph_composition = _join_edge_runs(parts)
        merged.box = copy.copy(body.box)
        merged.box.x, merged.box.x2 = head.box.x, parts[-1].box.x2
        merged.box.y = min(p.box.y for p in parts)
        merged.box.y2 = max(p.box.y2 for p in parts)
        merged.layout_label = "figure_caption" if start.lower().strip().startswith("f") else "table_caption"
        result.append(merged)
    count = len(paragraphs) - len(result)
    if count:
        paragraphs[:] = result
    return count


def _balance_title(chars, source, size):
    """Balance two already typeset lines without changing the baseline pair or glyph sizes."""
    text = "".join(getattr(c,"char_unicode","") or "" for c in chars)
    if (len(text) != len(chars) or len(chars) < 7
            or not re.search(r"[\u3400-\u9fff]", text)):
        return
    upper = chars[0].box.y
    wraps = [i for i,c in enumerate(chars) if upper-c.box.y > .7*size]
    if not wraps:
        return
    boundary = wraps[0]
    lower = chars[boundary].box.y
    if (upper-lower < 1.05*size or upper-lower > 2*size
            or any(abs(c.box.y-(upper if i<boundary else lower)) > .15*size for i,c in enumerate(chars))):
        return
    # Retain real advances and tracking; only the old line break has no
    # horizontal distance. Use the last glyph's own width for that boundary.
    advances = [c.box.x2-c.box.x if i+1 in (len(chars),boundary) else chars[i+1].box.x-c.box.x
                for i,c in enumerate(chars)]
    if any(not 0 < v < 2*size for v in advances):
        return
    span = source.x2-source.x
    cut = boundary
    if sum(advances[boundary:]) < .44*sum(advances[:boundary]):
        choices = []
        for i in range(2,len(text)-1):
            a,b = text[i-1],text[i]
            if (a in _OPEN or b in _CLOSE or a.isspace() or b.isspace()
                    or not re.search(r"[\u3400-\u9fff]", a+b)):
                continue
            left,right = sum(advances[:i]),sum(advances[i:])
            if max(left,right)>span or min(left,right)<.44*max(left,right):
                continue
            penalty = 0 if a in "，：的与和及" else 2*size
            choices.append((abs(left-right)+penalty,i))
        if choices:
            cut = min(choices)[1]
    shifts = []
    for a,b,y in ((0,cut,upper),(cut,len(chars),lower)):
        width = sum(advances[a:b-1])+chars[b-1].box.x2-chars[b-1].box.x
        if width > span+.01 or max(c.box.y2-c.box.y for c in chars[a:b]) >= upper-lower:
            return
        x = (source.x+source.x2-width)*.5
        for i in range(a,b):
            c = chars[i]
            shifts.append((c,x-c.box.x,y-c.box.y))
            x += advances[i]
    for c,dx,dy in shifts:
        for box in {id(v):v for v in (c.box,_visible_box(c))}.values():
            box.x += dx
            box.x2 += dx
            box.y += dy
            box.y2 += dy


def center_headline(page: Any, paragraph: Any, source: Any, source_text: str = "") -> None:
    """首页大标题和单行通栏题注沿用原中心，移动范围不超出原框。"""
    if not source:
        return
    crop = getattr(getattr(page, "cropbox", None), "box", None)
    size = getattr(getattr(paragraph, "pdf_style", None), "font_size", 0) or 0
    if not crop or size <= 0:
        return
    label = getattr(paragraph, "layout_label", None)
    width = crop.x2 - crop.x
    minimum_width = .24 if _NUMBERED_CAPTION.match(source_text) else .45
    if (source.x2 - source.x < minimum_width * width
            or abs(source.x + source.x2 - crop.x - crop.x2) > width * .03):
        return
    headline = (label == "title" and getattr(page, "page_number", None) == 0
                and size >= 12 and source.y2 >= crop.y + .72 * (crop.y2 - crop.y))
    if not headline:
        # 题注中西文字体升部、降部可达字号的 1.7 倍。仍须满足译后单行条件。
        caption = (label in {"figure_caption", "table_caption", "table_title"}
                   or _NUMBERED_CAPTION.match(source_text))
        if (not caption or source.y2 - source.y > size * 1.8
                or source.x2 - source.x > width * .79):
            return
    chars = [getattr(c, "pdf_character", None) for c in paragraph.pdf_paragraph_composition]
    if not chars or any(not c or not c.box or getattr(c, "vertical", False) for c in chars):
        return
    if max(c.box.y for c in chars) - min(c.box.y for c in chars) > size * .25:
        if headline:
            _balance_title(chars,source,size)
        return
    left = min(c.box.x for c in chars)
    right = max(c.box.x2 for c in chars)
    if right - left > source.x2 - source.x:
        return
    dx = (source.x + source.x2 - left - right) * .5
    boxes = {id(box): box for c in chars for box in (c.box, _visible_box(c))}
    for box in boxes.values():
        box.x += dx
        box.x2 += dx


def detached_breaks(page: Any, source_text: dict[int, str],
                    translated: set[int]) -> dict[int, tuple[int, int]]:
    """识别被单独切成一个段落的英文换行连字符。两段都已翻译后才能移除。"""
    found = {}
    parts = page.pdf_paragraph
    for i in range(1, len(parts) - 1):
        mark = parts[i]
        if (mark.unicode or "").strip() not in _BREAK_MARKS:
            continue
        first, last = parts[i - 1], parts[i + 1]
        if id(first) not in translated or id(last) not in translated:
            continue
        if not (first.xobj_id == mark.xobj_id == last.xobj_id
                and all(p.layout_label in {"plain text", "text", "paragraph_hybrid"}
                        for p in (first, mark, last))):
            continue
        a, b, c = first.box, mark.box, last.box
        if (a and b and c and 0 < b.x2 - b.x < 6 and b.x2 >= a.x2 - 2 and b.x <= a.x2 + 2
                and a.y <= b.y <= b.y2 <= a.y2 and b.y - a.y <= 7
                and abs(c.x - a.x) < 6 and -2 < a.y - c.y2 < 6
                and re.search(r"[A-Za-z]{2}$", source_text.get(id(first), "").rstrip())
                and re.match(r"[a-z]{2}", source_text.get(id(last), "").lstrip())):
            found[id(mark)] = (id(first), id(last))
    return found


def _joined_letter(left, middle, right):
    """Recover a descender assigned to a neighbouring detected region."""
    if (not re.fullmatch("[a-z]", getattr(middle, "unicode", "") or "")
            or getattr(left, "layout_id", None) is None
            or left.layout_id != getattr(right, "layout_id", None)
            or left.layout_id == getattr(middle, "layout_id", None)):
        return None
    parts = left, middle, right
    if any(getattr(p, "layout_label", "") not in {"plain text", "text", "paragraph", "paragraph_hybrid"}
           or not getattr(p, "pdf_paragraph_composition", None) or getattr(p, "vertical", False)
           or p.xobj_id != left.xobj_id or not p.box for p in parts):
        return None
    a, m, b = [getattr(p.pdf_paragraph_composition[i], "pdf_same_style_characters", None)
               for p, i in zip(parts, (-1,0,0))]
    if (not all(t and t.pdf_character for t in (a,m,b)) or len(m.pdf_character) != 1
            or len(middle.pdf_paragraph_composition) != 1):
        return None
    before, letter, after = a.pdf_character[-1], m.pdf_character[0], b.pdf_character[0]
    size = getattr(m.pdf_style, "font_size", None)
    order = getattr(letter, "render_order", None)
    if (not size or order is None or not all(c.box for c in (before,letter,after))
            or before.render_order != order-1 or after.render_order != order+1
            or not (before.char_unicode or "").isalpha() or letter.char_unicode != middle.unicode
            or max(abs(c.box.y-letter.box.y) for c in (before,after)) > .10*size
            or abs(letter.box.x-before.box.x2) > .12*size):
        return None
    gap = after.box.x-letter.box.x2
    if not -.10*size <= gap <= .48*size:
        return None
    runs = _join_edge_runs(parts)
    if len(runs) != sum(len(p.pdf_paragraph_composition) for p in parts)-2:
        return None
    joined = copy.copy(left)
    joined.pdf_paragraph_composition = runs
    space = " " if gap > .14*size and after.char_unicode.isalpha() else ""
    joined.unicode = left.unicode + middle.unicode + space + right.unicode
    joined.box = _envelope([p.box for p in parts])
    return joined


def _title_edge(left, right):
    prefix = getattr(left, "layout_label", "") == "fallback_line"
    title, fragment = (right,left) if prefix else (left,right)
    value = getattr(fragment, "unicode", "") or ""
    acronym = (prefix and getattr(title, "layout_label", "") == "title"
               and re.fullmatch(r"[A-Z][A-Za-z0-9-]{1,14}:", value))
    section = (prefix and getattr(title, "layout_label", "") in {"title", "section_title"}
               and re.fullmatch(r"\d{1,2}(?:\.\d{1,2}){1,3}", value)
               and re.match(r"^\.\s*[A-Z]", title.unicode or ""))
    tail = (not prefix and getattr(title, "layout_label", "") in {"title", "section_title"}
            and re.fullmatch(r"[a-z]{1,3}\s+[A-Za-z]{2,14}", value))
    stamp = getattr(title,"layout_label","") == "abandon" and re.match(
        r"^(?:Published by|Proceedings of)\b",getattr(title,"unicode","") or "",re.I)
    if ((not stamp and getattr(title, "layout_label", "") not in {"title", "section_title", "figure_caption", "table_caption"})
            or getattr(fragment, "layout_label", "") != "fallback_line"
            or not (acronym or section or tail) and not re.fullmatch("[A-Z]" if prefix else "[a-z]{1,3}[∗*†‡]?", value)
            or not section and not re.search("^[A-Z][a-zA-Z]" if acronym else "^[a-z]{3}" if prefix else "[a-zA-Z]{3}$",
                             getattr(title,"unicode","") or "")
            or title.xobj_id != fragment.xobj_id or not title.pdf_paragraph_composition
            or not fragment.pdf_paragraph_composition or not title.box or not fragment.box):
        return None
    a = left.pdf_paragraph_composition[-1].pdf_same_style_characters
    b = right.pdf_paragraph_composition[0].pdf_same_style_characters
    if not (a and b and a.pdf_character and b.pdf_character):
        return None
    last, first = a.pdf_character[-1], b.pdf_character[0]
    size = getattr(a.pdf_style, "font_size", None)
    if (not size or not last.box or not first.box or last.render_order is None
            or first.render_order != last.render_order+1
            or not -.1*size <= first.box.x-last.box.x2 <= (.5 if acronym else .1)*size
            or abs(last.box.y-first.box.y) > .1*size):
        return None
    runs = _join_edge_runs((left, right), number=bool(acronym or section))
    if len(runs) != len(left.pdf_paragraph_composition)+len(right.pdf_paragraph_composition)-1:
        return None
    merged = copy.copy(title)
    merged.unicode = left.unicode + (" " if acronym else "") + right.unicode
    merged.box = _envelope([left.box,right.box])
    merged.pdf_paragraph_composition = runs
    return merged


_EXAMPLE_LABEL = re.compile(
    r"(?:Candidate|Reference|Input|Output|Query|Expected output)\s*\d{0,2}\s*:", re.I)


def split_labeled_examples(page: Any) -> set[int]:
    """Keep fixed-width example values, translate labels and the surrounding prose."""
    mono = {f.font_id for f in getattr(page, "pdf_font", ()) or ()
            if getattr(f, "monospace", False) or
            re.search(r"cmtt\d+|courier|mono|consolas|inconsolata", getattr(f, "name", "") or "", re.I)}
    if not mono:
        return set()
    from babeldoc.format.pdf.document_il.utils.layout_helper import (
        get_paragraph_bounding_box, get_paragraph_unicode,
    )
    fixed = set()
    result = []
    for paragraph in page.pdf_paragraph:
        runs = paragraph.pdf_paragraph_composition
        if (len(runs) < 2 or paragraph.vertical
                or not _EXAMPLE_LABEL.match((paragraph.unicode or "").strip())):
            result.append(paragraph)
            continue
        stop = 0
        while stop+1 < len(runs):
            label, value = (r.pdf_same_style_characters for r in runs[stop:stop+2])
            if not label or not value or not label.pdf_character or not value.pdf_character:
                break
            text = "".join(c.char_unicode or "" for c in label.pdf_character).strip()
            if (not _EXAMPLE_LABEL.fullmatch(text) or not value.pdf_style or not label.pdf_style
                    or value.pdf_style.font_id not in mono or label.pdf_style.font_id in mono):
                break
            stop += 2
        if not stop:
            result.append(paragraph)
            continue
        rows = [[run] for run in runs[:stop]]
        if stop < len(runs):
            rows.append(runs[stop:])
        pieces = []
        for n, parts in enumerate(rows):
            p = copy.copy(paragraph)
            p.pdf_paragraph_composition = parts
            p.box = get_paragraph_bounding_box(p)
            p.unicode = get_paragraph_unicode(p).strip()
            role = parts[0].pdf_same_style_characters
            if not role or not role.pdf_character or not p.box or not p.unicode:
                break
            p.pdf_style = role.pdf_style
            p.render_order = role.pdf_character[0].render_order
            p.first_line_indent = False
            if p.debug_id:
                p.debug_id = f"{p.debug_id}-part{n}"
            if n < stop and n % 2 == 0:
                p.layout_label = "title"
            pieces.append(p)
        if len(pieces) != len(rows):
            result.append(paragraph)
            continue
        fixed.update(id(p) for p in pieces[1:stop:2])
        result.extend(pieces)
    if fixed:
        page.pdf_paragraph[:] = result
    return fixed


def _note_start(marker, following, em):
    """Require a raised, small number directly before a regular baseline."""
    note = getattr(marker, "pdf_formula", None)
    run = getattr(following, "pdf_same_style_characters", None)
    if not note or not run or not note.pdf_character or not run.pdf_character:
        return None
    digits = "".join(c.char_unicode or "" for c in note.pdf_character)
    if not re.fullmatch(r"[1-9]\d{0,2}", digits):
        return None
    first, last = note.pdf_character[0], note.pdf_character[-1]
    text = run.pdf_character[0]
    size = getattr(first.pdf_style, "font_size", None)
    if (not size or not .36*em <= size <= .83*em or not first.box or not text.box or not last.box
            or not first.xobj_id == last.xobj_id == text.xobj_id
            or not -.2*em <= text.box.x-last.box.x2 <= .8*em
            or not .16*em <= first.box.y-text.box.y <= .8*em):
        return None
    return int(digits), first.box.x, first.box.y


def _footnote_rows(paragraph, floor, height):
    """Split only a sequence of numbered footnotes, leaving inline numbers intact."""
    if (getattr(paragraph, "layout_label", "") not in {"abandon", "note", "footnote", "plain text"}
            or getattr(paragraph, "vertical", False) or not getattr(paragraph, "box", None)
            or paragraph.box.y2 > floor + height*.25):
        return
    em = getattr(getattr(paragraph, "pdf_style", None), "font_size", None)
    runs = getattr(paragraph, "pdf_paragraph_composition", ()) or ()
    if not em or not 5 <= em <= 11 or len(runs) < 4:
        return
    prev = _note_start(runs[0], runs[1], em)
    if not prev:
        return
    starts = [0]
    for i in range(2, len(runs)-1):
        marker = _note_start(runs[i], runs[i+1], em)
        if (marker and marker[0] == prev[0]+1 and abs(marker[1]-prev[1]) <= .9*em
                and prev[2]-marker[2] >= .8*em):
            starts.append(i)
            prev = marker
    if len(starts) == 1:
        return
    from babeldoc.format.pdf.document_il.utils.layout_helper import (
        get_paragraph_bounding_box, get_paragraph_unicode,
    )

    pieces = []
    for i, (start, stop) in enumerate(zip(starts, [*starts[1:], len(runs)])):
        # The writer sorts all glyphs by (paragraph order, character order).
        # Reusing the parent's order would interleave text from separate
        # footnotes even when the rendered lines look perfectly separated.
        order = runs[start].pdf_formula.pdf_character[0].render_order
        if order is None or (pieces and order <= pieces[-1].render_order):
            return
        note = copy.copy(paragraph)
        note.render_order = order
        note.pdf_paragraph_composition = runs[start:stop]
        note.box = get_paragraph_bounding_box(note)
        if not note.box or (pieces and note.box.y2 > pieces[-1].box.y + .45*em):
            return
        note.unicode = get_paragraph_unicode(note)
        note.first_line_indent = False
        if i and note.debug_id:
            note.debug_id = f"{note.debug_id}-note{i}"
        pieces.append(note)
    return pieces


def separate_caption_folios(pages):
    """Recover a running folio drawn over a long, full-width caption."""
    support = defaultdict(list)
    candidates = []
    for page in pages:
        crop = getattr(getattr(page,"cropbox",None),"box",None)
        number = getattr(page,"page_number",None)
        if not crop or number is None:
            continue
        w,h = crop.x2-crop.x, crop.y2-crop.y
        for p in getattr(page,"pdf_paragraph",()):
            b = getattr(p,"box",None)
            if not b or b.y > crop.y+.12*h:
                continue
            value = (getattr(p,"unicode","") or "").strip()
            if (re.fullmatch(r"\d{1,6}",value) and b.y2<crop.y+.12*h
                    and abs(b.x+b.x2-crop.x-crop.x2)<.06*w
                    and getattr(p,"layout_label","") in {"abandon","footer","page_number"}):
                support[int(value)-number].append((number,b))
            elif (b.x2-b.x > .55*w and getattr(p,"layout_label","") in
                  {"figure_caption","table_caption","caption"}):
                candidates.append((page,p,crop))
    if not support or not candidates:
        return 0
    from babeldoc.format.pdf.document_il.utils.layout_helper import get_paragraph_unicode

    separated = 0
    for page,p,crop in candidates:
        parts = p.pdf_paragraph_composition
        for i in range(1,len(parts)-1):
            expr = parts[i].pdf_formula
            if not expr or expr.pdf_curve or expr.pdf_form or not expr.box:
                continue
            marks = expr.pdf_character
            value = "".join(c.char_unicode or "" for c in marks)
            if not re.fullmatch(r"\d{1,6}",value):
                continue
            peers = support.get(int(value)-page.page_number,())
            b = expr.box
            if len({n for n,r in peers if abs(r.y2-b.y2)<2 and abs(r.x+r.x2-b.x-b.x2)<5}) < 2:
                continue
            left = parts[i-1].pdf_same_style_characters
            right = parts[i+1].pdf_same_style_characters
            if not (left and right and left.box and right.box and right.pdf_character):
                continue
            # The page number interrupts a line wrap in reading order, but
            # was painted *after* the next line. Do not pull out inline values.
            if (left.box.x2 <= b.x2 or right.box.x >= b.x or right.box.y2 >= b.y2
                    or any(not c.box or c.render_order is None or c.xobj_id not in (-1,0) for c in marks)
                    or (right.pdf_character[0].render_order or 0) >= marks[0].render_order):
                continue
            top = max(c.box.y2 for c in marks)
            dy = p.box.y - max(2.,(b.y2-b.y)*.4) - top
            region = copy.copy(b)
            region.y,region.y2 = min(c.box.y for c in marks)+dy,top+dy
            if (dy>=0 or region.y < crop.y+3 or any(
                    q is not p and getattr(q,"box",None) and _overlaps(region,q.box)
                    for q in [*page.pdf_paragraph,*page.pdf_character])):
                continue
            parts.pop(i)
            p.unicode = get_paragraph_unicode(p)
            for c in marks:
                c.box = copy.copy(c.box)
                c.box.y += dy
                c.box.y2 += dy
                if c.visual_bbox and c.visual_bbox.box:
                    c.visual_bbox = copy.deepcopy(c.visual_bbox)
                    c.visual_bbox.box.y += dy
                    c.visual_bbox.box.y2 += dy
                page.pdf_character.append(c)
            separated += 1
            break
    return separated


def split_numbered_notes(page: Any) -> int:
    """Preserve the real line breaks before translation and link mapping."""
    crop = getattr(getattr(page, "cropbox", None), "box", None)
    parts = getattr(page, "pdf_paragraph", None)
    if not crop or not parts:
        return 0
    result = []
    for p in parts:
        result.extend(_footnote_rows(p, crop.y, crop.y2-crop.y) or [p])
    count = len(result) - len(parts)
    if count:
        parts[:] = result
    return count


def join_detached_words(page: Any) -> int:
    """Send both halves of a wrapped word together, retaining all original glyphs."""
    parts = getattr(page, "pdf_paragraph", ()) or ()
    if len(parts) < 2:
        return 0
    merged_parts = []
    count = 0
    for p in parts:
        if merged_parts:
            completed = _title_edge(merged_parts[-1], p)
            if completed is not None:
                merged_parts[-1] = completed
                count += 1
                continue
        merged_parts.append(p)
        if len(merged_parts) >= 3:
            result = _joined_letter(*merged_parts[-3:])
            if result is not None:
                merged_parts[-3:] = [result]
                count += 1
    if count:
        parts[:] = merged_parts
    source = {id(p): (getattr(p, "unicode", None) or "") for p in parts}
    candidates = detached_breaks(page, source, set(source))
    if not candidates:
        return count
    # Check each boundary against its original neighbours. The paragraph on
    # either side may itself end in a second discretionary line break.
    result = []
    skip = False
    for i, mark in enumerate(parts):
        if skip:
            skip = False
            continue
        if id(mark) not in candidates:
            result.append(mark)
            continue
        a, b = result[-1], parts[i+1]
        group = (a, mark, b)
        if any(getattr(p, "vertical", False) or not p.pdf_paragraph_composition for p in group):
            result.append(mark)
            continue
        runs = _join_edge_runs(group)
        if len(runs) != sum(len(p.pdf_paragraph_composition) for p in group)-2:
            result.append(mark)
            continue
        merged = copy.copy(a)
        merged.pdf_paragraph_composition = runs
        merged.unicode = "".join(p.unicode for p in group)
        merged.box = copy.copy(a.box)
        merged.box.x = min(a.box.x, b.box.x)
        merged.box.x2 = max(p.box.x2 for p in group)
        merged.box.y = b.box.y
        result[-1] = merged
        skip = True
        count += 1
    if count:
        parts[:] = result
    return count


def _word_underline(chars, index, rule):
    """A short underline drawn immediately before its word is not a separator."""
    first = chars[index]
    size = getattr(first.pdf_style, "font_size", None)
    line = rule.box
    if (not size or not first.box or not 1.0*size < line.x2-line.x < 7*size
            or abs(line.x-first.box.x) > .1*size
            or not .08*size <= first.box.y-line.y <= .35*size):
        return False
    for j in range(index, min(index+22, len(chars))):
        c = chars[j]
        if (c is None or not (c.char_unicode or "").isalpha() or not c.box
                or c.xobj_id != rule.xobj_id or c.render_order != first.render_order+j-index
                or abs(c.box.y-first.box.y) > .12*size):
            break
        if abs(c.box.x2-line.x2) < .1*size:
            return j-index >= 2 and (j+1 == len(chars) or not (chars[j+1].char_unicode or "").isalpha())
    return False


def _trailing_underline(chars, index, rule):
    """Some producers paint the underline with a one-pixel image after the word."""
    last = chars[index]
    size = getattr(last.pdf_style, "font_size", None)
    box = rule.box
    if (not size or not last.box or box.y2-box.y > .09*size or box.x2-box.x > 8*size
            or abs(box.x2-last.box.x2) > .06*size or not .08*size <= last.box.y-box.y2 <= .37*size):
        return False
    for i in range(index, max(-1, index-24), -1):
        c = chars[i]
        if (not c or not c.box or c.xobj_id != rule.xobj_id or abs(c.box.y-last.box.y) > .1*size
                or c.render_order != last.render_order-(index-i)
                or not re.fullmatch(r"[a-zA-Z]", c.char_unicode or "")):
            return False
        if abs(c.box.x-box.x) < .06*size:
            return True
    return False


def _identifier_join(left, right, barrier, paragraph, size):
    """Recognize a missing underscore from the source font and pen positions."""
    if (not left.char_unicode.isupper() or not right.char_unicode.isupper()
            or not getattr(left.pdf_style, "font_id", None)
            or left.pdf_style.font_id != right.pdf_style.font_id
            or not .30*size <= barrier.x2-barrier.x <= .72*size
            or not .10*size < left.box.y-barrier.y < .32*size
            or abs(barrier.x-left.box.x2) > .12*size):
        return False
    if abs(left.box.y-right.box.y) < .08*size:
        return abs(right.box.x-barrier.x2) <= .12*size
    # TeX can place an underscore at the end of a line.
    area = getattr(paragraph, "box", None)
    return bool(area and .86*size < left.box.y-right.box.y < 1.7*size
                and abs(barrier.x2-area.x2)<size and abs(right.box.x-area.x)<size)


def _restore_identifier(paragraph, chars, index, *, numbered=False, evidence=None):
    """Only replace a gap inside an identifier proven on the printed page."""
    split = index
    while split and (chars[split-1].char_unicode or "").isspace():
        split -= 1
    left, right = split, index
    token_char = r"[a-zA-Z0-9]" if numbered else r"[A-Z0-9]"
    def new_word(position):
        a, b = chars[position-1], chars[position]
        return (numbered and a.box and b.box and b.pdf_style.font_size and
                (b.box.x-a.box.x2 > .15*b.pdf_style.font_size or
                 abs(b.box.y-a.box.y) > .2*b.pdf_style.font_size))

    while left and re.fullmatch(token_char, chars[left-1].char_unicode or ""):
        if left != split and new_word(left):
            break
        left -= 1
    while right < len(chars) and re.fullmatch(token_char, chars[right].char_unicode or ""):
        if right != index and new_word(right):
            break
        right += 1
    a = "".join(c.char_unicode for c in chars[left:split])
    b = "".join(c.char_unicode for c in chars[index:right])
    if numbered:
        if not re.fullmatch(r"[A-Za-z]{2,20}\d{1,3}", a) or not re.fullmatch(r"[A-Za-z]|\d{1,3}", b):
            return False
        if evidence is not None:
            evidence.setdefault(id(paragraph), []).append((a,b))
            return True
    elif min(len(a),len(b)) < 2:
        return False
    space = r"[ \t_]*" if numbered else r"[ \t]+"
    gap = re.compile(r"(?<!"+token_char+")"+a+space+r"(?="+b+"(?!"+token_char+"))")
    changed = False
    for part in getattr(paragraph, "pdf_paragraph_composition", ()):
        run = getattr(part, "pdf_same_style_unicode_characters", None)
        if run and run.unicode:
            run.unicode, count = gap.subn(a+"_", run.unicode)
            changed |= count > 0
    if changed:
        paragraph.unicode = gap.sub(a+"_", paragraph.unicode)
    return changed


def drawn_identifiers(page):
    """Find layer names with an actual underscore stroke before sending text."""
    evidence = {}
    if getattr(page, "pdf_curve", None):
        paragraphs = getattr(page, "pdf_paragraph", ()) or ()
        snapshots = {id(p): (p, None, p.pdf_paragraph_composition) for p in paragraphs}
        vector_separators(page, snapshots, paragraphs, evidence=evidence)
    return evidence


def prepare_identifiers(text, evidence):
    """Only change the text sent to the translator. Keep the source IL intact."""
    for (a,b), count in Counter(evidence).items():
        pattern = re.compile(a+r"[ \t_]*"+b)
        if len(pattern.findall(text)) != count:
            continue
        def token(m):
            left = m.start() and text[m.start()-1].isalpha()
            right = m.end() < len(text) and text[m.end()].isalpha()
            return (" " if left else "") + a+"_"+b + (" " if right else "")
        text = pattern.sub(token, text)
    return text


def vector_separators(page: Any, snapshots: dict, paragraphs: list[Any], *, evidence=None) -> dict[int, int]:
    """只在正文已译出时移除源词下方的独立装饰线及词内分隔线。"""
    rules = {}
    for curve in getattr(page, "pdf_curve", ()) or ():
        b = curve.box
        if (b and b.y == b.y2 and 0 < b.x2 - b.x < 80 and curve.stroke_path
                and not curve.fill_background and curve.render_order is not None
                and len(curve.pdf_path) == 2 and [v.op for v in curve.pdf_path] == ["m", "l"]):
            rules[curve.xobj_id, curve.render_order] = curve
    for form in getattr(page, "pdf_form", ()) or ():
        b = form.box
        if (getattr(form,"form_type","") == "image" and b and 0 < b.y2-b.y < 1.4
                and 0 < b.x2-b.x < 80 and form.render_order is not None):
            rules[form.xobj_id, form.render_order] = form
    if not rules:
        return {}
    found = {}
    for p in paragraphs:
        snapshot = snapshots.get(id(p))
        if not snapshot or snapshot[0] is not p:
            continue
        preceding = None
        for part in snapshot[2]:
            if part.pdf_formula:
                preceding = None
                continue
            owner = part.pdf_same_style_characters or part.pdf_line
            chars = owner.pdf_character if owner else [part.pdf_character]
            for index, ch in enumerate(chars):
                if ch is None or not (ch.char_unicode or "").strip():
                    continue
                if ch.render_order and evidence is None:
                    line = rules.get((ch.xobj_id, ch.render_order-1))
                    if line and getattr(line, "form_type", "") != "image" and _word_underline(chars, index, line):
                        found[id(line)] = id(p)
                    # Emphasis on the initial of a word is commonly painted
                    # directly after that one glyph. Do not leave a dash in
                    # the vacated space after translating the line.
                    after = rules.get((ch.xobj_id, ch.render_order+1))
                    if after and _trailing_underline(chars, index, after):
                        found[id(after)] = id(p)
                left, preceding = preceding, ch
                if not (left and ch.render_order and left.render_order == ch.render_order - 2
                        and left.xobj_id == ch.xobj_id and ch.box and left.box and ch.pdf_style
                        and re.fullmatch(r"[A-Za-z0-9]", left.char_unicode or "")
                        and re.fullmatch(r"[A-Za-z0-9]", ch.char_unicode)):
                    continue
                rule = rules.get((ch.xobj_id, ch.render_order - 1))
                size = ch.pdf_style.font_size
                if not rule or not size or getattr(rule, "form_type", "") == "image":
                    continue
                b = rule.box
                if left.char_unicode.isdigit() or ch.char_unicode.isdigit():
                    # TeX can draw an underscore as a short rule between
                    # layer-number and suffix instead of encoding a glyph.
                    if (left.char_unicode.isdigit() and getattr(left.pdf_style, "font_id", None)
                            and left.pdf_style.font_id == ch.pdf_style.font_id
                            and .24*size <= b.x2-b.x <= .5*size
                            and max(abs(left.box.y-b.y), abs(ch.box.y-b.y)) < .075*size
                            and -.05*size < b.x-left.box.x2 < .12*size
                            and -.05*size < ch.box.x-b.x2 < .23*size
                            and _restore_identifier(p, chars, index, numbered=True, evidence=evidence)):
                        found[id(rule)] = id(p)
                    continue
                if evidence is not None:
                    continue
                if _identifier_join(left, ch, b, p, size):
                    found[id(rule)] = id(p)
                    _restore_identifier(p, chars, index)
                    continue
                if (0.1 * size < b.x2 - b.x < min(8, 0.55 * size)
                        and abs(ch.box.y - b.y) < 0.08 * size
                        and abs(left.box.y - b.y) < 0.08 * size
                        and abs(ch.box.x - b.x2) < 0.09 * size
                        and abs(left.box.x2 - b.x) < 0.09 * size):
                    found[id(rule)] = id(p)
    return found


def _author_year_entry(entry: str) -> bool:
    """括号里的年份也可能只是正文的一部分，需另有作者名。"""
    year = r"(?:19|20)\d{2}[a-z]?"
    match = re.fullmatch(rf"(.+?)(?:\s*[,，]\s*|\s+){year}(?:\s*[,，、/]\s*{year})*",
                         entry.strip())
    if not match:
        return False
    authors = re.sub(r"(?:\s+et\s+al\.?|\s*等)$", "", match[1])
    names = re.split(r"\s*(?:[,，、]\s*(?:and\b|&)?|\band\b|[&与和及])\s*", authors)
    for name in names:
        if re.fullmatch(r"[\u3400-\u9fff]{2,4}", name):
            continue
        words = name.split()
        if not words or not words[-1][0].isupper():
            return False
        for word in words:
            if word in {"de", "del", "der", "van", "von", "da", "di", "la"}:
                continue
            if not word[0].isupper() or not all(c.isalpha() or c in ".'’-" for c in word):
                return False
    return True


def _break_costs(text: str, units: list[Any]) -> list[int]:
    """下标 i 表示单元 i 前的断点。整组、分隔符、词界、硬断依次选取。"""
    costs = [0] * (len(text) + 1)
    for token in _TOKEN.finditer(text):
        for i in range(token.start() + 1, token.end()):
            costs[i] = 1 if text[i-1] in _SEPARATORS else 3
    for value in re.finditer(r"(?:\d+(?:\.\d+)?\s*个?百分点|(?:\d{1,3}|\ufffc)(?:,\d{3})+(?!\d))", text):
        for i in range(value.start()+1, value.end()):
            costs[i] = max(3, costs[i])
    for citation in _CITATION.finditer(text):
        if not all(_author_year_entry(item) for item in re.split(r"[;；]", citation[1])):
            continue
        for i in range(citation.start() + 1, citation.end()):
            previous = text[i-1]
            cost = 1 if previous in ";；" else 2 if previous.isspace() or previous in ",，、" else 3
            costs[i] = max(costs[i], cost)
    # Some embedded fonts put the last digits of 90,000+ into one formula.
    for match in re.finditer(r"\d[.,，](?=\ufffc)", text):
        right = getattr(units[match.end()], "formular", None)
        tail = "".join(c.char_unicode or "" for c in getattr(right, "pdf_character", ()))
        if re.fullmatch(r"\d{1,6}(?:[%+％σ×]|[A-Za-zμ]{1,3})?", tail.strip()):
            costs[match.end()] = 4
    # A short inline expression may be split into a variable, its arguments
    # and a second formula containing only "= value". Prefer a break before
    # the entire expression. Keep a soft boundary for very narrow columns.
    for match in re.finditer(r"\ufffc(?:\s*[（(][^()（）\ufffc\n]{1,24}[）)])?\s*(?=\ufffc)", text):
        right = getattr(units[match.end()], "formular", None)
        chars = getattr(right, "pdf_character", ())
        if not chars or len(chars) > 14:
            continue
        value = "".join(c.char_unicode or "" for c in chars).strip()
        if re.match(r"^[=<>≈≤≥]\s*[-+−]?\d", value):
            for i in range(match.start()+1,match.end()+1):
                costs[i] = max(costs[i], 2)
    # 右标点不得单独换行。开标点及跟随的空格与下一字同行。
    after_open = False
    for i in range(1, len(text)):
        prev, char = text[i-1], text[i]
        after_open = prev in _OPEN or units[i-1].is_cannot_appear_in_line_end_punctuation or (
            after_open and prev.isspace()
        )
        if char in _CLOSE or after_open:
            costs[i] = 4
        if char in _CLOSE:
            # A style boundary after a linked label can introduce a space.
            # Breaking before it would skip the gap at the next line's start
            # and leave punctuation as the first visible character.
            j = i
            while j > 1 and units[j-1].is_space:
                j -= 1
                costs[j] = 4
    return costs


class _Extent(NamedTuple):
    left: float
    bottom: float
    right: float
    top: float

    @property
    def advance(self) -> float:
        return self.right - min(self.left, 0.0)


def _extent(unit: Any) -> _Extent:
    # 含上下标的公式可能有负偏移，测量和落笔必须用同一变换。
    if unit.formular:
        moved = unit.relocate(0, 0, 1.0)
        box = moved.box
        left, right = box.x, box.x2
        # A subset math font can report a 1 pt ink box for a full-size
        # variable. Keep its actual advance without moving the formula ink.
        for c in getattr(getattr(moved, "formular", None), "pdf_character", ()):
            if not (c.char_unicode or "").isalnum():
                continue
            ink = _visible_box(c)
            width = c.box.x2-c.box.x
            em = getattr(c.pdf_style, "font_size", None)
            if (em and .22*em <= width <= 1.6*em and ink.x2-ink.x < .5*width
                    and ink.y2-ink.y < .4*em):
                left = min(left, c.box.x)
                right = max(right, c.box.x2)
        return _Extent(left, box.y, right, box.y2)
    return _Extent(0, 0, unit.width, unit.height)


def _mixed_gap(left: Any, right: Any, size: float) -> float:
    # Superscript note markers and a following year can collapse to one
    # number in the PDF text layer. Keep a real gap at this boundary only.
    if left.formular and not right.formular and (right.try_get_unicode() or "").isdigit():
        marks = getattr(left.formular, "pdf_character", ())
        if (1 <= len(marks) <= 2 and (getattr(left.formular, "y_offset", 0) or 0) > .18*size
                and all((c.char_unicode or "").isdigit() and 0 < (c.pdf_style.font_size or 0) < .9*size
                        for c in marks)):
            return .28*size
    if (left.is_space or right.is_space or left.formular or right.formular
            or left.is_cjk_char == right.is_cjk_char
            or left.mixed_character_blacklist or right.mixed_character_blacklist
            or left.try_get_unicode() in _PUNCTUATION
            or right.try_get_unicode() in _PUNCTUATION):
        return 0.0
    return size * 0.15


def _balance_tail(text, costs, extents, gaps, start, boundary, width, size):
    """尽量以完整短句收尾，避免最后一行只有引文、句号或半个词。"""
    if width < 10 * size or len(text) - boundary > 12 or boundary - start < 6:
        return boundary
    # 只调整中文尾行。公式是一个不可拆分的单元，按实际外框参与宽度核算。
    if not re.search(r"[\u3400-\u9fff]", text[max(start, boundary-6):]):
        return boundary
    available = width * .50
    occupied = sum(e.advance for e in extents[boundary:]) + sum(gaps[boundary+1:])
    if occupied > available:
        return boundary
    best = boundary
    short = occupied <= 3.6 * size
    for i in range(boundary - 1, max(start + 3, boundary - 13), -1):
        occupied += extents[i].advance + gaps[i + 1]
        if occupied > available:
            break
        if text[i] in "。？！；":
            break
        if costs[i] or text[i].isspace():
            continue
        if text[i - 1] in "，。？！；：" and occupied >= 3 * size:
            return i
        if short and (occupied <= 7.5 * size or best == boundary) and "\u3400" <= text[i] <= "\u9fff":
            best = i
        if not short and occupied > 10 * size:
            break
    return best


def _ink_right(unit: Any) -> float:
    """Rightmost painted point, using the advance when no outline is available."""
    try:
        from pymupdf import mupdf
        matrix = mupdf.FzMatrix(1, 0, 0, 1, 0, 0)
        glyph = unit.font.has_glyph(ord(unit.try_get_unicode()))
        if glyph:
            path = mupdf.fz_outline_glyph(unit.font.this, glyph, matrix)
            ink = mupdf.fz_bound_path(path, mupdf.FzStrokeState(None), matrix)
            if 0 <= ink.x0 < ink.x1 and math.isfinite(ink.x1):
                return ink.x1 * unit.font_size
    except (AttributeError, ValueError, TypeError, RuntimeError):
        pass
    return unit.width


def layout_body(units: list[Any], box: Any, paragraph: Any,
                line_spacing: float = 1.5, scale: float = 1.0) -> tuple[list[Any], bool]:
    """按实测字宽断行，不改动排版器实例，也不复制每个字符后的整段后缀。

    有可用断点时，同一优先级取最靠右者。仅在整栏仍放不下长串时才
    使用串内断点。不能拆开的公式超宽时，返回未通过以便保留原段。
    """
    if not units or box.x2 <= box.x:
        return [], False
    # 样式占位符可能留下连续空白。空白不应独占一行或挤走末尾的正文。
    stop = len(units)
    while stop and units[stop - 1].is_space:
        stop -= 1
    if not stop:
        return [], False
    units = units[:stop]
    size = float(paragraph.pdf_style.font_size)
    text = "".join(s if len(s := u.try_get_unicode() or "") == 1 else "\ufffc" for u in units)
    costs = _break_costs(text, units)
    extents = [_extent(u) for u in units]
    gaps = [0.0] + [_mixed_gap(a, b, size) for a, b in zip(units, units[1:])]
    # A full-width stop has unpainted space on its right. Retain the source
    # formula's left offset only where the glyph outline proves that it fits.
    for i in range(1, len(units)):
        if extents[i].left < 0 and units[i].formular and text[i-1] in "，。；：、":
            bearing = units[i-1].width - _ink_right(units[i-1]) - .1*size
            gaps[i] -= min(-extents[i].left, max(0, bearing))
    # Break in source units. Relocate once so formula offsets and rules
    # are transformed by the same factor as ordinary glyphs.
    width = (box.x2 - box.x) / scale
    # 若整个作者年组超过一行，分号即可断开，仍尽量完整保留每一条。
    for note in _CITATION.finditer(text):
        end = note.end()
        while end < len(text) and text[end] in _CLOSE:
            end += 1
        occupied = (sum(v.advance for v in extents[note.start():end])
                    + sum(gaps[note.start()+1:end]))
        if occupied <= width:
            continue
        single = not re.search(r"[;；]", note[1])
        for i in range(note.start() + 1, note.end()):
            if costs[i] == 1 and text[i - 1] in ";；":
                costs[i] = 0
            elif single and costs[i] == 2 and text[i-1].isspace() and text[i].isalpha():
                # 一条引文本身已超栏宽，不必再为它单独空出一行。
                # 允许在词界换行，末位作者与年份仍优先保持在一起。
                costs[i] = 0
    indent = 2 * size if paragraph.first_line_indent else 0
    placed = []
    start = 0
    ceiling = box.y2
    previous_y = None
    optical_ends = set()
    while start < len(units):
        while start < len(units) and units[start].is_space:
            start += 1
        if start == len(units):
            break
        x = indent
        positions = []
        best_cost = 4
        boundary = start
        for i in range(start, len(units)):
            if i > start:
                if costs[i] < 4 and costs[i] <= best_cost:
                    boundary, best_cost = i, costs[i]
                x += gaps[i]
            # A formula can have a negative left offset even in mid-line.
            # Reserve the bearing here as well as at the start of a line.
            if x + extents[i].advance > width + _EPS:
                if indent and (boundary == start or best_cost > 0):
                    # 首行缩进不应迫使首个英文词或公式在行内断开。
                    indent = 0
                    positions = []
                    break
                if boundary == start:
                    # A single near-column-width formula may leave room for the
                    # visible mark, but not all of its full-width side bearing.
                    # Never leave the mark alone or shrink the equation.
                    if (i == start + 1 and units[start].formular and text[i] in "，。；：、"
                            and costs[i + 1] < 4 and x + _ink_right(units[i]) <= width + _EPS):
                        positions.append(x)
                        optical_ends.add(len(placed) + 1)
                        break
                    return placed, False
                boundary = _balance_tail(text, costs, extents, gaps, start, boundary, width, size)
                positions = positions[:boundary-start]
                break
            positions.append(x - min(extents[i].left, 0.0))
            x += extents[i].advance
        if not positions:
            continue
        end = start + len(positions)
        line = extents[start:end]
        baseline = ceiling - max(x.top for x in line) * scale
        if previous_y is not None:
            baseline = min(baseline, previous_y - size * line_spacing * scale)
        for index, offset in enumerate(positions, start):
            placed.append(units[index].relocate(box.x + offset * scale, baseline, scale))
        ceiling = baseline + (min(x.bottom for x in line) - size * (line_spacing - 1)) * scale
        previous_y = baseline
        start = end
        indent = 0
    fits = bool(placed) and all(
        u.box.x >= box.x - _EPS and (u.box.x2 <= box.x2 + _EPS or index in optical_ends)
        and u.box.y >= box.y - _EPS and u.box.y2 <= box.y2 + _EPS
        for index, u in enumerate(placed)
    )
    return placed, fits


def page_text_containers(page: Any, bounds: tuple[float, ...]) -> set[int]:
    """定位实际承载译文的整页 Form 及其外层包装。图像和无归属的 Form 仍阻挡正文。"""
    left, bottom, right, top = bounds
    xs, ys = (right-left)*0.04, (top-bottom)*0.04
    objects = defaultdict(list)
    for obj in getattr(page, "pdf_xobject", ()):
        if obj.xref_id is not None and obj.xobj_id is not None:
            objects[obj.xref_id].append(obj)
    parents = {}
    for form in getattr(page, "pdf_form", ()):
        if form.form_type != "form" or not form.box:
            continue
        xobj = getattr(form.pdf_form_subtype, "pdf_xobj_form", None)
        if xobj is None or xobj.xref_id is None:
            continue
        b = form.box
        if (b.x > left+xs or b.y > bottom+ys or b.x2 < right-xs or b.y2 < top-ys):
            continue
        matches = [obj for obj in objects.get(xobj.xref_id, ()) if obj.box
                   and all(abs(getattr(b, k) - getattr(obj.box, k)) < 0.1
                           for k in ("x", "y", "x2", "y2"))]
        if len(matches) == 1:
            parents[matches[0].xobj_id] = form
    result = set()
    for paragraph in page.pdf_paragraph:
        owner = paragraph.xobj_id
        while owner in parents:
            form = parents[owner]
            if id(form) in result:
                break
            result.add(id(form))
            owner = form.xobj_id
    return result


def repeated_text_backgrounds(pages: list[Any], source: Any) -> set[int]:
    """跨页重复、低不透明度且源正文从中穿过的图像，不切断正文。

    只跳过排版障碍，不删除图像。没有可单独核实的透明蒙版时按插图处理。
    """
    if source is None or len(pages) < 2:
        return set()
    candidates = defaultdict(list)
    for page in pages:
        area = getattr(getattr(page, "cropbox", None), "box", None)
        if area is None:
            continue
        for form in getattr(page, "pdf_form", ()):
            if form.form_type != "image" or form.box is None:
                continue
            xobj = getattr(form.pdf_form_subtype, "pdf_xobj_form", None)
            if not xobj or not xobj.xref_id:
                continue
            b = form.box
            if b.x2 - b.x < (area.x2 - area.x) * 0.35 or b.y2 - b.y < (area.y2 - area.y) * 0.1:
                continue
            position = tuple(round(v, 1) for v in (b.x, b.y, b.x2, b.y2))
            candidates[xobj.xref_id, position].append((page, form))

    import pymupdf

    def under_prose(page, box):
        for paragraph in page.pdf_paragraph:
            if paragraph.layout_label not in {"text", "plain text", "paragraph_hybrid"}:
                continue
            original = paragraph.box
            if original is None or len(paragraph.unicode or "") < 60:
                continue
            dx = min(original.x2, box.x2) - max(original.x, box.x)
            dy = min(original.y2, box.y2) - max(original.y, box.y)
            if dx > 0.5 * (original.x2 - original.x) and dy > 20:
                return True
        return False

    result = set()
    for (xref, _), group in candidates.items():
        overlap = {page.page_number for page, form in group if under_prose(page, form.box)}
        if len(overlap) < 2:
            continue
        try:
            # 读取尺寸受限的单通道蒙版，不把整页渲染进内存。
            if source.xref_get_key(xref, "Subtype") != ("name", "/Image"):
                continue
            kind, ref = source.xref_get_key(xref, "SMask")
            if kind != "xref":
                continue
            mask = int(ref.split()[0])
            dims = [int(source.xref_get_key(mask, k)[1]) for k in ("Width", "Height")]
            if min(dims) <= 0 or dims[0] * dims[1] > 4_000_000:
                continue
            pix = pymupdf.Pixmap(source, mask)
            if pix.n == 1 and max(pix.samples_mv) <= 51:
                result.update(id(form) for _, form in group)
        except (AttributeError, IndexError, RuntimeError, TypeError, ValueError):
            continue
    return result


def _overlaps(a: Any, b: Any) -> bool:
    return min(a.x2, b.x2) > max(a.x, b.x) and min(a.y2, b.y2) > max(a.y, b.y)


def _first_overlap(ink, obstacles):
    """Discard remote obstacles once per paragraph, then test exact glyph boxes."""
    if not ink or not obstacles:
        return None
    left = min(b.x for b in ink)
    right = max(b.x2 for b in ink)
    bottom = min(b.y for b in ink)
    top = max(b.y2 for b in ink)
    close = [b for b in obstacles if b.y2 > bottom and b.y < top and b.x2 > left and b.x < right]
    if not close:
        return None
    return next(((b, obj) for b in ink for obj in close if _overlaps(b, obj)), None)


def _single_flow(boxes, width):
    """Wide paragraphs can share space on single-column pages, not across adjacent columns."""
    if not any(b.x2-b.x > .65*width for b in boxes):
        return False
    narrow = [b for b in boxes if .14*width <= b.x2-b.x <= .55*width]
    return not any(a.x2 <= b.x and min(a.y2,b.y2) > max(a.y,b.y)
                   for a in narrow for b in narrow)


def _contained(box: Any, area: Any) -> bool:
    return (box is not None and box.x >= area.x - 2 and box.x2 <= area.x2 + 2
            and box.y >= area.y - 2 and box.y2 <= area.y2 + 2)

def _shift_object(owner: Any, dy: float) -> Any:
    # 对独立对象保持全部字段及路径；只平移页面坐标和仿射矩阵的平移项。
    moved = copy.copy(owner)
    moved.box = copy.copy(owner.box)
    moved.box.y += dy
    moved.box.y2 += dy
    visual = getattr(owner, "visual_bbox", None)
    if visual:
        moved.visual_bbox = copy.copy(visual)
        moved.visual_bbox.box = copy.copy(visual.box)
        moved.visual_bbox.box.y += dy
        moved.visual_bbox.box.y2 += dy
    if hasattr(moved, "relocation_transform"):
        transform = list(moved.relocation_transform or [1, 0, 0, 1, 0, 0])
        transform[5] += dy
        moved.relocation_transform = transform
    return moved

def _visible_box(obj: Any) -> Any:
    return getattr(getattr(obj, "visual_bbox", None), "box", None) or obj.box

def _fixed_curve_box(curve: Any, box: Any) -> Any:
    # 水平、垂直描边的 IL 框只包住中心线。仅在归属判定后补上法向线宽。
    horizontal, vertical = box.y == box.y2, box.x == box.x2
    if horizontal == vertical or not curve.stroke_path:
        return box
    from pymupdf import Matrix
    from babeldoc.format.pdf.document_il import Box

    state = str(getattr(curve.graphic_state, "passthrough_per_char_instruction", "") or "")
    widths = re.findall(r"(?<!\S)(\+?(?:\d+(?:\.\d*)?|\.\d+))\s+w(?=\s|$)", state)
    half_width = float(widths[-1]) / 2 if widths else 0.5
    identity = (1, 0, 0, 1, 0, 0)
    matrix = Matrix(*(curve.ctm or identity)) * Matrix(*(curve.relocation_transform or identity))
    # 0 w 是设备发丝线，保留中心线与实际文字相交的检测。
    if horizontal:
        dy = max(math.ulp(box.y), half_width * math.hypot(matrix.b, matrix.d))
        return Box(box.x, box.y - dy, box.x2, box.y2 + dy)
    dx = max(math.ulp(box.x), half_width * math.hypot(matrix.a, matrix.c))
    return Box(box.x - dx, box.y, box.x2 + dx, box.y2)

def _envelope(boxes: list[Any]) -> Any:
    from babeldoc.format.pdf.document_il import Box
    return Box(min(b.x for b in boxes), min(b.y for b in boxes),
               max(b.x2 for b in boxes), max(b.y2 for b in boxes))

def _mid_y(box: Any) -> float:
    return (box.y + box.y2) / 2

def _plan(right: float, items: list[Any], measurements: dict, top: float, floor: float,
         minimum_gap: float, keep_equations: bool, spacing: float,
         preserve_body_gaps: bool = False) -> tuple[list, float]:
    # 从下向上求必须预留的高度，再从上向下选择最接近源位置的可行顶线。
    # spacing=1 保留全部源间距，0 仅保留最小间距。
    from babeldoc.format.pdf.document_il import Box
    gaps = []
    for (a, first), (b, second) in itertools.pairwise(items):
        body_pair = not isinstance(first, dict) and not isinstance(second, dict)
        fraction = 1.0 if preserve_body_gaps and body_pair else spacing
        gaps.append(minimum_gap + fraction * max(0.0, a.y - b.y2 - minimum_gap))
    gaps.append(0.0)
    limits = []
    needed = floor
    for (box, owner), gap in reversed(list(zip(items, gaps))):
        height = (box.y2 - box.y if isinstance(owner, dict) else
                  measurements[id(owner)].above + measurements[id(owner)].below)
        needed += height + gap
        if keep_equations and isinstance(owner, dict):
            if needed > box.y2 + 0.001:
                return [], needed - box.y2
            needed = box.y2
        limits.append(needed)
    if needed > top + 0.001:
        return [], needed - top
    cursor = top
    result = []
    for (box, owner), gap, limit in zip(items, gaps, reversed(limits)):
        chosen = min(cursor, max(box.y2, limit))
        if isinstance(owner, dict):
            if keep_equations and chosen < box.y2 - 0.001:
                return [], box.y2 - chosen
            result.append((owner, chosen - box.y2))
            cursor = chosen - (box.y2 - box.y) - gap
        else:
            m = measurements[id(owner)]
            baseline_top = chosen - m.above
            result.append((owner, Box(box.x, baseline_top - m.height, right, baseline_top)))
            cursor = baseline_top - m.below - gap
    return result, 0.0

def body_expected_unit_count(paragraph: Any) -> int:
    """计数源组合中的排版单元，缺字不能借重排被掩盖。"""
    expected_units = 0
    for composition in paragraph.pdf_paragraph_composition:
        unicode_run = getattr(composition, "pdf_same_style_unicode_characters", None)
        if unicode_run is not None:
            expected_units += len((unicode_run.unicode or "").replace("\n", ""))
        elif composition.pdf_formula is not None or composition.pdf_character is not None:
            expected_units += 1
        else:
            for owner in (composition.pdf_line, composition.pdf_same_style_characters):
                expected_units += len(getattr(owner, "pdf_character", ()) or ())
    return expected_units


def _prose_panels(page, bodies, source_boxes):
    """Find compact highlights and larger bordered panels containing prose."""
    fills = [c.box for c in getattr(page, "pdf_curve", ()) if getattr(c, "fill_background", False)
             and c.box and c.box.x2-c.box.x >= 80 and c.box.y2-c.box.y >= 12]
    if not fills:
        return {}
    height = page.cropbox.box.y2 - page.cropbox.box.y
    text = [p for p, _ in bodies if p.layout_label in
            {"plain text", "text", "paragraph", "paragraph_hybrid"} and p.pdf_style.font_size]
    enclosed = {}
    for frame in sorted(fills, key=lambda f:(f.x2-f.x)*(f.y2-f.y)):
        h = frame.y2-frame.y
        if h > height*.88:
            continue
        inside = [p for p in text if id(p) not in enclosed
                  and frame.x-.5 <= (box := source_boxes[id(p)]).x <= frame.x + 3.5*p.pdf_style.font_size
                  and box.x2 <= frame.x2+.5 and frame.y-.5 <= box.y and box.y2 <= frame.y2+.5]
        if not inside:
            continue
        # A long list can contain many short lines. Require closely matching
        # outer and inner fills, plus several fully enclosed paragraphs.
        similar = [f for f in fills if max(abs(getattr(f,k)-getattr(frame,k))
                                           for k in ("x","x2","y","y2")) < 2]
        multi = len(inside)>=2 and len(similar)>=2 and any(
            source_boxes[id(p)].x2-source_boxes[id(p)].x > .58*(frame.x2-frame.x) for p in inside)
        group = (frozenset(id(f) for f in similar), frame)
        for p in inside:
            box = source_boxes[id(p)]
            size = p.pdf_style.font_size
            if multi or (1.5*size <= h <= 18*size and box.x <= frame.x+size
                         and box.x2-box.x > .68*(frame.x2-frame.x)):
                enclosed[id(p)] = group
    return enclosed


def _folio_bands(paragraphs, source_boxes, bounds, repeated):
    """Reserve a centered running page number before the bilingual column shift."""
    x0, y0, x1, y1 = bounds
    width, height = x1-x0, y1-y0
    bands = []
    for p in paragraphs:
        if (id(p) not in repeated and getattr(p, "layout_label", "") not in
                {"abandon","header","footer","page_number"}):
            continue
        box = source_boxes.get(id(p))
        if (box is None or box.x2-box.x > .2*width or not 0 < box.y2-box.y <= .035*height
                or abs((box.x+box.x2-x0-x1)/2) > .04*width
                or not re.fullmatch(r"(?:page\s*)?\d{1,6}(?:\s*(?:of|/)\s*\d{1,6})?",
                                    (p.unicode or "").strip(),re.I)):
            continue
        band = copy.copy(box)
        band.x, band.x2 = x0, x1
        clearance = min(5., max(2., .4*(box.y2-box.y)))
        if box.y2 < y0+.1*height:
            band.y, band.y2 = y0, box.y2+clearance
        elif box.y > y1-.1*height:
            band.y, band.y2 = box.y-clearance, y1
        else:
            continue
        bands.append(band)
    return bands


def prelayout_body_columns(
    instance: Any, entries: list[tuple[Any, Any, Any]], source_boxes: dict[int, Any],
    request_state: dict, *, eligible: Any, box_tuple: Any, text_box: Any, report: Any,
) -> None:
    """在页内同栏硬边间优先原字号试排，成功整组落地；不足只登记实际测量。

    source_boxes 是上游缩框前的段落框。组只包含译文正文与几何唯一归属
    的页级公式/编号；其他段落、图表和未知页级对象均作不可穿越边界。
    """
    if not entries:
        return
    page = entries[0][1]
    bounds = box_tuple(getattr(getattr(page, "cropbox", None), "box", None))
    if bounds is None:
        return
    from babeldoc.format.pdf.document_il import Box

    bodies = [(p, fonts) for p, _, fonts in entries if eligible(p)
              and id(p) not in request_state.get("body_rendered_compositions", {})]
    if not bodies:
        return
    # 单栏论文的正文常占整页宽度的八成。双栏页仍将跨栏段落作为硬边界。
    columns = []
    width = bounds[2]-bounds[0]
    panels = _prose_panels(page, bodies, source_boxes)
    single = _single_flow([source_boxes[id(p)] for p, _ in bodies], width)
    for p, fonts in sorted(bodies, key=lambda item: source_boxes[id(item[0])].x):
        box = source_boxes[id(p)]
        if id(p) not in panels and not single and box.x2 - box.x > width * .65:
            continue
        column = next((c for c in columns if abs(c[0] - box.x) < 12
                       and min(c[1], box.x2) > max(c[0], box.x)
                       and panels.get(id(c[2][0][0])) == panels.get(id(p))), None)
        if column is None:
            columns.append([box.x, box.x2, [(p, fonts)]])
        else:
            column[1] = max(column[1], box.x2)
            column[2].append((p, fonts))

    source_fonts = {f.font_id: f for f in page.pdf_font}
    def occupied_box(obj: Any) -> Any:
        box = _visible_box(obj)
        style = getattr(obj, "pdf_style", None)
        font = source_fonts.get(style.font_id) if style else None
        if font and font.ascent is not None and font.descent is not None:
            size = style.font_size / 1000
            return Box(box.x, min(box.y, obj.box.y + font.descent * size),
                       box.x2, max(box.y2, obj.box.y + font.ascent * size))
        return box

    # 在全页只判定一次所有权。可视框来自源字形轮廓，数学大括号的笔位
    # 可能在检测框外。横线可零高，不能用正面积相交判定它的归属。
    layouts = [l for l in page.page_layout if box_tuple(l.box) is not None]
    equations = []
    fixed = [l.box for l in layouts if str(l.class_name).lower() in {
        "figure", "table", "title", "caption", "figure_caption", "table_caption"}]
    fixed.extend(_folio_bands(page.pdf_paragraph, source_boxes, bounds,
                              request_state.get("repeated_marginal_ids", ())))
    vertical_strokes = []
    for l in layouts:
        if l.class_name != "isolate_formula":
            continue
        captions = [c for c in layouts if c.class_name == "formula_caption"
                    and c.box.x >= l.box.x2 and min(l.box.y2, c.box.y2) > max(l.box.y, c.box.y)
                    and any(left < l.box.x2 and right > l.box.x and c.box.x2 <= right + 12
                            for left, right, _ in columns)]
        # 同一水平带两栏都可能有公式，另一栏的编号不能归入本栏。
        local = [c for c in captions if not any(l.box.x2 <= left < c.box.x for left, _, _ in columns)]
        if local:
            captions = local
        regions = [l, *captions]
        region = _envelope([r.box for r in regions])
        intersected_columns = sum(min(right, region.x2) > max(left, region.x)
                                  for left, right, _ in columns)
        equations.append({"region": region, "layouts": regions, "objects": [],
                          "movable": len(captions) == 1 and (l.conf or 0) >= 0.5
                          and intersected_columns == 1})
    discarded = request_state.get("detached_breaks", {})
    containers = page_text_containers(page, bounds)
    separators = request_state.get("vector_separators", {})
    containers.update(request_state.get("body_background_forms", ()))
    for attr in ("pdf_character", "pdf_curve", "pdf_form", "pdf_figure"):
        for index, obj in enumerate(getattr(page, attr, ())):
            if attr in {"pdf_curve","pdf_form"} and id(obj) in separators:
                continue
            if attr == "pdf_form" and id(obj) in containers:
                continue
            if obj.box is None:
                continue
            if attr == "pdf_character" and (obj.char_unicode or "").isspace():
                continue
            box = _visible_box(obj)
            candidates = [e for e in equations if min(e["region"].x2, box.x2) >= max(e["region"].x, box.x)
                          and min(e["region"].y2, box.y2) >= max(e["region"].y, box.y)]
            if len(candidates) == 1 and attr != "pdf_figure" and any(
                _contained(box, l.box) for l in candidates[0]["layouts"]
            ):
                candidates[0]["objects"].append((attr, index, obj))
            else:
                barrier = _fixed_curve_box(obj, box) if attr == "pdf_curve" else box
                fixed.append(barrier)
                if barrier is not box and box.x == box.x2:
                    vertical_strokes.append((box.x, barrier))
                for e in candidates:
                    e["movable"] = False
    movable = []
    for e in equations:
        boxes = [_visible_box(obj) for _, _, obj in e["objects"]]
        occupied = [occupied_box(obj) for _, _, obj in e["objects"]]
        if e["movable"] and boxes and all(
            any(_contained(box, l.box) for box in boxes) for l in e["layouts"]
        ):
            e["box"] = _envelope(occupied)
            movable.append(e)
        else:
            fixed.append(_envelope([e["region"], *boxes]))

    from pymupdf import mupdf
    identity = mupdf.FzMatrix(1, 0, 0, 1, 0, 0)
    no_stroke = mupdf.FzStrokeState(None)

    @functools.lru_cache(maxsize=4096)
    def glyph_bounds(font: Any, char: str) -> Any:
        # 此版本的 Font.glyph_bbox 对部分嵌入字体返回整套字体的外框。
        outline = mupdf.fz_outline_glyph(font.this, font.has_glyph(ord(char)), identity)
        return mupdf.fz_bound_path(outline, no_stroke, identity)

    def ink_boxes(placed: list[Any], text_metrics: bool = True) -> list[Any]:
        boxes = []
        for u in placed:
            if u.is_space:
                continue
            if u.unicode:
                glyph = glyph_bounds(u.font, u.unicode)
                s = u.font_size
                bottom = min(glyph.y0, u.font.descender) if text_metrics else glyph.y0
                top = max(glyph.y1, u.font.ascender) if text_metrics else glyph.y1
                boxes.append(Box(u.x + glyph.x0 * s, u.y + bottom * s,
                                 u.x + glyph.x1 * s, u.y + top * s))
            else:
                chars, curves, forms = u.render()
                boxes.extend((occupied_box(obj) if text_metrics else _visible_box(obj))
                             for obj in [*chars, *curves, *forms]
                             if obj.box and not (getattr(obj, "char_unicode", "") or "").isspace())
        return boxes

    class BodyMeasure(NamedTuple):
        height: float
        above: float
        below: float
        overflow: float
        ink: list[Any]

    def measure(p: Any, units: list[Any], right: float, spacing: float = 1.5,
                scale: float = 1.0) -> BodyMeasure:
        # 行宽决定断点，纵向空间只用于检验是否放得下。通过一次试排取得完整高度。
        b = source_boxes[id(p)]
        generous = Box(b.x, b.y2 - 16384.0, right, b.y2)
        placed, fits = layout_body(units, generous, p, spacing, scale)
        horizontal = max((max(b.x - u.box.x, u.box.x2 - right) for u in placed), default=0.0)
        if not fits or not placed:
            # Long formulas may include full lines. Measure the entire unit
            # group that cannot be split, including any adjacent punctuation.
            chars = "".join(s if len(s := u.try_get_unicode() or "") == 1 else "\ufffc" for u in units)
            breaks = _break_costs(chars, units)
            runs = [i for i in range(len(units)+1) if breaks[i] < 4]
            def span(start, end):
                return (sum(_extent(u).advance for u in units[start:end])
                        + sum(_mixed_gap(units[i-1], units[i], p.pdf_style.font_size)
                              for i in range(start + 1, end)))
            width, start, end = max((span(a, z), a, z) for a, z in itertools.pairwise(runs))
            shortage = max(horizontal, width - (right - b.x))
            pos = request_state.get("paragraph_positions", {}).get(id(p), (page.page_number, 0))
            report({"event": "body_line_fit_failed", "page": pos[0]+1, "paragraph": pos[1]+1,
                    "width": round(width, 3), "available": round(right-b.x, 3),
                    "group": ["formula" if u.formular else "punctuation" if c in _PUNCTUATION
                              else "space" if u.is_space else "text"
                              for u, c in zip(units[start:end][:10], chars[start:end][:10])],
                    "completed": len(placed), "expected": len(units)})
            return BodyMeasure(0.0, 0.0, 0.0, shortage if shortage > 0 else math.inf, [])
        occupied = ink_boxes(placed)
        if not occupied:
            return BodyMeasure(0.0, 0.0, 0.0, 0.0, [])
        ink = _envelope(occupied)
        height = b.y2 - min(u.box.y for u in placed) + 0.01
        return BodyMeasure(height, max(0.0, ink.y2 - b.y2), b.y2 - ink.y, 0.0, ink_boxes(placed, False))

    def balance_prose(group, original_ink, obstacles):
        """Redistribute large translation-induced gaps inside one prose column.

        Preserve source line widths and paragraph order. No widening, object
        shifts, or smaller font sizes. A failed optional adjustment leaves the
        already valid original placements intact.
        """
        if not group or len(original_ink) != len(group):
            return
        paragraphs = [p for p, _ in group]
        size = paragraphs[0].pdf_style.font_size
        if (not size or any(abs(p.pdf_style.font_size - size) > .1*size
                            or p.layout_label not in {"text", "paragraph", "plain text", "paragraph_hybrid"}
                            for p in paragraphs)):
            return
        source = [source_boxes[id(p)] for p in paragraphs]
        gaps = [a.y - b.y2 for a,b in itertools.pairwise(source)]
        if any(g > 1.5*size or g < -.75*size for g in gaps):
            return
        single = len(group) == 1
        if single:
            # A long passage between two section titles has no internal
            # paragraph break. Use its own spare height, never the title gap.
            ink = original_ink[0]
            if ink.y2-ink.y < 7.5*size or ink.y-source[0].y < 3*size:
                return
        elif not any(a.y - b.y2 > g + 2.5*size
                     for (a,b),g in zip(itertools.pairwise(original_ink), gaps)):
            return
        gaps = [max(g, .45*size) for g in gaps]
        top = original_ink[0].y2
        bottom = min(source[-1].y, original_ink[-1].y)
        # Line breaks are independent of line spacing. Try a slightly more
        # open leading before distributing the remaining vertical space.
        # Add at most .22 em of leading and only when the average unused
        # height justifies it. Spreading lines inside a paragraph is less
        # disruptive than a large empty band between consecutive paragraphs.
        total_ink = sum(b.y2-b.y for b in original_ink)
        slack = top-bottom-total_ink-sum(gaps)
        spacious = slack > .14*total_ink and slack >= 2.5*size
        spacings = (1.72, 1.65, 1.57) if spacious else (1.65, 1.57)
        for spacing in spacings if single else (*spacings, 1.5):
            metrics = [measure(p, units_by_id[id(p)], box.x2, spacing)
                       for p, box in zip(paragraphs, source)]
            if any(m.overflow or not m.ink for m in metrics):
                continue
            extra = (top - bottom - sum(gaps) - sum(m.above+m.below for m in metrics))
            if extra >= 0:
                break
        else:
            return
        share = extra / len(group)
        cursor = top
        targets = []
        occupied = list(obstacles)
        for p, box, m, gap in zip(paragraphs, source, metrics, gaps+[0.]):
            head = cursor - m.above
            target = Box(box.x, head-m.height, box.x2, head)
            units = units_by_id[id(p)]
            placed, fits = layout_body(units, target, p, spacing)
            if not fits or sum(not u.is_space for u in placed) != sum(not u.is_space for u in units):
                return
            ink = ink_boxes(placed)
            if not ink or _first_overlap(ink, occupied):
                return
            occupied.extend(ink)
            targets.append(target)
            cursor = head - m.below - gap - share
        for p, target in zip(paragraphs, targets):
            p.box = target
        request_state.setdefault("body_line_spacing", {}).update({id(p): spacing for p in paragraphs})
        report({"event": "body_spacing_balanced", "page": page.page_number + 1,
                "count": len(group), "line_spacing": spacing, "added_gap_pt": round(share, 2)})

    for left, right, members in columns:
        panel_ids, frame = panels.get(id(members[0][0]), (frozenset(), None))
        if frame is not None:
            right = min(right, frame.x2 - 1)
        plan = functools.partial(_plan, right)
        area = Box(left, bounds[1], right, bounds[3])
        member_ids = {id(p) for p, _ in members}
        hard = [b for b in fixed if id(b) not in panel_ids and min(b.x2, right) >= max(b.x, left)]
        if frame is not None:
            # The fill stays fixed. Its edges constrain the inside column and
            # its entire area blocks surrounding prose.
            hard.extend((Box(frame.x, frame.y2-1, frame.x2, frame.y2),
                         Box(frame.x, frame.y, frame.x2, frame.y+1)))
        hard.extend(source_boxes[id(p)] for p, _, _ in entries
                    if id(p) not in member_ids and id(p) not in discarded and _overlaps(source_boxes[id(p)], area))
        column_equations = [e for e in movable if _overlaps(e["box"], area)]
        units_by_id = {}
        for p, fonts in members:
            units = instance.create_typesetting_units(p, fonts)
            if not units or len(units) != body_expected_unit_count(p) or all(u.can_passthrough for u in units):
                hard.append(source_boxes[id(p)])
            else:
                units_by_id[id(p)] = units
        # 贴栏竖线的描边可以伸进栏内空白。只有横向覆盖正文墨迹或公式时，
        # 才用它的端点分隔整栏；最终位置仍须通过全部硬障碍的碰撞检查。
        edge_ids = {id(h) for x, h in vertical_strokes
                    if h.x <= right and h.x2 >= left and not left < x < right}
        column_measures = {}
        dividers = hard
        if edge_ids:
            column_measures = {id(p): measure(p, units_by_id[id(p)], right)
                               for p, _ in members if id(p) in units_by_id}
            occupied = [e["box"] for e in column_equations]
            occupied.extend(i for m in column_measures.values() for i in m.ink)
            dividers = [h for h in hard if id(h) not in edge_ids
                        or any(min(h.x2, i.x2) > max(h.x, i.x) for i in occupied)]
        def segment(b: Any, dividers: list = dividers) -> tuple[float, float]:
            center = _mid_y(b)
            return (min([bounds[3], *[h.y for h in dividers if _mid_y(h) >= center]]),
                    max([bounds[1] + (bounds[3] - bounds[1]) * 0.05,
                         *[h.y2 for h in dividers if _mid_y(h) < center]]))
        segments = {}
        for p, fonts in members:
            if id(p) in units_by_id:
                segments.setdefault(segment(source_boxes[id(p)]), []).append((p, fonts))
        for (upper, lower), group in segments.items():
            group.sort(key=lambda item: -_mid_y(source_boxes[id(item[0])]))
            equations = [e for e in column_equations if segment(e["box"]) == (upper, lower)]
            obstacles = [*hard, *[e["box"] for e in column_equations]]
            obstacle_count = len(obstacles)
            original_ink = []
            initial_fits = True
            for p, _ in group:
                placed, fits = instance._layout_typesetting_units(units_by_id[id(p)], p.box, 1.0, 1.5, p)
                if not fits:
                    initial_fits = False
                    break
                ink = ink_boxes(placed)
                if _first_overlap(ink, obstacles):
                    initial_fits = False
                    break
                obstacles.extend(ink)
                if ink:
                    original_ink.append(_envelope(ink))
            if initial_fits:
                if not equations:
                    balance_prose(group, original_ink, obstacles[:obstacle_count])
                continue
            items = [(source_boxes[id(p)], p) for p, _ in group]
            items.extend((e["box"], e) for e in equations)
            items.sort(key=lambda item: -_mid_y(item[0]))
            gap = min(float(p.pdf_style.font_size) for p, _ in group) * 0.25
            top = items[0][0].y2 if upper == bounds[3] else upper - 0.02
            floor = lower + 0.02
            measurements = {id(p): column_measures.get(id(p)) or measure(p, units_by_id[id(p)], right)
                            for p, _ in group}
            # 先保持原字号并尽量保留段距。空间不足再逐档收紧行距。
            upper_edge, lower_edge = top, floor
            trials = [(1.0, s) for s in (1.5, 1.42, 1.34, 1.25, 1.19, 1.16)]
            # Fallback only inside this bounded group. Do not shrink another
            # section, already small print, or a separately positioned equation.
            smallest = min(float(p.pdf_style.font_size) for p, _ in group)
            trials.extend((s, 1.20) for s in (.98, .96, .94, .92, .90) if s*smallest >= 8.5)
            # A paragraph squeezed between two formulae or above a folio
            # often has less than ten lines of room. Offer the last few
            # sizes only for multiline prose; keep the 8.5 pt reading floor.
            if upper_edge-lower_edge >= 5*smallest:
                trials.extend((s, 1.16) for s in (.9, .88, .86, .84, .82) if s*smallest >= 8.5)
            failed_width = None
            for scale, line_spacing in trials:
                if scale == failed_width:
                    continue
                top, floor = upper_edge, lower_edge
                if line_spacing != 1.5:
                    measurements = {id(p): measure(p, units_by_id[id(p)], right, line_spacing, scale)
                                    for p, _ in group}
                # 首末段靠固定障碍的一侧只计与其水平相交的墨迹。短行旁边的
                # 小对象、检测框里的空白及字体上下行留量均不占用整行。
                relaxed_top, relaxed_floor = top, floor
                for index, edge, is_upper in ((0, upper, True), (-1, lower, False)):
                    b, owner = items[index]
                    if isinstance(owner, dict) or edge in (bounds[1], bounds[3]):
                        continue
                    m = measurements[id(owner)]
                    barriers = [h for h in hard if (h.y if is_upper else h.y2) == edge]
                    facing = [i for i in m.ink if any(min(i.x2, h.x2) > max(i.x, h.x)
                                                    for h in barriers)]
                    if facing and is_upper:
                        relaxed_top += max(0.0, m.above - max(0.0, max(i.y2 - b.y2 for i in facing)))
                    elif facing:
                        relaxed_floor -= max(0.0, m.below - max(b.y2 - i.y for i in facing))
                horizontal = max(v.overflow for v in measurements.values())
                if horizontal:
                    # Changing only the leading cannot make a long formula
                    # narrower. A smaller supported scale may still fit.
                    failed_width = scale
                    deficit = 0.0
                    continue
                planned = []
                spaces = ((True, top, floor), (False, top, floor),
                          (True, relaxed_top, relaxed_floor), (False, relaxed_top, relaxed_floor))
                # 先穷尽保留相邻两段原距的方案，包括利用公式两侧的空白。
                # 同样可保留段距时，优先让公式原位，再比较需要挪动公式的方案。
                for preserve_body_gaps, (fixed_equations, top, floor) in itertools.product((True, False), spaces):
                    planned, deficit = plan(items, measurements, top, floor, gap, fixed_equations, 1.0)
                    if planned:
                        break
                    tightened = functools.partial(plan, items, measurements, top, floor, 0.25,
                                                  fixed_equations, preserve_body_gaps=preserve_body_gaps)
                    planned, deficit = tightened(0.0)
                    if planned:
                        low, high = 0.0, 1.0
                        for _ in range(10):
                            middle = (low + high) / 2
                            trial, _ = tightened(middle)
                            if trial:
                                low, planned = middle, trial
                            else:
                                high = middle
                        break
                if not planned:
                    continue
                # 最终框再试排，全部成立后一次性提交，字形生成仍由原正文入口负责。
                prepared = {}
                # 按最终提交位置独立检查所有硬边、相邻公式和之前落定的段。
                moving = {id(e) for e in equations}
                barriers = [*hard, *[e["box"] for e in column_equations if id(e) not in moving]]
                for owner, target in planned:
                    if isinstance(owner, dict):
                        box = owner["box"]
                        barriers.append(Box(box.x, box.y + target, box.x2, box.y2 + target))
                for owner, target in planned:
                    if not isinstance(owner, dict):
                        units = units_by_id[id(owner)]
                        placed, fits = layout_body(units, target, owner, line_spacing, scale)
                        complete = sum(not u.is_space for u in placed) == sum(not u.is_space for u in units)
                        ink = ink_boxes(placed, False)
                        collision = _first_overlap(ink, barriers)
                        if not fits or not complete or collision:
                            break
                        prepared[id(owner)] = placed
                        barriers.extend(ink)
                # A short descender can still touch a footnote even when
                # the measured height fits. Try the remaining layouts before
                # returning the whole region to the source language.
                if len(prepared) == len(group):
                    break
            if deficit > 0 or horizontal > 0:
                # 组无解时不移动任何对象；所有正文一起回到源版，避免混排覆盖。
                request_state.setdefault("body_column_fallback", set()).update(id(p) for p, _ in group)
                first = group[0][0]
                emitted = request_state.setdefault("body_column_overflow_ids", set())
                if id(first) not in emitted:
                    region = Box(left, floor, right, top)
                    position = request_state.get("paragraph_positions", {}).get(id(first), (page.page_number, 0))
                    record = {"event": "body_layout_overflow", "reason": "insufficient_column_space",
                              "page": int(position[0]) + 1, "paragraph": int(position[1]) + 1,
                              "region": text_box(region, page),
                              "overflow_pt": round(horizontal or deficit, 3),
                              "axis": "horizontal" if horizontal else "vertical"}
                    if math.isfinite(record["overflow_pt"]) and record["overflow_pt"] > 0:
                        logging.getLogger("ztf_body_layout").warning(json.dumps(record, ensure_ascii=False))
                        emitted.add(id(first))
                continue
            from babeldoc.format.pdf.document_il import PdfParagraphComposition
            if len(prepared) != len(group):
                request_state.setdefault("body_column_fallback", set()).update(id(p) for p, _ in group)
                position = request_state.get("paragraph_positions", {}).get(id(owner), (page.page_number, 0))
                report({"event": "body_column_preflight_failed",
                    "reason": "最终试排单元不完整或墨迹侵入相邻对象", "count": len(group),
                    "fits": fits, "complete": complete, "line_spacing": line_spacing,
                    "available": [round(target.x2-target.x, 2), round(target.y2-target.y, 2)],
                    "widths": [round(max((_extent(u).advance for u in units), default=0), 2),
                               round(max((u.box.x2-target.x for u in placed), default=0), 2)],
                    "collision": [text_box(b, page) for b in collision] if collision else None,
                    "page": position[0] + 1, "paragraph": position[1] + 1,
                    "region": text_box(target, page)})
                continue
            moved_objects = []
            rendered_groups = {}
            try:
                for p, _ in group:
                    compositions, curves, forms = [], [], []
                    for unit in prepared[id(p)]:
                        chars, unit_curves, unit_forms = unit.render()
                        compositions.extend(PdfParagraphComposition(pdf_character=c) for c in chars)
                        curves.extend(unit_curves)
                        forms.extend(unit_forms)
                    rendered_groups[id(p)] = (compositions, curves, forms)
                for owner, target in planned:
                    if isinstance(owner, dict):
                        for attr, index, obj in owner["objects"]:
                            moved_objects.append((attr, index, _shift_object(obj, target)))
            except (ValueError, TypeError, AttributeError) as error:
                request_state.setdefault("body_column_fallback", set()).update(id(p) for p, _ in group)
                report({"event": "body_column_preflight_failed",
                    "reason": type(error).__name__, "count": len(group)})
                continue
            if line_spacing < 1.5:
                request_state.setdefault("body_line_spacing", {}).update(
                    {id(p): line_spacing for p, _ in group})
            if scale < 1:
                request_state.setdefault("body_fitted_scale", {}).update(
                    {id(p): scale for p, _ in group})
                report({"event":"body_dense_fit", "page":page.page_number + 1,
                        "count":len(group), "scale":scale, "line_spacing":line_spacing,
                        "minimum_size":round(scale * smallest, 3)})
            request_state.setdefault("body_prelaid_compositions", {}).update(rendered_groups)
            for owner, target in planned:
                if isinstance(owner, dict):
                    for layout in owner["layouts"]:
                        layout.box.y += target
                        layout.box.y2 += target
                else:
                    owner.box = target
            for attr, index, moved in moved_objects:
                getattr(page, attr)[index] = moved
