"""Build and render vector backgrounds for figure and table regions.

The module has two deliberately separate parts.  The first part only inspects
BabelDOC IL objects and removes objects that are copied from the source PDF.
The second part is an optional PyMuPDF post-processing step: it makes a
filtered source page, imports it as a Form XObject, and prepends that Form to
the BabelDOC page stream.  Keeping the selection logic independent makes the
ownership and duplicate-rendering rules testable without importing BabelDOC.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import functools
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from ztf_split_types import SPANNING


FIGURE_CLASSES = frozenset(("figure", "table"))


def _bounds(value: Any) -> tuple[float, float, float, float] | None:
    """Return a finite ``(x0, y0, x1, y1)`` tuple from an IL box-like value."""
    box = getattr(value, "box", value)
    if box is None:
        return None
    try:
        result = tuple(float(getattr(box, name)) for name in ("x", "y", "x2", "y2"))
    except (AttributeError, TypeError, ValueError):
        try:
            result = tuple(float(item) for item in box)
        except (TypeError, ValueError):
            return None
    if len(result) != 4 or not all(math.isfinite(item) for item in result):
        return None
    x0, y0, x1, y1 = result
    if x1 < x0 or y1 < y0:
        return None
    return result


def _contains(container: tuple[float, float, float, float],
              item: tuple[float, float, float, float]) -> bool:
    return (container[0] <= item[0] and container[1] <= item[1]
            and item[2] <= container[2] and item[3] <= container[3])


def _overlaps(first: tuple[float, float, float, float],
              second: tuple[float, float, float, float]) -> bool:
    """Use closed rectangles so a curve touching a figure edge is selected."""
    return not (first[2] < second[0] or second[2] < first[0]
                or first[3] < second[1] or second[3] < first[1])


def _figure_boxes(page: Any, convert_box: Callable[[Any], Any] | None = None
                  ) -> tuple[tuple[float, float, float, float], ...]:
    convert = convert_box or (lambda value: value)
    result = []
    for layout in getattr(page, "page_layout", ()) or ():
        if getattr(layout, "class_name", None) not in FIGURE_CLASSES:
            continue
        bounds = _bounds(convert(getattr(layout, "box", layout)))
        if bounds is not None:
            result.append(bounds)
    return tuple(result)


def figure_boxes(page: Any, convert_box: Callable[[Any], Any] | None = None
                 ) -> tuple[tuple[float, float, float, float], ...]:
    """Return BabelDOC ``figure``/``table`` layout boxes in page coordinates."""
    return _figure_boxes(page, convert_box)


def _chart_clips(page, figures, convert):
    """Return only verified Form clips, in the same coordinates as the figures."""
    clips, containers, instances = {}, {}, {}
    for obj in getattr(page, "pdf_xobject", ()) or ():
        box = _bounds(convert(getattr(obj,"box",obj)))
        key = getattr(obj, "xobj_id", None)
        if not box or key in (None, 0, -1):
            continue
        x0, y0, x1, y1 = box
        area = (x1-x0)*(y1-y0)
        if area <= 0:
            continue
        ref = getattr(obj,"xref_id",None)
        if ref:
            instances.setdefault(ref,[]).append(key)
        coverage = max(max(0, min(x1, r)-max(x0, l)) * max(0, min(y1, t)-max(y0, b))
                       for l, b, r, t in figures) / area
        if coverage >= .80:
            containers[key] = (x0-.25, y0-.25, x1+.25, y1+.25)
        if coverage >= .90:
            clips[key] = containers[key]
    # A cropped multi-panel chart can contain a taller nested Form. Its
    # characters are clipped by the outer panel even when their own BBox
    # includes a title belonging to a different drawing. Require one call.
    calls = {}
    for form in getattr(page,"pdf_form",()) or ():
        subtype = getattr(form,"pdf_form_subtype",None)
        ref = getattr(getattr(subtype,"pdf_xobj_form",None),"xref_id",None)
        if ref in instances:
            calls.setdefault(ref,[]).append(form.xobj_id)
    for ref, parents in calls.items():
        if len(parents)!=1 or len(instances[ref])!=1 or parents[0] not in containers:
            continue
        child = instances[ref][0]
        parent = containers[parents[0]]
        own = clips.get(child)
        if own:
            clips[child] = (max(own[0],parent[0]),max(own[1],parent[1]),
                            min(own[2],parent[2]),min(own[3],parent[3]))
        else:
            clips[child] = parent
    return clips


def discard_clipped_paint(page: Any) -> tuple[int, int]:
    """A chart imported as a PDF Form can still contain the rest of its source page.

    BabelDOC provides the transformed Form BBox in the same space as its glyphs.
    Keep partial and uncertain glyphs, and never touch enclosing page-wide forms.
    """
    figures = _figure_boxes(page)
    clips = _chart_clips(page,figures,lambda box:box) if figures else {}
    if not clips:
        return 0, 0

    def hidden(char):
        clip = clips.get(getattr(char, "xobj_id", None))
        if clip is None:
            return False
        cell = _bounds(char)
        ink = _bounds(getattr(char, "visual_bbox", None))
        return bool(cell and not _overlaps(clip, cell) and (not ink or not _overlaps(clip, ink)))

    def invisible(obj):
        clip = clips.get(getattr(obj, "xobj_id", None))
        box = _bounds(obj)
        if not clip or not box:
            return False
        # Be conservative around thick strokes and antialiased image edges.
        x, y, right, top = box
        return not _overlaps((x-4, y-4, right+4, top+4), clip)

    chars = getattr(page, "pdf_character", None) or []
    curves = getattr(page, "pdf_curve", None) or []
    forms = getattr(page, "pdf_form", None) or []
    before = len(chars), len(curves) + len(forms)
    chars[:] = [c for c in chars if not hidden(c)]
    curves[:] = [c for c in curves if not invisible(c)]
    # Never drop a nested resource dictionary or a parent Form invocation.
    forms[:] = [f for f in forms if getattr(f, "form_type", "") != "image" or not invisible(f)]
    return before[0] - len(chars), before[1] - len(curves) - len(forms)


def _inside_figure(value: Any, figures: tuple[tuple[float, float, float, float], ...],
                   convert_box: Callable[[Any], Any] | None = None) -> bool:
    bounds = _bounds((convert_box or (lambda item: item))(getattr(value, "box", value)))
    return bounds is not None and any(_contains(figure, bounds) for figure in figures)


def _chart_paint(bounds: tuple[float, float, float, float] | None,
                 figures: tuple[tuple[float, float, float, float], ...],
                 canvas: tuple[float, float, float, float] | None) -> bool:
    """局部图形允许 BBox 留白跨边；覆盖整页的载体保留在 IL。"""
    if bounds is None or canvas is not None and _contains(bounds, canvas):
        return False
    return any(_overlaps(bounds, figure) for figure in figures)


def _iter_char_containers(paragraph: Any) -> Iterable[Any]:
    for composition in getattr(paragraph, "pdf_paragraph_composition", ()) or ():
        direct = getattr(composition, "pdf_character", None)
        if direct is not None:
            yield composition
        for name in ("pdf_line", "pdf_same_style_characters", "pdf_formula"):
            child = getattr(composition, name, None)
            if child is not None and hasattr(child, "pdf_character"):
                yield child


def _iter_paragraph_chars(paragraph: Any) -> Iterable[Any]:
    seen = set()
    for container in _iter_char_containers(paragraph):
        value = getattr(container, "pdf_character", ())
        chars = (value,) if value is not None and not isinstance(value, (list, tuple)) else (value or ())
        for char in chars:
            if id(char) not in seen:
                seen.add(id(char))
                yield char


def _all_page_chars(page: Any) -> tuple[Any, ...]:
    result = []
    seen = set()
    for char in getattr(page, "pdf_character", ()) or ():
        if id(char) not in seen:
            seen.add(id(char))
            result.append(char)
    for paragraph in getattr(page, "pdf_paragraph", ()) or ():
        for char in _iter_paragraph_chars(paragraph):
            if id(char) not in seen:
                seen.add(id(char))
                result.append(char)
    return tuple(result)


def _owner(bounds: tuple[float, float, float, float],
           figures: tuple[tuple[float, float, float, float], ...],
           gutters: tuple[tuple[float, float], ...]) -> int:
    containing = [figure for figure in figures if _contains(figure, bounds)]
    if containing:
        bounds = min(containing, key=lambda box: (box[2] - box[0]) * (box[3] - box[1]))
    if any(bounds[0] < right and bounds[2] > left for left, right in gutters):
        return SPANNING
    return sum(bounds[0] >= right for _, right in gutters)


@dataclass(frozen=True)
class BackgroundPlan:
    """Selected IL objects and the exact rectangular union used for clipping."""

    figure_boxes: tuple[tuple[float, float, float, float], ...]
    selected_curves: tuple[Any, ...] = ()
    selected_characters: tuple[Any, ...] = ()
    selected_figures: tuple[Any, ...] = ()
    selected_forms: tuple[Any, ...] = ()
    selected_xobjects: tuple[Any, ...] = ()
    clip_regions: tuple[tuple[float, float, float, float], ...] = ()
    gutters: tuple[tuple[float, float], ...] = ()
    _owner_cache: dict[int, int] = field(default_factory=dict, compare=False, repr=False)
    _converted_bounds: dict[int, tuple[float, float, float, float]] = field(default_factory=dict, compare=False, repr=False)
    excluded_figure_boxes: tuple[tuple[float, float, float, float], ...] = ()
    page_images: tuple[tuple[float, float, float, float], ...] = ()

    def owner(self, item: Any) -> int:
        identity = id(item)
        cached = self._owner_cache.get(identity)
        if cached is not None:
            return cached
        bounds = self._converted_bounds.get(identity, _bounds(item))
        if bounds is None:
            result = SPANNING
        else:
            overlapping = tuple(figure for figure in self.figure_boxes if _overlaps(bounds, figure))
            if any(bounds[0] < right and bounds[2] > left for left, right in self.gutters):
                result = SPANNING
            elif overlapping:
                # 跨出图框的边框/填充也继承整块图的 owner；不能因自身
                # 外接框位于左半页，就把跨栏图的一半另放进左栏变体。
                figure = min(overlapping, key=lambda r: (r[2]-r[0])*(r[3]-r[1]))
                result = _owner(figure, (), self.gutters)
            else:
                result = _owner(bounds, self.clip_regions, self.gutters)
        self._owner_cache[identity] = result
        return result

    def for_owner(self, owner: int) -> "BackgroundPlan":
        """Return one column's objects and its matching clip rectangles."""
        def keep(item: Any) -> bool:
            return self.owner(item) == owner

        selected = tuple(item for item in self.selected_curves if keep(item))
        selected_chars = tuple(item for item in self.selected_characters if keep(item))
        selected_figures = tuple(item for item in self.selected_figures if keep(item))
        selected_forms = tuple(item for item in self.selected_forms if keep(item))
        selected_xobjects = tuple(item for item in self.selected_xobjects if keep(item))
        figures = tuple(region for region in self.figure_boxes
                        if _owner(region, (), self.gutters) == owner)
        regions = list(figures)
        for item in selected:
            bounds = self._converted_bounds.get(id(item), _bounds(item))
            if bounds in self.clip_regions and bounds not in regions:
                regions.append(bounds)
        return BackgroundPlan(
            figures, selected, selected_chars, selected_figures,
            selected_forms, selected_xobjects, tuple(regions), tuple(self.gutters),
            _converted_bounds=self._converted_bounds,
            excluded_figure_boxes=tuple(region for region in self.figure_boxes if region not in figures),
            page_images=self.page_images,
        )

    def with_gutters(self, gutters: tuple[tuple[float, float], ...]) -> "BackgroundPlan":
        """Return the same selection with the final split-column gutters."""
        return replace(self, gutters=tuple(gutters), _owner_cache={})


