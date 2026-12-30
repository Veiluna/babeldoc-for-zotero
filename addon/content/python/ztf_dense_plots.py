"""仅在过滤后的图表临时副本上，给超密集的散点描边生成透明图层。

坐标轴、图例、标注和文字仍由原 PDF 绘制。只处理 MuPDF 整理后独立、
不透明、状态完整的 RGB 描边组。未识别的操作和用户要求的全矢量模式原样通过。
"""
from __future__ import annotations

import logging
import math
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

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
    x0, y0, x1, y1 = bounds
    with fitz.open() as scratch:
        page = scratch.new_page(width=x1 - x0, height=y1 - y0)
        stream = scratch.get_new_xref()
        scratch.update_object(stream, "<<>>")
        scratch.update_stream(stream, f"q 1 0 0 1 {-x0} {-y0} cm ".encode() + commands + b" Q",
                              compress=False)
        page.set_contents(stream)
        pix = page.get_pixmap(matrix=fitz.Matrix(_SCALE, _SCALE), alpha=True)
        return _transparent_pixels(pix, x0, y1, _SCALE)


def _transparent_pixels(pix, x0, y1, scale):
    import numpy as np

    rgba = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width, 4)
    opacity = rgba[:, :, 3]
    rows = np.flatnonzero(opacity.any(axis=1))
    cols = np.flatnonzero(opacity.any(axis=0))
    if not len(rows) or not len(cols):
        raise ValueError("empty_layer")
    # Snap the outer transparent padding to full local points. A tight
    # fractional image origin makes PDF viewers resample even at integer zoom.
    left = max(0, (int(cols[0])-2)//scale*scale)
    top = max(0, (int(rows[0])-2)//scale*scale)
    right = min(pix.width, ((int(cols[-1])+2)//scale+1)*scale)
    bottom = min(pix.height, ((int(rows[-1])+2)//scale+1)*scale)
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
    matrix = (w / scale, h / scale, x0 + left / scale, y1 - bottom / scale)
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


# Matplotlib commonly draws thousands of copies of one small vector marker.
# Expanding every Form invocation separately in the PDF parser and in both
# reader columns is expensive. Only a complete, isolated sequence is eligible.
_MARK_START = re.compile(rb"(?<!\S)q\s+(?:" + _NUM + rb"\s+){4}re\s+W\s+n\s+/(?P<gs>\w+)\s+gs\s+")
_POINT = re.compile(rb"1\s+0\s+0\s+1\s+" + _NUM + rb"\s+" + _NUM +
                    rb"\s+cm\s+/(?P<name>[A-Za-z]\w*)\s+Do\s*")
_POINT_COUNT = 600


def _marker_form(doc, parent, name):
    kind, value = doc.xref_get_key(parent, "Resources/XObject/" + name)
    if kind != "xref":
        return False
    xref = int(value.split()[0])
    if (doc.xref_get_key(xref, "Subtype")[1] != "/Form" or
            any(doc.xref_get_key(xref, tag)[0] != "null" for tag in ("Group", "OC", "Matrix"))):
        return False
    bounds = doc.xref_get_key(xref, "BBox")[1].strip("[]").split()
    if len(bounds) != 4 or any(abs(float(x)) > 24 for x in bounds):
        return False
    raw = doc.xref_stream(xref)
    return bool(raw and len(raw) < 2400 and not set(raw.translate(None, _DELETE_NUMBERS).split()) -
                {b"J", b"j", b"w", b"m", b"l", b"c", b"h", b"re", b"B", b"f", b"S"})


def _closed_hull_end(raw, offset):
    """A cluster hull can precede the points, in its own saved state."""
    section = raw[offset:offset+8192]
    close = re.search(rb"(?<!\S)Q(?!\S)", section)
    if not close:
        return None
    tokens = section[:close.start()].translate(None, _DELETE_NUMBERS).split()
    if (len(tokens) < 5 or tokens[-2] != b"h" or tokens[-1] not in (b"B", b"f")
            or tokens.count(b"m") != 1 or tokens.count(b"l") < 2
            or set(tokens[:-2]) - {b"rg", b"RG", b"w", b"J", b"j", b"m", b"l"}):
        return None
    return offset+close.end()


def _marker_band(doc, ref, raw):
    start = end = None
    verified = set()
    total = 0
    for m in _MARK_START.finditer(raw):
        if end is None:
            head = raw[:m.start()]
            if any(t in head for t in (b"(", b"%", b"BI", b"BT", b" cm")):
                return None
            initial = re.findall(rb"/(\w+)\s+gs\b", head)
            if len(initial) != len(re.findall(rb"\bgs\b", head)):
                return None
            for name in initial:
                key = "Resources/ExtGState/" + name.decode("ascii")
                kind, state = doc.xref_get_key(ref,key)
                # The image uses non-stroking opacity. A chart background
                # may set CA to zero for an invisible border.
                if (kind != "dict" or re.search(r"/(?!(?:Type|ExtGState|CA|ca)\b)", state)
                        or not re.search(r"/ca\s+1(?=[/> ])", state)):
                    return None
        elif raw[end:m.start()].strip():
            break
        gs = m["gs"].decode("ascii")
        kind, state = doc.xref_get_key(ref, "Resources/ExtGState/"+gs)
        if kind != "dict" or re.search(r"/(?!(?:Type|ExtGState|CA|ca)\b)", state):
            break
        if start is None:
            hull_end = _closed_hull_end(raw,m.end())
            if hull_end is not None:
                # State is restored by the matched Q. Keep the hull in
                # vector form and do not add its area to the raster band.
                end = hull_end
                continue
        inner = re.search(rb"(?<!\S)q\s+", raw[m.end():m.end()+320])
        if inner is None:
            break
        style = raw[m.end():m.end()+inner.start()]
        if set(style.translate(None,_DELETE_NUMBERS).split()) - {b"rg",b"RG",b"J",b"j",b"w"}:
            break
        location = m.end()+inner.end()
        points = 0
        while (draw := _POINT.match(raw, location)):
            name = draw["name"].decode("ascii")
            if name not in verified:
                if not _marker_form(doc, ref, name):
                    return None
                verified.add(name)
            points += 1
            location = draw.end()
        stop = re.match(rb"Q\s+Q(?!\S)", raw[location:location+32])
        if not stop or points < 50:
            break
        start = m.start() if start is None else start
        end = location+stop.end()
        total += points
    if start is not None and total >= _POINT_COUNT:
        return start, end
    return None


def _display_scales(page, candidates, scales):
    """Read the actual transformation of each chart without visiting every dot."""
    native = fitz.mupdf
    document = native.pdf_document_from_fz_document(page.parent.this)

    class Walker(native.PdfProcessor2):
        def __init__(self, matrix, chain=()):
            super().__init__()
            self.matrix, self.stack, self.chain = matrix, [], chain
            for name in ("q", "Q", "cm", "Do_form"):
                getattr(self, "use_virtual_op_" + name)()

        def op_q(self, ctx):
            self.stack.append(self.matrix)

        def op_Q(self, ctx):
            if self.stack:
                self.matrix = self.stack.pop()

        def op_cm(self, ctx, a, b, c, d, e, f):
            self.matrix = fitz.Matrix(a,b,c,d,e,f) * self.matrix

        def op_Do_form(self, ctx, name, raw):
            obj = native.PdfObj(native.ll_pdf_keep_obj(raw))
            ref = native.pdf_to_num(obj)
            if ref in self.chain:
                return
            m = native.pdf_xobject_matrix(obj)
            matrix = fitz.Matrix(m.a,m.b,m.c,m.d,m.e,m.f) * self.matrix
            if ref in candidates:
                size = max(math.hypot(matrix.a,matrix.b), math.hypot(matrix.c,matrix.d))
                scales[ref] = max(scales.get(ref,0), size)
                return
            child = type(self)(matrix, (*self.chain,ref))
            native.pdf_process_contents(child, document, native.pdf_xobject_resources(obj),
                                        obj, native.FzCookie())

    native_page = native.pdf_page_from_fz_page(page.this)
    try:
        native.pdf_process_contents(Walker(page.transformation_matrix), document,
                                    native.pdf_page_resources(native_page),
                                    native.pdf_page_contents(native_page), native.FzCookie())
    finally:
        # Callback classes can outlive their work. Release their native
        # document reference now so Windows can close the input immediately.
        document = None


def _marker_command(doc, probe, ref, commands, bounds, scale, name, *, uniform=False):
    """Render only the selected commands in the original local coordinate system."""
    resources = probe.xref_get_key(ref, "Resources")[1]
    if len(bounds)!=4 or not all(math.isfinite(x) for x in bounds):
        return None
    x0,y0,x1,y1 = [fn(v) for fn,v in zip((math.floor,math.floor,math.ceil,math.ceil),bounds)]
    if not 0 < (x1-x0)*(y1-y0)*scale**2 <= _MAX_PIXELS or x1<=x0 or y1<=y0:
        return None
    page = probe.new_page(width=x1-x0,height=y1-y0)
    probe.xref_set_key(page.xref,"Resources",resources)
    stream=probe.get_new_xref()
    probe.update_object(stream,"<<>>")
    probe.update_stream(stream, f"1 0 0 1 {-x0} {-y0} cm ".encode()+commands)
    page.set_contents(stream)
    pix=page.get_pixmap(matrix=fitz.Matrix(scale,scale),alpha=True)
    (w,h,x,y),width,height,rgb,alpha=_transparent_pixels(pix,x0,y1,scale)
    if uniform:
        # All marks use one source colour. Fill transparent pixels with that
        # same colour to avoid a dark fringe when the mask is downsampled.
        pos=3*alpha.index(max(alpha))
        rgb=rgb[pos:pos+3]*(width*height)
    image=_image(doc,width,height,rgb,alpha)
    doc.xref_set_key(ref,"Resources/XObject/"+name,f"{image} 0 R")
    return f"q {w:g} 0 0 {h:g} {x:g} {y:g} cm /{name} Do Q".encode()


def _compact_marker_chart(doc, probe, ref, raw, band, scale):
    # Keep text, legend, axes, annotations and all other commands in order.
    bounds = [float(x) for x in doc.xref_get_key(ref, "BBox")[1].strip("[]").split()]
    start,end=band
    command=_marker_command(doc,probe,ref,raw[start:end],bounds,scale,"ZTFMarkers")
    if command is None:
        return False
    doc.update_stream(ref,raw[:start]+command+raw[end:])
    return True


_ISOLATED_CALL = re.compile(rb"(?<!\S)q\s*/(\w+)\s+gs\s*/(\w+)\s+Do\s+Q(?!\S)")


def _prune_transparent_marks(doc, ref, raw):
    """Remove repeated zero-opacity vector groups, never hidden text or annotation data."""
    if raw.count(b" Do") < 100 or b"BI" in raw or b"%" in raw or b"#" in raw:
        return 0
    kind, dictionary = doc.xref_get_key(ref, "Resources/XObject")
    if kind != "dict" or not re.fullmatch(r"<<(?:/\w+ \d+ 0 R)+>>",dictionary):
        return 0
    objects = {k:int(v) for k,v in re.findall(r"/(\w+) (\d+) 0 R",dictionary)}
    states, groups = {}, {}

    def transparent(name):
        kind,value = doc.xref_get_key(ref,"Resources/ExtGState/"+name)
        if kind=="xref":
            value=doc.xref_object(int(value.split()[0]),compressed=True)
        return ("/CA 0" in value and "/ca 0" in value and
                re.fullmatch(r"<<(?:/(?:Type/ExtGState|(?:CA|ca) 0|(?:AIS|OP|op) false|"
                             r"OPM [01]|SA (?:true|false)|SMask/None|BM/Normal))+>>",value))

    def graphic(xref):
        if (not xref or doc.xref_get_key(xref, "Subtype")[1]!="/Form"
                or doc.xref_get_key(xref, "Group/S")[1]!="/Transparency"
                or doc.xref_get_key(xref, "Group/K")[1] not in ("null","false")):
            return False
        paint=doc.xref_stream(xref)
        if not paint or len(paint)>512:
            return False
        operators=re.sub(rb"/\w+\s+gs\b",b"",paint).translate(None,_DELETE_NUMBERS).split()
        return (not set(operators)-{b"q",b"Q",b"cm",b"rg",b"RG",b"w",b"M",b"j",b"J",b"[]",b"d",
                                    b"re",b"f",b"m",b"l",b"S"} and
                operators.count(b"f")+operators.count(b"S")==1)

    if doc.xref_get_key(ref, "Group/K")[1]=="true":
        return 0
    # Skip matches inside strings, including nested and escaped parentheses.
    delimiters=iter(re.finditer(rb"\\.|\(|\)",raw,re.S))
    token=next(delimiters,None)
    depth=cursor=count=0
    removed=set()
    result=[]
    for m in _ISOLATED_CALL.finditer(raw):
        while token and token.start()<m.start():
            depth+=(token[0]==b"(")-(token[0]==b")")
            if depth<0:
                return 0
            token=next(delimiters,None)
        if depth:
            continue
        state, name = (key.decode("ascii") for key in m.groups())
        if state not in states:
            states[state]=transparent(state)
        if not states[state]:
            continue
        if name not in groups:
            groups[name]=graphic(objects.get(name))
        if groups[name]:
            result.append(raw[cursor:m.start()])
            cursor=m.end()
            removed.add(name)
            count+=1
    if count<64:
        return 0
    result.append(raw[cursor:])
    updated=b"".join(result)
    removed.difference_update(t.decode("ascii") for t in re.findall(rb"/(\w+)",updated))
    if removed:
        keep="".join(f"/{n} {i} 0 R" for n,i in objects.items() if n not in removed)
        doc.xref_set_key(ref, "Resources/XObject", "<<"+keep+">>")
    doc.update_stream(ref,updated)
    return count


_CLOUD = re.compile(
    rb"(?<!\S)q\s+((?:" + _NUM + rb"\s+){4})re\s+W\s+n\s+/(\w+)\s+cs\s+"
    rb"(?:" + _NUM + rb"\s+){3}scn\s+"
)
_SMALL = rb"-?(?:[0-3](?:\.\d{1,8})?|\.\d{1,8})"
_SPOT = re.compile(
    rb"q\s+1\s+0\s+0\s+1\s+(?:" + _NUM + rb"\s+){2}cm\s+0\s+0\s+m\s+"
    rb"(?:(?:" + _SMALL + rb"\s+){6}c\s+){4,10}h\s+f\*\s+Q\s+"
)


def _is_rgb(doc, ref, name):
    kind,value=doc.xref_get_key(ref,"Resources/ColorSpace/"+name.decode("ascii"))
    if kind=="name":
        return value=="/DeviceRGB"
    if kind=="xref":
        value=doc.xref_object(int(value.split()[0]),compressed=True)
    icc=re.fullmatch(r"\[\s*/ICCBased\s+(\d+)\s+0\s+R\s*\]",value)
    return bool(icc and doc.xref_get_key(int(icc[1]),"N")==("int","3"))


def _spot_bands(doc, ref, raw):
    """Recognise isolated, uniformly coloured runs of small closed Bézier paths."""
    if raw.count(b"f*") < _POINT_COUNT or b"ZTFSpotRun" in raw:
        return ()
    chunks, spans, previous = [], [], 0
    for opening in _CLOUD.finditer(raw):
        pos=opening.end()
        count=0
        while dot:=_SPOT.match(raw,pos):
            pos=dot.end()
            count+=1
        if (count < _POINT_COUNT or not re.match(rb"Q(?!\S)",raw[pos:pos+2])
                or not _is_rgb(doc,ref,opening[2])):
            continue
        x,y,w,h=map(float,opening[1].split())
        if not (w>0 and h>0 and all(map(math.isfinite,(x,y,x+w,y+h)))):
            continue
        spans.append((opening.start(),pos+1,(x,y,x+w,y+h)))
        chunks.extend((raw[previous:opening.start()],b" ZTFSpotRun "))
        previous=pos+1
    if not spans:
        return ()
    # Let MuPDF skip strings and comments and track graphics state *outside*
    # those balanced runs. A local transform, transparency, text or pending
    # clip invalidates the comparison with the Form's own bounding box.
    from ztf_split_margins import _operations
    chunks.append(raw[previous:])
    short=b"".join(chunks)
    if len(short)>1_000_000:
        return ()
    stack=[]
    clean=True
    pending=in_text=False
    found=0
    for _,_,op,args in _operations(short):
        if op=="ZTFSpotRun":
            if args or pending or in_text or not clean:
                return ()
            found+=1
        elif op=="q":
            stack.append(clean)
        elif op=="Q":
            if not stack:
                return ()
            clean=stack.pop()
        elif op in ("cm","gs"):
            clean=False
        elif op in ("BT","ET"):
            in_text=op=="BT"
        elif op in ("m","re","W","W*"):
            pending=True
        elif op in ("n","S","s","f","F","f*","B","B*","b","b*"):
            pending=False
    return spans if found==len(spans) and not stack else ()


def _compact_spots(doc, probe, ref, raw, bands, size):
    bounds=fitz.Rect([float(x)for x in doc.xref_get_key(ref,"BBox")[1].strip("[]").split()])
    if bounds.is_empty or bounds.is_infinite or not all(map(math.isfinite,bounds)):
        return False
    result=[]
    last=0
    for n,(start,end,clip) in enumerate(bands):
        name="ZTFSpots"+str(n)
        if doc.xref_get_key(ref,"Resources/XObject/"+name)[0]!="null":
            continue
        if bounds.intersects(fitz.Rect(clip)):
            # Sub-point scatter marks need finer edge sampling than an
            # ordinary line plot. All axes and labels remain live vectors.
            command=_marker_command(doc,probe,ref,raw[start:end],clip,
                                    max(1,math.ceil(8*size)),name,uniform=True)
            if command is None:
                continue
        else:
            # Both rectangles are in the same, untransformed Form space.
            command=b""
        result.extend((raw[last:start],command))
        last=end
    if not last:
        return False
    result.append(raw[last:])
    doc.update_stream(ref,b"".join(result))
    return True


def _prepare_markers(source, target):
    changed, seen = 0, set()
    candidates, scales, spots = {}, {}, {}
    with fitz.open(source) as doc, fitz.open(source) as probe:
        if doc.needs_pass or doc.is_repaired:
            return 0
        for p in doc:
            refs = {item[0] for item in p.get_xobjects()}
            for ref in refs:
                if not ref or ref in seen:
                    continue
                seen.add(ref)
                if (doc.xref_get_key(ref, "Resources")[0] != "dict" or
                        doc.xref_get_key(ref, "Resources/XObject")[0] != "dict" or
                        doc.xref_get_key(ref, "Resources/XObject/ZTFMarkers")[0] != "null"):
                    continue
                raw = doc.xref_stream(ref)
                if not raw or len(raw)>12_000_000:
                    continue
                if bands:=_spot_bands(doc,ref,raw):
                    candidates[ref]=spots[ref]=bands
                    continue
                if raw.count(b" Do") < 100:
                    continue
                if _prune_transparent_marks(doc,ref,raw):
                    changed+=1
                    continue
                if raw.count(b" Do") < _POINT_COUNT:
                    continue
                band = _marker_band(doc,ref,raw)
                if band:
                    candidates[ref] = band
            if refs.intersection(candidates):
                _display_scales(p, candidates, scales)
        for ref, size in scales.items():
            if ref in spots:
                if _compact_spots(doc,probe,ref,doc.xref_stream(ref),spots[ref],size):
                    changed+=1
                continue
            # At least four samples per displayed PDF point (288 dpi).
            scale = max(1, math.ceil(_SCALE * size - 1e-5))
            if _compact_marker_chart(doc, probe, ref, doc.xref_stream(ref), candidates[ref], scale):
                changed += 1
        if changed:
            doc.save(target, garbage=0, deflate=True)
    return changed


@contextmanager
def prepared_input(argv):
    """Supply a private, same-named working copy only for dense scatter charts."""
    if ("--files" not in argv or "--working-dir" not in argv
            or os.environ.get("ZTF_PRESERVE_DENSE_VECTORS")=="1"):
        yield 0
        return
    at = argv.index("--files")+1
    work = argv.index("--working-dir")+1
    if (max(at,work)>=len(argv) or not Path(argv[work]).is_dir() or
            not Path(argv[at]).is_file() or Path(argv[at]).suffix.lower()!=".pdf"):
        yield 0
        return
    original=argv[at]
    with tempfile.TemporaryDirectory(prefix="chart-",dir=argv[work],ignore_cleanup_errors=True) as scratch:
        target=Path(scratch)/Path(original).name
        try:
            count=_prepare_markers(original,target)
        except Exception as error:
            logging.getLogger(__name__).warning("marker_layers_retained %s", type(error).__name__)
            count=0
        if count:
            argv[at]=str(target)
        try:
            yield count
        finally:
            argv[at]=original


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
