"""恢复被公式框边缘误分的正文，并补全 BabelDOC 0.6.4 行内数学原子。

输入输出均为既有 IL 字形；保持对象、上下标和源顺序，不发起请求。
归属不唯一且段落边界完整时保留原段，缺少正文证据时不移动字形。
"""

from __future__ import annotations

import functools
import json
import logging
import math
import re
import unicodedata
from collections import defaultdict

_LETTER = re.compile(r"[A-Za-z\u0370-\u03ff]")
_MATH_LETTER = re.compile(r"[\U0001D400-\U0001D7CB]")
_SCRIPT = frozenset("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ")
_OPERATORS = frozenset("+-−±∓=≠≈≃≡<>≤≥×÷·⋅*/∈∉⊂⊆∪∩⊗⊕→")
_BRACKETS = {"(": ")", "[": "]", "{": "}"}
_PROSE_LAYOUTS = frozenset(("plain text", "text", "paragraph", "content", "paragraph_hybrid"))
_LOGGER = logging.getLogger(__name__)


def _coverage(char_box, layout_box):
    """返回布局覆盖字形视觉面积的比例；无效几何不参与恢复。"""
    values = (char_box.x, char_box.y, char_box.x2, char_box.y2,
              layout_box.x, layout_box.y, layout_box.x2, layout_box.y2)
    if not all(math.isfinite(v) for v in values):
        return 0.0
    area = (char_box.x2 - char_box.x) * (char_box.y2 - char_box.y)
    if area <= 0:
        return 0.0
    return (max(0, min(char_box.x2, layout_box.x2) - max(char_box.x, layout_box.x))
            * max(0, min(char_box.y2, layout_box.y2) - max(char_box.y, layout_box.y)) / area)


def _composition_characters(compositions):
    """展开已有源字形组合，不从 Unicode 或区域猜测段落内容。"""
    chars = []
    for comp in compositions:
        if comp.pdf_character is not None:
            chars.append(comp.pdf_character)
        else:
            for name in ("pdf_line", "pdf_formula", "pdf_same_style_characters"):
                item = getattr(comp, name, None)
                if item is not None:
                    chars.extend(item.pdf_character)
                    break
    return tuple(chars)


def _source_region(page, chars):
    """返回源页左上角坐标 [x0,y0,x1,y1]；缺页框时不虚构坐标。"""
    page_box = page.mediabox.box if page.mediabox else None
    boxes = [char.visual_bbox.box for char in chars]
    if page_box is None or not boxes:
        return None
    values = [value for box in [page_box, *boxes]
              for value in (box.x, box.y, box.x2, box.y2)]
    if not all(math.isfinite(value) for value in values):
        return None
    return [round(min(box.x for box in boxes) - page_box.x, 2),
            round(page_box.y2 - max(box.y2 for box in boxes), 2),
            round(max(box.x2 for box in boxes) - page_box.x, 2),
            round(page_box.y2 - min(box.y for box in boxes), 2)]


def _touching_on_line(left, right, max_gap_em=.4):
    """两个相邻源字形是否位于同一 XObject、同一基线且字距不超过普通词间距。"""
    if left.xobj_id != right.xobj_id or left.vertical or right.vertical:
        return False
    sizes = [getattr(char.pdf_style, "font_size", None) for char in (left, right)]
    if not all(size and size > 0 and math.isfinite(size) for size in sizes) or not (left.box and right.box):
        return False
    size = min(sizes)
    gap = max(left.box.x, right.box.x) - min(left.box.x2, right.box.x2)
    return abs(left.box.y - right.box.y) <= .15 * size and gap <= max_gap_em * size


def _word_at_gap(source, index, step):
    """从留白向词内读取源字形，支持词边标点及英语单字词。"""
    edge = source[index]
    letters = ""
    word = []
    while 0 <= index < len(source):
        char = source[index]
        if word and (not _touching_on_line(word[-1], char)
                     or step * (char.box.x - word[-1].box.x) <= 0):
            break
        if (char.formula_layout_id is not None or not char.pdf_style
                or char.pdf_style.font_id != edge.pdf_style.font_id
                or abs(char.pdf_style.font_size - edge.pdf_style.font_size) >= .01):
            break
        value = char.char_unicode or ""
        if re.fullmatch(r"[A-Za-z]", value):
            letters += value
        elif letters or not value or value not in ".,;:!?()[]{}\"'‘’“”":
            break
        word.append(char)
        if len(letters) == 2:
            return word
        index += step
    return word if letters in ("a", "A", "I") else []


def _source_neighbors(source, left_index, prose_layouts):
    """核对源序相邻字形；同一正文布局中的两个词还可由实际留白分隔。"""
    left, right = source[left_index], source[left_index + 1]
    if _touching_on_line(left, right):
        return True
    # 一 em 仅限制候选留白。两侧原字形还须组成同字体正文词，具备共同
    # 的原始正文布局。这样离散变量不能因靠近正文而成为完整性证据。
    if (not _touching_on_line(left, right, max_gap_em=1) or right.box.x <= left.box.x2
            or left.pdf_style.font_id != right.pdf_style.font_id
            or abs(left.pdf_style.font_size - right.pdf_style.font_size) >= .01):
        return False
    preceding = _word_at_gap(source, left_index, -1)
    following = _word_at_gap(source, left_index + 1, 1)
    return bool(preceding and following) and any(
        all(_coverage(c.box, layout.box) >= .95 for c in (*preceding, *following)) for layout in prose_layouts)


def _source_runs(chars, order, source, prose_layouts):
    """只连接源序相邻的页级字形，保留有正文证据的几何词间距。"""
    run = []
    for char in chars:
        if run:
            prev = run[-1]
            index = order[id(prev)]
            if order[id(char)] != index + 1 or not _source_neighbors(source, index, prose_layouts):
                yield run
                run = []
        run.append(char)
    if run:
        yield run