def _include_edge_labels(page, figures, convert):
    """Keep all glyphs of short labels whose ink belongs to a detected plot."""
    bodies, labels = [], []
    for paragraph in getattr(page, "pdf_paragraph", ()) or ():
        if getattr(paragraph, "box", None) is None:
            continue
        rect = _bounds(convert(paragraph.box))
        if rect is None:
            continue
        label = getattr(paragraph, "layout_label", "")
        text = (getattr(paragraph, "unicode", "") or "").strip()
        size = getattr(getattr(paragraph, "pdf_style", None), "font_size", None)
        axis = (label == "figure_caption" and size and 0 < size <= 7.5
                and not re.match(r"^(?:Fig(?:ure)?s?|Tab(?:le)?)\.?\s*\d", text, re.I))
        if not (axis or label == "fallback_line") or not 0 < len(text) <= 48:
            bodies.append(rect)
            continue
        if not any(_overlaps(rect, f) for f in figures):
            continue
        cells = [_bounds(convert(c.box)) for c in _iter_paragraph_chars(paragraph)
                 if getattr(c, "box", None) is not None and (c.char_unicode or "").strip()]
        if not cells or not all(cells):
            continue
        edges = list(zip(rect, *cells))
        labels.append(((min(edges[0]), min(edges[1]), max(edges[2]), max(edges[3])), axis))
    if not labels:
        return figures

    result = []
    for original in figures:
        left, top, right, bottom = original
        expanded = original
        for label, axis in labels:
            x, y, x2, y2 = label
            w, h = x2-x, y2-y
            if not 0 < h <= 20 or not 0 < w <= right-left or _contains(original, label):
                continue
            if (min(x2, right)-max(x, left) < .75*w or min(y2, bottom)-max(y, top) < (.65 if axis else .75)*h
                    or max(left-x, x2-right, top-y, y2-bottom) > min(3.5, .36*h)):
                continue
            trial = tuple(a if a == b else b + pad for a, b, pad in zip(
                original, (min(left, x), min(top, y), max(right, x2), max(bottom, y2)),
                (-.35, -.35, .35, .35)))
            trial = (min(expanded[0], trial[0]), min(expanded[1], trial[1]),
                     max(expanded[2], trial[2]), max(expanded[3], trial[3]))
            if not any(_overlaps(trial, b) and not _overlaps(original, b) for b in bodies):
                expanded = trial
        result.append(expanded)
    return tuple(result)


