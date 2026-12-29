"""仅在过滤后的图表临时副本上，给超密集的散点描边生成透明图层。

坐标轴、图例、标注和文字仍由原 PDF 绘制。只处理 MuPDF 整理后独立、
不透明、状态完整的 RGB 描边组。未识别的操作和用户要求的全矢量模式原样通过。
"""
from __future__ import annotations

import logging
import math
import os
import re

import pymupdf as fitz


_MIN_STROKES = 20_000
_SCALE = 4
_MAX_PIXELS = 9_000_000
_NUM = rb"-?(?:\d+(?:\.\d*)?|\.\d+)"
# 只接收显式矩阵、RGB 描边色、线帽、线连接、线宽和实线样式。
_START = re.compile(
    rb"(?<!\S)q (?P<transform>(?:" + _NUM + rb" ){6}cm )"
    rb"(?:" + _NUM + rb" ){3}RG(?P<state>/[A-Za-z0-9_]+) gs "
    rb"[012] J [012] j " + _NUM + rb" w\[\]0 d "
)
_DRAW_OPS = frozenset((b"m", b"l", b"c", b"h", b"S", b"re", b"RG"))
_DELETE_NUMBERS = b"0123456789.-"
_STROKE = re.compile(
    rb"(?<!\S)q (?P<style>(?:(?:" + _NUM + rb" ){3}RG )?[012] J [012] j "
    + _NUM + rb" w\[\]0 d )(?P<draw>(?:(?:" + _NUM + rb" ){2}m (?:(?:"
    + _NUM + rb" ){2}l )+(?:h )?|(?:" + _NUM + rb" ){4}re )S) Q(?!\S)"
)


def _fold_strokes(raw):
    """相邻图元使用完全相同的显式设置时共用 q/Q，每次 S 仍独立描边。

    不合并路径，避免改变交点、线帽或半透明图层叠加效果。只接受排版器
    整理过的普通操作符。图片、字符串、注释和不同设置均不能跨越。
    """
    if raw.count(b" S Q") < 3000 or b"BI" in raw or b"%" in raw:
        return raw
    delimiters = iter(re.finditer(rb"\\.|\(|\)", raw, re.S))
    token = next(delimiters, None)
    depth = end = cursor = 0
    style = None
    parts = []
    for match in _STROKE.finditer(raw):
        while token and token.start() < match.start():
            if token[0] == b"(":
                depth += 1
            elif token[0] == b")":
                depth -= 1
                if depth < 0:
                    return raw
            token = next(delimiters, None)
        if depth:
            continue
        if (match.start() == end + 1 and style == match["style"]
                and raw[end:end+1] == b" "):
            parts.append(raw[cursor:end-2])
            parts.append(b" ")
            cursor = match.start("draw")
        style, end = match["style"], match.end()
    if not parts:
        return raw
    parts.append(raw[cursor:])
    return b"".join(parts)


def _opaque(doc, xref, name):
    kind, value = doc.xref_get_key(xref, "Resources/ExtGState" + name.decode("ascii"))
    # 有混合模式、软蒙版或其它图形状态时不能分离。
    if kind != "dict":
        return False
    return value in ("<</CA 1/ca 1>>", "<</ca 1/CA 1>>")


def _layers(doc, xref, raw):
    """完整保留文字指令；只截取图元指令，绝不在任意文本中搜索并改写坐标。"""
    if raw.count(b" S ") < _MIN_STROKES:
        return
    for start in _START.finditer(raw):
        end = raw.find(b" Q", start.end())
        if end < 0 or end - start.end() < _MIN_STROKES * 8:
            continue
        stop = raw.rfind(b" S ", start.end(), end)
        if stop < 0 or not _opaque(doc, xref, start["state"]):
            continue
        tail = raw[stop+2:end]
        if tail and (not re.match(rb" (?:" + _NUM + rb" ){3}rg BT\b", tail)
                     or not tail.endswith(b"ET") or b" Tr" in tail):
            continue
        ink = raw[start.end():stop+2]
        if ink.count(b" S") < _MIN_STROKES:
            continue
        # 字符串、其它资源、剪裁、填充和嵌套图形状态均不允许出现在数据点内。
        if set(ink.translate(None, _DELETE_NUMBERS).split()) - _DRAW_OPS:
            continue
        matrix = [float(x) for x in start["transform"].split()[:-1]]
        if matrix[1:3] != [0, 0] or abs(matrix[0]) != 1 or abs(matrix[3]) != 1:
            continue
        prelude = start[0][2:]
        commands = prelude.replace(start["state"] + b" gs", b" ") + ink
        yield start.start(), stop + 2, start[0], commands