def _recover_prose_characters(finder, page, paragraphs, source_chars, layout_index, layout_map):
    """固定原段锚点后统一回插；不安全段落全部退回源字形，禁止残句送译。

    仅恢复独立公式边缘、唯一正文归属、同字体字号基线的 ASCII 字形。
    其他有正文证据的边缘字形触发整段保护。已确认边界输出 preserved，
    歧义或不足的证据输出 pending；日志仅含页、左上角区域、原因和计数。
    """
    from babeldoc.format.pdf.document_il import PdfParagraphComposition
    from babeldoc.format.pdf.document_il.utils.layout_helper import get_character_layout

    order = {id(char): index for index, char in enumerate(source_chars)}
    layouts_by_id = {layout.id: layout for layout in page.page_layout}
    prose_layouts = [layout for layout in page.page_layout if layout.class_name in _PROSE_LAYOUTS]
    # 元组冻结原始锚点集合。恢复结果不得成为下一字形的证据。
    snapshots = {id(para): (para, _composition_characters(para.pdf_paragraph_composition))
                 for para in paragraphs}
    planned = {}
    blocked = {}
    reasons = {}
    suspect_chars = {}
    edge_layouts = {}
    for char in tuple(page.pdf_character):
        value = char.char_unicode or ""
        if not value or char.vertical:
            continue
        selected = get_character_layout(char, layout_index, layout_map)
        if selected is None or selected.name != "isolate_formula":
            continue
        if not 0 < _coverage(char.visual_bbox.box, layouts_by_id[selected.id].box) <= .25:
            continue
        owners = [layout for layout in prose_layouts
                  if _coverage(char.visual_bbox.box, layout.box) >= .95]
        owner_ids = {layout.id for layout in owners}
        related = []
        for para, original_chars in snapshots.values():
            if para.layout_id not in owner_ids or para.xobj_id != char.xobj_id:
                continue
            # 正文证据不依赖字体或标点；否则混合字形会静默留下残句。
            nearby = [anchor for anchor in original_chars
                      if re.fullmatch(r"[A-Za-z]", anchor.char_unicode or "")
                      and abs(anchor.box.y - char.box.y) < .15 * char.pdf_style.font_size
                      and abs(anchor.box.x - char.box.x) <= 2 * char.pdf_style.font_size]
            if nearby:
                related.append((para, original_chars))
        if not related:
            if owner_ids and not value.isspace():
                edge_layouts[id(char)] = owner_ids
            continue
        reason = None
        pending = False
        if len(owners) != 1 or len(related) != 1:
            reason, pending = "ambiguous_prose_ownership", True
        else:
            para, original_chars = related[0]
            anchors = [anchor for anchor in original_chars
                       if re.fullmatch(r"[A-Za-z]", anchor.char_unicode or "")
                       and anchor.pdf_style.font_id == char.pdf_style.font_id
                       and abs(anchor.pdf_style.font_size - char.pdf_style.font_size) < .01
                       and abs(anchor.box.y - char.box.y) < .03 * char.pdf_style.font_size]
            # PDF 可把纯词间空格存成另一字体。让空白留在页级，由上游分行
            # 根据几何距离补词间距；回插会制造虚假 style/公式占位符。
            if value.isspace() and not anchors:
                continue
            pure = all(comp.pdf_character is not None for comp in para.pdf_paragraph_composition)
            if not pure:
                reason, pending = "mixed_prose_composition", True
            elif char.formula_layout_id is not None:
                reason, pending = "explicit_formula_ownership", True
            elif not re.fullmatch(r"[A-Za-z\s]", value):
                reason = "unsupported_prose_character"
            elif not anchors:
                reason = "unsupported_prose_style"
            elif len(anchors) < 3 or not any(
                    abs(anchor.box.x - char.box.x) <= 2 * char.pdf_style.font_size
                    for anchor in anchors):
                reason, pending = "insufficient_prose_anchors", True
        if reason:
            for para, original_chars in related:
                key = id(para)
                blocked[key] = (para, original_chars)
                # 有一处未知就不能宣称完整边界已确认。
                if key not in reasons or pending:
                    reasons[key] = (reason, pending)
                suspect_chars.setdefault(key, []).append(char)
        else:
            planned.setdefault(id(para), (para, []))[1].append(char)

    # 邻接只用于完整性校验，不为远端字形增加回插资格。若连续字组中
    # 任一可见字形缺少固定锚点支持，所有可能相关的原段都须原位保留。
    claims = {id(char): {key} for key, (_, chars) in planned.items() for char in chars}
    for key, chars in suspect_chars.items():
        for char in chars:
            claims.setdefault(id(char), set()).add(key)
    original_owners = {id(char): key for key, (_, chars) in snapshots.items() for char in chars}
    for run in _source_runs(page.pdf_character, order, source_chars, prose_layouts):
        owners = {key for char in run for key in claims.get(id(char), ())}
        # 近端可能深入公式框，连一个单字都无法归属；用两端紧邻的原段
        # 核实远端的正文布局，仅触发保护，不据此回插任何字形。
        unresolved_layouts = {layout for char in run for layout in edge_layouts.get(id(char), ())}
        if unresolved_layouts:
            for end, step in ((run[0], -1), (run[-1], 1)):
                index = order[id(end)] + step
                if 0 <= index < len(source_chars):
                    neighbor = source_chars[index]
                    key = original_owners.get(id(neighbor))
                    if (key is not None and snapshots[key][0].layout_id in unresolved_layouts
                            and _source_neighbors(source_chars, min(index, order[id(end)]), prose_layouts)):
                        owners.add(key)
        if not owners:
            continue
        if len(owners) > 1:
            reason = "ambiguous_prose_ownership"
        elif any(id(char) not in claims and not (char.char_unicode or "").isspace() for char in run):
            reason = "insufficient_prose_anchors"
        else:
            continue
        for key in owners:
            blocked[key] = snapshots[key]
            reasons[key] = (reason, True)
            suspect_chars.setdefault(key, []).extend(run)

    recovered = set()
    for key, (para, chars) in planned.items():
        if key in blocked:
            continue
        para.pdf_paragraph_composition.extend(PdfParagraphComposition(pdf_character=char) for char in chars)
        recovered.update(id(char) for char in chars)
        para.pdf_paragraph_composition.sort(key=lambda comp: order.get(id(comp.pdf_character), -1))
        finder.update_paragraph_data(para)
    restored = []
    for key, (_, original_chars) in blocked.items():
        restored.extend(original_chars)
        reason, pending = reasons[key]
        additions = planned[key][1] if key in planned else ()
        region = _source_region(page, (*original_chars, *suspect_chars[key], *additions))
        if region is None:
            reason, pending = "missing_page_geometry", True
        _LOGGER.warning(json.dumps({
            "event": "formula_source_pending" if pending else "formula_source_preserved",
            "page": page.page_number + 1, "region": region, "reason": reason,
            "count": len(original_chars),
        }))
    paragraphs[:] = [para for para in paragraphs if id(para) not in blocked]
    page.pdf_character = list({id(char): char for char in [*page.pdf_character, *restored]
                               if id(char) not in recovered}.values())
    page.pdf_character.sort(key=lambda char: order.get(id(char), -1))
    if recovered:
        _LOGGER.info(json.dumps({"event": "formula_source_recovered", "page": page.page_number + 1,
                               "count": len(recovered), "paragraphs": len(set(planned) - set(blocked))}))


def _physical_prose_lines(chars):
    """Refine a fused line only at a line return supported by two text baselines.

    Vertical projection alone can fuse lines when descenders overlap ascenders.
    Split in source order, before the insertion of artificial spaces. A script,
    fraction or other raised glyph by itself is never evidence of a new line.
    """
    if len(chars) < 9:
        return [chars]

    def has_words(seq, y, em):
        count = 0
        for c in seq:
            if (abs(c.box.y - y) <= .3 * em and c.formula_layout_id is None
                    and re.fullmatch(r"[a-zA-Z]", c.char_unicode or "")):
                count += 1
                if count >= 4:
                    return True
        return False

    cuts = [0]
    previous = None
    for i, c in enumerate(chars):
        if not (c.char_unicode or "").strip():
            continue
        left, previous = previous, c
        if (not left or c.vertical or not c.pdf_style or not left.pdf_style
                or c.xobj_id != left.xobj_id):
            continue
        em = max(c.pdf_style.font_size or 0, left.pdf_style.font_size or 0)
        if (em <= 0 or left.box.x - c.box.x < 2.5 * em
                or not .8 * em <= left.box.y - c.box.y <= 2.1 * em):
            continue
        if (has_words(chars[max(cuts[-1], i-48):i], left.box.y, em)
                and has_words(chars[i:i+48], c.box.y, em)):
            cuts.append(i)
    if len(cuts) == 1:
        return [chars]
    cuts.append(len(chars))
    return [chars[a:b] for a, b in zip(cuts, cuts[1:])]