def _clip_chart_canvases(source_page, figures, curve_bounds):
    """A direct PDF paint operation can have a clip without a Form BBox.

    Match the actual path in page coordinates. Do not guess which occurrence
    to use if the same shape is painted under multiple clipping states.
    """
    if source_page is None or getattr(source_page, "rotation", 0):
        return
    import pymupdf

    mid = source_page.rect.width / 2
    candidates = {}
    for key, bounds in curve_bounds.items():
        x0,y0,x1,y1 = bounds
        if (x0 < mid < x1 and x1-x0 >= mid*.25 and y1-y0 >= 8
                and any(_overlaps(bounds, f) and not _contains(f,bounds) for f in figures)):
            candidates.setdefault(tuple(round(x,1) for x in bounds), []).append(key)
    if not candidates:
        return
    try:
        drawings = source_page.get_cdrawings(extended=True)
    except (AttributeError, RuntimeError, ValueError):
        return
    stack, visible = [], {}
    for path in drawings:
        level = path["level"]
        while stack and stack[-1][0] >= level:
            stack.pop()
        if path["type"] == "clip":
            clip = pymupdf.Rect(path["scissor"])
            stack.append((level, clip & stack[-1][1] if stack else clip))
        elif path["type"] in ("f", "fs", "s"):
            key = tuple(round(x,1) for x in path["rect"])
            if key not in candidates:
                continue
            rect = pymupdf.Rect(path["rect"])
            if stack:
                rect &= stack[-1][1]
            visible.setdefault(key,set()).add(tuple(rect))
    for key, choices in visible.items():
        if len(choices) != 1:
            continue
        rect = pymupdf.Rect(next(iter(choices)))
        if (rect.is_empty or rect.x0 < mid < rect.x1 or not any(
                (rect & pymupdf.Rect(f)).get_area() >= .8*rect.get_area() for f in figures)):
            continue
        for identity in candidates[key]:
            curve_bounds[identity] = tuple(rect)


