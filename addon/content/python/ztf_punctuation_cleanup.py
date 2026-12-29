"""Remove duplicated punctuation left after placeholder restoration.

BabelDOC restores source placeholders (citation brackets, formulas, inline
styles) after our text-level punctuation normalisation, so a model output such
as "[4, 7, 12, 18], ，阻碍" keeps both the source ASCII comma and the Chinese
comma.  This module removes the redundant comma glyph from the finished PDF
text layer and leaves the Chinese punctuation and every other glyph untouched.
"""

from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
import os
import tempfile
from typing import Any

import pymupdf


_CJK_PUNCTUATION = "，；。！？、"
_COMMA_LIKE = ",，"
_WHITESPACE = " \t\r\n\u3000"


def _text_chars(page: pymupdf.Page) -> list[tuple[str, pymupdf.Rect]]:
    chars: list[tuple[str, pymupdf.Rect]] = []
    for block in page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for char in span.get("chars", []):
                    try:
                        chars.append((char["c"], pymupdf.Rect(char["bbox"])))
                    except (KeyError, TypeError, ValueError):
                        continue
    return chars


def _removal_indices(text: str) -> list[int]:
    """Indexes of comma glyphs that duplicate a following CJK punctuation."""
    removals: list[int] = []
    length = len(text)
    index = 0
    while index < length:
        current = text[index]
        if current not in _COMMA_LIKE:
            index += 1
            continue
        cursor = index + 1
        while cursor < length and text[cursor] in _WHITESPACE:
            cursor += 1
        if cursor >= length:
            index += 1
            continue
        following = text[cursor]
        if following in _COMMA_LIKE:
            # Two commas in a row: keep the Chinese one when there is one.
            if current == "," and following == "，":
                removals.append(index)
            else:
                removals.append(cursor)
            index = cursor + 1
            continue
        if current == "," and following in _CJK_PUNCTUATION:
            removals.append(index)
            index = cursor + 1
            continue
        index += 1
    # A run of identical Chinese punctuation keeps only its first glyph.
    for position in range(1, length):
        if (
            text[position] == text[position - 1]
            and text[position] in _CJK_PUNCTUATION
            and position not in removals
        ):
            removals.append(position)
    return removals


def _targets(chars, offset):
    """连续绘制的千位分隔符可能分属分子、分母。只允许清理同一基线的邻字。"""
    text = "".join(value for value, _ in chars)
    if len(text) != len(chars):
        return {}
    targets = {}
    for index in _removal_indices(text):
        val, box = chars[index]
        if box.is_empty or box.x0 < offset:
            continue
        # 前置的 ASCII 逗号遇到中文标点时删前者，其它重复标点删后者。
        following = index + 1
        while following < len(text) and text[following] in _WHITESPACE:
            following += 1
        if val == "," and following < len(text) and text[following] in _CJK_PUNCTUATION:
            left, right = index, following
        else:
            left, right = index - 1, index
            while left >= 0 and text[left] in _WHITESPACE:
                left -= 1
        if left < 0 or (text[left] == text[right] == "," and left + 1 != right):
            continue
        a, b = chars[left][1], chars[right][1]
        height = min(a.height, b.height)
        if (height <= 0 or a.x0 < offset or abs(a.y1 - b.y1) > .25 * height
                or not -.15 * height <= b.x0 - a.x1 <= height):
            continue
        # 各版本 MuPDF 按字框或实际墨迹判定。内缩边缘并拒绝重叠字形。
        dx, dy = min(.2, box.width * .1), min(.2, box.height * .1)
        core = box + (dx, dy, -dx, -dy)
        if not any(i != index and value.strip() and core.intersects(other)
                   for i, (value, other) in enumerate(chars)):
            targets[index] = core
    return targets


def _glyphs(chars, excluded=()):
    # 删除冗余逗号后，同一字串的后续字符可能向左收拢一个字宽。
    # 保持逐行的字形及数量，允许这类横向收拢。
    return Counter((value, round(box.y0, 1)) for i, (value, box) in enumerate(chars)
                   if value.strip() and i not in excluded)


def clean_duplicate_punctuation_document(document: Any, source: Any = None) -> dict:
    """在调用方持有的工作副本清理标点。failed 时调用方须丢弃副本。"""
    stats = {"pages": 0, "removed": 0, "failed": False, "changed": 0}
    for index in range(document.page_count):
        page = document[index]
        offset = 0.0
        if source is not None and index < source.page_count:
            width = float(source[index].rect.width)
            if 0 < width <= page.rect.width / 1.5:
                offset = width
        chars = _text_chars(page)
        targets = _targets(chars, offset)
        if not targets:
            continue
        # apply_redactions 会一并执行用户尚未应用的删改标记，必须保留该页。
        if any(kind == pymupdf.PDF_ANNOT_REDACT for _, kind, _ in page.annot_xrefs()):
            continue
        try:
            for rect in targets.values():
                page.add_redact_annot(rect, fill=False)
            page.apply_redactions(images=0, graphics=0)
            if _glyphs(_text_chars(page)) != _glyphs(chars, targets):
                stats["failed"] = True
                break
        except Exception:
            stats["failed"] = True
            break
        stats["pages"] += 1
        stats["removed"] += len(targets)
    stats["changed"] = int(stats["removed"] > 0 and not stats["failed"])
    return stats


def clean_duplicate_punctuation(output_path: str, source_path: str = "") -> dict:
    """文件入口与单语事务共用一套规则，清理失败不覆盖文档。"""
    temporary = None
    try:
        with ExitStack() as stack:
            doc = stack.enter_context(pymupdf.open(output_path))
            source = stack.enter_context(pymupdf.open(source_path)) if source_path else None
            stats = clean_duplicate_punctuation_document(doc, source)
            if not stats["changed"]:
                return stats
            with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(output_path)),
                                             suffix=".pdf", delete=False) as handle:
                temporary = handle.name
            doc.save(temporary, garbage=3, deflate=True)
        os.replace(temporary, output_path)
        temporary = None
        return stats
    finally:
        if temporary and os.path.isfile(temporary):
            os.unlink(temporary)