def _install_line_recovery(finder):
    original = finder._split_paragraph_into_lines
    if getattr(original, "_ztf_physical_lines", False):
        return

    @functools.wraps(original)
    def split(self, paragraph, formula_font_ids):
        result = original(self, paragraph, formula_font_ids)
        if paragraph.layout_label not in _PROSE_LAYOUTS or paragraph.vertical:
            return result
        comps = paragraph.pdf_paragraph_composition
        refined = []
        for comp in comps:
            line = comp.pdf_line
            if not line or not line.pdf_character:
                refined.append(comp)
                continue
            rows = _physical_prose_lines(line.pdf_character)
            if len(rows) == 1:
                refined.append(comp)
            else:
                refined.extend(self.create_line(row) for row in rows)
        if len(refined) > len(comps):
            paragraph.pdf_paragraph_composition = refined
            self.update_paragraph_data(paragraph)
        return result

    split._ztf_physical_lines = True
    finder._split_paragraph_into_lines = split


def _repair_word_edges(finder, paragraphs, order):
    """Correct layout switches in the middle of a word before line assembly."""
    def consecutive(parts, max_gap=.11):
        letters = [c.pdf_character for c in parts]
        if len(letters) < 2 or any(c is None or c.vertical or c.formula_layout_id is not None
                                   or not c.pdf_style or not c.box for c in letters):
            return False
        first = letters[0]
        start = order.get(id(first))
        em = first.pdf_style.font_size
        if not em or start is None:
            return False
        return all(
            order.get(id(c)) == start+i and c.xobj_id == first.xobj_id
            and c.pdf_style.font_id == first.pdf_style.font_id
            and abs(c.pdf_style.font_size-em)<.02 and abs(c.box.y-first.box.y)<.04*em
            and -.15*em <= c.box.x-letters[i-1].box.x2 <= max_gap*em
            for i,c in enumerate(letters[1:],1)
        )

    def letters(parts, pattern):
        text = "".join(getattr(c.pdf_character,"char_unicode","") or "" for c in parts)
        return re.fullmatch(pattern,unicodedata.normalize("NFKC",text)) is not None

    merged = []
    for row in paragraphs:
        if not merged or row.layout_label not in _PROSE_LAYOUTS:
            merged.append(row)
            continue
        prev = merged[-1]
        front, body = prev.pdf_paragraph_composition,row.pdf_paragraph_composition
        if not front or not body:
            merged.append(row)
            continue
        if prev.layout_label == "fallback_line" and 2 <= len(front) <= 18:
            # A narrow text box cut through a word, leaving its prefix and
            # a few preceding letters in a fallback span on this same line.
            if (letters(front[-2:]+body[:1],r"[A-Za-z]+[a-z]{2}")
                    and consecutive(front[-2:]+body[:1]) and consecutive(front,.65)):
                body[:0] = front
                merged.pop()
                finder.update_paragraph_data(row)
        elif (prev.layout_label == "title" and len(front) > 1
              and letters(front[-1:]+body[:1],r"[A-Z][a-z]") and consecutive(front[-1:]+body[:1])):
            # The preceding layout captured the initial on the next line.
            a,b = (c.pdf_character for c in front[-2:])
            if a and a.box and a.box.y-b.box.y >= .5*b.pdf_style.font_size:
                body.insert(0,front.pop())
                finder.update_paragraph_data(prev)
                finder.update_paragraph_data(row)
        elif prev.layout_label == "title" and len(merged)>=2 and len(front)<=5:
            left = merged[-2]
            base = left.pdf_paragraph_composition
            # Adjacent text and heading boxes may alternate on tall and
            # short glyphs. Only heal an interrupted run of the same layout.
            if (left.layout_label in _PROSE_LAYOUTS and left.layout_id == row.layout_id
                    and base and letters(base[-1:]+front,r"[a-z]{2,8}")
                    and consecutive(base[-1:]+front) and consecutive(front[-1:]+body[:1],.75)):
                base.extend(front)
                base.extend(body)
                merged.pop()
                finder.update_paragraph_data(left)
                continue
        merged.append(row)
    paragraphs[:] = merged


def _join_word_endings(finder, paragraphs, source):
    """A layout edge can leave letters of a single word in different regions."""
    if not any(p.layout_label in {"fallback_line","title"} for p in paragraphs):
        return
    order = {id(c): n for n, c in enumerate(source)}
    _repair_word_edges(finder,paragraphs,order)

    def attached(body, piece):
        if body.layout_label not in _PROSE_LAYOUTS or piece.layout_label != "fallback_line":
            return False
        first = body.pdf_paragraph_composition
        extra = piece.pdf_paragraph_composition
        if len(first) < 3 or not 1 <= len(extra) <= 5:
            return False
        chars = [p.pdf_character for p in first[-3:] + extra]
        if any(c is None or c.vertical or c.formula_layout_id is not None for c in chars):
            return False
        left, tail = chars[:3], chars[3:]
        word = unicodedata.normalize("NFKC","".join(c.char_unicode or "" for c in left))
        if not re.fullmatch(r"[A-Za-z]{3,}", word):
            return False
        if not re.fullmatch(r"[a-z]{1,3}\s*", "".join(c.char_unicode or "" for c in tail)):
            return False
        start = order.get(id(chars[0]))
        if start is None or any(order.get(id(c)) != start+i for i,c in enumerate(chars)):
            return False
        ref = left[-1]
        size = ref.pdf_style.font_size
        letters = [c for c in chars if not c.char_unicode.isspace()]
        return (size and size > 0
                and all(c.xobj_id == ref.xobj_id and c.pdf_style.font_id == ref.pdf_style.font_id
                        and abs(c.pdf_style.font_size-size) < .02
                        and abs(c.box.y-ref.box.y) < .04*size for c in letters)
                and all(-.15*size <= b.box.x-a.box.x2 <= .10*size
                        for a,b in zip(letters, letters[1:])))

    joined = []
    i = 0
    while i < len(paragraphs):
        piece = paragraphs[i]
        i += 1
        if not joined or not attached(joined[-1], piece):
            joined.append(piece)
            continue
        body = joined[-1]
        body.pdf_paragraph_composition.extend(piece.pdf_paragraph_composition)
        # The fallback alone interrupted the original run. Reconnect the next
        # line only if it resumes the same layout, source stream and XObject.
        if i < len(paragraphs) and paragraphs[i].layout_id == body.layout_id:
            following = paragraphs[i].pdf_paragraph_composition
            last = body.pdf_paragraph_composition[-1].pdf_character
            first = following[0].pdf_character if following else None
            if (first is not None and first.xobj_id == last.xobj_id
                    and order.get(id(first)) == order[id(last)] + 1):
                body.pdf_paragraph_composition.extend(following)
                i += 1
        finder.update_paragraph_data(body)
    paragraphs[:] = joined