def build_plan(page: Any, gutters: tuple[tuple[float, float], ...] = (),
               convert_box: Callable[[Any], Any] | None = None, *,
               background_ids: set[int] | None = None, source_page=None) -> BackgroundPlan:
    """Select chart curves, text, images and Forms without touching formula curves."""
    figures = _figure_boxes(page, convert_box)
    if not figures:
        return BackgroundPlan((), gutters=tuple(gutters))
    convert = convert_box or (lambda value: value)
    figures = _include_edge_labels(page, figures, convert)
    clips = _chart_clips(page,figures,convert)
    # A white canvas inside a cropped chart can be much wider than the
    # visible figure. Use only the intersection for ownership and clipping.
    # Preserve the original path and its source coordinates for rendering.
    curve_bounds = {}
    for curve in getattr(page,"pdf_curve",()) or ():
        bounds = _bounds(convert(getattr(curve,"box",curve)))
        if bounds is None:
            continue
        clip = clips.get(getattr(curve,"xobj_id",None))
        if clip and _overlaps(clip,bounds):
            bounds = (max(bounds[0],clip[0]),max(bounds[1],clip[1]),
                      min(bounds[2],clip[2]),min(bounds[3],clip[3]))
        curve_bounds[id(curve)] = bounds
    _clip_chart_canvases(source_page, figures, curve_bounds)
    characters = tuple(char for char in _all_page_chars(page)
                       if _inside_figure(char, figures, convert_box))
    canvas = getattr(page, "cropbox", None) or getattr(page, "mediabox", None)
    canvas = _bounds(convert(getattr(canvas, "box", canvas))) if canvas is not None else None
    figures_in = tuple(item for item in getattr(page, "pdf_figure", ()) or ()
                       if _chart_paint(_bounds(convert(getattr(item, "box", item))), figures, canvas))
    # 跨页半透明底纹由版面层完整绘制。不能因为压到表边就只保留表内的一角。
    page_images = tuple(_bounds(convert(item.box)) for item in getattr(page, "pdf_form", ()) or ()
                        if background_ids and id(item) in background_ids)
    forms = tuple(item for item in getattr(page, "pdf_form", ()) or ()
                  if (not background_ids or id(item) not in background_ids)
                  and _chart_paint(_bounds(convert(getattr(item, "box", item))), figures, canvas))
    removed_xobj_ids = {getattr(item, "xobj_id", None) for item in (*figures_in, *forms)}
    # ``pdf_xobject`` entries are resource carriers, not independent paint
    # operations.  Removing a carrier merely because its reported box is in a
    # chart can invalidate a Form invocation whose visible child extends
    # outside that box.  Remove carriers only when the corresponding Form or
    # figure object was selected above.
    xobjects = tuple(item for item in getattr(page, "pdf_xobject", ()) or ()
                     if getattr(item, "xobj_id", None) in removed_xobj_ids)
    regions = list(figures)
    for bounds in curve_bounds.values():
        if (any(_overlaps(bounds,figure) for figure in figures)
                and not any(_contains(figure,bounds) for figure in figures)
                and bounds not in regions):
            regions.append(bounds)
    # 跨框线的额外区域内已有的其他曲线也由底图绘制，避免在 IL 再画一次。
    curves = tuple(curve for curve in getattr(page, "pdf_curve", ()) or ()
                   if (bounds := curve_bounds.get(id(curve))) is not None
                   and (any(_overlaps(bounds, figure) for figure in figures)
                        or any(_contains(region, bounds) for region in regions)))
    converted_bounds = {
        id(item): _bounds(convert(getattr(item, 'box', item)))
        for item in (*characters, *figures_in, *forms, *xobjects)
    }
    converted_bounds.update({id(c):curve_bounds[id(c)] for c in curves})
    return BackgroundPlan(
        figures, curves, characters, figures_in, forms, xobjects,
        tuple(regions), tuple(gutters),
        _converted_bounds=converted_bounds,
        page_images=page_images,
    )