def _raster(commands, bounds):
    """Form 局部坐标下绘制四倍透明层，裁掉透明边缘，分离颜色与软蒙版。"""
    import numpy as np

    x0, y0, x1, y1 = bounds
    with fitz.open() as scratch:
        page = scratch.new_page(width=x1 - x0, height=y1 - y0)
        stream = scratch.get_new_xref()
        scratch.update_object(stream, "<<>>")
        scratch.update_stream(stream, f"q 1 0 0 1 {-x0} {-y0} cm ".encode() + commands + b" Q",
                              compress=False)
        page.set_contents(stream)
        pix = page.get_pixmap(matrix=fitz.Matrix(_SCALE, _SCALE), alpha=True)
        rgba = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width, 4)
        opacity = rgba[:, :, 3]
        rows = np.flatnonzero(opacity.any(axis=1))
        cols = np.flatnonzero(opacity.any(axis=0))
        if not len(rows) or not len(cols):
            raise ValueError("empty_layer")
        left, top = max(0, int(cols[0])-2), max(0, int(rows[0])-2)
        right, bottom = min(pix.width, int(cols[-1])+3), min(pix.height, int(rows[-1])+3)
        crop = rgba[top:bottom, left:right]
        alpha = crop[:, :, 3]
        rgb = crop[:, :, :3].copy()
        # MuPDF 的透明像素已预乘透明度。PDF SMask 要求独立颜色，避免边缘发黑。
        for first in range(0, len(alpha), 256):
            part = alpha[first:first+256]
            color = rgb[first:first+256]
            y, x = np.nonzero((part > 0) & (part < 255))
            a = part[y, x, None].astype(np.uint16)
            color[y, x] = np.minimum(255, (color[y, x].astype(np.uint16) * 255 + a // 2) // a)
        h, w = alpha.shape
        matrix = (w / _SCALE, h / _SCALE, x0 + left / _SCALE, y1 - bottom / _SCALE)
        return matrix, w, h, rgb.tobytes(), alpha.tobytes()


def _image(doc, w, h, rgb, alpha):
    def embed(data, space, extra=""):
        ref = doc.get_new_xref()
        doc.update_object(ref, f"<</Type/XObject/Subtype/Image/Width {w}/Height {h}"
                          f"/BitsPerComponent 8/ColorSpace/Device{space}/Interpolate true {extra}>>")
        doc.update_stream(ref, data)
        return ref

    mask = embed(alpha, "Gray")
    return embed(rgb, "RGB", f"/SMask {mask} 0 R")


def _optimize_form(doc, xref, rect):
    if (doc.xref_get_key(xref, "Resources")[0] != "dict"
            or not all(math.isfinite(x) for x in rect)):
        return 0
    x0, y0, x1, y1 = math.floor(rect[0]), math.floor(rect[1]), math.ceil(rect[2]), math.ceil(rect[3])
    if x1 <= x0 or y1 <= y0 or (x1-x0)*(y1-y0)*(_SCALE**2) > _MAX_PIXELS:
        return 0
    raw = doc.xref_stream(xref)
    if not raw or len(raw) > 32_000_000:
        return 0
    packed = _fold_strokes(raw)
    if packed != raw:
        doc.update_stream(xref, packed)
        return 1
    if (len(raw) < _MIN_STROKES * 8 or b"BI" in raw
            or doc.xref_get_key(xref, "Resources/XObject")[0] != "null"):
        return 0
    pieces, resources = [], []
    last = 0
    for start, end, prelude, commands in _layers(doc, xref, raw):
        position, width, height, rgb, alpha = _raster(commands, (x0, y0, x1, y1))
        ref = _image(doc, width, height, rgb, alpha)
        name = f"ZTFPlot{len(resources)}"
        resources.append(f"/{name} {ref} 0 R")
        w, h, x, y = position
        image = f"q {w:g} 0 0 {h:g} {x:g} {y:g} cm /{name} Do Q ".encode()
        pieces.extend((raw[last:start], image, prelude))
        last = end
    if resources:
        # 所有图层就绪后再更改入口。未被引用的新对象将由保存时的垃圾回收清除。
        updated = b"".join([*pieces, raw[last:]])
        doc.xref_set_key(xref, "Resources/XObject", "<<" + " ".join(resources) + ">>")
        doc.update_stream(xref, updated)
    return len(resources)


def optimize_page(page):
    if os.environ.get("ZTF_PRESERVE_DENSE_VECTORS") == "1":
        return 0
    count = 0
    visited = set()
    try:
        objects = page.get_xobjects()
    except Exception as error:
        logging.getLogger(__name__).warning("dense_plot_vectors_retained %s", type(error).__name__)
        return 0
    for xref, _, _, _ in objects:
        if xref in visited:
            continue
        visited.add(xref)
        doc = page.parent
        try:
            # get_xobjects 的矩形可能应用了 Form.Matrix，仅读取原始 BBox。
            kind, value = doc.xref_get_key(xref, "BBox")
            if kind == "array":
                rect = tuple(float(x) for x in value.strip("[]").split())
                if len(rect) == 4:
                    count += _optimize_form(doc, xref, rect)
        except Exception as error:
            logging.getLogger(__name__).warning("dense_plot_vectors_retained %s", type(error).__name__)
    if count:
        logging.getLogger(__name__).info("dense_plot_layers %d", count)
    return count