def _install_prose_recovery_patch():
    from babeldoc.format.pdf.document_il.midend.paragraph_finder import ParagraphFinder

    _install_line_recovery(ParagraphFinder)
    original = ParagraphFinder._group_characters_into_paragraphs
    if getattr(original, "_ztf_source_recovery", False):
        return

    @functools.wraps(original)
    def group(self, page, layout_index, layout_map):
        source_chars = list(page.pdf_character)
        formula_owned = [(char, char.formula_layout_id) for char in source_chars
                         if char.formula_layout_id is not None]
        paragraphs = original(self, page, layout_index, layout_map)
        for char, layout_id in formula_owned:
            char.formula_layout_id = layout_id
        _join_word_endings(self, paragraphs, source_chars)
        _recover_prose_characters(self, page, paragraphs, source_chars, layout_index, layout_map)
        return paragraphs

    group._ztf_source_recovery = True
    ParagraphFinder._group_characters_into_paragraphs = group


def _script_flags(chars):
    flags = [False] * len(chars)
    anchor = None
    for index, char in enumerate(chars):
        value = char.char_unicode or ""
        if value.isspace():
            continue
        size = char.pdf_style.font_size
        if value in _SCRIPT:
            flags[index] = True
        elif anchor is not None and (value.isalnum() or _LETTER.fullmatch(value)):
            base = chars[anchor]
            base_size = base.pdf_style.font_size
            # 使用原始字符框的基线关系，不能用有斜体下伸部的视觉框判断上下标。
            flags[index] = (
                size <= base_size * .85
                and abs(char.box.y - base.box.y) >= base_size * .08
                and -.5 * base_size <= char.box.x - chars[index - 1].box.x2 <= .6 * base_size
            )
        if not flags[index]:
            anchor = index
    return flags


def _tokens(chars, scripts):
    tokens = []
    index = 0
    while index < len(chars):
        start = index
        value = chars[index].char_unicode or ""
        if value.isspace():
            index += 1
            continue
        if scripts[index]:
            kind = "script"
            index += 1
            while index < len(chars) and scripts[index]:
                index += 1
        elif _MATH_LETTER.fullmatch(value) and value.isalpha():
            # A mathematical italic or bold symbol is one identifier. Recognise
            # it without normalising the glyph: otherwise a partial native
            # formula such as "𝑤=0" leaves ".9" in the translation input.
            kind = "word"
            index += 1
        elif _LETTER.fullmatch(value):
            kind = "word"
            index += 1
            while (index < len(chars) and not scripts[index]
                   and _LETTER.fullmatch(chars[index].char_unicode or "")):
                previous, current = chars[index - 1], chars[index]
                size = max(previous.pdf_style.font_size, current.pdf_style.font_size)
                # PDF 可以只有词间定位间距，没有空格字形；不能把 of 与 O(n²) 合为 ofO。
                if (current.box.x - previous.box.x2 > .15 * size
                        or abs(current.box.y - previous.box.y) > .15 * size):
                    break
                index += 1
        elif value.isdecimal():
            kind = "number"
            index += 1
            while index < len(chars) and not scripts[index]:
                following = chars[index].char_unicode or ""
                if not following.isdecimal() and not (
                        following == "." and index + 1 < len(chars)
                        and (chars[index + 1].char_unicode or "").isdecimal()):
                    break
                index += 1
        else:
            kind = "op" if value in _OPERATORS else value
            index += 1
        text = "".join(c.char_unicode or "" for c in chars[start:index])
        tokens.append((kind, text, start, index))
    return tokens


def _complete_inline_atoms(tagged):
    chars = [entry[0] for entry in tagged]
    if not chars:
        return tagged
    tokens = _tokens(chars, _script_flags(chars))

    def connected(left, right):
        a, b = chars[tokens[left][3] - 1], chars[tokens[right][2]]
        size = max(a.pdf_style.font_size, b.pdf_style.font_size)
        return (a.xobj_id == b.xobj_id and not a.vertical and not b.vertical
                and -size <= b.box.x - a.box.x2 <= .9 * size
                and abs(b.box.y - a.box.y) <= .8 * size)

    def function_connected(left, right):
        # 函数名与左括号必须直接相连；源空格或几何词间距表示普通词边界。
        if tokens[left][3] != tokens[right][2] or not connected(left, right):
            return False
        a, b = chars[tokens[left][3] - 1], chars[tokens[right][2]]
        return b.box.x - a.box.x2 <= .15 * max(a.pdf_style.font_size, b.pdf_style.font_size)

    def atom(index, depth):
        if index >= len(tokens) or depth > 16:
            return None
        kind, text, _, _ = tokens[index]
        scripted = False
        if kind == "op" and text in "+-−±∓":
            if index + 1 >= len(tokens) or not connected(index, index + 1):
                return None
            operand = atom(index + 1, depth + 1)
            if operand is None:
                return None
            end, scripted, _ = operand
            return end, scripted, True
        elif kind in _BRACKETS:
            inside = expression(index + 1, depth + 1)
            if inside is None:
                return None
            end, scripted, operator = inside
            if (end >= len(tokens) or tokens[end][1] != _BRACKETS[kind]
                    or not connected(index, index + 1) or not connected(end - 1, end)):
                return None
            end += 1
        elif kind in ("word", "number"):
            has_script = index + 1 < len(tokens) and tokens[index + 1][0] == "script"
            # 多字母标识符只有紧跟上下标时才接受，普通单词始终作为边界。
            if kind == "word" and not (len(text) == 1 or (len(text) <= 3 and has_script)):
                return None
            if kind == "word" and 2 <= len(text) <= 3 and has_script:
                # 英文短词后面的彩色脚注编号不是幂。只有原本是正文、上标为
                # 阿拉伯数字且独立变色时才保留分界，数学标识符仍整体移动。
                _, number, first, _ = tokens[index + 1]
                start = tokens[index][2]
                base, mark = chars[first - 1], chars[first]
                def paint(c):
                    state = getattr(c.pdf_style, "graphic_state", None)
                    return getattr(state, "passthrough_per_char_instruction", "") or ""
                if (text.isascii() and text.islower() and re.fullmatch(r"[0-9]{1,2}", number)
                        and not any(t[1] for t in tagged[start:first])
                        and mark.box.y > base.box.y and paint(base) != paint(mark)
                        and re.search(r"(?:^|\s)(?:rg|k)(?:\s|$)", paint(mark))):
                    return None
            end, operator = index + 1, False
        else:
            return None
        if end < len(tokens) and tokens[end][0] == "script" and connected(end - 1, end):
            end += 1
            scripted = True
        # O(n²) 等单字母函数调用与括号内容组成同一个数学原子。
        if (kind == "word" and len(text) == 1 and end < len(tokens)
                and tokens[end][0] == "(" and function_connected(end - 1, end)):
            argument = atom(end, depth + 1)
            if argument:
                end, subscripted, suboperator = argument
                scripted |= subscripted
                operator |= suboperator
        return end, scripted, operator

    def expression(index, depth=0):
        result = atom(index, depth)
        if result is None:
            return None
        end, scripted, operator = result
        while end + 1 < len(tokens) and tokens[end][0] == "op":
            if not connected(end - 1, end) or not connected(end, end + 1):
                break
            right = atom(end + 1, depth)
            if right is None:
                break
            end, right_script, _ = right
            scripted |= right_script
            operator = True
        return end, scripted, operator

    index = 0
    # Keep the source glyph when the translation fonts lack a dingbat.
    result = [(c, True, False) if c.char_unicode in {"✓","✔","✗","✘"} else (c, math, script)
              for c, math, script in tagged]
    # A hyphenated version can be classified as subtraction, e.g. the
    # "-12" in ABC-12. Keep a verified inline name as one original run;
    # superscripts, spaces, line wraps and ordinary words break the run.
    for i, (kind, name, first, stop) in enumerate(tokens):
        if (kind != "word" or not re.fullmatch(r"[A-Z][A-Za-z]{1,23}",name)
                or i+1 >= len(tokens) or not (tokens[i+1][1] == "-" or tokens[i+1][0] == "number")):
            continue
        suffix = ""
        for j in range(i+1,min(i+6,len(tokens))):
            if (tokens[j][0]=="script" or not function_connected(j-1,j)
                    or abs(chars[tokens[j][2]].box.y-chars[first].box.y) > .15*chars[first].pdf_style.font_size):
                break
            suffix += tokens[j][1]
            if (not re.fullmatch(r"(?:-\d{1,4}(?:\.\d+)?|-?\d{1,3}\.\d+-\d{1,4})[KMBT]?", suffix)
                    or not (any(c.isupper() for c in name[1:]) or suffix[-1].isalpha())):
                continue
            last = tokens[j][3]
            if any(flag for _, flag, _ in tagged[stop:last]):
                result[first:last] = [(char, True, False) for char in chars[first:last]]
    while index < len(tokens):
        candidate = expression(index)
        if candidate:
            end, scripted, operator = candidate
            first, last = tokens[index][2], tokens[end - 1][3]
            if (scripted or operator) and any(entry[1] for entry in tagged[first:last]):
                # 原始字形对象保持不动；同一个 PdfFormula 由 BabelDOC 整体搬移。
                result[first:last] = [(char, True, False) for char in chars[first:last]]
                index = end
                continue
        index += 1
    return result