def _filter_container(container: Any, selected: set[int]) -> None:
    chars = getattr(container, "pdf_character", None)
    if chars is not None:
        if isinstance(chars, (list, tuple)):
            container.pdf_character = [char for char in chars if id(char) not in selected]
        elif id(chars) in selected:
            container.pdf_character = None


def remove_selected_objects(page: Any, plan: BackgroundPlan) -> None:
    """Remove exactly the selected IL objects; leave formulas and other objects intact."""
    if not plan.figure_boxes:
        return
    selected_chars = {id(item) for item in plan.selected_characters}
    selected_curves = {id(item) for item in plan.selected_curves}
    selected_figures = {id(item) for item in plan.selected_figures}
    selected_forms = {id(item) for item in plan.selected_forms}
    selected_xobjects = {id(item) for item in plan.selected_xobjects}
    if hasattr(page, "pdf_curve"):
        page.pdf_curve = [item for item in page.pdf_curve if id(item) not in selected_curves]
    if hasattr(page, "pdf_character"):
        page.pdf_character = [item for item in page.pdf_character if id(item) not in selected_chars]
    if hasattr(page, "pdf_figure"):
        page.pdf_figure = [item for item in page.pdf_figure if id(item) not in selected_figures]
    if hasattr(page, "pdf_form"):
        page.pdf_form = [item for item in page.pdf_form if id(item) not in selected_forms]
    affected_paragraphs = set()
    for paragraph in getattr(page, "pdf_paragraph", ()) or ():
        if any(id(char) in selected_chars for char in _iter_paragraph_chars(paragraph)):
            affected_paragraphs.add(id(paragraph))
        for container in _iter_char_containers(paragraph):
            _filter_container(container, selected_chars)
    # 栏归属按源段落下标保存。保留空壳及对象身份，避免正文下标前移。
    for paragraph in getattr(page, 'pdf_paragraph', ()) or ():
        if id(paragraph) in affected_paragraphs and not tuple(_iter_paragraph_chars(paragraph)):
            # 轴标签也可能装在公式对象里。删完最后一个字符后，空公式
            # 已没有可写的字形；仅含线条或 Form 的公式仍需交给排版器。
            has_formula = any(
                getattr(getattr(comp, "pdf_formula", None), key, None)
                for comp in paragraph.pdf_paragraph_composition
                for key in ("pdf_character", "pdf_curve", "pdf_form")
            )
            if not has_formula and hasattr(paragraph, 'unicode'):
                paragraph.unicode = ''
    if hasattr(page, "pdf_xobject"):
        # Form.xobj_id 是调用所在的父资源域；移除子图表调用不能同时删去
        # 框外正文仍使用的父域字体（例如 P01 的 F49）。载体本身不绘图。
        active = {getattr(char, "xobj_id", None) for char in _all_page_chars(page)}
        for paragraph in getattr(page, "pdf_paragraph", ()) or ():
            if any(_iter_paragraph_chars(paragraph)):
                active.add(getattr(paragraph, "xobj_id", None))
        for name in ("pdf_curve", "pdf_form", "pdf_figure", "pdf_rectangle"):
            active.update(getattr(item, "xobj_id", None)
                          for item in getattr(page, name, ()) or ())
        page.pdf_xobject = [item for item in page.pdf_xobject
                            if id(item) not in selected_xobjects
                            or getattr(item, "xobj_id", None) in active]


