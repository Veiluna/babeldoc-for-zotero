"""在已确认的图形边界内恢复标签，并对齐对应的中文行标签。

输入为原文及译文 PDF（或已打开文档），输出为计数及原位修复的译文。
边界须有可识别的折线或热图轴布局佐证；无法确认归属时保持原版面，记录
页码与区域。整区计划通过后才写入，写回异常恢复原对象，文件入口通过临时
文件原子替换，不发起网络请求。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from itertools import pairwise
from typing import Any

import pymupdf
from pymupdf import mupdf

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ALNUM_RE = re.compile(r"[0-9A-Za-z]")
_LABEL_RE = re.compile(r"^[\w.\-/()+]{1,40}$")


def _text(value: str) -> str:
    return " ".join(str(value or "").split())


def _is_short_label(value: str) -> bool:
    text = _text(value)
    if not text or len(text) > 40:
        return False
    if not _ALNUM_RE.search(text):
        return False
    return bool(_LABEL_RE.fullmatch(text)) or len(text.split()) <= 4


def _text_regions(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """仅筛选待报告的短文字带，不能将其作为图的归属证据。"""
    blocks = []
    for block in page.get_text("blocks"):
        text = _text(block[4])
        if _is_short_label(text):
            blocks.append(block)
    blocks.sort(key=lambda block: (block[1], block[0]))
    clusters: list[dict] = []
    for block in blocks:
        target = None
        for cluster in clusters:
            if block[1] <= cluster["y1"] + 10 and block[3] >= cluster["y0"] - 10:
                target = cluster
                break
        if target is None:
            clusters.append({
                "x0": block[0], "y0": block[1], "x1": block[2], "y1": block[3],
                "count": 1,
            })
        else:
            target["x0"] = min(target["x0"], block[0])
            target["x1"] = max(target["x1"], block[2])
            target["y0"] = min(target["y0"], block[1])
            target["y1"] = max(target["y1"], block[3])
            target["count"] += 1
    regions = []
    for cluster in clusters:
        width = cluster["x1"] - cluster["x0"]
        height = cluster["y1"] - cluster["y0"]
        if cluster["count"] >= 8 and width >= page.rect.width * 0.4 and height >= 40:
            regions.append(pymupdf.Rect(
                cluster["x0"] - 2, cluster["y0"] - 2,
                cluster["x1"] + 2, cluster["y1"] + 2,
            ))
    return regions


def _diagnostic(page: pymupdf.Page, region: pymupdf.Rect, reason: str) -> None:
    """只记录定位与原因，不记录论文正文或路径。"""
    logging.getLogger(__name__).warning(json.dumps({
        "event": "figure_text_preserved", "page": page.number + 1,
        "region": [round(value, 2) for value in region],
        "reason": reason, "count": 1,
    }))


def _figure_regions(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """边界只用于筛选；折线或热图单元及外侧轴标签共同确认图归属。"""
    drawings = page.get_drawings()
    candidates = [pymupdf.Rect(item["bbox"]) for item in page.get_image_info()]
    candidates.extend(page.cluster_drawings(drawings=drawings))
    regions = []
    unconfirmed = []
    for candidate in candidates:
        region = pymupdf.Rect(candidate) & page.rect
        if (not all(math.isfinite(value) for value in region)
                or region.width < 40 or region.height < 40):
            continue
        # 整页底图不能证明其中任意正文属于图内标签。
        if region.get_area() >= page.rect.get_area() * 0.9:
            _diagnostic(page, region, "page_background_boundary")
            continue
        if not _confirmed_plot(page, region, drawings):
            unconfirmed.append(region)
            continue
        if any(region in other for other in regions):
            continue
        regions = [other for other in regions if other not in region]
        regions.append(region)
    # 互相交叠但互不包含的图框无法唯一归属，整块保留。
    ambiguous = [region for region in regions if any(
        other != region and (region & other).get_area() > 0
        for other in regions
    )]
    for region in ambiguous:
        _diagnostic(page, region, "overlapping_graphic_boundaries")
    regions = [region for region in regions if region not in ambiguous]
    for region in unconfirmed:
        if not any(region in confirmed for confirmed in regions):
            _diagnostic(page, region, "unconfirmed_graphic_ownership")
    for region in _text_regions(page):
        text_bounds = pymupdf.Rect(region.x0 + 2, region.y0 + 2, region.x1 - 2, region.y1 - 2)
        if not any(text_bounds in confirmed for confirmed in regions):
            _diagnostic(page, region, "unconfirmed_text_band")
    return regions


def _confirmed_plot(page: pymupdf.Page, region: pymupdf.Rect, drawings: list[dict]) -> bool:
    """保守支持数据折线和热图；装饰框、网格及单独位图不证明标签归属。"""
    cells = []
    colors = set()
    has_curve = False
    for drawing in drawings:
        if pymupdf.Rect(drawing["rect"]) not in region:
            continue
        segments = [item for item in drawing["items"] if item[0] == "l"]
        # 一条跨越绘图区的折线仍可能是装饰，还需独立的轴刻度。
        if (len(segments) >= 2
                and all(first[2] == second[1] for first, second in pairwise(segments))
                and drawing["rect"].width >= region.width / 2
                and any(abs(item[1].x - item[2].x) > 1
                        and abs(item[1].y - item[2].y) > 1 for item in segments)):
            has_curve = True
        if drawing.get("fill") is not None:
            for item in drawing["items"]:
                if item[0] == "re" and pymupdf.Rect(item[1]).get_area() < region.get_area() / 4:
                    cells.append(pymupdf.Rect(item[1]))
                    colors.add(tuple(drawing["fill"]))
    if has_curve:
        # 位图等比适配时，实际像素框比预留的轴框小。仅在识别刻度时
        # 接受紧挨左/下边界的数字，恢复文字仍然严格限制在图内。
        margin = min(6.0, min(region.width, region.height) * .06)
        tick_area = region + (-margin, 0, 0, margin)
        ticks = [line for line in _source_lines(page, tick_area)
                 if abs(line["angle"]) < 1 and re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?", line["text"])]
        for index, first in enumerate(ticks):
            for second in ticks[index + 1:]:
                if first["text"] == second["text"]:
                    continue
                a, b = first["origin"], second["origin"]
                if (abs(a.y - b.y) <= 2 and region.y1 - min(a.y, b.y) <= region.height * 0.2
                        and abs(a.x - b.x) >= region.width * 0.3):
                    return True
                if (abs(a.x - b.x) <= 2 and max(a.x, b.x) - region.x0 <= region.width * 0.2
                        and abs(a.y - b.y) >= region.height * 0.3):
                    return True
    # 热图必须有二维彩色单元和位于单元矩阵外的多个斜向轴标签。
    # 表格网格、统一底色及框内正文均不足以确认，保持原样并报告。
    if len(cells) < 16 or len(colors) < 4:
        return False
    matrix = pymupdf.Rect(cells[0])
    for cell in cells[1:]:
        matrix |= cell
    if len({round(cell.x0, 1) for cell in cells}) < 4 or len({round(cell.y0, 1) for cell in cells}) < 4:
        return False
    axes = [line for line in _source_lines(page, region)
            if 5 < abs(line["angle"]) < 85 and _LABEL_RE.fullmatch(line["text"])
            and (line["rect"] & matrix).get_area() == 0]
    return len(axes) >= 4


def _shift(rect: pymupdf.Rect, dx: float, dy: float) -> pymupdf.Rect:
    return pymupdf.Rect(rect.x0 + dx, rect.y0 + dy, rect.x1 + dx, rect.y1 + dy)


def _overlaps(first: pymupdf.Rect, second: pymupdf.Rect,
              tolerance: float = 0.5) -> bool:
    """True when two rectangles intersect, with a small optional tolerance."""
    return (
        first.x0 < second.x1 + tolerance
        and first.x1 > second.x0 - tolerance
        and first.y0 < second.y1 + tolerance
        and first.y1 > second.y0 - tolerance
    )


_ASCII_RUN_RE = re.compile(r"[ -~]+")


def _mixed_runs(text: str) -> list[tuple[str, str]]:
    """Split text into printable-ASCII and CJK runs with their fonts.

    The built-in china-s font renders ASCII glyphs at full CJK width, which
    turns mixed labels such as "WordPress扫描" into visibly spaced-out text.
    ASCII runs are therefore drawn with helv, CJK runs with china-s.
    """
    runs = []
    for match in re.finditer(r"[ -~]+|[^ -~]+", text):
        run = match.group(0)
        fontname = "helv" if _ASCII_RUN_RE.fullmatch(run) else "china-s"
        runs.append((run, fontname))
    return runs


def _mixed_width(text: str, size: float) -> float:
    return sum(
        pymupdf.get_text_length(run, fontname=fontname, fontsize=size)
        for run, fontname in _mixed_runs(text)
    )


def _insert_mixed_text(page: pymupdf.Page, point: pymupdf.Point,
                       text: str, size: float) -> list[tuple[str, pymupdf.Point]]:
    x = float(point.x)
    runs = []
    for run, fontname in _mixed_runs(text):
        origin = pymupdf.Point(x, point.y)
        written = page.insert_text(
            origin, run, fontname=fontname, fontsize=size,
            color=(0, 0, 0),
        )
        if written != 1:
            raise RuntimeError("incomplete figure text run")
        runs.append((run, origin))
        x += pymupdf.get_text_length(run, fontname=fontname, fontsize=size)
    return runs


def _source_lines(page: pymupdf.Page, region: pymupdf.Rect) -> list[dict]:
    lines = []
    # clip 会把越框正文截成短标签；先取完整行，再要求整行位于图内。
    data = page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
    for block in data.get("blocks", []):
        for line in block.get("lines", []):
            if pymupdf.Rect(line["bbox"]) not in region:
                continue
            text = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
            if not text or not _ALNUM_RE.search(text) or len(text) > 60:
                continue
            direction = line.get("dir") or (1.0, 0.0)
            angle = math.degrees(math.atan2(-float(direction[1]), float(direction[0])))
            span = line.get("spans", [{}])[0]
            lines.append({
                "text": _text(text),
                "rect": pymupdf.Rect(line["bbox"]),
                "size": float(span.get("size") or 8.0),
                "font": pymupdf.Base14_fontdict.get(span.get("font", "").lower(), "helv"),
                "angle": angle,
                "origin": pymupdf.Point(span["origin"]),
                "simple": all(
                    abs(float(item.get("size") or 8.0) - float(span.get("size") or 8.0)) < 0.01
                    and not any(name in item.get("font", "").lower()
                                for name in ("math", "symbol", "dingbats"))
                    for item in line.get("spans", [])
                ),
            })
    return lines


def _output_lines(page: pymupdf.Page) -> list[dict]:
    """提取完整行及逐字形边界；行号只用于当前修复计划内的目标确认。"""
    lines = []
    data = page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
    for block in data.get("blocks", []):
        for line in block.get("lines", []):
            chars = [char for span in line["spans"] for char in span["chars"]]
            lines.append({
                "text": _text("".join(char["c"] for char in chars)),
                "rect": pymupdf.Rect(line["bbox"]), "chars": chars,
                "spans": line["spans"], "dir": line.get("dir", (1, 0)),
            })
    return lines


def _local_label_match(line: dict, existing: dict, offset_x: float) -> bool:
    """同名标签仍按各自的预期基线位置及方向独立判重。"""
    if line["text"] != existing["text"] or not existing["spans"]:
        return False
    origin = existing["spans"][0]["origin"]
    angle = math.degrees(math.atan2(-existing["dir"][1], existing["dir"][0]))
    return (abs(origin[0] - line["origin"].x - offset_x) <= 2
            and abs(origin[1] - line["origin"].y) <= 2
            and abs((angle - line["angle"] + 180) % 360 - 180) <= 1)


def _snapshot_objects(document: pymupdf.Document) -> list[tuple[str, bytes | None]]:
    """保存原对象及原始流，异常时恢复同一文档，避免替换页面破坏链接。"""
    return [(document.xref_object(xref), document.xref_stream_raw(xref))
            for xref in range(1, document.xref_length())]


def _rollback_objects(page: pymupdf.Page, snapshot: list[tuple[str, bytes | None]]) -> None:
    """还原已存在对象；新增而不再引用的对象由文件入口保存时回收。"""
    document = page.parent
    for xref, (definition, stream) in enumerate(snapshot, 1):
        if (document.xref_object(xref) == definition
                and document.xref_stream_raw(xref) == stream):
            continue
        document.update_object(xref, definition, page=page if xref == page.xref else None)
        if stream is not None:
            # 原始流已编码，先原样写入，再恢复原 Filter / DecodeParms。
            document.update_stream(xref, stream, compress=False)
            document.update_object(xref, definition)


class _LabelDevice(mupdf.FzDevice2):
    """在原生绘图设备上回放裁剪与图形状态，只着墨指定位置的 PDF 字形。"""

    def __init__(self, draw, chars, cookie) -> None:
        super().__init__()
        target = self.draw = draw.m_internal
        self.cookie = cookie
        self.chars = {}
        for index, (unicode, origin) in enumerate(chars):
            self.chars.setdefault(unicode, []).append((index, origin))
        self.paints = [{} for _ in chars]
        for operation in ("clip_path", "clip_stroke_path", "clip_text", "clip_stroke_text",
                          "clip_image_mask", "pop_clip", "begin_group", "end_group",
                          "render_flags", "set_default_colorspaces"):
            # 代理相同签名的 MuPDF 图形状态指令；绘图设备自身维护嵌套裁剪栈。
            forward = getattr(mupdf, "ll_fz_" + operation)
            setattr(self, operation, lambda ctx, *args, call=forward: call(target, *args)
                    if not cookie.abort() else None)
            getattr(self, "use_virtual_" + operation)()
        self.use_virtual_fill_text()
        self.use_virtual_stroke_text()
        self.use_virtual_begin_mask()
        self.use_virtual_begin_tile()

    def begin_mask(self, ctx, *args):
        # 软蒙版与平铺还需要回放其他绘制内容，当前不能逐标签证明。
        self.cookie.set_abort()

    def begin_tile(self, ctx, *args):
        self.cookie.set_abort()
        return 0

    def _selected(self, text, ctm, operation):
        """同一次文字绘制可含多行；复制实际字形 ID、字体及矩阵，不重新排字。"""
        selected = mupdf.FzText()
        matched = False
        span = text.head
        while span:
            items = mupdf.FzTextSpan(span)
            for i in range(span.len):
                item = items.items(i)
                if item.ucs not in self.chars:
                    continue
                point = mupdf.ll_fz_transform_point_xy(item.x, item.y, ctm)
                indices = [index for index, origin in self.chars[item.ucs]
                           if math.dist((point.x, point.y), origin) < 0.02]
                if not indices:
                    continue
                paints = self.paints[indices[0]]
                glyph = int(text.this), int(span.this), i
                # 同一原生字形容许各一次填充、描边；重绘或位置归属不唯一则放弃。
                if len(indices) != 1 or operation in paints or (paints and glyph not in paints.values()):
                    self.cookie.set_abort()
                    return None
                paints[operation] = glyph
                matrix = mupdf.FzMatrix(span.trm)
                matrix.e, matrix.f = item.x, item.y
                selected.fz_show_glyph_aux(items.font(), matrix, item.adv, item.gid,
                                           item.ucs, item.cid, span.wmode, span.bidi_level,
                                           span.markup_dir, span.language)
                matched = True
            span = span.next
        return selected if matched else None

    def fill_text(self, ctx, text, ctm, colorspace, color, alpha, params):
        selected = self._selected(text, ctm, "fill")
        if selected and not self.cookie.abort():
            n = mupdf.ll_fz_colorspace_n(colorspace)
            if n > 4:
                self.cookie.set_abort()
                return
            values = [mupdf.floats_getitem(color, i) for i in range(n)]
            mupdf.ll_fz_fill_text(self.draw, selected.m_internal, ctm, colorspace, values, alpha, params)

    def stroke_text(self, ctx, text, stroke, ctm, colorspace, color, alpha, params):
        selected = self._selected(text, ctm, "stroke")
        if selected and not self.cookie.abort():
            mupdf.ll_fz_stroke_text(self.draw, selected.m_internal, stroke, ctm, colorspace,
                                    color, alpha, params)


def _label_pixels(display, chars, clip, offset_x):
    """同一源坐标采样格，使用与 Page.get_pixmap 相同的矩阵施加顺序。"""
    matrix = pymupdf.Matrix(8, 8).pretranslate(-offset_x, 0)
    box = (clip * matrix).irect
    pix = pymupdf.Pixmap(pymupdf.csGRAY, box, True)
    pix.clear_with()
    draw = mupdf.fz_new_draw_device(pymupdf.JM_matrix_from_py(matrix), pix.this)
    cookie = mupdf.FzCookie()
    device = _LabelDevice(draw, chars, cookie)
    try:
        mupdf.fz_run_display_list(display.this, device, mupdf.FzMatrix(),
                                  pymupdf.JM_rect_from_py(clip), cookie)
    finally:
        mupdf.fz_close_device(device)
        mupdf.fz_close_device(draw)
    if cookie.errors() or cookie.incomplete() or cookie.abort() or not chars or not all(device.paints):
        raise ValueError("figure glyph paints could not be isolated")
    return {(pix.x + i % pix.width, pix.y + i // pix.width)
            for i, alpha in enumerate(pix.samples[1::2]) if alpha > 127}


def _new_label_collision(source: pymupdf.Page, output: pymupdf.Page, insertions: list[dict],
                         drawn: list[pymupdf.Rect], output_chars: list, offset_x: float) -> bool:
    """缓存相交候选；只有成品着墨交集非空时才渲染对应源标签。"""
    displays = {}
    pixels = {}
    source_lines = None

    def ink(index: int, original: bool) -> set[tuple[int, int]]:
        nonlocal source_lines
        key = index, original
        if key not in pixels:
            if original not in displays:
                page = source if original else output
                displays[original] = page.get_displaylist(annots=False)
            if original:
                if source_lines is None:
                    source_lines = _output_lines(source)
                line = insertions[index]
                matches = [item for item in source_lines if item["text"] == line["text"]
                           and item["spans"] and math.dist(item["spans"][0]["origin"], line["origin"]) < 0.02]
                if len(matches) != 1:
                    raise ValueError("ambiguous source figure label")
                chars = [(ord(ch["c"]), ch["origin"]) for ch in matches[0]["chars"] if not ch.get("synthetic")]
                clip = _shift(drawn[index], -offset_x, 0)
            else:
                chars = output_chars[index]
                clip = drawn[index]
            pixels[key] = _label_pixels(displays[original], chars, clip, 0 if original else offset_x)
        return pixels[key]

    for i, rect in enumerate(drawn):
        for j in range(i):
            if not rect.intersects(drawn[j]):
                continue
            overlap = ink(i, False) & ink(j, False)
            if overlap and not (overlap <= ink(i, True) and overlap <= ink(j, True)):
                return True
    return False


def _written_label_problem(page: pymupdf.Page, first_seqno: int,
                           expected: list[tuple[str, pymupdf.Point, float, int | None]],
                           protected: list[pymupdf.Rect], region: pymupdf.Rect,
                           source: pymupdf.Page, insertions: list[dict], offset_x: float) -> str:
    """用已排好的 PDF 字形和绘制边界验整区；空串代表可发布本次改动。"""
    boxes = page.get_bboxlog()
    spans = [span for span in page.get_texttrace() if span["seqno"] >= first_seqno]
    if len(spans) != len(expected) or len(boxes) - first_seqno != len(expected):
        return "region_write_failed_rolled_back"
    # 同时保护旧文字的实际着墨边缘（如斜体外伸）和原先抽取的文字范围。
    protected = protected + [pymupdf.Rect(rect) for kind, rect in boxes[:first_seqno]
                             if kind in ("fill-text", "stroke-text")]
    row_bounds = []
    label_ink_bounds = []
    label_chars = []
    for span, (text, origin, angle, row_id) in zip(spans, expected):
        draw_type, drawn = boxes[span["seqno"]]
        actual = "".join(chr(char[0]) for char in span["chars"])
        direction = math.degrees(math.atan2(-span["dir"][1], span["dir"][0]))
        if (draw_type != "fill-text" or actual != text
                or math.dist(span["chars"][0][2], origin) > 0.02
                or abs((direction - angle + 180) % 360 - 180) > 0.01):
            return "region_write_failed_rolled_back"
        bounds = pymupdf.Rect(drawn) | pymupdf.Rect(span["bbox"])
        is_row = row_id is not None
        if bounds.is_empty or bounds not in region:
            return "row_target_outside_figure" if is_row else "label_target_outside_figure"
        if any(bounds.intersects(rect) for rect in protected):
            return "row_target_occupied" if is_row else "label_target_occupied"
        if any(other_id != row_id and bounds.intersects(rect) for other_id, rect in row_bounds):
            return "overlapping_row_targets" if is_row else "label_target_occupied"
        if is_row:
            row_bounds.append((row_id, bounds))
        else:
            label_ink_bounds.append(pymupdf.Rect(drawn))
            label_chars.append([(c[0], c[2]) for c in span["chars"]])
    if _new_label_collision(source, page, insertions, label_ink_bounds, label_chars, offset_x):
        return "label_target_occupied"
    return ""


def _restore_region(source_page: pymupdf.Page, output_page: pymupdf.Page,
                    region: pymupdf.Rect, offset_x: float) -> dict:
    stats = {"restored_labels": 0, "aligned_labels": 0, "removed_fragments": 0}
    output_region = _shift(region, offset_x, 0)
    source_lines = _source_lines(source_page, region)
    if not source_lines:
        return stats
    output_lines = _output_lines(output_page)
    rows = []
    translated_sources = set()
    # 在任何写入之前完成整区对应判断。无法证明唯一对应时整区保留。
    for index, line in enumerate(output_lines):
        text, rect, spans = line["text"], line["rect"], line["spans"]
        if not _CJK_RE.search(text) or rect not in output_region:
            continue
        if (len(text) > 60 or not spans or line["dir"] != (1.0, 0.0)
                or any(0xE000 <= ord(char) <= 0xF8FF or ord(char) > 0xFFFF for char in text)
                or any("math" in span.get("font", "").lower() for span in spans)):
            _diagnostic(source_page, region, "unsupported_row_glyphs")
            return stats
        matches = [source_index for source_index, source in enumerate(source_lines)
                   if source["angle"] == 0 and source["text"].isascii() and source["simple"]
                   and _is_short_label(source["text"])
                   and abs(source["origin"].y - spans[0]["origin"][1]) <= 4
                   and rect.x0 < source["rect"].x1 + offset_x + 20
                   and rect.x1 > source["rect"].x0 + offset_x - 50]
        if len(matches) != 1 or matches[0] in translated_sources:
            _diagnostic(source_page, region, "ambiguous_row_correspondence")
            return stats
        source_index = matches[0]
        translated_sources.add(source_index)
        right = source_lines[source_index]["rect"].x1 + offset_x
        realign = abs(rect.x1 - right) > 2
        size = float(spans[0]["size"])
        try:
            width = _mixed_width(text, size)
        except (RuntimeError, ValueError, TypeError):
            _diagnostic(source_page, region, "row_measurement_failed")
            return stats
        if not all(math.isfinite(value) for value in (width, size, right)):
            _diagnostic(source_page, region, "row_measurement_failed")
            return stats
        target = pymupdf.Rect(right - width, rect.y0, right, rect.y1)
        if target not in output_region:
            _diagnostic(source_page, region, "row_target_outside_figure")
            return stats
        rows.append({"index": index, "source": source_index, "rect": rect, "target": target,
                     "point": pymupdf.Point(right - width, spans[0]["origin"][1]),
                     "text": text, "size": size, "realign": realign, "force": False})

    # 只有与被翻译源标签在文字、原位及方向上对应的旧英文才是可删目标。
    # 未知英语片段、数字和旋转标签不靠相交关系推断为残留。
    fragments = set()
    for row in rows:
        for index, line in enumerate(output_lines):
            if (_local_label_match(source_lines[row["source"]], line, offset_x)
                    and _overlaps(line["rect"], row["target"], 0)):
                fragments.add(index)
                row["force"] = True
    changed_rows = [row for row in rows if row["realign"] or row["force"]]
    if any((row["target"] & other["target"]).get_area() > 0
           for index, row in enumerate(changed_rows) for other in changed_rows[index + 1:]):
        _diagnostic(source_page, region, "overlapping_row_targets")
        return stats
    target_ids = {row["index"] for row in changed_rows} | fragments
    redactions = [row["rect"] for row in changed_rows] + [output_lines[index]["rect"] for index in fragments]
    # MuPDF 按字符相交擦除，不按完整行。逐字形检查包括框外长正文。
    for index, line in enumerate(output_lines):
        if index in target_ids:
            continue
        if any((pymupdf.Rect(char["bbox"]) & rect).get_area() > 0
               for char in line["chars"] for rect in redactions):
            _diagnostic(source_page, region, "redaction_intersects_non_target")
            return stats
        if any((line["rect"] & row["target"]).get_area() > 0 for row in changed_rows):
            _diagnostic(source_page, region, "row_target_occupied")
            return stats
    # apply_redactions 还会移除相交链接及其他已有 redaction，不能顺带消费。
    if redactions and (any(annot.type[0] == pymupdf.PDF_ANNOT_REDACT for annot in output_page.annots())
                       or any((pymupdf.Rect(link["from"]) & rect).get_area() > 0
                              for link in output_page.get_links() for rect in redactions)):
        _diagnostic(source_page, region, "redaction_intersects_annotation")
        return stats
    insertions = []
    for index, line in enumerate(source_lines):
        if index in translated_sources:
            continue
        if not line["text"].isascii() or not line["simple"]:
            _diagnostic(source_page, line["rect"], "unsupported_label_glyphs")
            continue
        if not _is_short_label(line["text"]):
            continue
        if any(_local_label_match(line, existing, offset_x) for existing in output_lines):
            continue
        target = _shift(line["rect"], offset_x, 0)
        if (any((existing["rect"] & target).get_area() > 0 for existing in output_lines)
                or any((row["target"] & target).get_area() > 0 for row in changed_rows)):
            _diagnostic(source_page, region, "label_target_occupied")
            return stats
        insertions.append(line)
    if not insertions and not redactions:
        return stats
    # 全区写入按一次事务发布计数；失败恢复所有原对象（含流、资源和注释）。
    # 不启用 journal，以免改变调用者后续 helper 的写入约束。
    try:
        snapshot = _snapshot_objects(output_page.parent)
    except (RuntimeError, ValueError, TypeError):
        _diagnostic(source_page, region, "region_snapshot_failed")
        return stats
    failure_reason = "region_write_failed_rolled_back"
    try:
        for rect in redactions:
            output_page.add_redact_annot(rect, fill=False)
        if redactions and not output_page.apply_redactions(images=0, graphics=0):
            raise RuntimeError("figure text redaction was not applied")
        first_seqno = len(output_page.get_bboxlog())
        expected = []
        for row in changed_rows:
            runs = _insert_mixed_text(output_page, row["point"], row["text"], row["size"])
            expected.extend((run, origin, 0, row["index"]) for run, origin in runs)
        for line in insertions:
            point = pymupdf.Point(line["origin"].x + offset_x, line["origin"].y)
            angle = float(line["angle"])
            morph = (point, pymupdf.Matrix(angle)) if angle else None
            written = output_page.insert_text(point, line["text"], fontname=line["font"],
                                              fontsize=line["size"], color=(0, 0, 0), morph=morph)
            if written != 1:
                raise RuntimeError("incomplete figure label")
            expected.append((line["text"], point, angle, None))
        protected = [line["rect"] for index, line in enumerate(output_lines) if index not in target_ids]
        problem = _written_label_problem(output_page, first_seqno, expected, protected, output_region,
                                         source_page, insertions, offset_x)
        if problem:
            failure_reason = problem
            raise ValueError("figure label verification failed")
    except (RuntimeError, ValueError, TypeError):
        try:
            _rollback_objects(output_page, snapshot)
        except (RuntimeError, ValueError, TypeError):
            _diagnostic(source_page, region, "region_rollback_failed")
            raise
        _diagnostic(source_page, region, failure_reason)
        return stats
    stats["restored_labels"] = len(insertions)
    stats["aligned_labels"] = sum(row["realign"] for row in changed_rows)
    stats["removed_fragments"] = len(fragments)
    return stats


def restore_figure_text_document(source: Any, output: Any) -> dict:
    """Restore figure labels on already-open documents without saving them."""
    stats = {
        "pages": 0, "regions": 0, "restored_labels": 0,
        "aligned_labels": 0, "removed_fragments": 0,
    }
    for index in range(min(len(source), len(output))):
        source_page = source[index]
        output_page = output[index]
        # The bilingual output keeps the source page on the left; use its
        # width as the translation-side origin.
        dual = output_page.rect.width >= source_page.rect.width * 1.5
        offset_x = source_page.rect.width if dual else 0.0
        regions = _figure_regions(source_page)
        stats["regions"] += len(regions)
        page_stats = None
        for region in regions:
            current = _restore_region(source_page, output_page, region, offset_x)
            if page_stats is None:
                page_stats = current
            else:
                for key, value in current.items():
                    page_stats[key] += value
        if page_stats:
            for key, value in page_stats.items():
                stats[key] += value
            stats["pages"] += 1
    stats["changed"] = int(stats["restored_labels"] or stats["aligned_labels"] or
                            stats["removed_fragments"])
    return stats


def restore_figure_text(source_path: str, output_path: str) -> dict:
    """Rewrite the translated PDF, restoring figure labels in place."""
    temporary = output_path + ".figuretmp"
    try:
        with pymupdf.open(source_path) as source, pymupdf.open(output_path) as output:
            stats = restore_figure_text_document(source, output)
            output.save(temporary, garbage=3, deflate=True)
        os.replace(temporary, output_path)
        return stats
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