def _thin_rule(curve):
    """只处理零高、单线段描边。带填充的图形或复杂路径继续由上游处理。"""
    box = curve.box
    path = curve.pdf_path
    if (not box or not curve.stroke_path or curve.fill_background
            or not path or len(path) != 2 or path[0].op != "m" or path[1].op != "l"
            or not 0.5 < box.x2 - box.x < 64 or box.y2 != box.y):
        return False
    return all(p.y is not None and abs(p.y - box.y) < 0.001 for p in path)


def _overline_base(chars, line):
    """横线的两端应贴合一个数学基字的笔位，不能只凭落入公式外框判断。"""
    base = chars[0]
    size = base.pdf_style.font_size if base.pdf_style else None
    if not size or size <= 0 or not base.box or not base.visual_bbox:
        return False
    symbol = unicodedata.normalize("NFKC", base.char_unicode or "")
    if not _LETTER.fullmatch(symbol) or any(
        not c.pdf_style or not c.pdf_style.font_size or c.pdf_style.font_size > size * 0.85
        for c in chars[1:]
    ):
        return False
    b, ink = base.box, base.visual_bbox.box
    return (ink is not None and abs(line.x - b.x) <= 0.09 * size
            and abs(line.x2 - b.x2) <= 0.09 * size
            and abs(line.y - b.y2) <= 0.18 * size
            and 0.015 * size <= line.y - ink.y2 <= 0.34 * size)


def _radical_rule(chars, curve):
    """Match the pen order and both endpoints of a native TeX root."""
    line = curve.box
    order = curve.render_order
    if not order:
        return False
    for i,root in enumerate(chars[:-1]):
        if root.char_unicode != "√" or root.render_order != order-1:
            continue
        first = chars[i+1]
        em = getattr(root.pdf_style,"font_size",0)
        ink = getattr(root.visual_bbox,"box",None)
        if (not em or not ink or first.render_order != order+1
                or abs(line.x-root.box.x2) > .08*em or abs(line.x-first.box.x) > .13*em
                or abs(line.y-ink.y2) > .09*em):
            continue
        # Another root can follow immediately. Only the radicand below
        # this rule contributes evidence for its right end.
        for glyph in chars[i+1:]:
            b = glyph.box
            if (glyph.char_unicode=="√" or b.x>line.x2 or b.x<line.x-.15*em
                    or b.y>line.y or b.y<line.y-1.5*em):
                break
            if abs(b.x2-line.x2) < .13*em:
                return True
    return False


def _numeric_fraction(chars, line):
    """要求分数线上下各有一排紧邻的数字，至少一排的宽度接近分数线。"""
    rows = [[], []]
    for char in chars:
        if not (char.char_unicode or "").isdecimal() or not char.visual_bbox:
            continue
        ink = char.visual_bbox.box
        size = char.pdf_style.font_size if char.pdf_style else None
        if not size or not ink or not line.x <= (ink.x + ink.x2) / 2 <= line.x2:
            continue
        if 0 <= ink.y - line.y <= 0.45 * size:
            rows[0].append(ink)
        if 0 <= line.y - ink.y2 <= 0.45 * size:
            rows[1].append(ink)
    if not all(rows):
        return False
    width = line.x2 - line.x
    edges = [(min(g.x for g in row), max(g.x2 for g in row)) for row in rows]
    return (all(abs(a + b - line.x - line.x2) < 0.35 * width for a, b in edges)
            and any(0.45 * width <= b - a <= 1.12 * width for a, b in edges))


def _numeric_runs(compositions):
    """只合并同一正文行、两端已识别为公式、内部只剩数值和运算符的碎片。"""
    start = None
    for i, comp in enumerate(compositions):
        part = comp.pdf_formula or comp.pdf_line
        if part is None or any(
            not re.fullmatch(r"[\d\s.,+−·⋅×=*/%±<>≤≥\-]", ch.char_unicode or "")
            for ch in part.pdf_character
        ):
            start = None
            if comp.pdf_formula:
                yield i, i + 1
            continue
        if not comp.pdf_formula:
            continue
        if (start is None or comp.pdf_formula.line_id is None
                or comp.pdf_formula.line_id != compositions[start].pdf_formula.line_id):
            start = i
        if i > start:
            yield start, i + 1
        yield i, i + 1