# A small registry avoids adding fields to BabelDOC's generated slot dataclasses.
_PLANS: dict[int, BackgroundPlan] = {}
_PLAN_PAGES: dict[int, Any] = {}
_INJECTED_OUTPUTS: set[str] = set()
_REMOVED_PLAN_PAGES: set[int] = set()


def remember(page: Any, plan: BackgroundPlan, *, removed: bool = False) -> None:
    """登记页及计划；removed=True 表示 runner 已移除其选中 IL，不得重新采集。"""
    _PLANS[id(page)] = plan
    _PLAN_PAGES[id(page)] = page
    if removed:
        _REMOVED_PLAN_PAGES.add(id(page))
    else:
        _REMOVED_PLAN_PAGES.discard(id(page))


def remembered(page: Any) -> BackgroundPlan | None:
    return _PLANS.get(id(page))


def forget(page: Any) -> None:
    _PLANS.pop(id(page), None)
    _PLAN_PAGES.pop(id(page), None)
    _REMOVED_PLAN_PAGES.discard(id(page))


def forget_all() -> None:
    """文档结束时逐页 forget，并清除本次输出的注入记录。"""
    for page in tuple(_PLAN_PAGES.values()):
        forget(page)
    _INJECTED_OUTPUTS.clear()


def plan_objects_removed(page: Any) -> bool:
    """判断该页是否已由 runner 采集并移除选中 IL 对象。"""
    return id(page) in _REMOVED_PLAN_PAGES


def was_injected(output_path: str) -> bool:
    """判断本次文档是否已经给指定产物注入底图，防止重复文字。"""
    return os.path.abspath(str(output_path)) in _INJECTED_OUTPUTS


def _difference_rects(page_rect: tuple[float, float, float, float],
                     keep: Iterable[tuple[float, float, float, float]]) -> list[tuple[float, float, float, float]]:
    """Partition a page into rectangles outside a union of keep rectangles."""
    pieces = [page_rect]
    for raw in keep:
        x0, y0, x1, y1 = raw
        next_pieces = []
        for px0, py0, px1, py1 in pieces:
            ix0, iy0, ix1, iy1 = max(px0, x0), max(py0, y0), min(px1, x1), min(py1, y1)
            if ix1 < ix0 or iy1 < iy0:
                next_pieces.append((px0, py0, px1, py1))
                continue
            for candidate in ((px0, py0, px1, iy0), (px0, iy1, px1, py1),
                              (px0, iy0, ix0, iy1), (ix1, iy0, px1, iy1)):
                if candidate[2] > candidate[0] and candidate[3] > candidate[1]:
                    next_pieces.append(candidate)
        pieces = next_pieces
    return pieces


def _inside_printed_line(figure, spans):
    """A font's full vertical bounds can overstate the ink of a math sign."""
    for span in spans:
        x, y, x2, y2 = span["bbox"]
        if _contains(figure, span["bbox"]):
            continue
        size = span.get("size", 0)
        ascent, descent = span.get("ascender", 0), span.get("descender", 0)
        if (not 0 < size < (y2-y)/1.35 or ascent <= descent or "origin" not in span
                or max(figure[1]-y, y2-figure[3]) > .3*size):
            return False
        bottom = span["origin"][1] - size*descent/(ascent-descent)
        if not _contains(figure, (x,bottom-size,x2,bottom)):
            return False
    return bool(spans)


def _redact_outside(source_page: Any, plan: BackgroundPlan) -> None:
    """Keep only the vector/text union in a copied source page."""
    import pymupdf
    from ztf_dense_plots import optimize_page

    if plan.page_images:
        # 这里只处理独立的单页临时副本。底纹已在正文层，避免表内再叠印一次。
        by_xref = {}
        for image in source_page.get_image_info(xrefs=True):
            if image["xref"]:
                by_xref.setdefault(image["xref"], []).append(image["bbox"])
        for xref, boxes in by_xref.items():
            if all(any(max(abs(a-b) for a, b in zip(rect, known)) <= .25
                       for known in plan.page_images) for rect in boxes):
                source_page.delete_image(xref)
    # Remove source text outside figure boxes first.  This is separate from
    # graphics redaction so text in a crossing curve's extra rectangle does not
    # leak into the background Form.
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    for block in source_page.get_text("dict", flags=flags).get("blocks", []):
        for line in block.get("lines", []):
            rect = tuple(float(v) for v in line.get("bbox", ()))
            if len(rect) != 4 or any(_contains(figure, rect) for figure in plan.figure_boxes):
                continue
            # A typesetter may put the cell padding in a taller font. That
            # invisible span can cross the table rule while all printed
            # spans are inside. Redacting the line would erase the header.
            visible = [s for s in line["spans"] if s["text"].strip()]
            if visible and any(_inside_printed_line(figure, visible) for figure in plan.figure_boxes):
                continue
            if visible:
                source_page.add_redact_annot(rect, fill=False)
    source_page.apply_redactions(images=0, graphics=0, text=0)
    # 在临时底图上处理孤立的数据点层，文字、渐变及其它图形仍交由原 Form 绘制。
    optimize_page(source_page)