def _join_fraction_tails(finder, page, rules, protected):
    """Reunite the denominator of an inline fraction split at a layout boundary.

    The numerator, bar and beginning of the lower row must already belong
    together. Only consecutive math glyphs below that bar can extend it.
    Trailing prose punctuation remains a separate line composition.
    """
    paragraphs = page.pdf_paragraph
    if len(paragraphs) < 2:
        return

    def ink(c):
        return getattr(c.visual_bbox, "box", None) or c.box

    def tail_at(index, first, line):
        last = first.render_order
        if last is None:
            return None
        width = line.x2 - line.x
        if abs(ink(first).x-line.x) > .2*width or ink(first).x2 >= line.x+.7*width:
            return None
        pieces = []
        right = ink(first).x2
        for n in range(index+1, min(len(paragraphs), index+4)):
            p = paragraphs[n]
            parts = p.pdf_paragraph_composition
            if (p.layout_label not in _PROSE_LAYOUTS or p.xobj_id != first.xobj_id
                    or not parts or len(parts)>2 or not parts[0].pdf_formula):
                break
            stop = parts[1:]
            if stop and (not stop[0].pdf_line or
                         "".join(c.char_unicode or "" for c in stop[0].pdf_line.pdf_character).strip()
                         not in (".", ",", ";", ":")):
                break
            part = parts[0].pdf_formula
            glyphs = [c for c in part.pdf_character if (c.char_unicode or "").strip()]
            if not glyphs or len(glyphs)>24 or part.pdf_form or part.pdf_curve:
                break
            for c in glyphs:
                b = ink(c)
                if (c.xobj_id != first.xobj_id or c.formula_layout_id is not None or not b
                        or c.render_order != last+1 or b.x < line.x-1 or b.x2 > line.x2+1
                        or b.y2 > line.y+.4 or line.y-b.y > 2.6*first.pdf_style.font_size):
                    return None
                last = c.render_order
                right = max(right, b.x2)
            pieces.append(part)
            if right >= line.x2-.16*width:
                return pieces, stop
            if stop:
                break
        return None

    removed = set()
    for index, p in enumerate(paragraphs[:-1]):
        if index in removed or p.layout_label not in _PROSE_LAYOUTS or not p.pdf_paragraph_composition:
            continue
        formula = p.pdf_paragraph_composition[-1].pdf_formula
        if not formula or not formula.pdf_character:
            continue
        glyphs = [c for c in formula.pdf_character if (c.char_unicode or "").strip()]
        if len(glyphs)<2:
            continue
        first = glyphs[-1]
        size = getattr(first.pdf_style, "font_size", None)
        if not size or not ink(first) or first.formula_layout_id is not None:
            continue
        edge = ink(first).y2
        matches = []
        for y in range(math.floor(edge/16), math.floor((edge+.8*size)/16)+1):
            for rule in rules.get((first.xobj_id,y),()):
                b = rule.box
                if not (0 <= b.y-edge <= .8*size and b.x2-b.x >= size):
                    continue
                if any(r.x <= b.x2 and r.x2 >= b.x and r.y <= b.y <= r.y2 for r in protected):
                    continue
                if not any(c.xobj_id==first.xobj_id and ink(c) and b.x<=ink(c).x<ink(c).x2<=b.x2
                           and 0<=ink(c).y-b.y<=.8*size for c in glyphs[:-1]):
                    continue
                tail = tail_at(index, first, b)
                if tail:
                    matches.append((rule, *tail))
        if len(matches)!=1:
            continue
        rule, pieces, stop = matches[0]
        formula.pdf_character = [*formula.pdf_character, *(c for part in pieces for c in part.pdf_character)]
        formula.pdf_curve.append(rule)
        finder.update_formula_data(formula)
        p.pdf_paragraph_composition.extend(stop)
        for n in range(index+1,index+len(pieces)+1):
            p.unicode = (p.unicode or "")+(paragraphs[n].unicode or "")
            removed.add(n)
        if p.box:
            p.box.y = min(p.box.y, formula.box.y)
        rules[first.xobj_id, math.floor(rule.box.y/16)].remove(rule)
        page.pdf_curve.remove(rule)
    if removed:
        paragraphs[:] = [p for i,p in enumerate(paragraphs) if i not in removed]


def _stacked_expressions(paragraph, index):
    """Identify a symbolic fraction split into formula and punctuation runs.

    TeX draws the numerator, then a short rule, then the denominator. Check
    that order and the ink of both rows. Text outside the bar stays prose.
    """
    bounds = paragraph.box
    if not bounds:
        return
    bars = [c for y in range(math.floor((bounds.y-4)/16), math.floor((bounds.y2+4)/16)+1)
            for c in index.get((paragraph.xobj_id, y), ()) if c.render_order is not None
            and bounds.x <= c.box.x2 and bounds.x2 >= c.box.x]
    if not bars:
        return
    parts = paragraph.pdf_paragraph_composition
    ordered = {}
    for i, part in enumerate(parts):
        run = part.pdf_formula or part.pdf_line
        if run is None:
            continue
        for c in run.pdf_character:
            if c.render_order is not None and (c.char_unicode or "").strip():
                ordered[c.render_order] = (i, c)

    def row(c, line, upper):
        ink = getattr(c.visual_bbox, "box", None)
        size = getattr(c.pdf_style, "font_size", None)
        if (not ink or not size or c.formula_layout_id is not None or c.xobj_id != paragraph.xobj_id
                or ink.x < line.x-1 or ink.x2 > line.x2+1):
            return None
        near, far = ((ink.y-line.y, ink.y2-line.y) if upper else (line.y-ink.y2, line.y-ink.y))
        # A denominator subscript can sit nearly one script em below the bar.
        overshoot = .25*size if c.char_unicode in ("(",")","[","]") else .15
        return ink if -overshoot <= near <= size and far <= 1.65*size else None

    for bar in bars:
        line = bar.box
        width = line.x2-line.x
        rows = []
        owners = []
        glyphs = []
        skipped = False
        for step in (-1, 1):
            boxes = []
            seen = []
            order = bar.render_order + step
            while True:
                if order not in ordered:
                    # A separator may have been filtered by the text parser.
                    # Admit one missing draw order only for a verified derivative.
                    if not seen or skipped or order+step not in ordered:
                        break
                    if not row(ordered[order+step][1], line, step < 0):
                        break
                    skipped = True
                    order += step
                owner, char = ordered[order]
                box = row(char, line, step < 0)
                if box is None:
                    break
                boxes.append(box)
                owners.append(owner)
                seen.append(char)
                order += step
            glyphs.append(seen[::-1] if step < 0 else seen)
            if boxes:
                rows.append((min(b.x for b in boxes), max(b.x2 for b in boxes)))
        if (len(rows) != 2 or any(abs(x+x2-line.x-line.x2) > width*.3 for x, x2 in rows)
                or max(x2-x for x, x2 in rows) < .77*width):
            continue
        start, end = min(owners), max(owners)
        if all(len(g) >= 2 and g[0].char_unicode == "∂" for g in glyphs):
            # A derivative often switches to a text font for the function
            # name or final argument. Keep the verified two rows together,
            # but leave words following the denominator translatable.
            if not parts[start].pdf_formula:
                continue
            selected = {id(c) for chars in glyphs for c in chars}
            tail = parts[end].pdf_line
            keep = None
            if tail:
                keep = max(i for i,c in enumerate(tail.pdf_character) if id(c) in selected)+1
                if any((c.char_unicode or "").strip() and (not c.box or c.box.x < line.x2-.5)
                       for c in tail.pdf_character[keep:]):
                    continue
            prefix = {id(c) for c in parts[start].pdf_formula.pdf_character
                      if c.box and c.box.x2 <= line.x+.5}
            if tail:
                selected.update(id(c) for c in tail.pdf_character[keep:])
            if any(id(c) not in selected and id(c) not in prefix and (c.char_unicode or "").strip()
                   for c in _composition_characters(parts[start:end+1])):
                continue
            yield start, end+1, bar, 0, keep
            continue
        if skipped:
            continue
        if not parts[start].pdf_formula or not parts[end].pdf_formula:
            continue
        run = parts[start:end+1]
        if any(not part.pdf_formula and (not part.pdf_line or any(
                (c.char_unicode or "").strip() not in ("", "(", ")", "[", "]", ",", ".", "+", "−", "-")
                for c in part.pdf_line.pdf_character)) for part in run):
            continue
        chars = [c for c in _composition_characters(run) if (c.char_unicode or "").strip()]
        if not any((c.char_unicode or "").isalpha() for c in chars):
            continue
        extra = [c for c in chars if c.render_order is None
                 or not row(c, line, c.render_order < bar.render_order)]
        if extra and start == end:
            # A coefficient can follow the fraction in the *same* formula.
            # Never annex prose from a different composition or cross a line.
            trailing = 0
            for c in reversed(extra):
                if (c is not chars[-1-trailing] or not c.box or c.box.x < line.x2-.45
                        or c.xobj_id != bar.xobj_id or not c.render_order
                        or c.render_order <= bar.render_order or c.formula_layout_id is not None):
                    break
                trailing += 1
            if trailing:
                extra = extra[:-trailing]
        split_at = 0
        if extra:
            if any(a is not b for a,b in zip(extra, chars)):
                continue
            prefix = "".join(c.char_unicode or "" for c in extra)
            if prefix in {"as", "by", "is", "are", "or", "and", "with", "to", "of"} and start == end:
                raw = parts[start].pdf_formula.pdf_character
                split_at = next((i for i,c in enumerate(raw) if c is chars[len(extra)]), 0)
                if (not split_at or (raw[split_at-1].char_unicode or "").strip()
                        or any(not c.box or c.box.x2 > line.x or c.xobj_id != bar.xobj_id for c in extra)):
                    continue
            elif (prefix[-1:] not in ("=", "≈", "≤", "≥")
                  or (len(extra) > 1 and (start != end or len(extra) > 34))
                  or any(not c.box or c.box.x2 > line.x or c.xobj_id != bar.xobj_id for c in extra)
                  or extra[-1].box.x2 < line.x-12):
                continue
        yield start, end + 1, bar, split_at, None


def _bind_inline_rules(finder, page):
    """给面积包含率为零的行内横线确定唯一归属，沿用原生公式的搬移和输出。"""
    if not page.pdf_curve or not page.pdf_paragraph:
        return
    from babeldoc.format.pdf.document_il import PdfFormula, PdfLine, PdfParagraphComposition

    protected = [area.box for area in page.page_layout if area.box and
                 area.class_name in {"figure", "table", "isolate_formula", "formula_caption"}]
    index = defaultdict(list)
    for curve in page.pdf_curve:
        if _thin_rule(curve) and curve.xobj_id is not None:
            index[curve.xobj_id, math.floor(curve.box.y / 16)].append(curve)
    if not index:
        return
    _join_fraction_tails(finder, page, index, protected)
    claims = defaultdict(dict)
    prefixes = {}
    suffixes = {}
    for paragraph in page.pdf_paragraph:
        if paragraph.layout_label not in _PROSE_LAYOUTS:
            continue
        parts = paragraph.pdf_paragraph_composition
        for start, stop, curve, split_at, keep in _stacked_expressions(paragraph, index):
            line = curve.box
            if not any(b.x <= line.x2 and b.x2 >= line.x and b.y <= line.y <= b.y2 for b in protected):
                claims[id(curve)][id(paragraph)] = (paragraph, start, stop, curve)
                if split_at:
                    prefixes[id(paragraph), start, stop] = split_at
                if keep is not None:
                    suffixes[id(paragraph), start, stop] = keep
        for start, stop in _numeric_runs(parts):
            chars = [char for char in _composition_characters(parts[start:stop])
                     if (char.char_unicode or "").strip()]
            if not chars or any(c.formula_layout_id is not None or c.xobj_id != chars[0].xobj_id
                                or not c.box for c in chars):
                continue
            y0 = min(c.box.y for c in chars)
            y1 = max(c.box.y2 for c in chars)
            if y1 - y0 > 48:
                continue
            for bucket in range(math.floor(y0 / 16), math.floor((y1 + 3) / 16) + 1):
                for curve in index.get((chars[0].xobj_id, bucket), ()):
                    line = curve.box
                    if any(b.x <= line.x2 and b.x2 >= line.x and b.y <= line.y <= b.y2
                           for b in protected):
                        continue
                    if not ((stop == start + 1 and
                             (_overline_base(chars, line) or _radical_rule(chars,curve)))
                            or _numeric_fraction(chars, line)):
                        continue
                    # 一个分数也可能已经完整包含于更大的数学表达式。按段落记录，
                    # 保留覆盖完整数值表达式的区间。两个不同的段落同时认领则放弃。
                    candidates = claims[id(curve)]
                    old = candidates.get(id(paragraph))
                    if not old or (start <= old[1] and stop >= old[2]):
                        candidates[id(paragraph)] = (paragraph, start, stop, curve)
                    elif start >= old[2] or stop <= old[1]:
                        candidates[("conflict", id(paragraph))] = None

    groups = defaultdict(list)
    for candidates in claims.values():
        if len(candidates) == 1:
            paragraph, start, stop, curve = next(iter(candidates.values()))
            groups[id(paragraph), start, stop].append((paragraph, curve))
    moved = set()
    for (_, start, stop), owners in sorted(groups.items(), reverse=True):
        paragraph = owners[0][0]
        parts = paragraph.pdf_paragraph_composition
        formula = parts[start].pdf_formula
        split_at = prefixes.get((id(paragraph), start, stop))
        keep = suffixes.get((id(paragraph), start, stop))
        if keep is not None:
            last = parts[stop-1].pdf_line
            if keep < len(last.pdf_character):
                trailing = PdfLine(pdf_character=last.pdf_character[keep:])
                last.pdf_character = last.pdf_character[:keep]
                if any((c.char_unicode or "").strip() for c in trailing.pdf_character):
                    finder.update_line_data(trailing)
                    parts.insert(stop, PdfParagraphComposition(pdf_line=trailing))
        if split_at:
            line = PdfLine(pdf_character=formula.pdf_character[:split_at])
            finder.update_line_data(line)
            formula.pdf_character = formula.pdf_character[split_at:]
            finder.update_formula_data(formula)
            parts.insert(start, PdfParagraphComposition(pdf_line=line))
        if stop > start + 1:
            run = parts[start:stop]
            formula = PdfFormula(
                pdf_character=list(_composition_characters(run)), line_id=formula.line_id,
                pdf_curve=[c for item in run if item.pdf_formula for c in item.pdf_formula.pdf_curve],
                pdf_form=[f for item in run if item.pdf_formula for f in item.pdf_formula.pdf_form],
            )
            finder.update_formula_data(formula)
            parts[start:stop] = [PdfParagraphComposition(pdf_formula=formula)]
        for _, curve in owners:
            if id(curve) not in moved:
                formula.pdf_curve.append(curve)
                moved.add(id(curve))
    if moved:
        page.pdf_curve[:] = [curve for curve in page.pdf_curve if id(curve) not in moved]