def clip_source_layer_outside_figures(page: Any,
                                     figures: Iterable[tuple[float, float, float, float]]) -> None:
    """让源英文/页边层避开跨栏底图，防止源 Form 的白色填充盖图。"""
    figures = tuple(figures)
    if not figures:
        return
    rectangles = _difference_rects(tuple(page.rect), figures)
    height = float(page.rect.height)
    prefix = b"q\n" + b" ".join(
        f"{x0:g} {height-y1:g} {x1-x0:g} {y1-y0:g} re".encode()
        for x0, y0, x1, y1 in rectangles
    ) + b" W n\n"
    document = page.parent
    refs = []
    for data in (prefix, b"\nQ\n"):
        xref = document.get_new_xref()
        document.update_object(xref, "<<>>")
        document.update_stream(xref, data)
        refs.append(xref)
    contents = [refs[0], *page.get_contents(), refs[1]]
    document.xref_set_key(page.xref, "Contents",
                          "[" + " ".join(f"{xref} 0 R" for xref in contents) + "]")


def install_source_layer_guard(compose_helper: Any) -> None:
    """由 runner 在加载 split-compose 后安装；只排除已有 SPANNING 图框。

    读取现有 layout 与 variants sidecar。单栏/无图页不改，局部栏图仍由
    现有英文 owner 规则绘制。临时包装源层创建函数，合成结束必恢复。
    """
    if (getattr(compose_helper, "_ztf_figure_background_guard", False)
            or not hasattr(compose_helper, "_layer")):
        return
    original = compose_helper.compose_split_document

    @functools.wraps(original)
    def compose(source_pdf, mono_pdf, layout, output_pdf, **kwargs):
        sidecar = Path(str(mono_pdf) + ".variants.json")
        entries = (json.loads(sidecar.read_text(encoding="utf-8")).get("pages", ())
                   if sidecar.is_file() else ())
        entries = {entry["source_page"]: entry for entry in entries}
        regions = {}
        for page in layout.get("pages", ()):
            entry = entries.get(page["index"], {})
            if entry.get("columns", 1) <= 1:
                continue
            gutters = tuple(tuple(pair) for pair in entry.get("gutters", ()))
            regions[page["index"]] = tuple(
                tuple(item["box"]) for item in page.get("layouts", ())
                if item.get("class") in FIGURE_CLASSES
                and _owner(tuple(item["box"]), (), gutters) == SPANNING)
        original_layer = compose_helper._layer

        def layer(source, number, *args, **layer_kwargs):
            result = original_layer(source, number, *args, **layer_kwargs)
            try:
                clip_source_layer_outside_figures(result[0], regions.get(number, ()))
                return result
            except Exception:
                result.close()
                raise

        compose_helper._layer = layer
        try:
            return original(source_pdf, mono_pdf, layout, output_pdf, **kwargs)
        finally:
            compose_helper._layer = original_layer

    compose_helper.compose_split_document = compose
    compose_helper._ztf_figure_background_guard = True


def _prepend_filtered_form(target_page: Any, filtered: Any,
                           plan: BackgroundPlan) -> bool:
    before = list(target_page.get_contents() or ())
    target_page.show_pdf_page(target_page.rect, filtered, 0, clip=target_page.rect)
    after = list(target_page.get_contents() or ())
    added = [xref for xref in after if xref not in before]
    if not added:
        return False
    xref = added[-1]
    stream = target_page.parent.xref_stream(xref) or b""
    height = float(target_page.rect.height)
    # IL/source boxes and PyMuPDF rectangles use a top-left origin.  Raw PDF
    # content streams use a bottom-left origin, so flip y when writing the
    # explicit clipping path around the imported Form.
    path = b"q\n" + b" ".join(
        f"{x0:g} {height - y1:g} {x1 - x0:g} {y1 - y0:g} re".encode()
        for x0, y0, x1, y1 in plan.clip_regions
    ) + b" W n\n" + stream + b"\nQ\n"
    target_page.parent.update_stream(xref, path)
    refs = "[" + " ".join(f"{item} 0 R" for item in [*added, *before]) + "]"
    target_page.parent.xref_set_key(target_page.xref, "Contents", refs)
    return True