def _join_reversed_math(finder, page):
    """Restore an inline function printed as punctuation, variables and a subscript.

    Some equation editors draw a subscript from the Symbol font last, with
    zero advance. Keep the original glyph even if its text code is a diacritic.
    """
    if not page.pdf_character:
        return
    from babeldoc.format.pdf.document_il import PdfFormula, PdfLine, PdfParagraphComposition

    symbols = {font.font_id for font in page.pdf_font
               if re.fullmatch(r"(?:[A-Z]{6}\+)?Symbol(?:,Italic)?",font.name or "")}
    if not symbols:
        return
    marks = {}
    for c in page.pdf_character:
        if (c.box and not c.vertical and c.pdf_style and c.pdf_style.font_id in symbols
                and c.box.x==c.box.x2 and c.render_order and c.formula_layout_id is None):
            key = c.xobj_id,c.render_order
            marks[key] = c if key not in marks else None
    if not marks:
        return
    moved = set()
    for p in page.pdf_paragraph:
        if p.layout_label not in _PROSE_LAYOUTS:
            continue
        result = []
        for comp in p.pdf_paragraph_composition:
            line = comp.pdf_line
            if not line:
                result.append(comp)
                continue
            chars = line.pdf_character
            cursor = 0
            for last,tail in enumerate(chars):
                if not tail.render_order:
                    continue
                mark = marks.get((tail.xobj_id,tail.render_order+1))
                if not mark or id(mark) in moved:
                    continue
                start = next((j for j in range(last-1,max(cursor-1,last-24),-1)
                              if chars[j].char_unicode==")"),None)
                if start is None:
                    continue
                run = [c for c in chars[start:last+1] if (c.char_unicode or "").strip()]
                glyphs = "".join(c.char_unicode for c in run)
                if (not re.fullmatch(r"\)[,;]\([A-Za-z]{4,18}",glyphs)
                        or any(not c.box or c.xobj_id!=mark.xobj_id or c.vertical
                               or c.formula_layout_id is not None
                               or c.render_order!=mark.render_order-len(run)+n
                               for n,c in enumerate(run))):
                    continue
                close,comma,opening = run[:3]
                em = close.pdf_style.font_size
                if (not em or mark.pdf_style.font_size>.85*em
                        or not .08*em < close.box.y-mark.box.y < .7*em
                        or not mark.box.x < opening.box.x < comma.box.x < close.box.x
                        or not any(c.box.x<mark.box.x for c in run[3:])
                        or any(abs(c.box.y-close.box.y)>.8*em or
                               not close.box.x-12*em < c.box.x <= close.box.x for c in run)):
                    continue
                before = chars[cursor:start]
                if before and any((c.char_unicode or "").strip() for c in before):
                    head = PdfLine(pdf_character=before)
                    finder.update_line_data(head)
                    result.append(PdfParagraphComposition(pdf_line=head))
                formula = PdfFormula(pdf_character=sorted([*run,mark],key=lambda c:c.box.x))
                finder.update_formula_data(formula)
                result.append(PdfParagraphComposition(pdf_formula=formula))
                moved.add(id(mark))
                cursor = last+1
            if cursor==0:
                result.append(comp)
            elif any((c.char_unicode or "").strip() for c in chars[cursor:]):
                line.pdf_character=chars[cursor:]
                finder.update_line_data(line)
                result.append(comp)
        p.pdf_paragraph_composition[:] = result
    if moved:
        page.pdf_character[:] = [c for c in page.pdf_character if id(c) not in moved]


def _join_radicals(finder, page):
    """Keep an extensible radical's rule, radicand and hook in their native font."""
    from babeldoc.format.pdf.document_il import PdfParagraphComposition

    for paragraph in page.pdf_paragraph:
        if paragraph.layout_label not in _PROSE_LAYOUTS:
            continue
        parts = paragraph.pdf_paragraph_composition
        for i in range(len(parts)-3, -1, -1):
            top, formula, end = parts[i].pdf_line, parts[i+1].pdf_formula, parts[i+2].pdf_line
            if not top or not formula or not end or not end.pdf_character or not formula.box:
                continue
            bar = [c for c in top.pdf_character if (c.char_unicode or "").strip()]
            if len(bar)<4 or not bar[0].char_unicode or bar[0].char_unicode not in {"ﬃ","ﬀ","ffi","ff"}:
                continue
            root = end.pdf_character[0]
            ink = getattr(root.visual_bbox,"box",None)
            size = getattr(root.pdf_style,"font_size",None)
            if (not root.box or not ink or not size or ink.y2-ink.y<1.1*size
                    or not root.render_order or not formula.pdf_character):
                continue
            if any(not c.box or c.xobj_id!=root.xobj_id or c.char_unicode!=bar[0].char_unicode
                   or not c.pdf_style or c.pdf_style.font_id!=root.pdf_style.font_id
                   or c.box.x2-c.box.x > .35*size or abs(c.box.y-root.box.y) > .08*size
                   for c in bar):
                continue
            first,last = bar[0].box,bar[-1].box
            body = formula.box
            if (abs(first.x-root.box.x2) > .15*size or abs(first.x-body.x) > .35*size
                    or abs(last.x2-body.x2) > .5*size or not -.2*size <= first.y-body.y2 <= .55*size
                    or abs(ink.y-body.y) > .75*size):
                continue
            ordered = [*bar, *[c for c in formula.pdf_character if (c.char_unicode or "").strip()], root]
            if any(c.render_order is None or c.xobj_id!=root.xobj_id
                   or c.render_order!=root.render_order-len(ordered)+n+1 for n,c in enumerate(ordered)):
                continue
            formula.pdf_character = [*bar,*formula.pdf_character,root]
            finder.update_formula_data(formula)
            del end.pdf_character[0]
            while end.pdf_character and not (end.pdf_character[0].char_unicode or "").strip():
                del end.pdf_character[0]
            updated = [PdfParagraphComposition(pdf_formula=formula)]
            if end.pdf_character:
                finder.update_line_data(end)
                updated.append(parts[i+2])
            parts[i:i+3] = updated


def _install_inline_rules(klass):
    original = klass.collect_contained_elements
    if getattr(original, "_ztf_inline_rules", False):
        return

    @functools.wraps(original)
    def collect(self, page):
        result = original(self, page)
        _join_reversed_math(self, page)
        _join_radicals(self, page)
        _bind_inline_rules(self, page)
        return result

    collect._ztf_inline_rules = True
    klass.collect_contained_elements = collect


def install_inline_formula_patch():
    from babeldoc.format.pdf.document_il.midend.styles_and_formulas import (
        StylesAndFormulas,
    )

    _install_prose_recovery_patch()
    _install_inline_rules(StylesAndFormulas)
    original = StylesAndFormulas._classify_characters_in_composition
    if getattr(original, "_ztf_inline_atoms", False):
        return

    @functools.wraps(original)
    def classify(self, *args, **kwargs):
        tagged, first_is_bullet = original(self, *args, **kwargs)
        return _complete_inline_atoms(tagged), first_is_bullet

    classify._ztf_inline_atoms = True
    StylesAndFormulas._classify_characters_in_composition = classify