def prepend_background_form(target_page: Any, source_document: Any,
                            source_page_number: int, plan: BackgroundPlan) -> bool:
    """Import one filtered source page as a vector Form below target contents."""
    if not plan.clip_regions:
        return False
    import pymupdf

    filtered = pymupdf.open()
    try:
        filtered.insert_pdf(source_document, from_page=source_page_number, to_page=source_page_number)
        source_page = filtered[0]
        _redact_outside(source_page, plan)
        return _prepend_filtered_form(target_page, filtered, plan)
    finally:
        filtered.close()


def inject_backgrounds_document(output: Any, source: Any,
                                entries: Mapping[int, BackgroundPlan] | Iterable[tuple[int, BackgroundPlan]],
                                *, page_numbers: Iterable[int] | None = None) -> int:
    """Inject backgrounds into already-open documents without saving them."""
    mapping = dict(entries)
    changed = 0
    numbers = list(page_numbers) if page_numbers is not None else list(range(len(output)))
    for output_index, source_number in enumerate(numbers):
        if output_index >= len(output):
            break
        plan = mapping.get(source_number)
        if plan is not None and prepend_background_form(output[output_index], source, source_number, plan):
            changed += 1
    return changed


def inject_backgrounds(output_path: str, source_path: str,
                       entries: Mapping[int, BackgroundPlan] | Iterable[tuple[int, BackgroundPlan]],
                       *, page_numbers: Iterable[int] | None = None) -> int:
    """Inject backgrounds into an output PDF and return the number of pages changed."""
    import pymupdf

    temporary = output_path + ".figure-background.tmp"
    with pymupdf.open(output_path) as output, pymupdf.open(source_path) as source:
        changed = inject_backgrounds_document(output, source, entries, page_numbers=page_numbers)
        if not changed:
            return 0
        output.save(temporary, garbage=3, deflate=True)
    Path(temporary).replace(output_path)
    _INJECTED_OUTPUTS.add(os.path.abspath(str(output_path)))
    try:
        return changed
    finally:
        try:
            Path(temporary).unlink(missing_ok=True)
        except OSError:
            pass


def inject_background_sequence(output_path: str, source_path: str,
                               plans: Iterable[BackgroundPlan | None],
                               source_pages: Iterable[int]) -> int:
    """Inject one owner-specific plan for each output page in a variant PDF."""
    import pymupdf

    temporary = output_path + ".figure-background.tmp"
    output = pymupdf.open(output_path)
    source = pymupdf.open(source_path)
    changed = 0
    filtered_cache = {}
    try:
        for output_index, (plan, source_number) in enumerate(zip(plans, source_pages)):
            if output_index >= len(output) or plan is None:
                continue
            page_changed = bool(plan.excluded_figure_boxes)
            if page_changed:
                # 包围载体可能仍含其他 owner 的白色填充或图形；先让当前
                # 变体避开这些图框，平移嵌入 dual 时也不会盖住 SPANNING。
                clip_source_layer_outside_figures(output[output_index], plan.excluded_figure_boxes)
            if not plan.clip_regions:
                changed += int(page_changed)
                continue
            key = (source_number, plan.figure_boxes, plan.clip_regions)
            filtered = filtered_cache.get(key)
            if filtered is None:
                filtered = pymupdf.open()
                filtered.insert_pdf(source, from_page=source_number, to_page=source_number)
                _redact_outside(filtered[0], plan)
                filtered_cache[key] = filtered
            page_changed = _prepend_filtered_form(output[output_index], filtered, plan) or page_changed
            changed += int(page_changed)
        if not changed:
            return 0
        output.save(temporary, garbage=3, deflate=True)
        output.close()
        Path(temporary).replace(output_path)
        _INJECTED_OUTPUTS.add(os.path.abspath(str(output_path)))
        return changed
    finally:
        source.close()
        for filtered in filtered_cache.values():
            filtered.close()
        try:
            output.close()
        except ValueError:
            pass
        try:
            Path(temporary).unlink(missing_ok=True)
        except OSError:
            pass


__all__ = [
    "BackgroundPlan", "FIGURE_CLASSES", "build_plan",
    "figure_boxes", "forget", "inject_backgrounds", "inject_background_sequence",
    "prepend_background_form", "inject_backgrounds_document",
    "clip_source_layer_outside_figures", "install_source_layer_guard",
    "remember", "remembered", "remove_selected_objects", "was_injected",
    "plan_objects_removed", "forget_all",
]
