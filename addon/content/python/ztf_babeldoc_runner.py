"""Run BabelDOC with the API key kept out of the operating-system command line."""

from __future__ import annotations

import contextlib
import copy
import datetime
import functools
import itertools
import html
import importlib.metadata
import importlib.util
import json
import logging
import logging.handlers
import math
import multiprocessing
import os
import re
import sys
import threading
import time
import traceback
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from typing import Any


EXPECTED_BABELDOC_VERSION = "0.6.4"
MAX_OUTPUT_TOKENS = 50000
OUTPUT_EXPANSION_FACTOR = 1.6
JSON_OUTPUT_OVERHEAD_TOKENS = 20
OUTPUT_HEADROOM_RATIO = 0.10
CONSISTENCY_SYSTEM_PROMPT = (
    "Translate the complete document as one unit. Translate technical terms, "
    "abbreviations, and named entities consistently across every item. Use the "
    "translation chosen at the first occurrence again for later occurrences. Keep "
    "abbreviations, formulas, citations, and placeholders unchanged. Keep person "
    "names, author lines, affiliations, e-mail addresses, URLs, dataset or attack "
    "labels and other identifiers as they are (they may be returned unchanged); "
    "translate every sentence of body text. An item with "
    "fragment_id is one part (fragment_part first or second) of a sentence split across "
    "a column or page break; continues_in / continued_from give the id of the other part "
    "when it is in the same request. Translate only that item's own fragment, so that "
    "each output covers exactly its own source text: do not move content between items, "
    "and never return an empty output. Return exactly the JSON array format required by the "
    "surrounding prompt, with one output item for each input item and no extra text."
)

_PLACEHOLDER_TOKEN_RE = re.compile(
    r"<\s*style\b(?=[^>]*\bid\s*=)[^>]*>|<\s*/\s*style\s*>|"
    r"\{\s*v\s*\d+\s*\}|\{[A-Za-z][A-Za-z0-9_]*\}|"
    r"%[sdif]|\[\[[^\]\r\n]+\]\]|%%[^%\r\n]+%%",
    re.I,
)
_STYLE_OPEN_PLACEHOLDER_RE = re.compile(
    r"<\s*style\b(?=[^>]*\bid\s*=)[^>]*>", re.I
)
_STYLE_OPEN_SUPPORTED_RE = re.compile(r"<style id='(?P<id>[^']+)'>")
_STYLE_ID_RE = re.compile(
    r"\bid\s*=\s*(?:'(?P<single>[^']+)'|\"(?P<double>[^\"]+)\"|(?P<bare>[^\s>]+))",
    re.I,
)
_STYLE_CLOSE_PLACEHOLDER_RE = re.compile(r"<\s*/\s*style\s*>", re.I)
_ANY_STYLE_TAG_RE = re.compile(r"<\s*/?\s*style\b[^>]*>", re.I)
_FORMULA_PLACEHOLDER_RE = re.compile(r"\{\s*v\s*(?P<id>\d+)\s*\}", re.I)
_REFERENCE_HEADING_RE = re.compile(
    # Section numbers may be Arabic ("7."), Roman ("VIII.", "VII") or a letter ("A.").
    r"^\s*(?:(?:\d+(?:\.\d+)*|[IVXLCDM]{1,8}|[A-Z])\s*[.)]?\s*)?"
    r"(?:references|bibliography|works\s+cited|参考文献|文献目录)\s*[:.]?\s*$",
    re.I,
)
_REFERENCE_LAYOUT_RE = re.compile(r"reference|bibliograph", re.I)
_REFERENCE_END_LAYOUT_RE = re.compile(
    r"appendix|acknowledg|author.?bio|biograph|about.?the.?author", re.I
)
# Section number prefix shared by start and end headings: "7.", "VIII.", "A.".
_SECTION_NUMBER_PREFIX = r"(?:(?:\d+(?:\.\d+)*|[IVXLCDM]{1,8}|[A-Z])\s*[.)]?\s+)?"
_REFERENCE_END_HEADING_RE = re.compile(
    r"^\s*" + _SECTION_NUMBER_PREFIX
    + r"(?:(?:appendix|appendices)(?:\s+[A-Z0-9一二三四五六七八九十]+)?(?:\s*[:.\-–—]?\s*[^\r\n]{0,120})?"
    r"|(?:acknowledgments?|acknowledgements?|author biographies|about the authors?|"
    r"biograph(?:y|ies)|附录|致谢|作者简介)(?:\s+[A-Z0-9一二三四五六七八九十]+)?\s*[:.]?)\s*$",
    re.I,
)
_REFERENCE_END_HEADING_DETAIL_RE = re.compile(
    r"^\s*" + _SECTION_NUMBER_PREFIX + r"(?:appendix|appendices|acknowledgments?|acknowledgements?|"
    r"author biographies|about the authors?|biography|biographies)\b"
    r"[^\r\n]{0,160}[:.)-]\s*\S",
    re.I,
)
_BODY_TEXT_LAYOUT_LABELS = {"text", "plain text", "paragraph_hybrid"}
_CAPTION_FRAGMENT_OWNER_LABELS = _BODY_TEXT_LAYOUT_LABELS | {
    "table_caption",
    "figure_caption",
}
# 0.7.0 表格内容封存：题注仍走普通翻译路径，题注之外的表格框内段落保留原文。
_TABLE_CAPTION_LAYOUT_LABELS = frozenset({"table_title", "table_caption"})
_PRESERVED_LAYOUT_RE = re.compile(
    r"header|footer|page.?number|running.?head|license|copyright|watermark|stamp|marginalia",
    re.I,
)
# Unambiguous licence-stamp sentences: preserved wherever they appear. Weaker
# phrases ("IEEE Xplore", "Downloaded on", "all rights reserved") also occur in
# body text, so they only count inside the page edge band (see below).
_LICENSE_STAMP_RE = re.compile(
    r"authorized\s+licensed\s+use\s+limited\s+to|personal\s+use\s+is\s+permitted,?\s+but|"
    r"permission\s+for\s+republication|licensed\s+for\s+use\s+by",
    re.I,
)

_HELPER_MODULES: dict[str, Any] = {}


def _load_helper(name: str) -> Any:
    """Load and cache a sibling helper module next to the runner."""
    module = _HELPER_MODULES.get(name)
    if module is None and name == "ztf_timing":
        module = sys.modules.get(name)
    if module is None:
        helper_directory = os.path.dirname(__file__)
        if helper_directory not in sys.path:
            sys.path.insert(0, helper_directory)
        spec = importlib.util.spec_from_file_location(
            name, os.path.join(os.path.dirname(__file__), name + ".py"),
        )
        if spec is None or spec.loader is None:
            raise ImportError(name + ".py is missing next to the runner")
        candidate = importlib.util.module_from_spec(spec)
        # 执行前登记，让相邻 helper 的普通 import 复用同一份注册表和缓存。
        previous = sys.modules.get(name)
        sys.modules[name] = candidate
        try:
            spec.loader.exec_module(candidate)
        except BaseException:
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
            raise
        _HELPER_MODULES[name] = candidate
        module = candidate
        timing = sys.modules.get('ztf_timing')
        if timing is not None and timing._active is not None:
            timing._active.refresh()
    return module


def _style_guards() -> Any:
    """Load the sibling helper module that guards citation style spans."""
    return _load_helper("ztf_style_guards")


def _figure_text_helper() -> Any:
    """Load the sibling helper that restores figure-internal labels."""
    return _load_helper("ztf_figure_text")


def _punctuation_helper() -> Any:
    """Load the sibling helper that removes duplicate punctuation glyphs."""
    return _load_helper("ztf_punctuation_cleanup")


def _links_helper() -> Any:
    """Load the sibling helper module that restores PDF links after layout."""
    return _load_helper("ztf_links")


def _figure_background_helper() -> Any:
    """复用普通 import 或 runner 已加载的同一份图表底图模块。"""
    if "ztf_figure_background" in sys.modules:
        return sys.modules["ztf_figure_background"]
    return _load_helper("ztf_figure_background")


def _install_figure_background_hook(
    styles_class: Any, request_state: dict[str, Any], api_key: str
) -> None:
    """StylesAndFormulas 结束后采集、移除图表 IL，并登记源页和计划。

    request_state 保存 figure_background_plans（0 起源页号到计划）、
    figure_background_pages（待清理源页）及 figure_background_config（选页配置）。
    钩子不依赖分栏开关；原生 dual 的页面几何无法安全注入，故明确记录跳过，
    并保留其 IL。异常向上传递，由文档生命周期 finally 清理已登记计划。
    """
    original = getattr(styles_class, "process", None)
    if original is None or getattr(styles_class, "_ztf_figure_background_hook", False):
        return

    @functools.wraps(original)
    def process(instance, document, *args, **kwargs):
        result = original(instance, document, *args, **kwargs)
        if request_state.get("figure_background_captured"):
            return result
        if not _split_dual_requested() and "--no-dual" not in sys.argv:
            request_state["figure_background_skipped"] = "native_dual_unsafe"
            request_state["figure_background_captured"] = True
            _write_job_log(
                request_state,
                {"event": "figure_background", "skipped": "native_dual_unsafe", "count": 1},
                api_key,
            )
            return result

        helper = _figure_background_helper()
        plans: dict[int, Any] = {}
        pages: list[Any] = []
        preserved_paragraphs: list[list[int]] = []
        source_texts = request_state.setdefault("figure_background_source_texts", {})
        source_pdf = _argument_value(sys.argv, "--files")
        source = None
        try:
            if source_pdf:
                import pymupdf
                source = pymupdf.open(source_pdf)
            for page in getattr(document, "page", ()) or ():
                plan = helper.remembered(page)
                if plan is None:
                    convert = None
                    if source is not None and 0 <= int(page.page_number) < len(source):
                        matrix = source[int(page.page_number)].transformation_matrix

                        def convert(box, _matrix=matrix):
                            return tuple(pymupdf.Rect(box.x, box.y, box.x2, box.y2) * _matrix)

                    plan = helper.build_plan(page, convert_box=convert)
                    original_texts = {
                        id(p): getattr(p, "unicode", "")
                        for p in getattr(page, "pdf_paragraph", ()) or ()
                    }
                    helper.remove_selected_objects(page, plan)
                    # 仅保留被清空段落的原文供分类日志使用，不恢复其 IL 字符。
                    source_texts.update({
                        id(p): original_texts[id(p)]
                        for p in getattr(page, "pdf_paragraph", ()) or ()
                        if original_texts[id(p)] != getattr(p, "unicode", "")
                    })
                    preserved_paragraphs.extend(
                        [int(page.page_number) + 1, index]
                        for index, p in enumerate(getattr(page, "pdf_paragraph", ()) or ())
                        if id(p) in source_texts
                    )
                    helper.remember(page, plan, removed=True)
                plans[int(page.page_number)] = plan
                pages.append(page)
        finally:
            if source is not None:
                source.close()
        request_state["figure_background_plans"] = plans
        request_state["figure_background_pages"] = pages
        request_state["figure_background_config"] = getattr(instance, "translation_config", None)
        request_state["figure_background_captured"] = True
        _write_job_log(
            request_state,
            {"event": "figure_background", "planned": len(plans),
             "selected": sum(bool(getattr(plan, "figure_boxes", ())) for plan in plans.values()),
             "preserved_paragraphs": preserved_paragraphs},
            api_key,
        )
        return result

    styles_class.process = process
    styles_class._ztf_figure_background_hook = True


def _forget_figure_background(request_state: dict[str, Any]) -> None:
    """清理 request_state 的底图计划、源页以及 helper 的变体注册表。"""
    pages = tuple(request_state.pop("figure_background_pages", ()) or ())
    request_state.pop("figure_background_plans", None)
    request_state.pop("figure_background_config", None)
    request_state.pop("figure_background_captured", None)
    request_state.pop("figure_background_source_texts", None)
    helper = _figure_background_helper()
    for page in pages:
        helper.forget(page)
    helper.forget_all()


@contextlib.contextmanager
def _figure_background_lifecycle(request_state: dict[str, Any]):
    """文档成功或异常退出时统一释放源页及变体计划。"""
    try:
        yield
    finally:
        _forget_figure_background(request_state)


def _figure_background_source_pages(
    source_pdf: str, translation_config: Any, output_count: int
) -> list[int]:
    """按最终输出顺序返回 0 起源页号，选页后不使用输出序号冒充源页号。"""
    if not getattr(translation_config, "only_include_translated_page", False):
        return list(range(max(0, int(output_count))))
    import pymupdf

    with pymupdf.open(source_pdf) as source:
        return [
            index
            for index in range(len(source))
            if translation_config.should_translate_page(index + 1)
        ]


def _inject_figure_backgrounds(
    state: dict[str, Any], request_state: dict[str, Any], api_key: str
) -> None:
    """对 state.result 指向的 mono 注入底图；失败时取消缺图产物的交付。"""
    plans = request_state.get("figure_background_plans") or {}
    output_pdf = str(state.get("result") or "")
    source_pdf = _argument_value(sys.argv, "--files")
    if request_state.get("figure_background_skipped"):
        return
    if not plans or not output_pdf or not source_pdf or not os.path.isfile(output_pdf):
        _write_job_log(
            request_state,
            {"event": "figure_background", "skipped": "missing_path", "count": 1},
            api_key,
        )
        return
    helper = _figure_background_helper()
    if getattr(helper, "was_injected", lambda _path: False)(output_pdf):
        _write_job_log(
            request_state,
            {"event": "figure_background", "injected": 0,
             "skipped": "already_injected", "count": 1},
            api_key,
        )
        return
    try:
        import pymupdf

        with pymupdf.open(output_pdf) as output:
            output_count = len(output)
        page_numbers = _figure_background_source_pages(
            source_pdf, request_state.get("figure_background_config"), output_count
        )
        changed = helper.inject_backgrounds(
            output_pdf, source_pdf, plans, page_numbers=page_numbers
        )
        request_state["figure_background_injected"] = True
        _write_job_log(
            request_state,
            {"event": "figure_background", "injected": int(changed),
             "source_pages": len(page_numbers)},
            api_key,
        )
    except Exception as error:
        _write_job_log(
            request_state,
            {"event": "figure_background_error", "stage": "mono",
             "error": log_safe_error(error, api_key), "count": 1},
            api_key,
        )
        # 图表已从 IL 移除，不能把缺图的产物作为成功结果交付。
        state["result"] = ""
        state["dual_result"] = ""
        state["error"] = "图表底图写入失败，无法交付完整 PDF。"
        state["error_kind"] = "figure_background"


def _diagnostics_enabled() -> bool:
    """Return the opt-in switch shared with the existing timing diagnostics."""
    try:
        timing = _load_helper("ztf_timing")
        return bool(timing.enabled(os.path.dirname(__file__), os.environ))
    except Exception:
        return False


def _argument_value(arguments: list[str], name: str) -> str:
    """Read a single-valued BabelDOC CLI option."""
    for index, argument in enumerate(arguments):
        if argument == name and index + 1 < len(arguments):
            return arguments[index + 1]
        if argument.startswith(name + "="):
            return argument[len(name) + 1:]
    return ""


def _box_tuple(box: Any) -> list[float] | None:
    if box is None:
        return None
    try:
        values = [float(box.x), float(box.y), float(box.x2), float(box.y2)]
    except (TypeError, ValueError, AttributeError):
        return None
    if not all(math.isfinite(value) for value in values):
        return None
    if values[2] <= values[0] or values[3] <= values[1]:
        return None
    return [round(value, 3) for value in values]


def _il_page_geometry(il_page: Any) -> tuple[float, float, float]:
    """MediaBox height and CropBox origin for a BabelDOC IL page."""
    try:
        media = il_page.mediabox.box
        crop = il_page.cropbox.box
        return float(crop.x), float(crop.y), float(media.y2)
    except (AttributeError, TypeError, ValueError):
        return 0.0, 0.0, 0.0


def _il_box_to_text_box(box: Any, il_page: Any) -> list[float] | None:
    """BabelDOC IL boxes use PDF user space (bottom-left origin).

    Link rectangles, text extraction and paragraph output boxes used by this
    helper are CropBox-relative top-left coordinates.  Conversion is required;
    page rotation does not affect IL boxes because those are unrotated.
    """
    values = _box_tuple(box)
    if values is None:
        return None
    crop_x, crop_y, media_y2 = _il_page_geometry(il_page)
    if media_y2 <= 0:
        return values
    return [
        round(values[0] - crop_x, 3),
        round(media_y2 - values[3] - crop_y, 3),
        round(values[2] - crop_x, 3),
        round(media_y2 - values[1] - crop_y, 3),
    ]


def _paragraph_text_bbox(paragraph: Any, il_page: Any = None) -> list[float] | None:
    """Union of a paragraph's laid-out line/character boxes after typesetting."""
    boxes: list[Any] = []
    for composition in getattr(paragraph, "pdf_paragraph_composition", ()) or ():
        for attribute in ("pdf_line", "pdf_same_style_characters", "pdf_formula",
                          "pdf_character"):
            owner = getattr(composition, attribute, None)
            if owner is None:
                continue
            box = getattr(owner, "box", None)
            if box is not None:
                boxes.append(box)
            for character in getattr(owner, "pdf_character", ()) or ():
                character_box = getattr(character, "box", None)
                if character_box is not None:
                    boxes.append(character_box)
    if not boxes:
        return _il_box_to_text_box(getattr(paragraph, "box", None), il_page)
    union = None
    for box in boxes:
        values = _il_box_to_text_box(box, il_page)
        if values is None:
            continue
        if union is None:
            union = list(values)
        else:
            union = [
                min(union[0], values[0]), min(union[1], values[1]),
                max(union[2], values[2]), max(union[3], values[3]),
            ]
    return union


def _paragraph_formula_boxes(paragraph: Any, il_page: Any) -> list[list[float]]:
    """Formula boxes are the rendered citation glyphs when text extraction fails."""
    boxes: list[list[float]] = []
    for composition in getattr(paragraph, "pdf_paragraph_composition", ()) or ():
        formula = getattr(composition, "pdf_formula", None)
        if formula is None:
            continue
        box = _il_box_to_text_box(getattr(formula, "box", None), il_page)
        if box is not None:
            boxes.append(box)
    return boxes


def _paragraph_layout_snapshot(
    document: Any, source_text_by_id: dict[int, str] | None = None
) -> dict[int, dict[str, Any]]:
    """Record source paragraph boxes before typesetting mutates them in place."""
    snapshots: dict[int, dict[str, Any]] = {}
    source_text_by_id = source_text_by_id or {}
    for page_index, page in enumerate(getattr(document, "page", ()) or ()):
        # create_il 筛选选译页但不重编号；page_number 是当前 PDF 的物理页号。
        physical_page = getattr(page, "page_number", None)
        if type(physical_page) is not int or physical_page < 0:
            physical_page = page_index
        for paragraph in getattr(page, "pdf_paragraph", ()) or ():
            if getattr(paragraph, "xobj_id", None) not in (None, 0):
                continue
            box = _il_box_to_text_box(getattr(paragraph, "box", None), page)
            if box is None:
                continue
            snapshots[id(paragraph)] = {
                "id": id(paragraph),
                "source_page": physical_page,
                "source_box": box,
                "source_text": _text_preview(
                    source_text_by_id.get(id(paragraph))
                    or getattr(paragraph, "unicode", "")
                ),
            }
    return snapshots


def _split_source_snapshot(document: Any) -> dict[int, dict[str, Any]]:
    """在排版改写段落框之前，记录全部段落的原文框（供分栏规划使用）。

    与 _paragraph_layout_snapshot 不同，这里不跳过 Form XObject 中的段落：
    有些 PDF（例如整页正文都放在 XObject 里的期刊排版）若跳过它们，版面 JSON
    将没有任何正文段落，规划只能整页回退。BabelDOC IL 中这些段落的框同样是
    页面坐标，因此按同一方式换算。
    """
    snapshots: dict[int, dict[str, Any]] = {}
    for page in getattr(document, "page", ()) or ():
        for paragraph in getattr(page, "pdf_paragraph", ()) or ():
            box = _il_box_to_text_box(getattr(paragraph, "box", None), page)
            if box is not None:
                snapshots[id(paragraph)] = {"source_box": box}
    return snapshots


def _link_paragraph_map(
    document: Any, snapshots: dict[int, dict[str, Any]], page_offset: int = 0
) -> dict[str, Any]:
    """合并原文/译文框；IL 物理页号加一次独立 PDF 分片的页偏移。"""
    paragraphs = []
    for page_index, page in enumerate(getattr(document, "page", ()) or ()):
        physical_page = getattr(page, "page_number", None)
        if type(physical_page) is not int or physical_page < 0:
            physical_page = page_index
        for paragraph_index, paragraph in enumerate(getattr(page, "pdf_paragraph", ()) or ()):
            snapshot = snapshots.get(id(paragraph))
            if snapshot is None:
                continue
            output_box = _il_box_to_text_box(getattr(paragraph, "box", None), page)
            if output_box is None:
                continue
            paragraphs.append({
                **snapshot,
                "source_page": snapshot["source_page"] + page_offset,
                "output_page": physical_page + page_offset,
                "output_box": output_box,
                "output_text_bbox": _paragraph_text_bbox(paragraph, page),
                "output_formula_boxes": _paragraph_formula_boxes(paragraph, page),
            })
    return {"version": 1, "paragraphs": paragraphs}


def _finite_or_none(value: Any) -> float | None:
    """把数值转为有限浮点数；非数值或 NaN/无穷返回 None。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _split_layout_pages(
    document: Any,
    snapshots: dict[int, dict[str, Any]],
    preserved_ids: set[int],
    page_offset: int = 0,
    marginal_ids: set[int] | None = None,
    skips: Counter[str] | None = None,
) -> list[dict[str, Any]]:
    """导出分栏双语合成所需的逐页版面（规格 §1）。

    段落 ``box`` 取排版前快照中的原文框，栏识别因此依据原始版式；
    ``output_box`` 是单语译文中的排版框，用于扩展跨栏裁框。
    此处坐标是 BabelDOC IL 页面坐标（左上原点、单位 pt）。BabelDOC 解析前会把
    MediaBox 归零并清除 CropBox，写出时再恢复，因此在合成前还要用
    ``_normalize_split_layout_geometry`` 按原 PDF 的页面几何换算；为此每页额外
    导出 ``il_top``（IL MediaBox 上边界 y2）。

    ``marginal`` 标记页眉、页脚、页码和版权戳（重复边缘行或戳记规则）；
    ``author`` 标记文档首页的作者信息块，规划时同一行带的作者块整体跨栏。
    跳过的元素按原因计入 ``skips``（缺少快照、无效版面框、页面尺寸无效），
    由调用方写入结构化日志，不静默部分完成。
    """
    marginal_ids = marginal_ids or set()
    skips = skips if skips is not None else Counter()
    pages: list[dict[str, Any]] = []
    for page_index, page in enumerate(getattr(document, "page", ()) or ()):
        width = height = il_top = 0.0
        try:
            crop = page.cropbox.box
            values = [_finite_or_none(v) for v in (crop.x, crop.y, crop.x2, crop.y2)]
            media_top = _finite_or_none(page.mediabox.box.y2)
        except AttributeError:
            values, media_top = [None], None
        if all(v is not None for v in values) and media_top is not None:
            width = values[2] - values[0]
            height = values[3] - values[1]
            il_top = media_top
        else:
            skips["invalid_page_geometry"] += 1
        paragraphs = []
        for paragraph_index, paragraph in enumerate(getattr(page, "pdf_paragraph", ()) or ()):
            snapshot = snapshots.get(id(paragraph))
            if snapshot is None:
                skips["missing_snapshot"] += 1
                continue
            output_box = _il_box_to_text_box(getattr(paragraph, "box", None), page)
            if output_box is None:
                # 译文框无效时只影响跨栏扩框，段落本身仍按原文框规划。
                skips["invalid_output_box"] += 1
            paragraphs.append({
                "index": paragraph_index,
                "box": snapshot["source_box"],
                "output_box": output_box,
                "label": _paragraph_layout_label(paragraph),
                "translated": id(paragraph) not in preserved_ids,
                "marginal": id(paragraph) in marginal_ids
                or _paragraph_is_marginal_or_stamp(paragraph, page),
                "author": _is_first_page_author_block(
                    paragraph, page_index + page_offset
                ),
            })
        layouts = []
        for layout in getattr(page, "page_layout", ()) or ():
            box = _il_box_to_text_box(getattr(layout, "box", None), page)
            if box is None:
                skips["invalid_layout_box"] += 1
                continue
            layouts.append({
                "box": box,
                "class": str(getattr(layout, "class_name", "") or ""),
            })
        pages.append({
            "index": page_index + page_offset,
            "width": round(width, 3),
            "height": round(height, 3),
            "il_top": round(il_top, 3),
            # IL 页面没有旋转信息；合成前由原 PDF 补上真实旋转角度。
            "rotation": 0,
            "paragraphs": paragraphs,
            "layouts": layouts,
        })
    return pages


class RequestCapExceeded(RuntimeError):
    """Raised before issuing a completion request beyond the configured cap."""

    kind = "request_cap"


_HTML_ERROR_MARKER = re.compile(r"<!doctype\s+html|<html\b|<script\b|<title\b", re.I)


def _provider_status(value: Any) -> int | None:
    candidates = [
        getattr(value, "status_code", None),
        getattr(value, "status", None),
        getattr(getattr(value, "response", None), "status_code", None),
        getattr(getattr(value, "response", None), "status", None),
    ]
    for candidate in candidates:
        try:
            status = int(candidate)
        except (TypeError, ValueError):
            continue
        if 100 <= status <= 599:
            return status
    return None


def _embedded_html_error(value: Any) -> str:
    """Find an HTML body stored on an HTTP exception or its response object."""
    candidates = [getattr(value, "body", None)]
    response = getattr(value, "response", None)
    if response is not None:
        candidates.extend(
            [
                getattr(response, "text", None),
                getattr(response, "content", None),
                getattr(response, "body", None),
            ]
        )
    for candidate in candidates:
        if candidate is None:
            continue
        if isinstance(candidate, bytes):
            candidate_text = candidate.decode("utf-8", errors="replace")
        else:
            candidate_text = str(candidate)
        if _HTML_ERROR_MARKER.search(candidate_text):
            return candidate_text
    return ""


def sanitize_provider_error(value: Any, status: int | None = None) -> str:
    """Replace HTML API error pages with a short, readable diagnostic."""
    text = str(value if value is not None else "").strip()
    is_html = bool(_HTML_ERROR_MARKER.search(text))
    if not is_html:
        embedded_html = _embedded_html_error(value)
        if embedded_html:
            text = (text + "\n" + embedded_html).strip()
            is_html = True
    status = status or _provider_status(value)
    if status is None:
        status_match = re.search(
            r"\b(?:HTTP(?:/\d(?:\.\d)?)?\s+|Error code:\s*|status(?:_code)?\s*[=: ]\s*)(\d{3})\b",
            text,
            re.I,
        )
        if status_match:
            status = int(status_match.group(1))
    if not is_html:
        return text

    title_match = re.search(r"<title\b[^>]*>(.*?)</title\s*>", text, re.I | re.S)
    title = ""
    if title_match:
        title = re.sub(r"<[^>]*>", " ", title_match.group(1))
        title = re.sub(r"<[^>]*>", " ", html.unescape(title))
        title = " ".join(title.split())

    request_id = ""
    element_match = re.search(
        r"<[^>]*\bid\s*=\s*(['\"]?)requestId\1[^>]*>(.*?)</[^>]+>",
        text,
        re.I | re.S,
    )
    if element_match:
        request_id = re.sub(r"<[^>]*>", " ", element_match.group(2))
        request_id = re.sub(r"<[^>]*>", " ", html.unescape(request_id))
        request_id = " ".join(request_id.split())
    if not request_id:
        request_match = re.search(
            r"\brequest[_ -]?id\s*[:=]\s*['\"]?([A-Za-z0-9._-]{5,})",
            text,
            re.I,
        )
        if not request_match:
            # Some error templates expose the ID only as an argument to a small
            # script call after referencing the requestId element.
            request_match = re.search(
                r"requestId.{0,250}?\b[A-Za-z_$][\w$]*\s*\(\s*['\"]([A-Za-z0-9._-]{5,})['\"]\s*\)",
                text,
                re.I | re.S,
            )
        if request_match:
            request_id = request_match.group(1)

    parts = []
    if status:
        parts.append(f"HTTP {status}")
    parts.append(title or "接口返回了网页错误")
    if request_id:
        parts.append(f"requestId: {request_id}")
    if status:
        return parts[0] + "：" + parts[1] + (f"（{parts[2]}）" if len(parts) > 2 else "")
    return "；".join(parts)


def estimate_output_tokens(
    source_tokens: int,
    expansion_factor: float = OUTPUT_EXPANSION_FACTOR,
    json_overhead_tokens: int = JSON_OUTPUT_OVERHEAD_TOKENS,
) -> int:
    """Estimate Chinese output as 1.6x BabelDOC input tokens plus JSON overhead."""
    return max(1, math.ceil(max(0, source_tokens) * expansion_factor + json_overhead_tokens))


def pack_items_by_output_budget(
    items: list[Any],
    max_output_tokens: int,
    token_counter: Any,
    expansion_factor: float = OUTPUT_EXPANSION_FACTOR,
    max_items: int | None = None,
) -> list[list[Any]]:
    """Greedily pack ordered items with 10% output headroom.

    With positive per-item estimates, ordered greedy packing produces the minimum
    number of contiguous batches while preserving document reading order.
    """
    budget = max(1, math.floor(max_output_tokens * (1 - OUTPUT_HEADROOM_RATIO)))
    item_limit = max(1, int(max_items)) if max_items is not None else None
    batches: list[list[Any]] = []
    current: list[Any] = []
    current_estimate = 0

    for item in items:
        estimate = estimate_output_tokens(
            token_counter(item), expansion_factor=expansion_factor
        )
        if current and (
            current_estimate + estimate > budget
            or (item_limit is not None and len(current) >= item_limit)
        ):
            batches.append(current)
            current = []
            current_estimate = 0
        current.append(item)
        current_estimate += estimate

    if current:
        batches.append(current)
    return batches


def merge_document_pending_items(
    pending_items: list[dict[str, Any]],
    requeued_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Put unconfirmed items back into the document queue in reading order."""
    unique_items: dict[int, dict[str, Any]] = {}
    for item in [*pending_items, *requeued_items]:
        paragraph = item.get("paragraph")
        key = id(paragraph) if paragraph is not None else id(item)
        unique_items[key] = item
    return sorted(
        unique_items.values(),
        key=lambda item: (
            item.get("position", (0, 0)),
            item.get("task_index", 0),
            item.get("paragraph_index", 0),
        ),
    )


def prepare_and_pack_items(
    items: list[dict[str, Any]],
    max_output_tokens: int,
    prepare: Any,
    token_counter: Any,
    expansion_factor: float = OUTPUT_EXPANSION_FACTOR,
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    """Prepare/filter items first, then estimate and pack the actual prompt text."""
    prepared_items = []
    for item in items:
        prepared = prepare(item)
        if not isinstance(prepared, (tuple, list)) or not prepared or prepared[0] is None:
            continue
        prepared_item = dict(item)
        prepared_item["prepared_result"] = prepared
        prepared_item["source_tokens"] = max(0, int(token_counter(prepared[0])))
        prepared_items.append(prepared_item)

    packed = pack_items_by_output_budget(
        prepared_items,
        max_output_tokens,
        lambda item: item["source_tokens"],
        expansion_factor=expansion_factor,
    )
    return prepared_items, packed


def update_expansion_factor(
    current_factor: float, input_tokens: int, output_tokens: int
) -> float:
    """Raise the estimate to the observed output/input ratio after truncation."""
    if input_tokens <= 0 or output_tokens <= 0:
        return current_factor
    return max(current_factor, output_tokens / input_tokens)


def call_translator_without_cache(
    instance: Any,
    text: str,
    rate_limit_params: Any = None,
    *,
    llm: bool,
    rate_limiter: Any = None,
) -> Any:
    """Call BabelDOC's translator directly so fallback text cannot be cached."""
    if rate_limiter is not None:
        rate_limiter.wait()
    method = instance.do_llm_translate if llm else instance.do_translate
    return method(text, rate_limit_params)


class RequestBudget:
    """Count completion attempts and update the request progress display."""

    def __init__(self, max_requests: int | None = None, on_update: Any = None) -> None:
        self.max_requests = math.inf if max_requests is None else max_requests
        self.requests = 0
        self.planned = 0
        self.on_update = on_update

    def _notify(self) -> None:
        if self.on_update:
            self.on_update(self.requests, self.planned)

    def set_planned(self, planned: int) -> None:
        self.planned = max(0, int(planned))
        self._notify()

    def reserve_request(self) -> None:
        if self.requests >= self.max_requests:
            raise RequestCapExceeded(
                f"已达到单篇请求上限 {self.max_requests} 次，已停止以免耗尽接口额度"
            )
        self.requests += 1
        self._notify()

    def add_additional_requests(self, count: int) -> None:
        """Include further queue requests in the live estimate."""
        self.planned += max(0, int(count))
        self._notify()


def request_once(budget: RequestBudget, operation: Any) -> Any:
    """Run one counted operation without retries, enforcing the cap before it starts."""
    budget.reserve_request()
    return operation()


TOKEN_LIMIT_PARAMETERS = ("max_tokens", "max_completion_tokens")
_SAMPLING_PARAMETERS = ("temperature", "top_p", "presence_penalty", "frequency_penalty")
_ADAPTABLE_PARAMETERS = TOKEN_LIMIT_PARAMETERS + _SAMPLING_PARAMETERS
_REJECTED_PARAMETER_PATTERNS = (
    re.compile(r"\bunsupported\s+parameter\s*:\s*['\"]?([a-z_]+)['\"]?", re.I),
    re.compile(r"['\"`]?([a-z_]+)['\"`]?\s+(?:parameter\s+)?(?:is\s+)?not\s+supported\b", re.I),
    re.compile(r"\bdoes\s+not\s+support\s+(?:the\s+)?(?:parameter\s+)?['\"]?([a-z_]+)['\"]?", re.I),
)


def _rejected_parameter(message: str) -> str | None:
    """Return only a parameter named as rejected, never one suggested instead."""
    for pattern in _REJECTED_PARAMETER_PATTERNS:
        match = pattern.search(message)
        if match and match.group(1) in _ADAPTABLE_PARAMETERS:
            return match.group(1)
    return None


def parameter_adaptation(error: Any) -> str | None:
    """How to reshape a request the provider rejected *before* processing it.

    Newer models reject ``max_tokens`` ("Use 'max_completion_tokens' instead")
    or sampling parameters such as ``temperature``; such a 400 costs no quota.
    Returns "max_completion_tokens", "max_tokens" or "drop_sampling", or None
    for any other error (which is never retried).
    """
    if _provider_status(error) != 400:
        return None
    body = getattr(error, "body", None)
    details = body.get("error", body) if isinstance(body, dict) else {}
    details = details if isinstance(details, dict) else {}
    param = str(details.get("param") or "")
    code = str(details.get("code") or "")
    message = " ".join(
        str(part) for part in (details.get("message"), str(error)) if part
    ).casefold()
    unsupported = "unsupported" in code or "unsupported" in message or "not supported" in message
    if not unsupported:
        return None
    # The structured field is authoritative. Message fallback must identify
    # the rejected name, not a replacement mentioned later in the same text.
    if param == "max_tokens":
        return "max_completion_tokens"
    if param == "max_completion_tokens":
        return "max_tokens"
    if param in _SAMPLING_PARAMETERS:
        return "drop_sampling"
    rejected = _rejected_parameter(message)
    if rejected == "max_tokens":
        return "max_completion_tokens"
    if rejected == "max_completion_tokens":
        return "max_tokens"
    if rejected in _SAMPLING_PARAMETERS:
        return "drop_sampling"
    return None


def create_completion_adapting(
    client: Any,
    request_state: dict[str, Any],
    token_limit: int,
    *,
    request_metadata: dict[str, Any] | None = None,
    api_key: str = "",
    **kwargs: Any,
) -> Any:
    """``client.chat.completions.create`` with the provider's parameter dialect.

    参数适配与短暂故障恢复均逐次计数、记录；已完成的批次不在此处重发。
    首次尝试由调用方 request_once 计数，其余网络尝试在这里计数。
    """
    attempts = 0
    retries = 0
    network_attempt = 0
    budget = request_state.get("request_budget")
    while True:
        call = dict(kwargs)
        if request_state.get("drop_sampling"):
            for name in _SAMPLING_PARAMETERS:
                call.pop(name, None)
        call[request_state.get("token_param", "max_tokens")] = token_limit
        # extra_body 由 SDK 最后合并，不能让它覆盖固定输出策略。
        if isinstance(call.get("extra_body"), dict):
            call["extra_body"] = {key: value for key, value in call["extra_body"].items() if key not in TOKEN_LIMIT_PARAMETERS}
        if network_attempt and budget is not None:
            budget.add_additional_requests(1)
            budget.reserve_request()
        network_attempt += 1
        response = None
        failure = None
        delay = 0
        notify_start = request_state.get("notify_request_start")
        if callable(notify_start):
            try:
                notify_start()
            except Exception:
                pass
        try:
            response = client.chat.completions.create(**call)
            return response
        except Exception as error:
            failure = error
            # The final independent-fragment rescue is one network attempt,
            # including errors that normally trigger adaptation or recovery.
            if (request_metadata or {}).get("phase") == "fragment_group_split_retry":
                raise
            adaptation = parameter_adaptation(error)
            if adaptation is not None and attempts < 2:
                attempts += 1
                if adaptation == "drop_sampling":
                    if request_state.get("drop_sampling"):
                        raise
                    request_state["drop_sampling"] = True
                else:
                    if request_state.get("token_param") == adaptation:
                        raise
                    request_state["token_param"] = adaptation
                request_state.setdefault("parameter_adaptations", []).append(adaptation)
            elif retries < 2 and temporary_request_error(error):
                delay = (2, 4)[retries]
                retries += 1
            else:
                raise
        finally:
            usage = getattr(response, "usage", None)
            choices = getattr(response, "choices", None)
            record = dict(request_metadata or {"phase": "main", "item_count": 0})
            record.update({
                "event": "request",
                "request_index": budget.requests if budget is not None else network_attempt,
                "token_param": next(name for name in TOKEN_LIMIT_PARAMETERS if name in call),
                "max_output_tokens": token_limit,
                "actual_output_tokens": getattr(usage, "completion_tokens", None),
                "finish_reason": getattr(choices[0], "finish_reason", None) if choices else None,
            })
            if failure is not None:
                record["error"] = log_safe_error(failure, api_key)
                record["provider_message"] = provider_message_for_log(failure, api_key, "")
                record["status_code"] = _provider_status(failure)
            _write_job_log(request_state, record, api_key)
            notify_finish = request_state.get("notify_request_finish")
            if callable(notify_finish):
                try:
                    notify_finish()
                except Exception:
                    pass
        if delay:
            _write_job_log(request_state, {"event": "request_retry", "delay_seconds": delay,
                                          "request_index": budget.requests if budget else None}, api_key)
            # Zotero 取消会终止本进程，等待期间同样立即生效。
            time.sleep(delay)


def temporary_request_error(error: Exception) -> bool:
    """只恢复明确的短暂故障；余额、鉴权、配置错误立即失败。"""
    import openai

    body = getattr(error, "body", None)
    details: dict[str, Any] = {}
    if isinstance(body, dict):
        inner = body.get("error", body)
        if isinstance(inner, dict):
            details = inner
        elif isinstance(inner, str):
            # 部分网关直接以纯文本返回 "Insufficient balance"。
            details = {"message": inner}
    elif isinstance(body, str):
        details = {"message": body}
    diagnostic = " ".join(
        str(part or "")
        for part in (
            details.get("code"),
            details.get("type"),
            details.get("message"),
            "" if isinstance(error, openai.APIConnectionError) else str(error),
        )
    ).casefold()
    if any(marker in diagnostic for marker in (
        "insufficient_quota", "insufficient quota", "insufficient_balance",
        "insufficient balance", "quota_exceeded", "quota exceeded",
        "quota exhausted", "exceeded your current quota", "out of credits",
        "billing", "credit balance", "balance", "余额", "欠费", "配额耗尽",
    )):
        return False
    if isinstance(error, openai.APIConnectionError):
        return True
    status = _provider_status(error)
    return status in (408, 409, 429) or (status is not None and 500 <= status <= 599)


def _failed_json_items(
    items: list[dict[str, Any]], message: str
) -> list[dict[str, Any]]:
    """Return a valid, aligned batch that keeps each failed item's source text."""
    failed = []
    for index, item in enumerate(items):
        source = item.get("input", "")
        failed.append(
            {
                "id": item.get("id", index),
                "output": source if isinstance(source, str) else "",
                "_ztf_failed": message,
            }
        )
    return failed


_LOG_ERROR_MAX_CHARS = 160
# Provider errors: fixed summary. Reasons: our own messages, which may have a
# provider detail appended, so they are bounded and cut before any body.
_LOG_ERROR_FIELDS = ("error",)
_LOG_REASON_FIELDS = ("reason", "repair_reason")


def _bounded_log_reason(value: Any, api_key: str) -> str:
    text = _mask_api_key(" ".join(str(value if value is not None else "").split()), api_key)
    body_start = re.search(r"[\[{<]", text)
    if body_start:
        text = text[: body_start.start()].rstrip(" -:;；，,") + " …"
    return text[:_LOG_ERROR_MAX_CHARS]


def _api_key_variants(api_key: str) -> list[str]:
    """The key as it may appear after JSON, repr or URL escaping by an SDK or server."""
    if not api_key:
        return []
    variants = {
        api_key,
        json.dumps(api_key)[1:-1],
        repr(api_key)[1:-1],
        api_key.replace("/", "\\/"),
    }
    try:
        from urllib.parse import quote

        variants.add(quote(api_key, safe=""))
    except Exception:
        pass
    return sorted((variant for variant in variants if variant), key=len, reverse=True)


def _mask_api_key(text: str, api_key: str) -> str:
    for variant in _api_key_variants(api_key):
        text = text.replace(variant, "[已隐藏]")
    return re.sub(r"(?i)\b(bearer)\s+\S+", r"\1 [已隐藏]", text)


_LOG_SAFE_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9._:-]{1,80}")
_LOG_FREE_TEXT_MAX_CHARS = 80


def _safe_log_identifier(value: Any, api_key: str) -> str:
    """An id/type/code value, redacted, kept only if it looks like an identifier."""
    if not isinstance(value, str) or not value:
        return ""
    masked = _mask_api_key(value, api_key)
    if masked != value or not _LOG_SAFE_IDENTIFIER_RE.fullmatch(masked):
        # Anything that contained the key or is not a plain identifier may be
        # an echo of request content; record that it existed, not its value.
        return "[omitted]"
    return masked


def _provider_error_message(value: Any) -> str:
    """The provider's own error message (OpenAI-style body), if any."""
    body = getattr(value, "body", None)
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict):
            message = error.get("message") or error.get("msg") or error.get("detail")
            if isinstance(message, str):
                return message
        elif isinstance(error, str):
            return error
    message = getattr(value, "message", None)
    return message if isinstance(message, str) else ""


# Fixed diagnostic categories. The provider's own wording is never logged:
# even a short excerpt can be document text echoed back, so only the
# category that matched is recorded.
_PROVIDER_MESSAGE_CATEGORIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("quota_or_rate_limit", re.compile(r"rate.?limit|too many requests|quota|insufficient|balance|余额|额度|限流|次数", re.I)),
    ("context_or_max_tokens", re.compile(r"max_tokens|max_completion_tokens|context.?length|maximum context|too long|token limit", re.I)),
    ("model_unavailable", re.compile(r"model.{0,40}(?:not found|does not exist|not support|unavailable|invalid)|no such model|模型.{0,10}(?:不存在|不支持)", re.I)),
    ("authentication", re.compile(r"api.?key|unauthori[sz]ed|authenticat|permission|forbidden|鉴权|令牌", re.I)),
    ("json_mode_unsupported", re.compile(r"response_format|json_object|json mode", re.I)),
    ("content_filtered", re.compile(r"content.?(?:policy|filter|management)|moderation|safety|sensitive|违规|审核", re.I)),
    ("timeout", re.compile(r"time(?:d)?.?out|超时", re.I)),
    ("invalid_request", re.compile(r"invalid|bad request|malformed|parameter|参数", re.I)),
)


def provider_message_for_log(value: Any, api_key: str, request_text: str) -> str:
    """A fixed diagnostic category for the provider's error message, or "".

    Free text from the provider is never logged (a 24-char echo test cannot
    prove a message is not document text); instead the message is classified
    into one of a few allow-listed categories. ``api_key`` and ``request_text``
    are accepted for interface stability; nothing from them is returned.
    """
    del api_key, request_text
    message = _provider_error_message(value)
    if not message:
        return ""
    for category, pattern in _PROVIDER_MESSAGE_CATEGORIES:
        if pattern.search(message):
            return category
    return "unclassified"


def log_safe_error(value: Any, api_key: str = "") -> str:
    """Controlled, bounded error summary for the diagnostics log.

    Provider responses may echo the request (document text, headers, key), in
    any field. Only a fixed summary is logged: HTTP status, identifier-shaped
    type/code/request id, and — for transport errors without an HTTP status
    and without any body — a short redacted message such as "Connection error.".
    Every value is redacted before it is combined or truncated.
    """
    status = _provider_status(value) if not isinstance(value, str) else None
    raw = _mask_api_key(str(value if value is not None else ""), api_key)
    if status is None:
        status_match = re.search(
            r"\b(?:HTTP(?:/\d(?:\.\d)?)?\s+|Error code:\s*|status(?:_code)?\s*[=: ]\s*)(\d{3})\b",
            raw,
            re.I,
        )
        if status_match:
            status = int(status_match.group(1))

    parts: list[str] = []
    if status:
        parts.append(f"HTTP {status}")
    for attribute in ("type", "code"):
        detail = _safe_log_identifier(getattr(value, attribute, None), api_key)
        if detail:
            parts.append(f"{attribute}={detail}")
    request_id = _safe_log_identifier(getattr(value, "request_id", None), api_key)
    if request_id:
        parts.append(f"request_id={request_id}")
    if _HTML_ERROR_MARKER.search(raw) or _embedded_html_error(value):
        # The HTML summary keeps only the page title and its request id.
        parts.append(_mask_api_key(sanitize_provider_error(value, status), api_key))
    elif status is None:
        first_line = next((line.strip() for line in raw.splitlines() if line.strip()), "")
        body_like = bool(re.search(r"[\[{<]", first_line))
        if first_line and not body_like and len(first_line) <= _LOG_FREE_TEXT_MAX_CHARS:
            parts.append(first_line)
        elif first_line:
            parts.append("provider error body omitted")
    if not isinstance(value, str):
        parts.append(type(value).__name__)
    text = "; ".join(part for part in parts if part) or "error"
    return text[:_LOG_ERROR_MAX_CHARS]


_PLACEHOLDER_DIAGNOSTIC_MAX_CHARS = 40


def _truncate_placeholder_diagnostics(record: Any) -> Any:
    """Shorten placeholder issue values for the log — after redaction, so a key
    inside a returned tag is masked in full before anything is cut."""
    def shorten(issues: Any) -> Any:
        if not isinstance(issues, list):
            return issues
        return [
            {
                key: value[:_PLACEHOLDER_DIAGNOSTIC_MAX_CHARS] if isinstance(value, str) else value
                for key, value in issue.items()
            }
            if isinstance(issue, dict)
            else issue
            for issue in issues
        ]

    if isinstance(record, dict):
        if "placeholder_issues" in record:
            record["placeholder_issues"] = shorten(record["placeholder_issues"])
        checks = record.get("checks")
        if isinstance(checks, dict) and "placeholder_issues" in checks:
            checks["placeholder_issues"] = shorten(checks["placeholder_issues"])
    return record


def _write_job_log(request_state: dict[str, Any], value: dict[str, Any], api_key: str = "") -> None:
    """Append one redacted JSONL record without allowing diagnostics to break translation."""
    log_path = request_state.get("job_log_path")
    if not log_path:
        return
    try:
        record = dict(value)
        for field in _LOG_ERROR_FIELDS:
            if record.get(field) is not None:
                record[field] = log_safe_error(str(record[field]), api_key)
        for field in _LOG_REASON_FIELDS:
            if record.get(field) is not None:
                record[field] = _bounded_log_reason(record[field], api_key)
        record.setdefault("timestamp", datetime.datetime.now(datetime.timezone.utc).isoformat())
        safe_record = _truncate_placeholder_diagnostics(_redact_payload(record, api_key))
        with open(str(log_path), "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(safe_record, ensure_ascii=False, default=str) + "\n")
    except Exception:
        # A full disk or an unavailable profile path must not abort the PDF job.
        return


def _text_preview(value: Any, api_key: str = "") -> str:
    # Redact before truncating so a key straddling the cut cannot leak in part.
    text = _mask_api_key(" ".join(str(value or "").split()), api_key)
    return text[:80]


def _expected_placeholder_counts(translate_input: Any) -> dict[str, int]:
    expected = Counter(
        getattr(translate_input, "original_placeholder_tokens", {}) or {}
    )
    placeholder_counts: Counter[str] = Counter()
    for placeholder in getattr(translate_input, "placeholders", ()) or ():
        token = getattr(placeholder, "placeholder", None)
        if token:
            placeholder_counts[token] += 1
        for attribute in ("left_placeholder", "right_placeholder"):
            token = getattr(placeholder, attribute, None)
            if token:
                placeholder_counts[token] += 1
    for token, count in placeholder_counts.items():
        expected[token] = max(expected[token], count)
    return {str(token): int(count) for token, count in expected.items() if count > 0}


def _active_translator_token_counter(
    request_state: dict[str, Any], fallback: Any = len
) -> Any:
    translator = request_state.get("active_llm_translator")
    token_counter = getattr(translator, "calc_token_count", None)
    return token_counter if callable(token_counter) else fallback


def _canonical_placeholder_token(token: str) -> str:
    """Identify BabelDOC markers semantically, allowing harmless tag spacing/case."""
    if _STYLE_CLOSE_PLACEHOLDER_RE.fullmatch(token):
        return "style-close"
    if _STYLE_OPEN_PLACEHOLDER_RE.fullmatch(token):
        match = _STYLE_OPEN_SUPPORTED_RE.fullmatch(token)
        if match:
            return "style-open:" + match.group("id").strip().casefold()
        # BabelDOC 0.6.4 only restores the exact single-quoted opener. Keep
        # other syntactically similar tags distinct so validation rejects them.
        style_id = _STYLE_ID_RE.search(token)
        if style_id:
            identifier = next(
                value for value in style_id.groupdict().values() if value is not None
            )
            return "unsupported-style-open:" + identifier.strip().casefold()
    formula_match = _FORMULA_PLACEHOLDER_RE.fullmatch(token)
    if formula_match:
        return "formula:v" + formula_match.group("id")
    return "literal:" + token


def _normalized_verbatim_parts(text: str) -> tuple[tuple[str, str], ...]:
    """Normalize whitespace and BabelDOC placeholders for an echo comparison."""
    parts: list[tuple[str, str]] = []
    start = 0
    for match in _PLACEHOLDER_TOKEN_RE.finditer(text):
        plain_text = " ".join(text[start : match.start()].split())
        if plain_text:
            parts.append(("text", plain_text))
        parts.append(("placeholder", _canonical_placeholder_token(match.group(0))))
        start = match.end()
    plain_text = " ".join(text[start:].split())
    if plain_text:
        parts.append(("text", plain_text))
    return tuple(parts)


def _is_verbatim_output(source: Any, translated: Any) -> bool:
    return (
        isinstance(source, str)
        and isinstance(translated, str)
        and _normalized_verbatim_parts(source) == _normalized_verbatim_parts(translated)
    )


_CJK_PUNCT_AFTER_COMMA_RE = re.compile(r",(\s*)([，；。！？、])")
_DUPLICATE_CJK_PUNCT_RE = re.compile(r"([，；。！？、])\1+")


def _normalize_translated_punctuation(text: Any) -> Any:
    """Remove an English comma left before Chinese punctuation.

    The model sometimes returns "[0, 1], ；" / "[0, 1], ，": the bracket keeps
    its ASCII comma, then a Chinese comma/semicolon follows.  Only the
    comma immediately followed by CJK punctuation is removed; decimals,
    citation clusters and English lists keep their commas.
    """
    if not isinstance(text, str) or not text:
        return text
    normalized = _CJK_PUNCT_AFTER_COMMA_RE.sub(r"\2", text)
    return _DUPLICATE_CJK_PUNCT_RE.sub(r"\1", normalized)


def _apply_translation_output(
    source: Any,
    translated: Any,
    writeback: Any,
    *,
    model_output: Any = None,
) -> tuple[str, Any]:
    """Skip BabelDOC writeback for a canonical echo; otherwise apply it."""
    comparison_output = translated if model_output is None else model_output
    if _is_verbatim_output(source, comparison_output):
        return "kept_verbatim", False
    return "translated", writeback()


def _fragment_group_output_issues(
    input_items: list[dict[str, Any]],
    output_items: list[dict[str, Any]],
    token_counter: Any,
    expected_group_sizes: dict[str, int],
    group_outcomes: dict[str, dict[str, tuple[dict[str, Any], dict[str, Any]]]] | None = None,
    member_keys_by_item_id: dict[str, str] | None = None,
    member_qualities: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Accumulate fragment outcomes across requests and reject only actual failures."""
    if group_outcomes is None:
        group_outcomes = {}
    if member_keys_by_item_id is None:
        member_keys_by_item_id = {}
    outputs_by_id = {
        str(item.get("id")): item
        for item in output_items
        if isinstance(item, dict) and item.get("id") is not None
    }
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in input_items:
        group_id = str(item.get("fragment_id") or "")
        if group_id:
            groups.setdefault(group_id, []).append(item)

    issues: dict[str, str] = {}
    for group_id, items in groups.items():
        failed = False
        for item in items:
            output = outputs_by_id.get(str(item.get("id")), {})
            translated = output.get("output")
            if output.get("_ztf_deferred"):
                # Continuation repacking will submit this item again; it is not
                # a missing translation outcome yet.
                continue
            member_key = member_keys_by_item_id.get(
                str(item.get("id")), str(item.get("id", ""))
            )
            quality = (
                {"usable": False, "reason": str(output["_ztf_failed"]),
                 "checks": {"non_empty": False}}
                if output.get("_ztf_failed") else validate_translation_output(
                    str(item.get("input", "")), translated, item, token_counter
                )
            )
            if member_qualities is not None:
                member_qualities[member_key] = quality
            if not quality["usable"]:
                failed = True
                continue
            stored_input = dict(item)
            stored_output = dict(output)
            stored_input["id"] = member_key
            stored_output["id"] = member_key
            group_outcomes.setdefault(group_id, {})[member_key] = (
                stored_input,
                stored_output,
            )
        if failed:
            issues[group_id] = "关联片段中存在空白或无效译文，已合并补译整组。"
            continue

        outcomes = group_outcomes.get(group_id, {})
        expected_size = expected_group_sizes.get(group_id, len(outcomes))
        if len(outcomes) < expected_size:
            continue
        # A complete group is accepted based on its per-item checks above.
        # Short fragments can legitimately expand, so output length alone does
        # not indicate that the model merged neighboring content.
    return issues


def _link_fragment_items(entries: list[tuple[dict[str, Any], Any, dict[str, Any]]]) -> None:
    """Point continues_in/continued_from at the sibling's item id in this request.

    ``entries`` holds (request item, paragraph key, metadata) for one request.
    The metadata carries the fragment group and the sibling's paragraph key;
    when the sibling is not part of the same request (main-pass split or a
    repair batch boundary), the link is omitted and only the part is stated.
    """
    item_id_by_key = {key: item.get("id") for item, key, _ in entries}
    for item, _key, metadata in entries:
        for field in ("continues_in", "continued_from", "fragment_part"):
            item.pop(field, None)
        if not metadata.get("fragment"):
            continue
        item["fragment_id"] = str(metadata.get("fragment_id"))
        part = metadata.get("fragment_part")
        if part:
            item["fragment_part"] = part
        sibling_id = item_id_by_key.get(metadata.get("fragment_sibling_paragraph"))
        if sibling_id is None:
            continue
        item["continues_in" if part == "first" else "continued_from"] = sibling_id


def _is_fragment_item(item: dict[str, Any]) -> bool:
    return bool(
        item.get("fragment_id") or item.get("continues_in") or item.get("continued_from")
    )


# The first-page author-block rule requires an e-mail address as evidence.
_EMAIL_EVIDENCE_PATTERN = r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\}\s*@\s*[\w.-]+"
_EMAIL_EVIDENCE_RE = re.compile(_EMAIL_EVIDENCE_PATTERN)


_PROSE_MIN_LOWERCASE_WORDS = 4

# 已识别的应译角色：标题、摘要、图表标题与表头。它们即使很短也必须翻译，
# 只允许真正的缩写/标识符原样返回（见 _title_verbatim_allowed）。
_MUST_TRANSLATE_LAYOUT_LABELS = {
    "title", "doc_title", "document_title", "paragraph_title", "section_title",
    "heading", "abstract", "figure_caption", "table_caption", "table_header",
    "index_terms", "keywords",
}
# 正文段落：不能靠“小写词少于四个”放行回显，只允许名称/标识符原样保留。
_BODY_LAYOUT_LABELS = {
    "text", "plain_text", "paragraph_hybrid", "body", "body_text",
    "paragraph", "list", "list_item", "footnote", "note",
}
# 句子标记：正文出现这些词时，即使很短也按句子处理。
_SENTENCE_MARKERS = {
    "the", "we", "our", "this", "that", "these", "those", "it", "its",
    "is", "are", "was", "were", "be", "been", "has", "have", "can", "will",
    "not", "which", "while", "than", "then", "they", "their",
}
# 名称连接词：允许出现在机构、期刊、元数据等合法名称中。
_NAME_CONNECTORS = {
    "of", "and", "or", "for", "with", "to", "in", "on", "by", "from", "as",
    "at", "via", "using", "based", "received", "revised", "accepted",
}


def _normalized_layout_label(layout_label: Any) -> str:
    return str(layout_label or "").strip().lower().replace(" ", "_")


def _verbatim_identifier_like(text: str) -> bool:
    """名称、缩写、数字、链接等可以原样保留；普通英文句子返回 False。"""
    original_tokens = (text or "").split()
    # 每个词都带 BabelDOC 占位符时（"mean{v1} variance{v2}"），它是公式/数据
    # 列表而不是英文句子，必须原样保留。
    if original_tokens and all(
        _PLACEHOLDER_TOKEN_RE.search(token) for token in original_tokens
    ):
        return True
    plain = _PLACEHOLDER_TOKEN_RE.sub(" ", text or "").strip()
    if not plain:
        return False
    if re.search(r"[\u3400-\u9fff]", plain):
        return True
    if _URL_EMAIL_DOMAIN_RE.fullmatch(plain):
        return True
    tokens = [
        token.strip(",;:()[]\"'!?")
        for token in plain.split()
        if token.strip(",;:()[]\"'!?")
    ]
    if len(tokens) <= 1:
        # 正文单个词只有术语/标识符/链接可以原样保留；Security、Adaboost
        # 这类普通单词必须翻译，不能因“只有一个词”而放过。
        # _term_like_source 定义在本函数之后，调用发生在模块加载完成后。
        return _term_like_source(plain, "body")
    lowered = [token.casefold() for token in tokens]
    # 代词/系动词/冠词是句子标记；of/on/for 等连接词仍可属于合法名称。
    if any(word in _SENTENCE_MARKERS for word in lowered):
        return False
    # 名称样：首词大写（"Department of Computer Science"、IEEE Transactions on …、
    # Manuscript received …），或每个词都是大写/数字/符号。
    if tokens[0][0].isupper():
        return True
    return all(
        token[0].isupper() or re.search(r"[0-9\-_/.]", token)
        for token in tokens
    )


def _title_verbatim_allowed(text: str) -> bool:
    """已识别标题只允许缩写/标识符/专名原样返回。"""
    plain = _PLACEHOLDER_TOKEN_RE.sub(" ", text or "").strip()
    if not plain:
        return False
    if re.search(r"[\u3400-\u9fff]", plain):
        return True
    if _URL_EMAIL_DOMAIN_RE.fullmatch(plain):
        return True
    tokens = [
        token.strip(",;:()[]\"'!?")
        for token in plain.split()
        if token.strip(",;:()[]\"'!?")
    ]
    if not tokens:
        return False

    def identifier_like(token: str) -> bool:
        if re.fullmatch(r"[A-Z]{2,6}[a-z]?", token):  # HTTP, IEEE, LLMs
            # 全大写变体不能绕过标题词表：METHOD、RESULT 等必须翻译。
            return token.casefold() not in _TRANSLATABLE_TITLE_WORDS
        if re.search(r"[0-9]", token):  # CIC-IDS-2017, GPT-4, 754
            return True
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+", token):
            return True  # BERT-based, CIC-IDS
        if re.match(r"[A-Z][a-z]+[A-Z]", token):  # ChangeMamba
            return True
        if token.casefold() in _NAME_CONNECTORS:  # Transactions on …
            return True
        return False

    return all(identifier_like(token) for token in tokens)


def verbatim_output_allowed(text: str, layout_label: str = "") -> bool:
    """Whether text may stay as it is (names, author/affiliation lines, labels,
    identifiers, links). 正文与已识别标题不按词数放行；未知角色保留旧的
    短标签启发式，但明显以句号结尾的多词文本仍视为句子。"""
    label = _normalized_layout_label(layout_label)
    if label == "table_header":
        # A confirmed table header has general meaning. An unchanged label is
        # an untranslated header, not a name to preserve; only source text that
        # is already Chinese (or has no letters at all) may stay as it is.
        plain = _PLACEHOLDER_TOKEN_RE.sub(" ", text or "").strip()
        if not plain:
            return False
        if re.search(r"[㐀-鿿]", plain):
            return True
        return not re.search(r"[A-Za-z]", plain)
    if label in _MUST_TRANSLATE_LAYOUT_LABELS:
        return _title_verbatim_allowed(text)
    if label in _BODY_LAYOUT_LABELS:
        return _verbatim_identifier_like(text)
    if _verbatim_identifier_like(text):
        return True
    plain = _PLACEHOLDER_TOKEN_RE.sub(" ", text or "").strip()
    # Count raw tokens: one carrying a placeholder ("mean{v1}") is not a word.
    # A trailing full stop ends a sentence ("design.") unless the word is a
    # short abbreviation ("avg.", "std.", "min.", "max."), which never counts.
    lowercase = []
    for token in plain.split():
        word = token.strip(",;:()[]\"'!?")
        if word.endswith(".") and not word.endswith(".."):
            word = word[:-1]
            if len(word) < 4:
                continue
        if re.fullmatch(r"[a-z]+(?:['’-][a-z]+)*", word):
            lowercase.append(word)
    if len(plain.split()) >= 2 and re.search(r"[.!?]\s*$", plain):
        return False
    return len(lowercase) < _PROSE_MIN_LOWERCASE_WORDS


# 术语/标识符：不含普通英文句子的短文本，模型原样返回时可以保留原文。
# 这些词是常见可译标题，不能因为“全大写”或“单个词”而放过。
_TRANSLATABLE_TITLE_WORDS = {
    "abstract", "introduction", "conclusion", "keywords", "references",
    "acknowledgements", "acknowledgment", "appendix", "table", "figure",
    "section", "results", "discussion", "methods",
    # 常见标题/小标题词：全大写变体同样必须翻译，不能按缩写保留。
    "method", "result", "security", "overview", "analysis", "evaluation",
    "performance", "experiments", "dataset", "datasets", "attack", "attacks",
    "model", "models", "data", "system", "systems", "approach", "framework",
    # 与表头黑名单重叠的标题词：即使被识别为 title，全大写变体也必须翻译。
    "year", "title", "task", "rank", "number",
}
_TERM_ABBREVIATIONS = {
    "http", "https", "ftp", "doi", "auc", "url", "uri", "api", "cpu", "gpu",
    "ram", "ids", "ml", "ai", "llm", "pdf", "html", "css", "xml", "json",
    # 表格指标缩写：同时出现在表头黑名单里，但仍应原样保留。
    "roc", "tpr", "fpr", "tp", "fp", "tn", "fn",
}
# 通用表头词具有可译含义，不能因为“单个首字母大写的短词”被当作术语保留。
# 仅用于 table_header / table_body 的宽松回退；标题、正文只允许紧标识符。
# 多词条目按归一化后的整串匹配（"network traffic"、"machine learning"）。
_TRANSLATABLE_TABLE_HEADERS = {
    "label", "labels", "feature", "features", "weight", "network", "traffic",
    "email", "browser", "other", "method", "methods", "precision", "recall",
    "accuracy", "class", "value", "count", "total", "size", "length", "type",
    "name", "description", "result", "score", "rate", "time", "date", "status",
    "category", "group", "sample", "dataset", "attack", "normal", "training",
    "testing", "model", "data", "source", "target", "auc", "roc", "tpr", "fpr",
    "tp", "fp", "tn", "fn",
    # 常见表头（含多词整串）：单个首字母大写的短词不再一律视为术语。
    "year", "years", "title", "titles", "authors", "author", "number",
    "numbers", "task", "tasks", "rank", "pages", "page", "volume", "issue",
    "journal", "conference", "booktitle", "publisher", "address", "edition",
    "chapter", "chapters", "section", "sections", "figure", "figures", "note",
    "notes", "network traffic", "machine learning", "attack type", "day",
    "days", "hour", "hours", "percentage", "percent",
    # 单令牌的常见通用表头/数值词；模型原样返回时必须继续翻译，
    # 不能被后面的单令牌专名回退当成姓名或标识符放过。
    "average", "avg", "mean", "median", "std", "deviation", "minimum",
    "maximum", "min", "max", "sum", "filtered", "unfiltered", "scenario",
    "scenarios", "detector", "detectors", "alert", "alerts", "phase",
    "phases", "reduction", "increase", "decrease", "ratio", "proportion",
    "total", "totals", "count", "counts", "group", "groups", "class",
    "classes", "category", "categories", "value", "values", "type", "types",
    "name", "names", "source", "target", "result", "results", "score",
    "scores", "description", "status", "analysis", "evaluation",
    "experiment", "experiments", "training", "testing", "threshold",
    # 常见通用表头/网络与指标词：避免全小写专名回退把它们静默保留。
    "sensor", "sensors", "device", "devices", "protocol", "protocols",
    "latency", "host", "hosts", "user", "users", "event", "events", "flow",
    "flows", "packet", "packets", "port", "ports", "node", "nodes", "client",
    "server", "request", "requests", "response", "responses", "message",
    "messages", "session", "sessions", "connection", "connections",
    "bandwidth", "throughput", "timestamp", "input", "output", "process",
    "layer", "layers", "application", "parameter", "parameters",
}
# 句子标点与中文标点：出现任一字符就按句子/标题处理，不按术语保留。
_SENTENCE_PUNCTUATION_RE = re.compile(
    r"[.\[\]!?;:]|[\u3001\u3002\uff01\uff1f\uff1b\uff1a\uff0c"
    r"\u201c\u201d\u2018\u2019\uff08\uff09\u3010\u3011\u2014\u2026]"
)
# 纯数值/百分比/区间（12.7%、0.912、1,024、3–5、±0.3）不是英文句子，
# 句点在其中只是小数或千分位分隔符；必须原样保留，不计为未翻译。
_NUMERIC_VERBATIM_RE = re.compile(
    r"[+\-\u2212\u2013\u2014~±]?[0-9]"
    r"[0-9\s.,%+\-\u2212\u2013\u2014/()~×±eE]*"
)
# 表头/标题常带显著性、脚注标记（Method*、YEAR†、Label‡、Recall#）。
# 查词表与宽松回退前先剥离尾随标记，否则通用表头会漏过黑名单。
_TRAILING_MARKER_CHARS = "*\u2020\u2021#"


def _strip_trailing_markers(text: str) -> str:
    """Remove trailing significance/footnote markers from a label."""
    return str(text or "").rstrip(_TRAILING_MARKER_CHARS).strip()


# 表头单元格经常直接放人名、检测器名或作者姓（harrison、russellmitchell、
# wardbeck）。这些单令牌不是普通英文单词，模型原样返回时不应判为未翻译。
# 由于没有词典，这里用“功能词黑名单 + 英文构词后缀”做保守回退；真正的
# 兜底仍是 runner 收尾的降级输出（保留原文 + 警告），不会整篇失败。
_COMMON_ENGLISH_FUNCTION_WORDS = {
    "a", "an", "the", "and", "or", "nor", "but", "if", "then", "than",
    "as", "at", "by", "for", "from", "in", "into", "of", "on", "onto",
    "to", "with", "without", "via", "per", "vs", "versus", "about",
    "above", "below", "between", "during", "after", "before", "under",
    "over", "through", "within", "across", "against", "among", "around",
    "is", "are", "was", "were", "be", "been", "being", "am", "do", "does",
    "did", "has", "have", "had", "can", "could", "may", "might", "must",
    "shall", "should", "will", "would", "it", "its", "this", "that",
    "these", "those", "we", "our", "us", "they", "their", "them", "he",
    "she", "his", "her", "you", "your", "i", "not", "no", "all", "any",
    "each", "every", "both", "few", "more", "most", "other", "some",
    "such", "only", "own", "same", "so", "too", "very", "just", "also",
}
# 英文构词后缀：命中即视为普通英文词，不按专名保留。
_PROPER_NAME_SUFFIX_RE = re.compile(
    r"(?:tion|sion|ing|ed|ly|ment|ness|ity|ies|ive|ous|able|ible|al|ic|"
    r"age|ance|ence|ate|ise|ize|ary|ory)$",
    re.IGNORECASE,
)


def _proper_noun_like_token(token: str) -> bool:
    """Whether a lone *all-lowercase* table token is plausibly a proper name.

    Deliberately conservative: only all-lowercase tokens are eligible (capitalized
    short words already have their own older fallback; longer capitalized words
    must translate). The token must be a short Latin token, not a known
    translatable header/title word, not an abbreviation, not a common English
    function word, and neither the token nor its naive singular may carry a
    common English derivational suffix. Genuine misses only cost a warning
    because the runner now degrades instead of failing the whole document.
    """
    if not re.fullmatch(r"[A-Za-z][A-Za-z'’-]{2,29}", token):
        return False
    if not token.islower():
        return False
    folded = token.casefold()
    if folded in _TERM_ABBREVIATIONS:
        return False
    if folded in _COMMON_ENGLISH_FUNCTION_WORDS:
        return False
    singular = folded[:-1] if folded.endswith("s") and len(folded) > 3 else folded
    candidates = {folded, singular}
    if candidates & (_TRANSLATABLE_TITLE_WORDS | _TRANSLATABLE_TABLE_HEADERS):
        return False
    for candidate in candidates:
        if _PROPER_NAME_SUFFIX_RE.search(candidate):
            return False
    return True


def _term_like_source(source: Any, layout_label: str = "") -> bool:
    """术语、缩写、标识符或编号：模型原样返回时无需翻译。

    基础规则：不含中文；长度不超过 40；纯数值/百分比直接放行；无句子
    标点；单词数不超过 2。词表匹配与宽松回退前先剥离尾随标记（*、†、‡、#）。

    判定顺序（前两条优先于全大写快捷）：
    1. 单个词命中 _TRANSLATABLE_TITLE_WORDS：METHOD、RESULT、YEAR 等
       可译标题词在任意角色下都必须翻译；
    2. table_header / table_body 的整串命中 _TRANSLATABLE_TABLE_HEADERS：
       YEAR、TITLE、TASK 等通用表头必须翻译；AUC 等已认定缩写除外；
    3. 第一层（任何角色都放行）：“紧标识符/缩写”，即含数字且不含
       普通英文单词（F1、CIC-IDS-2017、IEEE 754；"5 models" 不算）、
       在 _TERM_ABBREVIATIONS 中（http、https、auc 等），或 2–6 个
       全大写字母（SECOND、SVM、CNN）；
    4. 第二层（宽松回退，仅 table_header / table_body）：未命中黑名单的
       单个首字母大写短词（Adaboost、Swin）放行；全小写单令牌（harrison、
       russellmitchell 这类人名/检测器名）走 _proper_noun_like_token 的
       保守回退，且不影响标题、正文角色。误判的代价只是保留原文并给出
       降级警告（见 ADR 0004），不再整篇失败。
    """
    text = _PLACEHOLDER_TOKEN_RE.sub(" ", str(source or "")).strip()
    if not text or len(text) > 40:
        return False
    if re.search(r"[\u3400-\u9fff]", text):
        return False
    # 数值/百分比/区间不是英文句子；必须在句子标点判断之前放行，否则
    # 正文 "12.7%"、"0.912" 的小数点会被当成句子标点。
    if _NUMERIC_VERBATIM_RE.fullmatch(text):
        return True
    if _SENTENCE_PUNCTUATION_RE.search(text):
        return False
    words = text.split()
    if not words or len(words) > 2:
        return False
    label = _normalized_layout_label(layout_label)
    unmarked = _strip_trailing_markers(text)
    unmarked_words = unmarked.split()
    if not unmarked_words:
        return False
    normalized = " ".join(unmarked.casefold().split())

    # 可译标题词与表头黑名单必须先于全大写快捷执行，否则 YEAR/METHOD 等
    # 会被 [A-Z]{2,6} 当成缩写放行。带 *、†、‡、# 的表头按去标记文本匹配。
    if (
        len(unmarked_words) == 1
        and unmarked_words[0].casefold() in _TRANSLATABLE_TITLE_WORDS
    ):
        return False
    if (
        label in ("table_header", "table_body")
        and normalized in _TRANSLATABLE_TABLE_HEADERS
        and unmarked.casefold() not in _TERM_ABBREVIATIONS
    ):
        return False

    # 第一层：紧标识符/缩写，任何角色都放行。
    if re.search(r"[0-9]", unmarked) and not _ordinary_english_words(unmarked):
        return True
    if unmarked.casefold() in _TERM_ABBREVIATIONS:
        return True
    if re.fullmatch(r"[A-Z]{2,6}", unmarked):
        return True

    # 第二层：只有表格角色允许宽松回退；标题、正文等必须翻译。
    if label not in ("table_header", "table_body"):
        return False
    if len(unmarked_words) == 1:
        word = unmarked_words[0]
        if word[:1].isupper() and len(word) <= 8:
            return True
        # 仅全小写单令牌尝试专名回退（harrison、russellmitchell）；较长的
        # 大写普通词（Bandwidth、Throughput）仍必须翻译。
        if word.islower():
            return _proper_noun_like_token(word)
        return False
    return False


def _verbatim_echo_allowed(
    source: Any, translated: Any, layout_label: Any
) -> bool:
    """Whether an echoed item may keep its source without counting as failure."""
    label = str(layout_label or "")
    if not _is_verbatim_output(source, translated):
        return False
    if not _normalized_layout_label(label):
        # 调用点漏传 layout_label 时不得回退到“短标签”启发式：没有版式
        # 上下文时只信术语/标识符，避免表头或正文普通单词被当成保留。
        return _term_like_source(source, "")
    return verbatim_output_allowed(str(source or ""), label) or _term_like_source(
        source, label
    )


def _is_first_page_author_block(paragraph: Any, page_index: int) -> bool:
    text = getattr(paragraph, "unicode", "") or ""
    has_email_evidence = bool(_EMAIL_EVIDENCE_RE.search(text))
    return (
        page_index == 0
        and has_email_evidence
        and verbatim_output_allowed(text)
    )


def _source_english_residue_ratio(source: str, translated: str) -> float:
    """Share of the source's ordinary English words that survive in the output.

    Only all-lowercase words count: abbreviations (HTTP, DNS), capitalized names
    and identifiers are legitimately kept verbatim in a Chinese translation, while
    an untranslated sentence still shows up through its ordinary words.
    """
    source_words = _ordinary_english_words(source)
    if len(source_words) < 8:
        return 0.0
    output_words = set(_ordinary_english_words(translated))
    return sum(word in output_words for word in source_words) / len(source_words)


_ORDINARY_WORD_RE = re.compile(r"(?<![A-Za-z])[a-z]{2,}(?![A-Za-z])")
# URLs, e-mail addresses (incl. "{a.b, c.d}@host" groups) and bare domains are
# kept verbatim in a translation; their lowercase pieces are not English prose.
_URL_EMAIL_DOMAIN_RE = re.compile(
    r"(?:https?://|ftp://|www\.)\S+"
    r"|\{[^{}]*\}\s*@\s*[\w.-]+"
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
    # Bare domains by shape rather than a fixed TLD list: a path
    # ("kth.se/research"), several labels ("inf.ethz.ch"), a two-letter country
    # code ("ethz.ch") or a common generic TLD. A run-together sentence
    # ("datasets.Researchers") has none of these and is not matched.
    r"|\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.[a-z]{2,24}/\S*"
    r"|\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+){2,}\b"
    r"|\b[a-z0-9][a-z0-9-]*\.(?:[a-z]{2}|com|org|net|edu|gov|info|io|ai)\b",
)


def _ordinary_english_words(text: str) -> list[str]:
    """All-lowercase words of 2+ letters, ignoring placeholders, URLs and e-mails.

    The single word rule used by every English-residue check, so the checks
    cannot disagree (abbreviations, names, identifiers, links are excluded).
    """
    text = _PLACEHOLDER_TOKEN_RE.sub(" ", text or "")
    return _ORDINARY_WORD_RE.findall(_URL_EMAIL_DOMAIN_RE.sub(" ", text))


def _formula_placeholder_nesting(text: str) -> Counter[tuple[str, tuple[str, ...]]]:
    """Map each formula placeholder to the style spans that enclose it.

    BabelDOC 0.6.4 drops a formula when its placeholder is moved into (or out of)
    a <style id='…'>…</style> span, even though every token is still present once.
    """
    nesting: Counter[tuple[str, tuple[str, ...]]] = Counter()
    stack: list[str] = []
    for match in _PLACEHOLDER_TOKEN_RE.finditer(text or ""):
        canonical = _canonical_placeholder_token(match.group(0))
        if canonical.startswith(("style-open:", "unsupported-style-open:")):
            stack.append(canonical.split(":", 1)[1])
        elif canonical == "style-close":
            if stack:
                stack.pop()
        elif canonical.startswith("formula:"):
            nesting[(canonical, tuple(stack))] += 1
    return nesting


def validate_translation_output(
    source: str,
    translated: Any,
    item: dict[str, Any],
    token_counter: Any,
) -> dict[str, Any]:
    """Check output before BabelDOC can pass it to placeholder restoration/typesetting."""
    checks: dict[str, Any] = {
        "non_empty": isinstance(translated, str) and bool(translated.strip()),
        "kept_verbatim": False,
        "identical_english": False,
        "source_english_residue_ratio": 0.0,
        "length_ratio": None,
        "edit_distance": None,
        "placeholder_issues": [],
    }
    if not checks["non_empty"]:
        return {"usable": False, "reason": "模型返回空译文，已进入合并补译。", "checks": checks}

    output = str(translated)
    identical = " ".join(output.split()) == " ".join(source.split())
    # A term, abbreviation or identifier may legitimately come back unchanged
    # even from a must-translate label ("Adaboost", "F1", "http"); it keeps the
    # original glyphs and is not a failed translation.
    if identical and _term_like_source(source, item.get("layout_label", "")):
        checks["kept_verbatim"] = True
        return {"usable": True, "reason": "术语或标识符无需翻译，保留原文。", "checks": checks}
    if _is_verbatim_output(source, output) and verbatim_output_allowed(source, item.get("layout_label", "")):
        checks["kept_verbatim"] = True
        return {"usable": True, "reason": "模型原样返回，保留原段落与排版。", "checks": checks}

    source_words = _ordinary_english_words(source)
    has_ordinary_words = len(source_words) >= 2
    # Identical output is fine only for abbreviations, names, numbers and
    # identifiers ("HTTP", "CIC-IDS-2017", a lone "pcap"); two or more ordinary
    # lowercase words ("of the system") mean the text was simply not translated.
    # Label-like sources (names, author lines, labels) skip every
    # "left in English" heuristic; the prompt asks to keep them unchanged.
    label_like = verbatim_output_allowed(source, item.get("layout_label", ""))
    verbatim_ok = identical and label_like
    if identical and not verbatim_ok:
        checks["identical_english"] = True
        return {"usable": False, "reason": "模型返回了未翻译的英文原文，已进入合并补译。", "checks": checks}

    residue_ratio = _source_english_residue_ratio(source, output)
    checks["source_english_residue_ratio"] = round(residue_ratio, 4)
    plain_output = _PLACEHOLDER_TOKEN_RE.sub(" ", output)
    output_words = set(_ordinary_english_words(output))
    # No Chinese at all and every ordinary source word still there: an English
    # echo, even if only punctuation or spacing was changed.
    if (
        not label_like
        and has_ordinary_words
        and not re.search("[㐀-鿿]", plain_output)
        and all(word in output_words for word in source_words)
    ):
        checks["source_english_residue_ratio"] = 1.0
        return {
            "usable": False,
            "reason": "译文仍是英文原句，已进入合并补译。",
            "checks": checks,
        }
    if not label_like and residue_ratio >= 0.72:
        return {
            "usable": False,
            "reason": "译文仍保留大部分英文原句，已进入合并补译。",
            "checks": checks,
        }

    expected = item.get("required_placeholders") or []
    expected_counts: Counter[str] = Counter()
    expected_spellings: dict[str, str] = {}
    for entry in expected:
        token = str(entry.get("token", "")) if isinstance(entry, dict) else str(entry)
        count = int(entry.get("count", 1)) if isinstance(entry, dict) else 1
        if token:
            canonical = _canonical_placeholder_token(token)
            expected_counts[canonical] += count
            expected_spellings.setdefault(canonical, token)
    # Literal look-alikes in the source text ("%s", "{Alice}", "[[0]]") are not
    # BabelDOC placeholders and are not in required_placeholders; keeping them
    # verbatim is correct, so the source's own count is also expected.
    for token in _PLACEHOLDER_TOKEN_RE.findall(source):
        canonical = _canonical_placeholder_token(token)
        source_count = sum(
            1
            for other in _PLACEHOLDER_TOKEN_RE.findall(source)
            if _canonical_placeholder_token(other) == canonical
        )
        if source_count > expected_counts.get(canonical, 0):
            expected_counts[canonical] = source_count
            expected_spellings.setdefault(canonical, token)
    actual_counts: Counter[str] = Counter()
    actual_spellings: dict[str, str] = {}
    for token in _PLACEHOLDER_TOKEN_RE.findall(output):
        canonical = _canonical_placeholder_token(token)
        actual_counts[canonical] += 1
        actual_spellings.setdefault(canonical, token)
        if _STYLE_OPEN_PLACEHOLDER_RE.fullmatch(token):
            expected_spelling = expected_spellings.get(canonical)
            if token != expected_spelling:
                checks["placeholder_issues"].append(
                    {
                        "token": token,
                        "expected_spelling": expected_spelling,
                        "actual_spelling": token,
                        "reason": "unsupported_style_opener",
                    }
                )
    for canonical in expected_counts.keys() | actual_counts.keys():
        expected_count = expected_counts.get(canonical, 0)
        actual_count = actual_counts.get(canonical, 0)
        if actual_count != expected_count:
            checks["placeholder_issues"].append(
                {
                    "token": expected_spellings.get(canonical) or actual_spellings.get(canonical) or canonical,
                    "expected": expected_count,
                    "actual": actual_count,
                }
            )
    # A bare or malformed tag ("<style>", "<style class=x>") is not a BabelDOC
    # placeholder, so the token scan above misses it; BabelDOC would typeset it
    # as literal text. Any style tag beyond the source's own count is an issue.
    required_style_tags = sum(
        int(entry.get("count", 1)) if isinstance(entry, dict) else 1
        for entry in expected
        if _ANY_STYLE_TAG_RE.fullmatch(
            str(entry.get("token", "")) if isinstance(entry, dict) else str(entry)
        )
    )
    extra_style_tags = len(_ANY_STYLE_TAG_RE.findall(output)) - max(
        len(_ANY_STYLE_TAG_RE.findall(source)), required_style_tags
    )
    if extra_style_tags > 0:
        checks["placeholder_issues"].append(
            {"reason": "unexpected_style_tag", "extra": extra_style_tags}
        )
    # A model can keep every tag count and still move a citation span around
    # ordinary translated prose. Protected citation spans must keep their own
    # source text; that is what bounds the blue colour to the citation.
    protected_spans = item.get("protected_spans") if isinstance(item, dict) else None
    if protected_spans and not checks["placeholder_issues"]:
        checks["placeholder_issues"].extend(
            _style_guards().citation_span_issues(output, protected_spans)
        )
    if not checks["placeholder_issues"]:
        source_nesting = _formula_placeholder_nesting(source)
        output_nesting = _formula_placeholder_nesting(output)
        if source_nesting != output_nesting:
            for (canonical, enclosing), _ in (output_nesting - source_nesting).items():
                checks["placeholder_issues"].append(
                    {
                        "token": canonical,
                        "reason": "formula_nesting_changed",
                        "enclosing_styles": list(enclosing),
                    }
                )
            if not checks["placeholder_issues"]:
                checks["placeholder_issues"].append({"reason": "formula_nesting_changed"})
    if checks["placeholder_issues"]:
        citation_broken = any(
            str(issue.get("reason", "")).startswith("citation_span")
            for issue in checks["placeholder_issues"]
            if isinstance(issue, dict)
        )
        return {
            "usable": False,
            "reason": (
                "译文中的引用样式覆盖了普通正文，已进入合并补译。"
                if citation_broken
                else "译文中的占位符缺失、重复、被改写或移动了位置，已进入合并补译。"
            ),
            "checks": checks,
        }

    # Confirmed verbatim content (links, short identifiers, evidenced bylines)
    # is identical by design; the length/edit-distance heuristics do not apply.
    # Placeholder checks above still ran.
    if not _is_fragment_item(item) and not label_like:
        try:
            input_tokens = max(1, int(token_counter(source)))
            output_tokens = max(0, int(token_counter(output)))
            ratio = output_tokens / input_tokens
            checks["length_ratio"] = ratio
            # For labels like "CSV Volume" (2 tokens) a correct translation can
            # easily exceed 3x; the ratio only means something for real text.
            if input_tokens > 4 and not (0.3 < ratio < 3.0):
                return {
                    "usable": False,
                    "reason": "译文长度异常，已进入合并补译。",
                    "checks": checks,
                }
        except Exception:
            pass

        if len(source) <= 4000 and len(output) <= 4000:
            similarity = SequenceMatcher(None, source, output, autojunk=False).ratio()
            distance = int(round((1.0 - similarity) * max(len(source), len(output))))
            checks["edit_distance"] = distance
            if distance < 5 and int(token_counter(source)) > 20:
                return {
                    "usable": False,
                    "reason": "译文与原文差异过小，已进入合并补译。",
                    "checks": checks,
                }

    return {"usable": True, "reason": "", "checks": checks}


def _paragraph_layout_label(paragraph: Any) -> str:
    return str(getattr(paragraph, "layout_label", "") or "").strip()


def _is_structural_quality_failure(checks: Any) -> bool:
    """Whether a failure means the translation could not be restored safely.

    Missing/changed placeholders and citation-style boundaries are structural:
    the paragraph still holds source text, so it may not be reported as a
    translatable paragraph that simply kept its original wording.
    """
    if not isinstance(checks, dict):
        return False
    if checks.get("apply_error") or checks.get("restore_failed"):
        return True
    return bool(checks.get("placeholder_issues"))


def _paragraph_location(request_state: dict[str, Any], paragraph: Any) -> str:
    positions = request_state.get("paragraph_positions") or {}
    position = positions.get(id(paragraph)) if paragraph is not None else None
    if position:
        page_index, paragraph_index = position
        location = f"第 {page_index + 1} 页第 {paragraph_index + 1} 段"
    else:
        location = "页码未知的段落"
    label = _paragraph_layout_label(paragraph) if paragraph is not None else ""
    return f"{location}（{label or 'text'}）"


def _record_quality_failure(
    request_state: dict[str, Any],
    paragraph: Any,
    reason: str,
    checks: Any,
    api_key: str,
    phase: str = "repair",
) -> None:
    """Remember a structural failure; main() imports the PDF with a warning when possible."""
    location = _paragraph_location(request_state, paragraph)
    key: Any = id(paragraph) if paragraph is not None else f"unbound:{location}:{reason}"
    positions = request_state.get("paragraph_positions") or {}
    position = positions.get(id(paragraph)) if paragraph is not None else None
    entry = {
        "location": location,
        "page": position[0] + 1 if position else None,
        "paragraph": position[1] + 1 if position else None,
        "layout_label": (
            _paragraph_layout_label(paragraph)
            if paragraph is not None
            else ""
        ),
        "reason": reason,
        "checks": checks if isinstance(checks, dict) else {},
        "phase": phase,
    }
    request_state.setdefault("quality_failures", {})[key] = entry
    _write_job_log(
        request_state,
        {
            "event": "quality_failure",
            "phase": phase,
            "location": location,
            "layout_label": entry["layout_label"],
            "reason": reason,
            "checks": entry["checks"],
        },
        api_key,
    )


def _caption_fragment_edge_boxes(layout: Any, page: Any, layouts: list[Any]) -> list[Any] | None:
    """Return unowned edge runs from a broad fallback frame."""
    line_box = getattr(layout, "box", None)
    if line_box is None:
        return None
    characters = list(getattr(page, "pdf_character", ()) or ())
    if not characters:
        return [line_box]

    line_characters = []
    for char in characters:
        char_box = getattr(getattr(char, "visual_bbox", None), "box", None)
        if char_box is None:
            continue
        center_x = (char_box.x + char_box.x2) / 2
        center_y = (char_box.y + char_box.y2) / 2
        if line_box.x <= center_x <= line_box.x2 and line_box.y <= center_y <= line_box.y2:
            is_owned = any(
                getattr(owner, "class_name", "") in _CAPTION_FRAGMENT_OWNER_LABELS
                and owner is not layout
                and getattr(owner, "box", None) is not None
                and min(char_box.x2, owner.box.x2) > max(char_box.x, owner.box.x)
                and min(char_box.y2, owner.box.y2) > max(char_box.y, owner.box.y)
                for owner in layouts
            )
            line_characters.append((char_box, is_owned))
    if not line_characters:
        return None

    line_characters.sort(key=lambda item: item[0].x)
    unowned_groups: list[tuple[int, int, list[Any]]] = []
    for index, (char_box, is_owned) in enumerate(line_characters):
        if is_owned:
            continue
        if not unowned_groups or unowned_groups[-1][1] != index - 1:
            unowned_groups.append((index, index, [char_box]))
        else:
            start, _, group = unowned_groups[-1]
            group.append(char_box)
            unowned_groups[-1] = (start, index, group)

    if not unowned_groups:
        return None

    fragment_boxes = []
    for first_unowned, last_unowned, edge_group in unowned_groups:
        if first_unowned != 0 and last_unowned != len(line_characters) - 1:
            return None
        fragment_box = copy.copy(line_box)
        fragment_box.x = min(char_box.x for char_box in edge_group)
        fragment_box.y = min(char_box.y for char_box in edge_group)
        fragment_box.x2 = max(char_box.x2 for char_box in edge_group)
        fragment_box.y2 = max(char_box.y2 for char_box in edge_group)
        fragment_boxes.append(fragment_box)
    return fragment_boxes


def _caption_expansion_covers_body(caption_box: Any, fragment_boxes: list[Any], layouts: list[Any]) -> bool:
    expanded = copy.copy(caption_box)
    for fragment_box in fragment_boxes:
        expanded.x = min(expanded.x, fragment_box.x)
        expanded.y = min(expanded.y, fragment_box.y)
        expanded.x2 = max(expanded.x2, fragment_box.x2)
        expanded.y2 = max(expanded.y2, fragment_box.y2)

    def intersection_area(left: Any, right: Any) -> float:
        width = max(0, min(left.x2, right.x2) - max(left.x, right.x))
        height = max(0, min(left.y2, right.y2) - max(left.y, right.y))
        return width * height

    return any(
        str(getattr(owner, "class_name", "") or "").lower() in _BODY_TEXT_LAYOUT_LABELS
        and getattr(owner, "box", None) is not None
        and intersection_area(expanded, owner.box) > intersection_area(caption_box, owner.box)
        for owner in layouts
    )


def _merge_caption_fragment_layouts(page: Any) -> None:
    """把表格题注附近的 fallback_line 碎片并回 table_caption/figure_caption 框。

    0.7.0 表格内容封存后只保留题注碎片合并：BabelDOC 的 fallback_line 阶段
    可能把一条多行题注拆成多个碎片（例如 "Tabl" + 其余文本 + "."），不合并会
    导致题注部分保留英文、部分送译，出现中英混杂。题注合并只扩展 caption
    框并移除无主碎片，不做表格内容 gutter 列切分/翻译相关处理。
    """
    layouts = list(getattr(page, "page_layout", ()) or ())
    table_layouts = [
        layout for layout in layouts if getattr(layout, "class_name", "") == "table"
    ]
    repaired_layouts = layouts

    removed_fallback_ids: set[int] = set()
    for layout in repaired_layouts:
        if getattr(layout, "class_name", "") != "fallback_line":
            continue
        line_box = layout.box
        fragment_boxes = _caption_fragment_edge_boxes(layout, page, repaired_layouts)
        if not fragment_boxes:
            continue
        line_height = line_box.y2 - line_box.y
        if line_height <= 0:
            continue

        matched_caption = None
        valid_fragments = True
        for fragment_box in fragment_boxes:
            center_x = (fragment_box.x + fragment_box.x2) / 2
            center_y = (fragment_box.y + fragment_box.y2) / 2
            if any(
                table.box.x <= center_x <= table.box.x2
                and table.box.y <= center_y <= table.box.y2
                for table in table_layouts
            ):
                valid_fragments = False
                break

            matches = []
            for caption in repaired_layouts:
                if getattr(caption, "class_name", "") not in {
                    "table_caption",
                    "figure_caption",
                }:
                    continue
                caption_box = caption.box
                vertical_overlap = max(
                    0,
                    min(fragment_box.y2, caption_box.y2)
                    - max(fragment_box.y, caption_box.y),
                )
                if vertical_overlap <= line_height * 0.5:
                    continue
                if any(
                    str(getattr(owner, "class_name", "") or "").lower()
                    in _BODY_TEXT_LAYOUT_LABELS
                    and min(fragment_box.x2, owner.box.x2)
                    > max(fragment_box.x, owner.box.x)
                    and min(fragment_box.y2, owner.box.y2)
                    > max(fragment_box.y, owner.box.y)
                    for owner in repaired_layouts
                    if owner is not caption and getattr(owner, "box", None) is not None
                ):
                    continue
                overlap_width = max(
                    0,
                    min(fragment_box.x2, caption_box.x2)
                    - max(fragment_box.x, caption_box.x),
                )
                fragment_width = fragment_box.x2 - fragment_box.x
                caption_width = caption_box.x2 - caption_box.x
                if (
                    min(fragment_width, caption_width) <= 0
                    or overlap_width > min(fragment_width, caption_width) * 0.5
                ):
                    # A small edge overlap is common when a model box misses the
                    # first few glyphs. A wrapped/covering frame has a large overlap.
                    continue
                horizontal_gap = max(
                    0,
                    caption_box.x - fragment_box.x2,
                    fragment_box.x - caption_box.x2,
                )
                if horizontal_gap < line_height:
                    matches.append((horizontal_gap, -vertical_overlap, caption))
            if not matches:
                valid_fragments = False
                break
            caption = min(matches, key=lambda item: (item[0], item[1]))[2]
            if matched_caption is not None and caption is not matched_caption:
                valid_fragments = False
                break
            matched_caption = caption

        if not valid_fragments or matched_caption is None:
            continue
        if _caption_expansion_covers_body(
            matched_caption.box,
            fragment_boxes,
            repaired_layouts,
        ):
            continue

        for fragment_box in fragment_boxes:
            matched_caption.box.x = min(matched_caption.box.x, fragment_box.x)
            matched_caption.box.y = min(matched_caption.box.y, fragment_box.y)
            matched_caption.box.x2 = max(matched_caption.box.x2, fragment_box.x2)
            matched_caption.box.y2 = max(matched_caption.box.y2, fragment_box.y2)
        removed_fallback_ids.add(id(layout))

    page.page_layout = [
        layout for layout in repaired_layouts if id(layout) not in removed_fallback_ids
    ]


def _paragraph_center_inside_table(paragraph: Any, page: Any) -> bool:
    paragraph_box = getattr(paragraph, "box", None)
    if paragraph_box is None:
        return False
    try:
        center_x = (float(paragraph_box.x) + float(paragraph_box.x2)) / 2
        center_y = (float(paragraph_box.y) + float(paragraph_box.y2)) / 2
    except (TypeError, ValueError, AttributeError):
        return False
    return any(
        getattr(layout, "class_name", "") == "table"
        and layout.box.x <= center_x <= layout.box.x2
        and layout.box.y <= center_y <= layout.box.y2
        for layout in getattr(page, "page_layout", ()) or ()
    )


_TABLE_NOTE_START_RE = re.compile(r"^\s*[\*\u2020\u2021\u00a7\u00b6\u203b]")
_TABLE_NOTE_WORD_RE = re.compile(
    r"^\s*(?:Source|Sources|Note|Notes|Table\s+notes?|Data\s+source)\s*:",
    re.I,
)


_TABLE_NOTE_LAYOUT_LABELS = {"fallback_line", "table_footnote", "table_footnotes"}


def _paragraph_near_table_layout(paragraph: Any, page: Any) -> bool:
    """段落是否邻近某个 BabelDOC table 布局框（同列 x 重叠 + 垂直距离近）。

    Source:/Note: 起首词只有在邻近表格时才视为表注；页面无表格、或距离过远的
    普通正文不保留，照常翻译。
    """
    box = getattr(paragraph, "box", None)
    if box is None:
        return False
    try:
        height = float(box.y2) - float(box.y)
    except (TypeError, ValueError):
        return False
    if height <= 0:
        return False
    for layout in getattr(page, "page_layout", ()) or ():
        if getattr(layout, "class_name", "") != "table":
            continue
        table_box = getattr(layout, "box", None)
        if table_box is None:
            continue
        try:
            overlap_width = min(float(box.x2), float(table_box.x2)) - max(
                float(box.x), float(table_box.x)
            )
            vertical_gap = max(
                0.0,
                float(box.y) - float(table_box.y2),
                float(table_box.y) - float(box.y2),
            )
        except (TypeError, ValueError):
            continue
        if overlap_width <= 0:
            continue
        if vertical_gap <= max(60.0, height * 6.0):
            return True
    return False


def _paragraph_inside_table_frame(paragraph: Any, page: Any) -> bool:
    """段落是否大部分位于 BabelDOC table 布局框内（表格单元格语义）。

    0.7.0 定界：表内单元格（含以 */†/‡ 开头的注号单元格）保留原文；表格框外
    的题注仍走普通翻译，表注保留原文（不翻译、不合并）。用“框内重叠 >= 80%”
    而不是中心点：表注可能紧贴表格底边、中心略入框内，但大部分仍在框外。
    """
    box = getattr(paragraph, "box", None)
    if box is None:
        return False
    try:
        width = float(box.x2) - float(box.x)
        height = float(box.y2) - float(box.y)
    except (TypeError, ValueError):
        return False
    if width <= 0 or height <= 0:
        return False
    for layout in getattr(page, "page_layout", ()) or ():
        if getattr(layout, "class_name", "") != "table":
            continue
        table_box = getattr(layout, "box", None)
        if table_box is None:
            continue
        try:
            overlap_width = min(float(box.x2), float(table_box.x2)) - max(
                float(box.x), float(table_box.x)
            )
            overlap_height = min(float(box.y2), float(table_box.y2)) - max(
                float(box.y), float(table_box.y)
            )
        except (TypeError, ValueError):
            continue
        center_x = (float(box.x) + float(box.x2)) / 2
        center_y = (float(box.y) + float(box.y2)) / 2
        center_inside = (
            float(table_box.x) <= center_x <= float(table_box.x2)
            and float(table_box.y) <= center_y <= float(table_box.y2)
        )
        if overlap_width >= width * 0.8 and overlap_height >= height * 0.8:
            return True
        # 边缘 guard：79% 等紧贴边界的表格单元格（中心仍在框内、宽度大部分在框内）
        # 仍按表格内容保留；表注通常中心略入框内但高度大部分在框外（<70%）。
        if (
            center_inside
            and overlap_width >= width * 0.8
            and overlap_height >= height * 0.7
        ):
            return True
    return False


def collect_table_content_paragraph_ids(document: Any) -> set[int]:
    """0.7.0 表格内容与表注封存：保留原文、不送译的段落 id。

    表格布局框内（题注除外）的段落一律保留原文；表格框外的表注候选
    （table_footnote，或注号/Source:/Note: 开头的 fallback_line）也保留原文。
    table_title/table_caption 仍走普通翻译路径。
    """
    content_ids: set[int] = set()
    note_seeds: list[tuple[Any, int]] = []
    for page in getattr(document, "page", ()) or ():
        paragraphs = list(getattr(page, "pdf_paragraph", ()) or ())
        for index, paragraph in enumerate(paragraphs):
            label = _normalized_layout_label(_paragraph_layout_label(paragraph))
            if label in _TABLE_CAPTION_LAYOUT_LABELS:
                continue
            text = str(getattr(paragraph, "unicode", "") or "").strip()
            # 先几何、后 marker：表框内（含 */†/‡ 开头）的单元格按表格内容保留，
            # 不做 marker 豁免、不送译。
            if _paragraph_inside_table_frame(paragraph, page):
                content_ids.add(id(paragraph))
                continue
            # 方案 A（0.7.0 收敛）：表注也保留原文，不翻译、不合并。
            if label in ("table_footnote", "table_footnotes"):
                content_ids.add(id(paragraph))
                note_seeds.append((page, index))
                continue
            marker_note = bool(_TABLE_NOTE_START_RE.match(text))
            word_note = bool(_TABLE_NOTE_WORD_RE.match(text))
            if (
                label == "fallback_line"
                and len(text) >= 8
                and (
                    marker_note
                    or (word_note and _paragraph_near_table_layout(paragraph, page))
                )
            ):
                content_ids.add(id(paragraph))
                note_seeds.append((page, index))
                continue
            if _paragraph_center_inside_table(paragraph, page):
                content_ids.add(id(paragraph))
    # 表注续行碎片（如 "* Values..." 后的 "publication."）不以注号开头，
    # 但也不能送译；从注号种子向后扩展相邻 fallback_line/table_footnote 碎片，
    # 仅加入 preserved（不修改段落、不合并 glyph）。
    for page, seed_index in note_seeds:
        _expand_table_note_fragment_ids(page, seed_index, content_ids)
    return content_ids


_URL_FRAGMENT_RE = re.compile(r"^[A-Za-z0-9._~:/?#@!$&'()*+,;=%-]+$")


def _looks_like_url_fragment(value: str) -> bool:
    text = str(value or "").strip()
    return (
        len(text) >= 6
        and ("/" in text or "." in text)
        and not re.search(r"\s", text)
        and bool(_URL_FRAGMENT_RE.match(text))
    )


def _expand_table_note_fragment_ids(page: Any, seed_index: int, content_ids: set[int]) -> None:
    """把表注种子相邻的续行碎片加入 preserved（不合并、不修改段落）。

    BabelDOC 可能把 URL 行识别为普通文本标签，因此候选还允许 URL-like 片段；
    同列/相邻/gap 约束防止把双栏正文并入。
    """
    paragraphs = list(getattr(page, "pdf_paragraph", ()) or ())
    if seed_index >= len(paragraphs):
        return
    seed = paragraphs[seed_index]
    seed_box = getattr(seed, "box", None)
    if seed_box is None:
        return
    group_boxes = [copy.copy(seed_box)]
    line_height = max(6.0, float(seed_box.y2 - seed_box.y))
    changed = True
    while changed:
        changed = False
        for candidate in paragraphs:
            if id(candidate) in content_ids:
                continue
            label = _normalized_layout_label(_paragraph_layout_label(candidate))
            text = str(getattr(candidate, "unicode", "") or "").strip()
            box = getattr(candidate, "box", None)
            if not text or box is None or label in _TABLE_CAPTION_LAYOUT_LABELS:
                continue
            if _paragraph_inside_table_frame(candidate, page):
                continue
            if label not in _TABLE_NOTE_LAYOUT_LABELS and not _looks_like_url_fragment(text):
                continue
            candidate_width = float(box.x2) - float(box.x)
            for group_box in group_boxes:
                vertical_gap = max(
                    0.0,
                    float(group_box.y) - float(box.y2),
                    float(box.y) - float(group_box.y2),
                )
                horizontal_gap = max(
                    0.0,
                    float(box.x) - float(group_box.x2),
                    float(group_box.x) - float(box.x2),
                )
                if vertical_gap > line_height * 1.2 or horizontal_gap > line_height * 4.0:
                    continue
                column_overlap = min(float(group_box.x2), float(box.x2)) - max(
                    float(group_box.x), float(box.x)
                )
                same_row = (
                    min(float(group_box.y2), float(box.y2))
                    - max(float(group_box.y), float(box.y))
                ) > line_height * 0.5
                x_start_close = (
                    abs(float(box.x) - float(seed_box.x)) <= max(line_height * 2.0, 20.0)
                )
                horizontal_contiguous = same_row and (
                    0.0 <= float(box.x) - float(group_box.x2) <= line_height * 1.5
                )
                column_overlap_ok = (
                    candidate_width > 0 and column_overlap / candidate_width > 0.5
                )
                if not (x_start_close or horizontal_contiguous or column_overlap_ok):
                    continue
                content_ids.add(id(candidate))
                group_boxes.append(copy.copy(box))
                changed = True
                break


def _is_body_text_paragraph(paragraph: Any) -> bool:
    return _paragraph_layout_label(paragraph).lower() in _BODY_TEXT_LAYOUT_LABELS


def _is_independent_formula_paragraph(paragraph: Any) -> bool:
    """Exclude paragraphs made only of formula compositions; include inline formulas."""
    compositions = list(getattr(paragraph, "pdf_paragraph_composition", ()) or ())
    return bool(compositions) and all(
        getattr(composition, "pdf_formula", None) is not None
        for composition in compositions
    )


def _paragraph_is_reference_heading(paragraph: Any) -> bool:
    return bool(_REFERENCE_HEADING_RE.match(str(getattr(paragraph, "unicode", "") or "")))


def collect_reference_paragraph_ids(document: Any, translate_references: bool) -> set[int]:
    """Keep a detected bibliography region out of translation unless opted in."""
    if translate_references:
        return set()
    references_started = False
    reference_ids: set[int] = set()
    for page in getattr(document, "page", ()) or ():
        for paragraph in getattr(page, "pdf_paragraph", ()) or ():
            label = _paragraph_layout_label(paragraph)
            heading = str(getattr(paragraph, "unicode", "") or "")
            if references_started and (
                _REFERENCE_END_LAYOUT_RE.search(label)
                or _REFERENCE_END_HEADING_RE.match(heading)
                or _REFERENCE_END_HEADING_DETAIL_RE.match(heading)
            ):
                references_started = False
            if _REFERENCE_LAYOUT_RE.search(label) or _paragraph_is_reference_heading(paragraph):
                references_started = True
            if references_started:
                reference_ids.add(id(paragraph))
    return reference_ids


def _is_in_page_edge_band(paragraph: Any, page: Any, band: float = 0.12) -> bool:
    """True when the whole paragraph lies within the top or bottom ``band``.

    Merely touching the band is not enough: a body paragraph that starts near
    the top of a column must not be treated as a running header or stamp.
    """
    box = getattr(paragraph, "box", None)
    page_box = getattr(getattr(page, "cropbox", None), "box", None) or getattr(
        getattr(page, "mediabox", None), "box", None
    )
    try:
        low = float(getattr(page_box, "y", 0.0))
        high = float(getattr(page_box, "y2"))
        height = high - low
        if height <= 0 or box is None:
            return False
        # PDF y grows upward: box.y is the paragraph's lower edge, box.y2 its upper edge.
        inside_bottom_band = (float(box.y2) - low) / height <= band
        inside_top_band = (high - float(box.y)) / height <= band
        return inside_bottom_band or inside_top_band
    except (TypeError, ValueError, AttributeError):
        return False


def _normalized_margin_text(text: str) -> str:
    # Page numbers and dates differ per page; compare the rest of the line.
    return re.sub(r"\d+", "#", " ".join(text.split()).casefold())


def collect_repeated_marginal_ids(document: Any, min_pages: int = 2) -> set[int]:
    """Find running headers/footers that BabelDOC labels as ordinary body text.

    Short text in the top/bottom edge band whose digit-normalized form appears
    on at least ``max(min_pages, 2, ceil(page_count / 3))`` different pages is
    a running header or footer.
    """
    pages = getattr(document, "page", ()) or ()
    required_pages = max(min_pages, 2, math.ceil(len(pages) / 3))
    pages_by_text: dict[str, set[int]] = {}
    candidates: list[tuple[str, int]] = []
    for page_index, page in enumerate(pages):
        for paragraph in getattr(page, "pdf_paragraph", ()) or ():
            text = str(getattr(paragraph, "unicode", "") or "")
            if not text.strip() or len(text) > 200:
                continue
            if not _is_in_page_edge_band(paragraph, page):
                continue
            key = _normalized_margin_text(text)
            pages_by_text.setdefault(key, set()).add(page_index)
            candidates.append((key, id(paragraph)))
    return {
        paragraph_id
        for key, paragraph_id in candidates
        if len(pages_by_text.get(key, ())) >= required_pages
    }


_EDGE_STAMP_PHRASE_RE = re.compile(
    r"\bdoi\s*:\s*\S|\bisbn(?:-1[03])?\s*:?\s*[\d-]{10,}|©|\(c\)\s*\d{4}|"
    r"\bcopyright\s+(?:©|\(c\)|\d{4})|\ball rights reserved\b|"
    r"\bdownloaded\s+on\s+\w+\s+\d|\bfrom\s+ieee\s+xplore\b|\brestrictions\s+apply\b|"
    r"\bauthorized\s+licensed\s+use\b",
    re.I,
)


def _paragraph_is_marginal_or_stamp(paragraph: Any, page: Any) -> bool:
    text = " ".join(str(getattr(paragraph, "unicode", "") or "").split())
    label = _paragraph_layout_label(paragraph)
    if _PRESERVED_LAYOUT_RE.search(label):
        return True
    if not text:
        return False
    if _LICENSE_STAMP_RE.search(text):
        return True

    edge_text = _is_in_page_edge_band(paragraph, page)

    if re.fullmatch(r"(?:page\s*)?\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?", text, re.I):
        return True
    # Only stamp phrasing, not single words: "We downloaded the datasets…" or
    # "We searched IEEE Xplore…" near a page edge is still body text.
    if edge_text and len(text) <= 280 and _EDGE_STAMP_PHRASE_RE.search(text):
        return True
    return False


def body_font_scale_plan(raw_scales: list[float]) -> tuple[float, list[float], int]:
    """正文只允许原字号；旧缩放测量只用于标出待排段落。"""
    return 1.0, [1.0 for _ in raw_scales], sum(scale < 1.0 for scale in raw_scales)


def _source_body_font_size(paragraph: Any) -> float | None:
    """从非公式实字取主字号；空格及已归入公式的上下标不参与。"""
    sizes: Counter[float] = Counter()
    for composition in getattr(paragraph, "pdf_paragraph_composition", ()) or ():
        if getattr(composition, "pdf_formula", None) is not None:
            continue
        chars = []
        for name in ("pdf_line", "pdf_same_style_characters"):
            owner = getattr(composition, name, None)
            chars.extend(getattr(owner, "pdf_character", ()) or ())
        char = getattr(composition, "pdf_character", None)
        if char is not None:
            chars.append(char)
        for char in chars:
            if not str(getattr(char, "char_unicode", "") or "").strip():
                continue
            if getattr(char, "formula_layout_id", None) is not None:
                continue
            value = getattr(getattr(char, "pdf_style", None), "font_size", None)
            if value is not None and math.isfinite(float(value)) and float(value) > 0:
                sizes[float(value)] += 1
    return sizes.most_common(1)[0][0] if sizes else None


def _body_author_year_entry(entry: str) -> bool:
    """辨认一条作者－年份引文；正文与引文共享的括号、数字本身不足以判定。"""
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


def _body_atom_lookahead(units: list[Any], width: float) -> dict[int, float]:
    """返回短单元内当前位置之后的宽度；长字符串只在原有分隔符处断开。"""
    text = "".join(value if len(value := unit.try_get_unicode() or "") == 1 else "\ufffc"
                   for unit in units)
    pattern = re.compile(
        r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\u3400-\u9fff，。；（）]+|"
        r"(?:图|表|式)\s*[（(]?\d+[）)]?|[A-Za-z_][A-Za-z0-9_\-]*"
    )
    citations = (m for m in re.finditer(r"[（(]([^()（）]+)[）)]", text)
                 if all(_body_author_year_entry(entry) for entry in re.split(r"[;；]", m[1])))
    spans = []
    for match in itertools.chain(pattern.finditer(text), citations):
        start, end = match.span()
        # 右括号及句末标点随前一单元移动，不使用超出栏界的悬挂标点。
        while end < len(text) and text[end] in "，。！？；：、,.!?;:）)]】》”’":
            end += 1
        parts = [(start, end)]
        if sum(unit.width for unit in units[start:end]) > width:
            parts = []
            cursor = start
            # 并列引文先在条目间断行；只有长 URL/标识符再使用其他已有分隔符。
            separators = r"[;；]" if text[start] in "（(" else r"[/?.&#=_\-;；]"
            for separator in re.finditer(separators, text[start:end]):
                stop = start + separator.end()
                parts.append((cursor, stop))
                cursor = stop
            if cursor < end:
                parts.append((cursor, end))
        spans.extend(parts)
    for match in re.finditer(r"[^\s，。！？；：、,.!?;:）)\]】》”’][，。！？；：、,.!?;:）)\]】》”’]+", text):
        spans.append(match.span())
    # 各条规则约束同一组断点。例如开括号后的标识符和紧随其后的闭标点
    # 都属于下一次可断行之前的宽度，不能分别测量后仅取最大值。
    joined = set()
    for start, end in spans:
        joined.update(range(start, end - 1))
    for i, unit in enumerate(units[:-1]):
        if unit.is_cannot_appear_in_line_end_punctuation:
            joined.add(i)
            while i + 1 < len(units) - 1 and units[i + 1].is_space:
                i += 1
                joined.add(i)
    lookahead: dict[int, float] = {}
    remaining = 0.0
    for i in range(len(units) - 1, -1, -1):
        unit = units[i]
        if i not in joined:
            remaining = 0.0
        lookahead[id(unit)] = remaining
        remaining += unit.width
        if i in joined and remaining > width:
            raise ValueError("短单元超过栏宽，排版待确认")
    return lookahead


def _has_cut_off_json_prefix(text: str, error: json.JSONDecodeError) -> bool:
    """Recognize an unfinished JSON array, without treating empty or bad JSON as cut off."""
    prefix = text.strip()
    if not prefix or not prefix.startswith("["):
        return False
    if error.msg == "Unterminated string starting at":
        return True
    if _ends_with_incomplete_json_escape(prefix):
        return True
    if error.pos < len(prefix) - 1:
        return False
    if prefix.endswith((",", ":", "[", "{")):
        return True

    stack: list[str] = []
    in_string = False
    escaped = False
    matching = {"}": "{", "]": "["}
    for character in prefix:
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character in "[{":
            stack.append(character)
        elif character in "]}":
            if not stack or stack.pop() != matching[character]:
                return False
    return in_string or bool(stack)


def _ends_with_incomplete_json_escape(text: str) -> bool:
    """Recognize a response cut off inside a JSON escape, including ``\\u4e``."""
    in_string = False
    position = 0
    valid_escapes = {'"', "\\", "/", "b", "f", "n", "r", "t"}
    while position < len(text):
        character = text[position]
        if not in_string:
            if character == '"':
                in_string = True
            position += 1
            continue
        if character == '"':
            in_string = False
            position += 1
            continue
        if character != "\\":
            position += 1
            continue
        if position + 1 >= len(text):
            return True
        escaped = text[position + 1]
        if escaped == "u":
            digits = text[position + 2 : position + 6]
            if len(digits) < 4 and all(
                digit in "0123456789abcdefABCDEF" for digit in digits
            ):
                return position + 2 + len(digits) == len(text)
            if len(digits) >= 4 and all(
                digit in "0123456789abcdefABCDEF" for digit in digits[:4]
            ):
                position += 6
                continue
            return False
        if escaped not in valid_escapes:
            return False
        position += 2
    return False


def _align_json_items(
    input_items: list[dict[str, Any]], output_items: Any
) -> list[dict[str, Any]]:
    """Validate model output per item and preserve good siblings independently."""
    if isinstance(output_items, dict) and len(input_items) == 1:
        output_items = [output_items]
    if not isinstance(output_items, list):
        return _failed_json_items(input_items, "模型没有返回所需的 JSON 数组，已保留原文。")

    by_id: dict[str, dict[str, Any]] = {}
    ambiguous_ids: set[str] = set()
    for candidate in output_items:
        if not isinstance(candidate, dict) or candidate.get("id") is None:
            continue
        key = str(candidate["id"])
        if key in by_id:
            ambiguous_ids.add(key)
        else:
            by_id[key] = candidate

    aligned = []
    for index, item in enumerate(input_items):
        item_id = item.get("id", index)
        key = str(item_id)
        candidate = by_id.get(key)
        translated = None
        if candidate is not None and key not in ambiguous_ids:
            translated = candidate.get("output", candidate.get("input"))
        if isinstance(translated, str) and translated.strip():
            aligned.append({"id": item_id, "output": translated})
        else:
            aligned.extend(
                _failed_json_items(
                    [item], "模型未返回该段的有效译文，已保留原文。"
                )
            )
    return aligned


def _parse_json_array_prefix(text: str) -> tuple[list[Any], bool, bool]:
    """Parse complete values from the start of an array, even if its tail was cut off."""
    prefix = text.strip()
    if not prefix.startswith("["):
        return [], False, False

    decoder = json.JSONDecoder()
    values: list[Any] = []
    position = 1
    while True:
        while position < len(prefix) and prefix[position].isspace():
            position += 1
        if position >= len(prefix):
            return values, False, True
        if prefix[position] == "]":
            return values, not prefix[position + 1 :].strip(), False
        if values:
            if prefix[position] != ",":
                return values, False, False
            position += 1
            while position < len(prefix) and prefix[position].isspace():
                position += 1
            if position >= len(prefix):
                return values, False, True
            if prefix[position] == "]":
                return values, False, False
        try:
            value, next_position = decoder.raw_decode(prefix, position)
        except json.JSONDecodeError as error:
            return values, False, _has_cut_off_json_prefix(prefix, error)
        values.append(value)
        position = next_position
        while position < len(prefix) and prefix[position].isspace():
            position += 1
        if position >= len(prefix):
            return values, False, True
        if prefix[position] == "]":
            return values, not prefix[position + 1 :].strip(), False
        if prefix[position] != ",":
            return values, False, False


def snapshot_paragraph_state(
    document: Any, source_texts: dict[int, str] | None = None
) -> dict[int, tuple[Any, Any]]:
    """按对象身份保存分类日志快照；底图段落沿用移除 IL 前的原文预览。"""
    return {
        id(paragraph): ((source_texts or {}).get(id(paragraph), paragraph.unicode),
                        paragraph.pdf_paragraph_composition)
        for page in document.page
        for paragraph in page.pdf_paragraph
    }


def classify_paragraphs(
    document: Any, original: dict[int, tuple[Any, Any]], api_key: str = ""
) -> list[dict[str, Any]]:
    """Whether each paragraph ended with model output written back.

    BabelDOC's post_translate_paragraph is the only step before typesetting
    that replaces pdf_paragraph_composition, and rollbacks restore the original
    object, so a paragraph still holding its original composition keeps its
    original glyphs and layout. Text equality is not enough: BabelDOC also
    writes back an output identical to the paragraph's text.
    """
    records = []
    for page_index, page in enumerate(document.page):
        for paragraph_index, paragraph in enumerate(page.pdf_paragraph):
            text, composition = original.get(
                id(paragraph), (paragraph.unicode, paragraph.pdf_paragraph_composition)
            )
            records.append(
                {
                    "page": page_index + 1,
                    "index": paragraph_index,
                    "preview": _text_preview(text, api_key)[:60],
                    "decision": "kept"
                    if paragraph.pdf_paragraph_composition is composition
                    else "translated",
                }
            )
    return records


def restore_paragraph_snapshots(
    snapshots: dict[int, tuple[Any, Any, Any]], paragraph_ids: set[int]
) -> None:
    """Restore the original text and composition for paragraphs kept untranslated."""
    for paragraph_id in paragraph_ids:
        snapshot = snapshots.get(paragraph_id)
        if snapshot is None:
            continue
        paragraph, original_unicode, original_composition = snapshot
        paragraph.unicode = original_unicode
        paragraph.pdf_paragraph_composition = original_composition


def rollback_fragment_group(
    policy: Any,
    request_state: dict[str, Any],
    group_members: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    reason: str,
    exempt_failure_ids: set[int] | None = None,
) -> set[int]:
    """Restore a linked group, excluding verbatim members from failure counts."""
    if exempt_failure_ids is None:
        exempt_failure_ids = set()
    paragraph_ids = {
        id(member["paragraph"])
        for member in group_members
        if member.get("paragraph") is not None
    }
    restore_paragraph_snapshots(
        request_state.get("document_paragraph_snapshots", {}), paragraph_ids
    )
    request_state.setdefault("translated_paragraph_ids", set()).difference_update(
        paragraph_ids
    )
    request_state.setdefault("final_fragment_failure_ids", set()).update(paragraph_ids)
    for member in group_members:
        paragraph = member.get("paragraph")
        if paragraph is not None and id(paragraph) not in exempt_failure_ids:
            policy.record_failure(paragraph, reason)
    return paragraph_ids


def _clear_unkept_fragment_outputs(
    accepted_outputs: dict[int, dict[str, Any]],
    member_ids: set[int],
    kept_verbatim_ids: set[int],
) -> None:
    for member_id in member_ids - kept_verbatim_ids:
        accepted_outputs.pop(member_id, None)


def _mark_paragraph_kept_verbatim(
    request_state: dict[str, Any], policy: Any, paragraph: Any
) -> None:
    if paragraph is None:
        return
    paragraph_id = id(paragraph)
    request_state.setdefault("kept_verbatim_paragraph_ids", set()).add(paragraph_id)
    request_state.get("final_fragment_failure_ids", set()).discard(paragraph_id)
    request_state.get("translated_paragraph_ids", set()).discard(paragraph_id)
    policy.clear_failure(paragraph)


def record_submitted_paragraphs(
    policy: Any,
    input_items: list[dict[str, Any]],
    prepared_paragraphs: list[Any],
    submitted_paragraph_ids: set[int],
) -> None:
    """Count paragraphs only once they are part of an actual completion request."""
    for item_index, input_item in enumerate(input_items):
        try:
            paragraph_index = int(input_item.get("id", item_index))
        except (TypeError, ValueError):
            continue
        if paragraph_index < 0 or paragraph_index >= len(prepared_paragraphs):
            continue
        paragraph = prepared_paragraphs[paragraph_index]
        if paragraph is None:
            continue
        paragraph_id = id(paragraph)
        policy._record_attempt(paragraph)
        submitted_paragraph_ids.add(paragraph_id)


def record_submitted_batch_failures(
    policy: Any,
    paragraph_snapshots: dict[int, tuple[Any, Any, Any]],
    submitted_paragraph_ids: set[int],
    message: str,
) -> None:
    """Mark sent paragraphs as failed when a fatal error prevents result application."""
    for paragraph_id in submitted_paragraph_ids:
        snapshot = paragraph_snapshots.get(paragraph_id)
        if snapshot is not None:
            policy.record_failure(snapshot[0], message)


def translate_json_items_with_splitting(
    items: list[dict[str, Any]],
    request: Any,
    budget: RequestBudget,
    on_truncation: Any = None,
    repack_remaining: Any = None,
    defer_remaining: Any = None,
    on_zero_prefix: Any = None,
    stop_when_capped: bool = False,
    single_pass: bool = False,
    on_batch_error: Any = None,
) -> list[dict[str, Any]]:
    """Translate from one ordered queue, returning only unconfirmed items to its head.

    When ``defer_remaining`` is supplied, this function handles exactly one request;
    the document executor owns the shared queue and will repack the returned suffix
    together with all later paragraphs. Without it, this function drives that same
    queue itself. A zero-prefix truncation only sets a half-size cap for the next
    request; it never sends both halves as pre-formed child batches.

    ``single_pass`` (repair): every item is submitted at most once — after a
    truncated response the unconfirmed items are failed, never re-sent.
    ``on_batch_error`` (repair): a request error fails only that batch and the
    loop continues, so earlier batches keep their results; the callback gets
    the exception. A request-cap stop still ends the loop.
    """

    def item_key(item: dict[str, Any], index: int) -> str:
        return str(item.get("id", index))

    def merge_results(
        batch: list[dict[str, Any]], results: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        by_id = {str(result.get("id")): result for result in results}
        merged = []
        for index, item in enumerate(batch):
            result = by_id.get(item_key(item, index))
            if result is None:
                result = _failed_json_items(
                    [item], "模型未返回该段的有效译文，已保留原文。"
                )[0]
            merged.append(result)
        return merged

    def observe_successes(
        input_batch: list[dict[str, Any]],
        output_batch: list[dict[str, Any]],
    ) -> None:
        if on_truncation is None:
            return
        successful_inputs = []
        successful_outputs = []
        for input_item, output_item in zip(input_batch, output_batch):
            if not output_item.get("_ztf_failed"):
                successful_inputs.append(input_item)
                successful_outputs.append(output_item)
        if successful_inputs:
            on_truncation(successful_inputs, successful_outputs)

    if not items:
        return []

    pending = list(items)
    results_by_id: dict[str, dict[str, Any]] = {}
    next_item_limit: int | None = None
    document_executor_owns_queue = defer_remaining is not None

    while pending:
        if repack_remaining is None:
            batch = pending[:next_item_limit] if next_item_limit else pending[:]
        else:
            batches = [part for part in repack_remaining(pending) if part]
            batch = batches[0] if batches else pending[:]
            if next_item_limit is not None:
                batch = batch[:next_item_limit]
        if not batch:
            batch = pending[:1]
        next_item_limit = None

        if budget.requests >= budget.max_requests and stop_when_capped:
            results_by_id.update(
                {
                    str(result.get("id")): result
                    for result in _failed_json_items(
                        pending, "请求上限已用完，补译未发送，已保留原文。"
                    )
                }
            )
            break
        if budget.planned <= budget.requests:
            budget.add_additional_requests(1)
        if on_batch_error is None:
            response = request_once(budget, lambda: request(batch))
        else:
            try:
                response = request_once(budget, lambda: request(batch))
            except RequestCapExceeded:
                results_by_id.update(
                    {
                        str(result.get("id")): result
                        for result in _failed_json_items(
                            pending, "请求上限已用完，补译未发送，已保留原文。"
                        )
                    }
                )
                break
            except Exception as error:
                on_batch_error(error)
                results_by_id.update(
                    {
                        str(result.get("id")): result
                        for result in _failed_json_items(
                            batch, "该批补译请求失败，已保留原文。"
                        )
                    }
                )
                pending = pending[len(batch) :]
                continue
        content, finish_reason = response[0], response[1]
        refusal = response[2] if len(response) > 2 else None
        finish_reason = str(finish_reason or "").lower()
        if refusal or finish_reason in {"content_filter", "refusal"}:
            aligned = _failed_json_items(
                batch, "模型拒绝或过滤了该批次，已保留原文。"
            )
            results_by_id.update(
                {str(result.get("id")): result for result in aligned}
            )
            pending = pending[len(batch) :]
            if document_executor_owns_queue:
                break
            continue

        cleaned = str(content or "").strip()
        if not cleaned and finish_reason != "length":
            aligned = _failed_json_items(batch, "模型返回空内容，已保留原文。")
            results_by_id.update(
                {str(result.get("id")): result for result in aligned}
            )
            pending = pending[len(batch) :]
            if document_executor_owns_queue:
                break
            continue
        if cleaned.startswith("<json>"):
            cleaned = cleaned[6:]
        if cleaned.endswith("</json>"):
            cleaned = cleaned[:-7]
        if cleaned.startswith("```json"):
            cleaned = cleaned[7:]
        elif cleaned.startswith("```"):
            cleaned = cleaned[3:]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip()

        parsed, complete_array, cutoff_error = _parse_json_array_prefix(cleaned)
        is_truncated = finish_reason == "length" or cutoff_error
        if not is_truncated:
            if not complete_array:
                aligned = _failed_json_items(
                    batch, "模型返回了无效的 JSON，已保留原文。"
                )
            else:
                aligned = _align_json_items(batch, parsed)
                observe_successes(batch, aligned)
            results_by_id.update(
                {str(result.get("id")): result for result in aligned}
            )
            pending = pending[len(batch) :]
            if document_executor_owns_queue:
                break
            continue

        # A truncated response never confirms its last parsed object, even when
        # finish_reason says "length" after a syntactically closed JSON array.
        complete_prefix = parsed[:-1]
        parsed_id_counts: dict[str, int] = {}
        candidates_by_id: dict[str, dict[str, Any]] = {}
        for candidate in parsed:
            if not isinstance(candidate, dict) or candidate.get("id") is None:
                continue
            candidate_id = str(candidate["id"])
            parsed_id_counts[candidate_id] = parsed_id_counts.get(candidate_id, 0) + 1
        for candidate in complete_prefix:
            if not isinstance(candidate, dict) or candidate.get("id") is None:
                continue
            candidate_id = str(candidate["id"])
            candidates_by_id[candidate_id] = candidate

        confirmed_outputs: list[dict[str, Any]] = []
        for index, item in enumerate(batch):
            key = item_key(item, index)
            if parsed_id_counts.get(key) != 1 or key not in candidates_by_id:
                break
            candidate = candidates_by_id[key]
            translated = candidate.get("output", candidate.get("input"))
            if not isinstance(translated, str) or not translated.strip():
                break
            confirmed_outputs.append(
                {"id": item.get("id", index), "output": translated}
            )

        observe_successes(batch[: len(confirmed_outputs)], confirmed_outputs)
        results_by_id.update(
            {str(result.get("id")): result for result in confirmed_outputs}
        )
        unresolved_request_items = batch[len(confirmed_outputs) :]

        if single_pass:
            # Repair sends each item once: what the truncated answer did not
            # confirm keeps its original text instead of being re-sent.
            results_by_id.update(
                {
                    str(result.get("id")): result
                    for result in _failed_json_items(
                        unresolved_request_items,
                        "补译输出被截断，未确认的段落保留原文。",
                    )
                }
            )
            pending = pending[len(batch) :]
            continue

        if not confirmed_outputs and len(batch) == 1:
            failed = _failed_json_items(
                batch, "模型输出被截断，单段无法继续拆分，已保留原文。"
            )
            results_by_id.update(
                {str(result.get("id")): result for result in failed}
            )
            pending = pending[1:]
            if document_executor_owns_queue:
                break
            continue

        if unresolved_request_items and document_executor_owns_queue:
            if not confirmed_outputs and len(batch) > 1 and on_zero_prefix:
                on_zero_prefix(len(batch))
            deferred_results = defer_remaining(unresolved_request_items) or []
            results_by_id.update(
                {
                    str(result.get("id")): result
                    for result in merge_results(
                        unresolved_request_items, deferred_results
                    )
                }
            )
            break

        if confirmed_outputs:
            pending = pending[len(confirmed_outputs) :]
        else:
            # Keep the complete queue intact. The next request takes only its
            # first half; later items are then eligible for greedy repacking.
            next_item_limit = max(1, len(batch) // 2)

    return merge_results(items, list(results_by_id.values()))


def _redact(value: Any, api_key: str) -> str:
    text = str(value if value is not None else "")
    for variant in _api_key_variants(api_key):
        text = text.replace(variant, "[已隐藏]")
    return text


def _redact_payload(value: Any, api_key: str) -> Any:
    """Redact protocol values before JSON escapes quotes and backslashes."""
    if isinstance(value, str):
        return _redact(value, api_key)
    if isinstance(value, dict):
        return {
            _redact(key, api_key): _redact_payload(item, api_key)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_payload(item, api_key) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _redact(value, api_key)


def _emit(prefix: str, payload: dict[str, Any], api_key: str) -> None:
    safe_payload = _redact_payload(payload, api_key)
    line = prefix + json.dumps(safe_payload, ensure_ascii=False, default=str)
    print(line, flush=True)


_PRESERVATION_REASONS = frozenset({
    "ambiguous_prose_ownership", "page_background_boundary",
    "overlapping_graphic_boundaries", "unconfirmed_text_band",
    "unsupported_label_glyphs", "label_insertion_failed", "unsupported_row_glyphs",
    "ambiguous_row_correspondence", "row_measurement_failed", "row_target_outside_figure",
    "redaction_failed", "row_insertion_failed",
    "unconfirmed_graphic_ownership", "overlapping_row_targets",
    "redaction_intersects_non_target", "row_target_occupied", "redaction_intersects_annotation",
    "label_target_occupied", "label_target_outside_figure", "region_snapshot_failed",
    "region_rollback_failed", "region_write_failed_rolled_back",
    "mixed_prose_composition", "explicit_formula_ownership", "unsupported_prose_character",
    "unsupported_prose_style", "insufficient_prose_anchors", "missing_page_geometry",
    "insufficient_column_space",
})


def _preservation_warning(record: logging.LogRecord, api_key: str) -> dict[str, Any] | None:
    """只接受 helper 与正文排版的定位事件；输出数字定位及固定原因和状态。

    page 是 helper 提供的源 PDF 一基页号，region 是源页坐标；count 表示
    一条段落/区域保留记录，不能使用 helper 的字形数作为段落失败数。
    """
    events = {"ztf_figure_text": {"figure_text_preserved"},
              "ztf_inline_formulas": {"formula_source_preserved", "formula_source_pending"},
              "ztf_body_layout": {"body_layout_overflow"}}
    expected = events.get(record.name)
    if expected is None:
        return None
    try:
        value = json.loads(record.getMessage())
    except (TypeError, ValueError):
        return None
    if (not isinstance(value, dict) or not isinstance(value.get("event"), str)
            or value["event"] not in expected):
        return None
    return _preservation_item(value)


def _preservation_item(value: dict[str, Any]) -> dict[str, Any] | None:
    """统一新诊断与旧报告的数字定位；自由文本和未经确认的结果不传播。"""
    event = value.get("event")
    if not isinstance(event, str) or event not in {
            "figure_text_preserved", "formula_source_preserved", "formula_source_pending",
            "body_layout_overflow"}:
        return None
    page = value.get("page")
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        return None
    reason = value.get("reason")
    reason = reason if isinstance(reason, str) and reason in _PRESERVATION_REASONS else "unclassified"
    status = "pending_confirmation"
    if event == "figure_text_preserved" and reason not in {
            "unclassified", "region_rollback_failed", "label_insertion_failed",
            "redaction_failed", "row_insertion_failed"}:
        status = "layout_preserved"
    elif event == "formula_source_preserved" and reason in {
            "unsupported_prose_character", "unsupported_prose_style"}:
        status = "source_preserved"
    item = {"event": event, "page": page, "count": 1, "reason": reason, "status": status}
    region = value.get("region")
    if (isinstance(region, list) and len(region) == 4
            and all(isinstance(number, (int, float)) and not isinstance(number, bool)
                    and math.isfinite(number) for number in region)
            and region[0] < region[2] and region[1] < region[3]):
        item["region"] = [round(number, 2) for number in region]
    paragraph = value.get("paragraph")
    if isinstance(paragraph, int) and not isinstance(paragraph, bool) and paragraph > 0:
        item["paragraph"] = paragraph
    if event == "body_layout_overflow":
        overflow = value.get("overflow_pt")
        axis = value.get("axis")
        if (reason != "insufficient_column_space" or "paragraph" not in item or "region" not in item
                or isinstance(overflow, bool) or not isinstance(overflow, (int, float))
                or not math.isfinite(overflow) or overflow <= 0
                or not isinstance(axis, str) or axis not in {"horizontal", "vertical"}):
            return None
        item.update(overflow_pt=overflow, axis=axis)
    return item


def _safe_preservation_warnings(values: Any) -> list[dict[str, Any]]:
    """导出前再筛选旧记录，防止旁路写入状态中的自由文本进入协议或汇总日志。"""
    if not isinstance(values, list):
        return []
    safe = []
    seen_overflows = set()
    for value in values:
        item = _preservation_item(value) if isinstance(value, dict) else None
        if item is None:
            continue
        if item["event"] == "body_layout_overflow":
            key = (item["page"], item["paragraph"])
            if key in seen_overflows:
                continue
            seen_overflows.add(key)
        safe.append(item)
    return safe


class _SynchronousPolicyCapture(logging.Filter):
    """Collect policy records on the emitting thread before QueueHandler enqueues them."""

    def __init__(self, policy: "TranslationPolicy") -> None:
        super().__init__()
        self.policy = policy

    def filter(self, record: logging.LogRecord) -> bool:
        self.policy.handle(record)
        return True


def _install_synchronous_log_capture(babeldoc_main: Any, policy: "TranslationPolicy") -> None:
    """Keep policy collection ahead of BabelDOC 0.6.4's lossy QueueListener path."""
    original_speed_up_logs = babeldoc_main.speed_up_logs
    capture_filter = _SynchronousPolicyCapture(policy)

    @functools.wraps(original_speed_up_logs)
    def speed_up_logs_with_policy_capture() -> Any:
        root_logger = logging.getLogger()
        # Do not let QueueListener invoke policy later on its own thread; by then
        # thread-local paragraph context is gone and EvictQueue may have dropped logs.
        root_logger.handlers[:] = [
            handler for handler in root_logger.handlers if handler is not policy
        ]
        result = original_speed_up_logs()

        queue_handlers = [
            handler
            for handler in root_logger.handlers
            if isinstance(handler, logging.handlers.QueueHandler)
        ]
        if queue_handlers:
            queue_handlers[0].addFilter(capture_filter)
        elif root_logger.handlers:
            # Retain synchronous collection if another BabelDOC version does not
            # use QueueHandler, while preserving its configured output handlers.
            root_logger.handlers[0].addFilter(capture_filter)
        else:
            root_logger.addHandler(policy)
        return result

    babeldoc_main.speed_up_logs = speed_up_logs_with_policy_capture


class TranslationPolicy(logging.Handler):
    """Collect paragraph failures and token counts from BabelDOC's own logs."""

    _completion_tokens_re = re.compile(r"^Completion tokens:\s*(\d+)\s*$")
    _translation_counts_re = re.compile(
        r"Translation completed\.\s*Total:\s*(\d+)\s*,\s*Successful:\s*(\d+)\s*,\s*Fallback:\s*(\d+)",
        re.I,
    )

    def __init__(self) -> None:
        super().__init__(logging.NOTSET)
        self._lock = threading.Lock()
        self._thread_state = threading.local()
        self._attempted_paragraph_ids: dict[int, Any] = {}
        self._failed_paragraph_ids: set[int] = set()
        self.failure_reasons: dict[int, str] = {}
        self.paragraph_locations: dict[int, tuple[int, int]] = {}
        self._unbound_failed_paragraphs = 0
        self.paragraph_attempts = 0
        self.failed_paragraphs = 0
        self.track_pretranslate_attempts = True
        self.completion_tokens: int | None = None
        self.translation_counts: tuple[int, int, int] | None = None
        self.first_error = ""
        self.preservation_state: dict[str, Any] | None = None
        self.preservation_api_key = ""
        self._preservation_regions: set[str] = set()

    def _record_attempt(self, paragraph: Any) -> None:
        if paragraph is None:
            return
        paragraph_id = id(paragraph)
        with self._lock:
            # Keep the object alive so its id cannot be reused during the job.
            self._attempted_paragraph_ids.setdefault(paragraph_id, paragraph)
            self.paragraph_attempts = len(self._attempted_paragraph_ids)

    def record_failure(self, paragraph: Any, message: str) -> None:
        """Count a suppressed per-paragraph fallback while preserving its source text."""
        with self._lock:
            if paragraph is None:
                self._unbound_failed_paragraphs += 1
            else:
                paragraph_id = id(paragraph)
                self._attempted_paragraph_ids.setdefault(paragraph_id, paragraph)
                self._failed_paragraph_ids.add(paragraph_id)
                self.failure_reasons[paragraph_id] = sanitize_provider_error(message)
            self.paragraph_attempts = len(self._attempted_paragraph_ids)
            self.failed_paragraphs = (
                len(self._failed_paragraph_ids) + self._unbound_failed_paragraphs
            )
            if not self.first_error:
                self.first_error = sanitize_provider_error(self._first_line(message)) or (
                    "BabelDOC produced an unusable batch translation."
                )

    def clear_failure(self, paragraph: Any) -> None:
        """Remove a provisional failure once a later model echo keeps the source."""
        if paragraph is None:
            return
        with self._lock:
            self._failed_paragraph_ids.discard(id(paragraph))
            self.failure_reasons.pop(id(paragraph), None)
            self.failed_paragraphs = (
                len(self._failed_paragraph_ids) + self._unbound_failed_paragraphs
            )

    def instrument(self, il_translator_class: type) -> None:
        """Count paragraphs with text in both batch and fallback translation paths."""
        policy = self
        original_paragraph = il_translator_class.translate_paragraph
        original_pre_translate = il_translator_class.pre_translate_paragraph

        @functools.wraps(original_paragraph)
        def tracked_paragraph(instance: Any, *args: Any, **kwargs: Any) -> Any:
            paragraph = args[0] if args else kwargs.get("paragraph")
            missing = object()
            previous = getattr(policy._thread_state, "paragraph", missing)
            policy._thread_state.paragraph = paragraph
            try:
                return original_paragraph(instance, *args, **kwargs)
            finally:
                if previous is missing:
                    del policy._thread_state.paragraph
                else:
                    policy._thread_state.paragraph = previous

        @functools.wraps(original_pre_translate)
        def tracked_pre_translate(instance: Any, *args: Any, **kwargs: Any) -> Any:
            paragraph = args[0] if args else kwargs.get("paragraph")
            result = original_pre_translate(instance, *args, **kwargs)
            if (
                policy.track_pretranslate_attempts
                and isinstance(result, (tuple, list))
                and result
                and result[0] is not None
            ):
                policy._record_attempt(paragraph)
            return result

        il_translator_class.translate_paragraph = tracked_paragraph
        il_translator_class.pre_translate_paragraph = tracked_pre_translate

    @staticmethod
    def _is_paragraph_error(record: logging.LogRecord, message: str) -> bool:
        return (
            record.name.endswith(".il_translator")
            and (
                message.startswith("Error translating paragraph.")
                or message.startswith("ContentFilterError:")
            )
        )

    @staticmethod
    def _first_line(value: Any) -> str:
        text = str(value).strip()
        return text.splitlines()[0].strip() if text else ""

    @staticmethod
    def _exception_name(record: logging.LogRecord) -> str:
        exc_info = record.exc_info
        if exc_info and len(exc_info) > 1 and exc_info[1] is not None:
            return type(exc_info[1]).__name__
        return ""

    @staticmethod
    def _underlying_error(record: logging.LogRecord, message: str) -> str:
        exc_info = record.exc_info
        exception_name = ""
        if exc_info and len(exc_info) > 1 and exc_info[1] is not None:
            exception_name = type(exc_info[1]).__name__
            detail = TranslationPolicy._first_line(
                sanitize_provider_error(exc_info[1])
            )
            if detail:
                return detail

        if message.startswith("ContentFilterError:"):
            detail = TranslationPolicy._first_line(message.partition(":")[2])
            if detail.endswith("."):
                detail = detail[:-1].rstrip()
            if detail:
                return sanitize_provider_error(detail)

        # Paragraph source text can itself contain "Error:". BabelDOC appends
        # the actual exception at the end, so parse the final marker only.
        marker = message.rfind("Error:")
        if marker >= 0:
            detail = TranslationPolicy._first_line(message[marker + len("Error:"):])
            # BabelDOC appends a period after the exception text in this log message.
            if detail.endswith("."):
                detail = detail[:-1].rstrip()
            if detail:
                return sanitize_provider_error(detail)
        return sanitize_provider_error(
            exception_name
            or message.strip()
            or "BabelDOC reported a paragraph translation error."
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            item = _preservation_warning(record, self.preservation_api_key)
            if item is not None and self.preservation_state is not None:
                with self._lock:
                    if getattr(record, "_ztf_preservation_captured", False):
                        return
                    record._ztf_preservation_captured = True
                    # mono/dual 后处理可能再次遇到同一图区域，用户报告只展示一次。
                    key = json.dumps(item, sort_keys=True)
                    if item["event"] == "figure_text_preserved" and item["reason"] != "unclassified":
                        if key in self._preservation_regions:
                            return
                        self._preservation_regions.add(key)
                    elif item["event"] == "body_layout_overflow":
                        key = f"body_layout_overflow:{item['page']}:{item['paragraph']}"
                        if key in self._preservation_regions:
                            return
                        self._preservation_regions.add(key)
                    self.preservation_state.setdefault("preservation_warnings", []).append(item)
                    _write_job_log(self.preservation_state, item, self.preservation_api_key)
                return
            message = record.getMessage()
            token_match = self._completion_tokens_re.match(message)
            if token_match:
                with self._lock:
                    self.completion_tokens = int(token_match.group(1))

            counts_match = self._translation_counts_re.search(message)
            if counts_match:
                with self._lock:
                    self.translation_counts = tuple(
                        int(value) for value in counts_match.groups()
                    )

            if not self._is_paragraph_error(record, message):
                return

            paragraph = getattr(self._thread_state, "paragraph", None)
            with self._lock:
                if paragraph is not None:
                    paragraph_id = id(paragraph)
                    self._attempted_paragraph_ids.setdefault(paragraph_id, paragraph)
                    self._failed_paragraph_ids.add(paragraph_id)
                    self.paragraph_attempts = len(self._attempted_paragraph_ids)
                else:
                    # BabelDOC executor logging can lose thread-local context;
                    # each matching fallback error record still represents one failed paragraph.
                    self._unbound_failed_paragraphs += 1
                self.failed_paragraphs = (
                    len(self._failed_paragraph_ids) + self._unbound_failed_paragraphs
                )

            # Count the failed paragraph before extracting a human-readable
            # diagnostic so an empty or malformed exception message cannot hide it.
            try:
                error = self._underlying_error(record, message)
            except Exception:
                error = self._exception_name(record) or (
                    "BabelDOC reported a paragraph translation error."
                )
            with self._lock:
                if not self.first_error:
                    self.first_error = error
                if paragraph is not None:
                    self.failure_reasons[id(paragraph)] = error
        except Exception:
            # Diagnostics must never interfere with BabelDOC's translation threads.
            return

    def decision(self) -> dict[str, Any] | None:
        with self._lock:
            attempts = self.paragraph_attempts
            failures = self.failed_paragraphs
            first_error = self.first_error
            details = []
            for paragraph_id in sorted(self._failed_paragraph_ids, key=lambda key: self.paragraph_locations.get(key, (math.inf, key))):
                location = self.paragraph_locations.get(paragraph_id)
                details.append({
                    "page": location[0] + 1 if location is not None else None,
                    "paragraph": location[1] + 1 if location is not None else None,
                    "reason": self.failure_reasons.get(paragraph_id) or first_error or "应译段落未完成",
                })

        count_summary = self.count_summary()

        if failures:
            locations = "；".join(
                f"第 {item['page']} 页段落 {item['paragraph']}：{item['reason']}"
                for item in details if item["page"] is not None
            )
            return {
                "kind": "translation_failed",
                "failed_paragraphs": failures,
                "failures": details,
                "message": (locations or first_error or "应译段落补译后仍失败。")
                + (f"；{count_summary}" if count_summary else ""),
            }
        return None

    def count_summary(self) -> str:
        """Summarize final wrapper outcomes, including items kept as source text."""
        with self._lock:
            total = self.paragraph_attempts
            fallback = min(total, self.failed_paragraphs)
            translation_finished = self.translation_counts is not None
        if total <= 0 or not translation_finished:
            return ""
        successful = total - fallback
        return f"{total} 段中 {successful} 段成功（{fallback} 段保留原文）"


def _configure_logging(
    api_key: str, policy: TranslationPolicy, request_state: dict[str, Any] | None = None,
) -> None:
    policy.preservation_state = request_state
    policy.preservation_api_key = api_key

    class RedactingStreamHandler(logging.StreamHandler):
        def format(self, record: logging.LogRecord) -> str:
            item = _preservation_warning(record, api_key)
            if item is None and record.name == "ztf_body_layout":
                item = {"event": "preservation_diagnostic_rejected"}
            if item is None and record.name in {"ztf_figure_text", "ztf_inline_formulas"}:
                try:
                    value = json.loads(record.getMessage())
                except (TypeError, ValueError):
                    value = None
                if isinstance(value, dict) and (
                        "paragraph_start" in value or value.get("event") in (
                            "figure_text_preserved", "formula_source_preserved", "formula_source_pending")):
                    item = {"event": "preservation_diagnostic_rejected"}
            if item is not None:
                record = logging.makeLogRecord({**record.__dict__,
                    "msg": json.dumps(item, ensure_ascii=False), "args": ()})
            return _redact(super().format(record), api_key)

    handler = RedactingStreamHandler(stream=sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

    # BabelDOC's cli() uses basicConfig with a RichHandler that writes to stdout.
    # Configure the root first; basicConfig then leaves this sanitized stderr handler in place.
    root_logger = logging.getLogger()
    root_logger.handlers[:] = [handler, policy]
    root_logger.setLevel(logging.INFO)

    babeldoc_logger = logging.getLogger("babeldoc")
    babeldoc_logger.handlers.clear()
    babeldoc_logger.propagate = True


def _read_boolean_setting(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean value.")


def ensure_runner_options(arguments: list[str]) -> list[str]:
    """Always disable extra glossary/fallback calls and use this runner's prompt.

    The consistency + fragment prompt is owned here; any --custom-system-prompt
    passed by the caller (e.g. an older plugin build) is replaced, never kept,
    so the fragment rules cannot be lost.
    """
    result: list[str] = []
    skip_next = False
    for argument in arguments:
        if skip_next:
            skip_next = False
            continue
        if argument == "--custom-system-prompt":
            skip_next = True
            continue
        if argument.startswith("--custom-system-prompt="):
            continue
        result.append(argument)
    for flag in ("--no-auto-extract-glossary", "--disable-same-text-fallback"):
        if flag not in result:
            result.append(flag)
    result.extend(["--custom-system-prompt", CONSISTENCY_SYSTEM_PROMPT])
    return result


def _extract_json_array_prompt(text: str) -> tuple[str, list[dict[str, Any]]] | None:
    # Match the template's standalone heading. The same phrase can appear in a
    # paragraph serialized inside the JSON array, where it is not a delimiter.
    headings = list(re.finditer(r"(?m)^## Here is the input:[ \t]*$", text))
    if not headings:
        return None
    start = text.find("[", headings[-1].end())
    if start < 0:
        return None
    try:
        items = json.loads(text[start:])
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        return None
    return text[:start], items


def _normalize_cjk_tounicode(data: bytes) -> bytes:
    """Patch single-character destinations in the backend's CMap records.

    Keep unrelated entries (including multi-character destinations) verbatim.
    This deliberately handles bfchar, scalar ranges and array ranges,
    rather than parsing arbitrary source-PDF CMaps.
    """
    def destination(value: bytes) -> bytes:
        # MuPDF also emits five-digit scalar values for supplementary glyphs.
        if len(value) == 5:
            code = int(value, 16)
            if 0x2F800 <= code <= 0x2FA1F:
                return unicodedata.normalize("NFD", chr(code)).encode("utf-16-be").hex().encode()
            return value
        if len(value) % 4:
            return value
        raw = bytes.fromhex(value.decode("ascii"))
        try:
            char = raw.decode("utf-16-be")
        except UnicodeDecodeError:
            return value
        if len(char) == 1 and (
            0xF900 <= ord(char) <= 0xFAFF or 0x2F800 <= ord(char) <= 0x2FA1F
        ):
            return unicodedata.normalize("NFD", char).encode("utf-16-be").hex().encode()
        return value

    def block(match: re.Match[bytes]) -> bytes:
        kind, body = match.group("kind", "body")
        if kind == b"bfchar":
            changed = re.sub(
                rb"(?m)^(\s*<[0-9a-fA-F]+>\s*)<([0-9a-fA-F]+)>([ \t]*\r?$)",
                lambda entry: entry[1] + b"<" + destination(entry[2]) + b">" + entry[3],
                body,
            )
            return match[0].replace(body, changed, 1)

        def ranges(entry: re.Match[bytes]) -> list[bytes]:
            first, last, value, array = entry.group(1, 2, 3, 4)
            if array is not None:
                changed = re.sub(
                    rb"<([0-9a-fA-F]+)>",
                    lambda item: b"<" + destination(item[1]) + b">", array,
                )
                return [entry[0].replace(array, changed, 1)]
            start, stop = int(first, 16), int(last, 16)
            # Generated Identity-H fonts use two-byte CIDs. Leave other forms alone.
            if len(first) != 4 or len(last) != 4 or (len(value) != 5 and len(value) % 4):
                return [entry[0]]
            base = int(value, 16)
            lines = []
            run = start
            for cid in range(start, stop + 1):
                original = f"{base + cid - start:0{len(value)}x}".encode()
                normalized = destination(original)
                if normalized.lower() == original.lower():
                    continue
                if run < cid:
                    lines.append(f"<{run:04x}><{cid - 1:04x}><{base + run - start:0{len(value)}x}>")
                lines.append(f"<{cid:04x}><{cid:04x}><{normalized.decode('ascii')}>")
                run = cid + 1
            if not lines:
                return [entry[0]]
            if run <= stop:
                lines.append(f"<{run:04x}><{stop:04x}><{base + run - start:0{len(value)}x}>")
            return [line.encode() for line in lines]

        records = []
        changed = False
        cursor = 0
        for entry in re.finditer(
            rb"<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>\s*"
            rb"(?:<([0-9a-fA-F]+)>|(\[(?:\s*<[0-9a-fA-F]+>)*\s*\]))",
            body,
        ):
            # Keep an unsupported block intact instead of dropping its contents.
            if body[cursor:entry.start()].strip():
                return match[0]
            rewritten = ranges(entry)
            records.extend(rewritten)
            changed |= rewritten != [entry[0]]
            cursor = entry.end()
        if not changed or body[cursor:].strip():
            return match[0]
        return b"\n".join(
            str(len(records[offset:offset + 100])).encode() + b" beginbfrange\n"
            + b"\n".join(records[offset:offset + 100]) + b"\nendbfrange"
            for offset in range(0, len(records), 100)
        )

    return re.sub(
        rb"\d+ begin(?P<kind>bfchar|bfrange)\s*\n(?P<body>.*?)end(?P=kind)",
        block, data, flags=re.S,
    )


def _install_pdf_unicode_patch() -> None:
    from babeldoc.assets.embedding_assets_metadata import FONT_NAMES
    from babeldoc.format.pdf import high_level

    def reproduce_cmap(doc: Any) -> Any:
        seen = set()
        for page in doc:
            for font in page.get_fonts():
                name = re.sub(r"^[A-Z]{6}\+", "", font[3])
                if font[1] != "ttf" or name not in FONT_NAMES or ".ttf" not in font[4]:
                    continue
                kind, value = doc.xref_get_key(font[0], "ToUnicode")
                if kind != "xref":
                    continue
                xref = int(value.split()[0])
                if xref in seen:
                    continue
                seen.add(xref)
                original = doc.xref_stream(xref)
                normalized = _normalize_cjk_tounicode(original)
                if normalized != original:
                    doc.update_stream(xref, normalized)
        return doc

    # fix_cmap already saves to a working file before replacing each output PDF.
    high_level.reproduce_cmap = reproduce_cmap


def _install_min_request_patches(
    policy: TranslationPolicy,
    request_budget: RequestBudget,
    request_state: dict[str, Any],
    max_output_tokens: int,
    repair_failed: bool,
    translate_references: bool,
    api_key: str,
) -> None:
    """Batch the complete document, count requests, and suppress fallback calls."""
    import openai
    import babeldoc.format.pdf.document_il.midend.il_translator_llm_only as llm_module
    import babeldoc.translator.translator as translator_module
    from babeldoc.format.pdf.document_il.midend.il_translator import ILTranslator
    from babeldoc.format.pdf.document_il.midend.layout_parser import LayoutParser
    from babeldoc.format.pdf.document_il.midend.styles_and_formulas import StylesAndFormulas
    from babeldoc.format.pdf.document_il.midend.typesetting import Typesetting
    from babeldoc.translator.translator import OpenAITranslator

    _install_pdf_unicode_patch()
    _install_figure_background_hook(StylesAndFormulas, request_state, api_key)
    formula_spec = importlib.util.spec_from_file_location(
        "ztf_inline_formulas", os.path.join(os.path.dirname(__file__), "ztf_inline_formulas.py")
    )
    formula_module = importlib.util.module_from_spec(formula_spec)
    formula_spec.loader.exec_module(formula_module)
    formula_module.install_inline_formula_patch()
    original_openai = openai.OpenAI

    original_post_translate_paragraph = ILTranslator.post_translate_paragraph

    def log_applied(
        paragraph: Any,
        overridden: bool,
        outcome: str = "translated",
    ) -> None:
        accepted = request_state.get("accepted_outputs", {}).pop(id(paragraph), None)
        if accepted is None:
            return
        metadata = accepted.get("metadata") or {}
        _write_job_log(
            request_state,
            {
                "event": "item_outcome",
                "phase": "main",
                "id": accepted.get("item_id"),
                "outcome": outcome,
                "reason": "模型原样返回，保留原段落与排版。" if outcome == "kept_verbatim" else "",
                "babeldoc_check_overridden": overridden,
                "fragment": bool(metadata.get("fragment")),
                "fragment_type": metadata.get("fragment_type"),
                "fragment_id": metadata.get("fragment_id"),
                "preview": _text_preview(accepted.get("source", ""), api_key),
                "output_preview": _text_preview(accepted.get("text", ""), api_key),
            },
            api_key,
        )

    @functools.wraps(original_post_translate_paragraph)
    def post_translate_paragraph_with_log(instance: Any, paragraph: Any, *args: Any, **kwargs: Any) -> Any:
        translate_input = args[1] if len(args) > 1 else kwargs.get("translate_input")
        translated_text = args[2] if len(args) > 2 else kwargs.get("translated_text")
        normalized_text = _normalize_translated_punctuation(translated_text)
        if normalized_text != translated_text:
            args = list(args)
            if len(args) > 2:
                args[2] = normalized_text
            else:
                kwargs = dict(kwargs)
                kwargs["translated_text"] = normalized_text
            translated_text = normalized_text
        source = getattr(translate_input, "unicode", None)
        accepted = request_state.get("accepted_outputs", {}).get(id(paragraph))
        if accepted is None:
            return original_post_translate_paragraph(
                instance, paragraph, *args, **kwargs
            )
        outcome, result = _apply_translation_output(
            source,
            translated_text,
            lambda: original_post_translate_paragraph(instance, paragraph, *args, **kwargs),
            model_output=accepted.get("text"),
        )
        if outcome == "kept_verbatim":
            _mark_paragraph_kept_verbatim(request_state, policy, paragraph)
        log_applied(paragraph, overridden=False, outcome=outcome)
        return result

    ILTranslator.post_translate_paragraph = post_translate_paragraph_with_log

    # Keep the pre-translation paragraph text for the link mapping and for
    # diagnostics.  ILTranslatorLLMOnly has its own translate method, so both
    # classes are wrapped; a second call never overwrites the source text.
    source_text_by_id = request_state.setdefault("source_paragraph_text", {})

    def snapshot_paragraph_source_text(document: Any) -> None:
        for page in getattr(document, "page", ()) or ():
            for paragraph in getattr(page, "pdf_paragraph", ()) or ():
                text = getattr(paragraph, "unicode", None)
                if text and id(paragraph) not in source_text_by_id:
                    source_text_by_id[id(paragraph)] = str(text)
                if _is_body_text_paragraph(paragraph) and not _is_independent_formula_paragraph(paragraph):
                    size = _source_body_font_size(paragraph)
                    if size is not None:
                        request_state.setdefault("body_source_font_sizes", {})[id(paragraph)] = size

    def prepare_source_body_style(paragraph: Any) -> None:
        size = request_state.get("body_source_font_sizes", {}).get(id(paragraph))
        if size is not None and paragraph.pdf_style is not None:
            # 只在实际准备送译时复制本段 base_style，保持保留段及强调样式不变。
            paragraph.pdf_style = copy.copy(paragraph.pdf_style)
            paragraph.pdf_style.font_size = size

    for translator_class in (ILTranslator, llm_module.ILTranslatorLLMOnly):
        original_translate = getattr(translator_class, "translate", None)
        if original_translate is None:
            continue

        @functools.wraps(original_translate)
        def translate_with_source_snapshot(
            instance: Any, document: Any, *args: Any,
            _original: Any = original_translate, **kwargs: Any
        ) -> Any:
            # 方案 A：表注保留原文（不翻译、不合并）；snapshot 只记录原文，
            # 供 links.json 恢复链接使用。
            snapshot_paragraph_source_text(document)
            return _original(instance, document, *args, **kwargs)

        translator_class.translate = translate_with_source_snapshot

    original_generate_fallback_line_layouts = (
        LayoutParser.generate_fallback_line_layout_for_page
    )

    @functools.wraps(original_generate_fallback_line_layouts)
    def generate_fallback_line_layouts_with_caption_merge(
        instance: Any, page: Any, progress: Any
    ) -> Any:
        # 必须在 pdf_paragraph 生成和表格内容判定之前把题注碎片并回 caption 框，
        # 否则题注会被拆成多个段落，部分碎片被保留、部分被送译（中英混杂）。
        result = original_generate_fallback_line_layouts(instance, page, progress)
        _merge_caption_fragment_layouts(page)
        return result

    LayoutParser.generate_fallback_line_layout_for_page = (
        generate_fallback_line_layouts_with_caption_merge
    )
    def apply_accepted_after_babeldoc_rejection(owner: Any, args: tuple[Any, ...]) -> bool:
        """BabelDOC re-checks length after our validation and hands rejected
        paragraphs to its fallback translator. Our checks are authoritative
        (e.g. "Recall" → "召回率" is 1→3 tokens, valid but rejected by BabelDOC),
        so apply the accepted text directly; if that fails, queue repair.
        Returns True when the paragraph was handled here."""
        paragraph = args[0] if args else None
        accepted = request_state.get("accepted_outputs", {}).get(id(paragraph))
        if paragraph is None or accepted is None:
            return False
        tracker = args[3] if len(args) > 3 else accepted.get("tracker")
        pbar = args[2] if len(args) > 2 else None
        try:
            translate_input = accepted["translate_input"]
            accepted_text = _normalize_translated_punctuation(accepted["text"])
            outcome, _ = _apply_translation_output(
                getattr(translate_input, "unicode", None),
                accepted_text,
                lambda: original_post_translate_paragraph(
                    owner, paragraph, tracker, translate_input, accepted_text
                ),
            )
            if outcome == "kept_verbatim":
                _mark_paragraph_kept_verbatim(request_state, policy, paragraph)
        except Exception as error:
            request_state.get("accepted_outputs", {}).pop(id(paragraph), None)
            queue_unapplied_for_repair(paragraph, accepted, error)
        else:
            log_applied(paragraph, overridden=True, outcome=outcome)
        if pbar is not None and hasattr(pbar, "advance"):
            pbar.advance(1)
        return True

    def queue_unapplied_for_repair(paragraph: Any, accepted: dict[str, Any], error: Exception) -> None:
        reason = "译文无法应用到段落，已进入合并补译。" if repair_failed else "译文无法应用到段落，已保留原文。"
        metadata = accepted.get("metadata") or {}
        request_state.get("translated_paragraph_ids", set()).discard(id(paragraph))
        _write_job_log(
            request_state,
            {
                "event": "item_outcome",
                "phase": "main",
                "id": accepted.get("item_id"),
                "outcome": "needs_repair" if repair_failed else "retained_source",
                "reason": reason,
                "checks": {"apply_error": log_safe_error(error, api_key)},
                "fragment": bool(metadata.get("fragment")),
                "fragment_type": metadata.get("fragment_type"),
                "fragment_id": metadata.get("fragment_id"),
                "preview": _text_preview(accepted.get("source", ""), api_key),
                "output_preview": "",
            },
            api_key,
        )
        if not repair_failed or request_state.get("fatal_error"):
            if not repair_failed:
                _record_quality_failure(
                    request_state,
                    paragraph,
                    reason,
                    {"apply_error": True},
                    api_key,
                    phase="main",
                )
            policy.record_failure(paragraph, reason)
            return
        request_state.setdefault("failed_batch_paragraph_ids", set()).add(id(paragraph))
        request_state.setdefault("repair_records", {})[id(paragraph)] = {
            "paragraph": paragraph,
            "translate_input": accepted.get("translate_input"),
            "tracker": accepted.get("tracker"),
            "source": accepted.get("source", ""),
            "reason": reason,
            "checks": {"apply_error": True},
            "metadata": metadata,
            "layout_label": _paragraph_layout_label(paragraph),
            "fragment": bool(metadata.get("fragment")),
            "repair_status": "pending",
        }
        group_id = metadata.get("fragment_id")
        if group_id:
            # A fragment pair is one unit: undo an already-applied sibling so the
            # repair pass (which adds every member of an invalid group) rewrites both.
            request_state.setdefault("invalid_fragment_groups", {}).setdefault(str(group_id), reason)
            member_ids = {
                id(member["paragraph"])
                for member in request_state.get("fragment_group_members", {}).get(str(group_id), ())
            }
            restore_paragraph_snapshots(
                request_state.get("document_paragraph_snapshots", {}), member_ids
            )
            request_state.get("translated_paragraph_ids", set()).difference_update(member_ids)
            kept_verbatim_ids = request_state.get(
                "kept_verbatim_paragraph_ids", set()
            )
            _clear_unkept_fragment_outputs(
                request_state.get("accepted_outputs", {}),
                member_ids,
                kept_verbatim_ids,
            )

    def _font_policy_body(paragraph: Any) -> bool:
        if id(paragraph) not in request_state.get("translated_paragraph_ids", set()):
            return False
        if not _is_body_text_paragraph(paragraph):
            return False
        return not _is_independent_formula_paragraph(paragraph)

    original_layout_typesetting_units = Typesetting._layout_typesetting_units

    @functools.wraps(original_layout_typesetting_units)
    def layout_with_body_line_spacing(
        instance: Any,
        typesetting_units: Any,
        box: Any,
        scale: float,
        line_skip: float,
        paragraph: Any,
        use_english_line_break: bool = True,
    ) -> Any:
        if not _font_policy_body(paragraph):
            return original_layout_typesetting_units(
                instance,
                typesetting_units,
                box,
                scale,
                line_skip,
                paragraph,
                use_english_line_break,
            )
        # 记录原生换行器给出的实际笔位。公式的可视框可带横向、纵向偏移。
        placements = []

        def place(source: Any, x: float, y: float, factor: float) -> Any:
            placed = source.relocate(x, y, factor)
            placements.append((y, x, source, placed))
            return placed

        trial_units = []
        for source in typesetting_units:
            trial = copy.copy(source)
            trial.relocate = functools.partial(place, source)
            trial_units.append(trial)
        lookahead = _body_atom_lookahead(trial_units, box.x2 - box.x)
        previous = instance.__dict__.get("_get_width_before_next_break_point")
        instance._get_width_before_next_break_point = (
            lambda suffix, factor: lookahead.get(id(suffix[0]), 0.0) * factor
            if suffix else 0.0
        )
        try:
            result, fits = original_layout_typesetting_units(
                instance,
                trial_units,
                box,
                1.0,
                1.5,
                paragraph,
                use_english_line_break,
            )
            if not fits:
                return result, False
            adjusted = []
            shift = 0.0
            ceiling = box.y2
            gap = float(paragraph.pdf_style.font_size) * 0.5
            for baseline, row in itertools.groupby(placements, key=lambda p: p[0]):
                line = list(row)
                shift = max(shift, max(placed.box.y2 for _, _, _, placed in line) - ceiling)
                # 始终从源单元定位到最终笔位，曲线和 Form 保留从原路径到页面的矩阵。
                for _, x, source, placed in line:
                    adjusted.append(source.relocate(x, baseline - shift, 1.0) if shift else placed)
                ceiling = min(placed.box.y for _, _, _, placed in line) - shift - gap
            result = adjusted
            fits = fits and all(
                unit.box.x >= box.x - 0.001 and unit.box.x2 <= box.x2 + 0.001
                and unit.box.y >= box.y - 0.001 and unit.box.y2 <= box.y2 + 0.001
                for unit in result
            )
            return result, fits
        finally:
            if previous is None:
                del instance._get_width_before_next_break_point
            else:
                instance._get_width_before_next_break_point = previous

    Typesetting._layout_typesetting_units = layout_with_body_line_spacing

    original_get_optimal_scale = Typesetting._get_optimal_scale

    @functools.wraps(original_get_optimal_scale)
    def get_optimal_scale_with_capture(
        instance: Any,
        paragraph: Any,
        page: Any,
        typesetting_units: Any,
        use_english_line_break: bool = True,
    ) -> float:
        if _font_policy_body(paragraph):
            return 1.0
        scale = original_get_optimal_scale(
            instance,
            paragraph,
            page,
            typesetting_units,
            use_english_line_break,
        )
        request_state.setdefault("body_raw_scales", {})[id(paragraph)] = float(scale)
        return scale

    Typesetting._get_optimal_scale = get_optimal_scale_with_capture

    original_preprocess_document = Typesetting.preprocess_document

    @functools.wraps(original_preprocess_document)
    def preprocess_document_with_body_scale_classes(
        instance: Any, document: Any, pbar: Any
    ) -> Any:
        result = original_preprocess_document(instance, document, pbar)
        # BabelDOC clamps every paragraph to a document-wide mode scale. Restore
        # each paragraph's independent pre-clamp result first so the custom body
        # policy does not change captions, tables, formulas, or other layout types.
        # The common per-class body scale is applied later, against the final
        # paragraph boxes (see typesetting_document_two_phase).
        raw_scales = request_state.get("body_raw_scales", {})
        for page in getattr(document, "page", ()) or ():
            for paragraph in getattr(page, "pdf_paragraph", ()) or ():
                paragraph.optimal_scale = float(raw_scales.get(id(paragraph), 1.0))
        return result

    Typesetting.preprocess_document = preprocess_document_with_body_scale_classes

    original_render_page = Typesetting.render_page

    def apply_common_body_scales(
        instance: Any, deferred: list[tuple[Any, Any, Any]]
    ) -> None:
        """正文在最终段落框内保持原字号，真实溢出由完整试排后统计。"""
        groups: dict[float, list[tuple[Any, float]]] = {}
        for paragraph, page, fonts in deferred:
            if not _font_policy_body(paragraph):
                continue
            try:
                font_size = float(paragraph.pdf_style.font_size)
            except (TypeError, ValueError, AttributeError):
                continue
            try:
                units = instance.create_typesetting_units(paragraph, fonts)
                if all(unit.can_passthrough for unit in units):
                    continue
                raw_scale = float(instance._get_optimal_scale(paragraph, page, units))
            except Exception:
                continue
            # 只归并诊断统计；paragraph 的实际字号仍保留源值。
            groups.setdefault(round(font_size, 2), []).append((paragraph, raw_scale))

        class_summary = []
        for font_size, members in sorted(groups.items()):
            common_scale, final_scales, overflow_count = body_font_scale_plan(
                [raw for _, raw in members]
            )
            for (paragraph, _), final_scale in zip(members, final_scales):
                paragraph.optimal_scale = final_scale
            class_summary.append(
                {
                    "original_font_size": font_size,
                    "paragraph_count": len(members),
                    "common_scale": round(common_scale, 4),
                    "overflow_paragraphs": overflow_count,
                }
            )
        request_state["body_font_class_summary"] = class_summary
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

    def prelayout_body_columns(instance: Any, entries: list[tuple[Any, Any, Any]], source_boxes: dict[int, Any]) -> None:
        """在页内同栏硬边间原字号试排，成功整组落地；不足只登记实际测量。

        source_boxes 是上游缩框前的段落框。组只包含译文正文与几何唯一归属
        的页级公式/编号；其他段落、图表和未知页级对象均作不可穿越边界。
        """
        if not entries:
            return
        page = entries[0][1]
        bounds = _box_tuple(getattr(getattr(page, "cropbox", None), "box", None))
        if bounds is None:
            return
        from babeldoc.format.pdf.document_il import Box

        bodies = [(p, fonts) for p, _, fonts in entries if _font_policy_body(p)
                  and id(p) not in request_state.get("body_rendered_compositions", {})]
        if not bodies:
            return
        # 原有段落的横向相交区形成栏；跨栏正文不参与借空间。
        columns = []
        for p, fonts in sorted(bodies, key=lambda item: source_boxes[id(item[0])].x):
            box = source_boxes[id(p)]
            if box.x2 - box.x > (bounds[2] - bounds[0]) * 0.65:
                continue
            column = next((c for c in columns if abs(c[0] - box.x) < 12
                           and min(c[1], box.x2) > max(c[0], box.x)), None)
            if column is None:
                columns.append([box.x, box.x2, [(p, fonts)]])
            else:
                column[1] = max(column[1], box.x2)
                column[2].append((p, fonts))

        def overlaps(a: Any, b: Any) -> bool:
            return min(a.x2, b.x2) > max(a.x, b.x) and min(a.y2, b.y2) > max(a.y, b.y)

        def contained(box: Any, area: Any) -> bool:
            return (box is not None and box.x >= area.x - 2 and box.x2 <= area.x2 + 2
                    and box.y >= area.y - 2 and box.y2 <= area.y2 + 2)

        def shift_object(owner: Any, dy: float) -> Any:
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

        def visible_box(obj: Any) -> Any:
            return getattr(getattr(obj, "visual_bbox", None), "box", None) or obj.box

        def fixed_curve_box(curve: Any, box: Any) -> Any:
            # 水平、垂直描边的 IL 框只包住中心线。仅在归属判定后补上法向线宽。
            horizontal, vertical = box.y == box.y2, box.x == box.x2
            if horizontal == vertical or not curve.stroke_path:
                return box
            from pymupdf import Matrix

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

        source_fonts = {f.font_id: f for f in page.pdf_font}
        def occupied_box(obj: Any) -> Any:
            box = visible_box(obj)
            style = getattr(obj, "pdf_style", None)
            font = source_fonts.get(style.font_id) if style else None
            if font and font.ascent is not None and font.descent is not None:
                size = style.font_size / 1000
                return Box(box.x, min(box.y, obj.box.y + font.descent * size),
                           box.x2, max(box.y2, obj.box.y + font.ascent * size))
            return box

        def envelope(boxes: list[Any]) -> Any:
            return Box(min(b.x for b in boxes), min(b.y for b in boxes),
                       max(b.x2 for b in boxes), max(b.y2 for b in boxes))

        def mid_y(box: Any) -> float:
            return (box.y + box.y2) / 2

        # 在全页只判定一次所有权。可视框来自源字形轮廓，数学大括号的笔位
        # 可能在检测框外。横线可零高，不能用正面积相交判定它的归属。
        layouts = [l for l in page.page_layout if _box_tuple(l.box) is not None]
        equations = []
        fixed = [l.box for l in layouts if str(l.class_name).lower() in {
            "figure", "table", "title", "caption", "figure_caption", "table_caption"}]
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
            region = envelope([r.box for r in regions])
            intersected_columns = sum(min(right, region.x2) > max(left, region.x)
                                      for left, right, _ in columns)
            equations.append({"region": region, "layouts": regions, "objects": [],
                              "movable": len(captions) == 1 and (l.conf or 0) >= 0.5
                              and intersected_columns == 1})
        for attr in ("pdf_character", "pdf_curve", "pdf_form", "pdf_figure"):
            for index, obj in enumerate(getattr(page, attr, ())):
                if obj.box is None:
                    continue
                if attr == "pdf_character" and (obj.char_unicode or "").isspace():
                    continue
                box = visible_box(obj)
                candidates = [e for e in equations if min(e["region"].x2, box.x2) >= max(e["region"].x, box.x)
                              and min(e["region"].y2, box.y2) >= max(e["region"].y, box.y)]
                if len(candidates) == 1 and attr != "pdf_figure" and any(
                    contained(box, l.box) for l in candidates[0]["layouts"]
                ):
                    candidates[0]["objects"].append((attr, index, obj))
                else:
                    barrier = fixed_curve_box(obj, box) if attr == "pdf_curve" else box
                    fixed.append(barrier)
                    if barrier is not box and box.x == box.x2:
                        vertical_strokes.append((box.x, barrier))
                    for e in candidates:
                        e["movable"] = False
        movable = []
        for e in equations:
            boxes = [visible_box(obj) for _, _, obj in e["objects"]]
            occupied = [occupied_box(obj) for _, _, obj in e["objects"]]
            if e["movable"] and boxes and all(
                any(contained(box, l.box) for box in boxes) for l in e["layouts"]
            ):
                e["box"] = envelope(occupied)
                movable.append(e)
            else:
                fixed.append(envelope([e["region"], *boxes]))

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
                    boxes.extend((occupied_box(obj) if text_metrics else visible_box(obj))
                                 for obj in [*chars, *curves, *forms]
                                 if obj.box and not (getattr(obj, "char_unicode", "") or "").isspace())
            return boxes

        from typing import NamedTuple

        class BodyMeasure(NamedTuple):
            height: float
            above: float
            below: float
            overflow: float
            ink: list[Any]

        def measure(p: Any, units: list[Any], right: float) -> BodyMeasure:
            # 先在整栏宽度下完整换行，再用原排版器找可接受的底线。
            b = source_boxes[id(p)]
            generous = Box(b.x, b.y2 - 16384.0, right, b.y2)
            def trial(height: float) -> tuple[list[Any], bool]:
                return instance._layout_typesetting_units(
                    units, Box(b.x, b.y2 - height, right, b.y2), 1.0, 1.5, p)
            placed, fits = trial(generous.y2 - generous.y)
            horizontal = max((max(b.x - u.box.x, u.box.x2 - right) for u in placed), default=0.0)
            if not fits or not placed:
                shortage = max(horizontal, max(u.width for u in units) - (right - b.x))
                return BodyMeasure(0.0, 0.0, 0.0, max(0.0, shortage), [])
            occupied = ink_boxes(placed)
            if not occupied:
                return BodyMeasure(0.0, 0.0, 0.0, 0.0, [])
            ink = envelope(occupied)
            height = b.y2 - min(u.box.y for u in placed) + 0.01
            if not trial(height)[1]:
                low = height
                high = generous.y2 - generous.y
                while high - low > 0.01:
                    middle = (high + low) / 2
                    if trial(middle)[1]:
                        high = middle
                    else:
                        low = middle
                height = high
            return BodyMeasure(height, max(0.0, ink.y2 - b.y2), b.y2 - ink.y, 0.0, ink_boxes(placed, False))

        def plan(items: list[Any], measurements: dict, top: float, floor: float,
                 minimum_gap: float, keep_equations: bool, spacing: float,
                 preserve_body_gaps: bool = False) -> tuple[list, float]:
            # 从下向上求必须预留的高度，再从上向下选择最接近源位置的可行顶线。
            # spacing=1 保留全部源间距，0 仅保留最小间距。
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

        for left, right, members in columns:
            area = Box(left, bounds[1], right, bounds[3])
            member_ids = {id(p) for p, _ in members}
            hard = [b for b in fixed if min(b.x2, right) >= max(b.x, left)]
            hard.extend(source_boxes[id(p)] for p, _, _ in entries
                        if id(p) not in member_ids and overlaps(source_boxes[id(p)], area))
            column_equations = [e for e in movable if overlaps(e["box"], area)]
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
                center = mid_y(b)
                return (min([bounds[3], *[h.y for h in dividers if mid_y(h) >= center]]),
                        max([bounds[1] + (bounds[3] - bounds[1]) * 0.05,
                             *[h.y2 for h in dividers if mid_y(h) < center]]))
            segments = {}
            for p, fonts in members:
                if id(p) in units_by_id:
                    segments.setdefault(segment(source_boxes[id(p)]), []).append((p, fonts))
            for (upper, lower), group in segments.items():
                group.sort(key=lambda item: -mid_y(source_boxes[id(item[0])]))
                equations = [e for e in column_equations if segment(e["box"]) == (upper, lower)]
                obstacles = [*hard, *[e["box"] for e in column_equations]]
                initial_fits = True
                for p, _ in group:
                    placed, fits = instance._layout_typesetting_units(units_by_id[id(p)], p.box, 1.0, 1.5, p)
                    if not fits:
                        initial_fits = False
                        break
                    ink = ink_boxes(placed)
                    if any(overlaps(b, obstacle) for b in ink for obstacle in obstacles):
                        initial_fits = False
                        break
                    obstacles.extend(ink)
                if initial_fits:
                    continue
                items = [(source_boxes[id(p)], p) for p, _ in group]
                items.extend((e["box"], e) for e in equations)
                items.sort(key=lambda item: -mid_y(item[0]))
                gap = min(float(p.pdf_style.font_size) for p, _ in group) * 0.25
                top = items[0][0].y2 if upper == bounds[3] else upper - 0.02
                floor = lower + 0.02
                measurements = {id(p): column_measures.get(id(p)) or measure(p, units_by_id[id(p)], right)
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
                                  "region": _il_box_to_text_box(region, page),
                                  "overflow_pt": round(horizontal or deficit, 3),
                                  "axis": "horizontal" if horizontal else "vertical"}
                        if math.isfinite(record["overflow_pt"]) and record["overflow_pt"] > 0:
                            logging.getLogger("ztf_body_layout").warning(json.dumps(record, ensure_ascii=False))
                            emitted.add(id(first))
                    continue
                # 最终框再试排，全部成立后一次性提交，字形生成仍由原正文入口负责。
                prepared = {}
                from babeldoc.format.pdf.document_il import PdfParagraphComposition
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
                        placed, fits = instance._layout_typesetting_units(units, target, 1.0, 1.5, owner)
                        complete = sum(not u.is_space for u in placed) == sum(not u.is_space for u in units)
                        ink = ink_boxes(placed, False)
                        if not fits or not complete or any(overlaps(i, h) for i in ink for h in barriers):
                            break
                        prepared[id(owner)] = placed
                        barriers.extend(ink)
                if len(prepared) != len(group):
                    request_state.setdefault("body_column_fallback", set()).update(id(p) for p, _ in group)
                    position = request_state.get("paragraph_positions", {}).get(id(owner), (page.page_number, 0))
                    _write_job_log(request_state, {"event": "body_column_preflight_failed",
                        "reason": "最终试排单元不完整或墨迹侵入相邻对象", "count": len(group),
                        "page": position[0] + 1, "paragraph": position[1] + 1,
                        "region": _il_box_to_text_box(target, page)}, api_key)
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
                                moved_objects.append((attr, index, shift_object(obj, target)))
                except (ValueError, TypeError, AttributeError) as error:
                    request_state.setdefault("body_column_fallback", set()).update(id(p) for p, _ in group)
                    _write_job_log(request_state, {"event": "body_column_preflight_failed",
                        "reason": _bounded_log_reason(str(error), api_key), "count": len(group)}, api_key)
                    continue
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

    def typesetting_document_two_phase(instance: Any, document: Any) -> None:
        """BabelDOC's render_page shrinks paragraph boxes to resolve overlaps and
        then re-typesets each paragraph independently, which undid a scale
        chosen on the original boxes. Run its box adjustment first with
        rendering deferred, fix the body scales on the final boxes, then render."""

        def run(pbar: Any) -> None:
            instance.preprocess_document(document, pbar)
            deferred_by_page: list[list[tuple[Any, Any, Any]]] = []
            source_boxes = {id(p): copy.deepcopy(p.box) for page in document.page
                            for p in page.pdf_paragraph if p.box is not None}
            for page in document.page:
                instance.translation_config.raise_if_cancelled()
                page_deferred: list[tuple[Any, Any, Any]] = []
                instance.render_paragraph = (
                    lambda paragraph, owner, fonts, _sink=page_deferred: _sink.append(
                        (paragraph, owner, fonts)
                    )
                )
                try:
                    original_render_page(instance, page)
                finally:
                    del instance.render_paragraph
                deferred_by_page.append(page_deferred)
            apply_common_body_scales(
                instance, [entry for page_entries in deferred_by_page for entry in page_entries]
            )
            for page_entries in deferred_by_page:
                instance.translation_config.raise_if_cancelled()
                prelayout_body_columns(instance, page_entries, source_boxes)
                for paragraph, page, fonts in page_entries:
                    instance.render_paragraph(paragraph, page, fonts)
                if pbar is not None:
                    pbar.advance()

        monitor = getattr(instance.translation_config, "progress_monitor", None)
        if monitor:
            with monitor.stage_start(instance.stage_name, len(document.page) * 2) as pbar:
                run(pbar)
        else:
            run(None)

    original_typesetting_document = Typesetting.typesetting_document

    @functools.wraps(original_typesetting_document)
    def typesetting_document_with_scale_log(
        instance: Any, document: Any
    ) -> Any:
        # Capture the source layout before typesetting mutates paragraph boxes
        # in place; the link restorer needs both source and translated boxes.
        link_snapshots = _paragraph_layout_snapshot(
            document, request_state.get("source_paragraph_text")
        )
        # 分栏规划需要全部段落的原文框（含 Form XObject 内的段落），链接快照会跳过它们。
        split_snapshots = (
            _split_source_snapshot(document) if _split_dual_requested() else {}
        )
        result = typesetting_document_two_phase(instance, document)
        page_offset = int(request_state.get("link_page_offset", 0) or 0)
        link_map = _link_paragraph_map(document, link_snapshots, page_offset)
        combined = request_state.setdefault(
            "link_paragraph_map", {"version": 1, "paragraphs": []}
        )
        combined["paragraphs"].extend(link_map["paragraphs"])
        if _split_dual_requested():
            split_layout = request_state.setdefault(
                "split_layout", {"version": 1, "pages": []}
            )
            split_layout["pages"].extend(_split_layout_pages(
                document,
                split_snapshots,
                set(request_state.get("preserved_paragraph_ids") or ()),
                page_offset,
                set(request_state.get("repeated_marginal_ids") or ()),
                request_state.setdefault("split_layout_skips", Counter()),
            ))
        request_state["link_page_offset"] = page_offset + len(
            getattr(document, "page", ()) or ()
        )
        if page_offset:
            request_state["link_paragraph_map_split"] = True
        by_page: dict[int, list[float]] = {}
        by_class: dict[float, list[float]] = {}
        for page_index, page in enumerate(getattr(document, "page", ()) or (), start=1):
            for paragraph in getattr(page, "pdf_paragraph", ()) or ():
                if not _font_policy_body(paragraph):
                    continue
                scale = getattr(paragraph, "scale", None)
                if scale is None:
                    scale = getattr(paragraph, "optimal_scale", None)
                try:
                    final_scale = float(scale)
                    font_size = float(paragraph.pdf_style.font_size)
                except (TypeError, ValueError, AttributeError):
                    continue
                by_page.setdefault(page_index, []).append(final_scale)
                by_class.setdefault(round(font_size, 2), []).append(final_scale)
        for item in request_state.get("body_font_class_summary", []):
            item["overflow_paragraphs"] = sum(
                id(paragraph) in request_state.get("body_layout_pending", {})
                and round(paragraph.pdf_style.font_size, 2) == item["original_font_size"]
                for page in document.page for paragraph in page.pdf_paragraph
            )
        summary = {
            "classes": [
                {
                    "original_font_size": font_size,
                    "count": len(scales),
                    "min_scale": round(min(scales), 4),
                    "max_scale": round(max(scales), 4),
                }
                for font_size, scales in sorted(by_class.items())
            ],
            "pages": {
                str(page): {
                    "min_scale": round(min(scales), 4),
                    "max_scale": round(max(scales), 4),
                }
                for page, scales in sorted(by_page.items())
            },
            "line_spacing_adjusted_paragraphs": len(
                request_state.get("body_line_spacing", {})
            ),
            "class_policy": request_state.get("body_font_class_summary", []),
            "pending_paragraphs": len(request_state.get("body_layout_pending", {})),
        }
        request_state["body_font_scale_summary"] = summary
        _write_job_log(
            request_state,
            {"event": "body_font_scale_summary", **summary},
            api_key,
        )
        return result

    Typesetting.typesetting_document = typesetting_document_with_scale_log

    original_render_paragraph = Typesetting.render_paragraph
    original_create_units = Typesetting.create_typesetting_units

    @functools.wraps(original_create_units)
    def create_body_units_after_render(instance: Any, paragraph: Any, fonts: Any) -> Any:
        if request_state.get("body_rendered_compositions", {}).get(id(paragraph)) is paragraph.pdf_paragraph_composition:
            from babeldoc.format.pdf.document_il.midend.typesetting import (
                TypesettingUnit,
            )

            units = []
            for composition in paragraph.pdf_paragraph_composition:
                if composition.pdf_formula is not None:
                    units.append(TypesettingUnit(formular=composition.pdf_formula))
                elif composition.pdf_character is not None:
                    units.append(TypesettingUnit(char=composition.pdf_character))
                else:
                    # 未经渲染的完整来源组合仍由原生入口展开。
                    return original_create_units(instance, paragraph, fonts)
            return units
        return original_create_units(instance, paragraph, fonts)

    Typesetting.create_typesetting_units = create_body_units_after_render

    @functools.wraps(original_render_paragraph)
    def render_body_at_source_size(instance: Any, paragraph: Any, page: Any, fonts: Any) -> Any:
        """先完整试排再提交字形；溢出保留待排译文和完整源段，绝不写出半段。"""
        rendered = request_state.setdefault("body_rendered_compositions", {})
        if rendered.get(id(paragraph)) is paragraph.pdf_paragraph_composition:
            return None
        if not _font_policy_body(paragraph):
            return original_render_paragraph(instance, paragraph, page, fonts)
        reason = "原字号空间不足"
        expected_units = body_expected_unit_count(paragraph)
        try:
            units = instance.create_typesetting_units(paragraph, fonts)
            if not units or len(units) != expected_units:
                laid_out, fits = [], False
                reason = "排版单元不完整"
            elif all(unit.can_passthrough for unit in units):
                return original_render_paragraph(instance, paragraph, page, fonts)
            else:
                laid_out, fits = instance._layout_typesetting_units(
                    units, paragraph.box, 1.0, 1.5, paragraph,
                )
                fits = fits and len(laid_out) == sum(not unit.is_space for unit in units) + sum(
                    unit.is_space for unit in laid_out
                )
        except (ValueError, TypeError, AttributeError) as error:
            laid_out, fits = [], False
            reason = _bounded_log_reason(str(error), api_key)
        if id(paragraph) in request_state.get("body_column_fallback", set()):
            fits = False
            reason = "同栏同节可用空间不足"
        if not fits:
            pending = request_state.setdefault("body_layout_pending", {})
            pending.setdefault(id(paragraph), {
                "paragraph": paragraph, "unicode": paragraph.unicode,
                "composition": paragraph.pdf_paragraph_composition,
                "box": copy.deepcopy(paragraph.box), "reason": reason,
            })
            snapshot = request_state.get("document_paragraph_snapshots", {}).get(id(paragraph))
            if snapshot is None or not snapshot[2]:
                request_state["fatal_kind"] = "layout_pending"
                request_state["fatal_error"] = "排版待确认：缺少完整原文快照，不能安全写出 PDF。"
                _record_quality_failure(request_state, paragraph, request_state["fatal_error"],
                                        {"source_size": paragraph.pdf_style.font_size}, api_key,
                                        phase="typesetting")
                raise RuntimeError(request_state["fatal_error"])
            _, source_text, source_composition = snapshot
            paragraph.unicode = source_text
            paragraph.pdf_paragraph_composition = source_composition
            paragraph.scale = 1.0
            request_state.get("translated_paragraph_ids", set()).discard(id(paragraph))
            request_state.setdefault("preserved_paragraph_ids", set()).add(id(paragraph))
            _record_quality_failure(request_state, paragraph,
                                    f"排版待确认：{reason}，已保留完整原文，译文留待重排。",
                                    {"source_size": paragraph.pdf_style.font_size}, api_key,
                                    phase="typesetting")
            policy.record_failure(paragraph, f"排版待确认：{reason}，已保留完整原文。")
            result = original_render_paragraph(instance, paragraph, page, fonts)
            rendered[id(paragraph)] = paragraph.pdf_paragraph_composition
            return result
        # unit.render 也先写临时集合，避免其中一个公式失败时留下部分正文。
        prepared = request_state.get("body_prelaid_compositions", {}).pop(id(paragraph), None)
        if prepared is not None:
            compositions, curves, forms = prepared
        else:
            compositions, curves, forms = [], [], []
            from babeldoc.format.pdf.document_il import PdfParagraphComposition

            for unit in laid_out:
                chars, unit_curves, unit_forms = unit.render()
                compositions.extend(PdfParagraphComposition(pdf_character=char) for char in chars)
                curves.extend(unit_curves)
                forms.extend(unit_forms)
        paragraph.pdf_paragraph_composition = compositions
        paragraph.scale = paragraph.optimal_scale = 1.0
        page.pdf_curve.extend(curves)
        page.pdf_form.extend(forms)
        instance._update_paragraph_render_order(paragraph)
        rendered[id(paragraph)] = paragraph.pdf_paragraph_composition

    Typesetting.render_paragraph = render_body_at_source_size

    @functools.wraps(original_openai)
    def openai_without_retries(*args: Any, **kwargs: Any) -> Any:
        kwargs["max_retries"] = 0
        return original_openai(*args, **kwargs)

    openai.OpenAI = openai_without_retries

    paragraph_font_maps: dict[int, tuple[Any, Any]] = {}
    original_pre_translate = ILTranslator.pre_translate_paragraph

    @functools.wraps(original_pre_translate)
    def pre_translate_with_paragraph_fonts(
        instance: Any,
        paragraph: Any,
        tracker: Any,
        page_font_map: Any = None,
        xobj_font_map: Any = None,
    ) -> Any:
        prepare_source_body_style(paragraph)
        prepared_cache = request_state.get("preprocessed_results", {})
        if id(paragraph) in prepared_cache:
            result = prepared_cache[id(paragraph)]
        else:
            specific_maps = paragraph_font_maps.get(id(paragraph))
            if specific_maps is not None:
                page_font_map, xobj_font_map = specific_maps
            result = original_pre_translate(
                instance, paragraph, tracker, page_font_map, xobj_font_map
            )
        prepared_paragraphs = request_state.get("prepared_paragraphs")
        if (
            prepared_paragraphs is not None
            and isinstance(result, (tuple, list))
            and result
            and result[0] is not None
        ):
            prepared_paragraphs.append(paragraph)
        return result

    ILTranslator.pre_translate_paragraph = pre_translate_with_paragraph_fonts

    def record_request_error(error: Exception) -> None:
        if isinstance(error, RequestCapExceeded):
            request_state["fatal_kind"] = "request_cap"
        else:
            request_state["fatal_kind"] = "api_error"
        if not request_state.get("fatal_error"):
            request_state["fatal_error"] = sanitize_provider_error(error) or type(error).__name__
            request_state["fatal_error_log"] = log_safe_error(error, api_key)

    def completion_options(instance: Any, rate_limit_params: Any) -> tuple[dict[str, Any], dict[str, str]]:
        options: dict[str, Any] = {}
        if instance.send_temperature:
            options.update(instance.options)
        if (
            instance.enable_json_mode_if_requested
            and rate_limit_params
            and rate_limit_params.get("request_json_mode", False)
        ):
            options["response_format"] = {"type": "json_object"}
        headers: dict[str, str] = {}
        if instance.send_dashscope_header:
            headers["X-DashScope-DataInspection"] = (
                '{"input": "disable", "output": "disable"}'
            )
        return options, headers

    def wait_for_split_request(request_index: int) -> None:
        # The uncached wrapper rate-limits the first request; continuations must
        # pass through BabelDOC's limiter too.
        if request_index <= 0:
            return
        limiter = getattr(translator_module, "_translate_rate_limiter", None)
        if limiter is not None:
            limiter.wait()

    def patched_do_llm_translate(
        instance: Any,
        text: str | None,
        rate_limit_params: dict[str, Any] | None = None,
    ) -> str | None:
        if text is None:
            return None

        options, extra_headers = completion_options(instance, rate_limit_params)
        parsed_prompt = _extract_json_array_prompt(text)
        request_index = 0

        def request_batch(
            batch: list[dict[str, Any]],
            *,
            prefix_override: str | None = None,
            phase: str = "main",
        ) -> tuple[str, str | None, Any]:
            nonlocal request_index
            wait_for_split_request(request_index)
            request_index += 1
            if phase == "main":
                record_submitted_paragraphs(
                    policy,
                    batch,
                    request_state.get("prepared_paragraphs") or [],
                    request_state.setdefault("submitted_paragraph_ids", set()),
                )
                # A continuation request may carry only part of a fragment
                # pair; rebuild the links against the items really sent.
                prepared = request_state.get("prepared_paragraphs") or []
                metadata_by_paragraph = request_state.get("validation_metadata", {})
                linked_batch = [dict(item) for item in batch]
                entries = []
                for item in linked_batch:
                    try:
                        paragraph = prepared[int(item.get("id"))]
                    except (TypeError, ValueError, IndexError):
                        continue
                    metadata = metadata_by_paragraph.get(id(paragraph))
                    if metadata:
                        entries.append((item, id(paragraph), metadata))
                _link_fragment_items(entries)
                batch = linked_batch
            prompt_prefix = (
                prefix_override
                if prefix_override is not None
                else parsed_prompt[0] if parsed_prompt else ""
            )
            prompt_text = (
                prompt_prefix + json.dumps(batch, ensure_ascii=False, indent=2)
                if parsed_prompt
                else text
            )
            active_translator = request_state.get("active_llm_translator")
            token_counter = getattr(active_translator, "calc_token_count", None)
            estimated_output_tokens = (
                sum(
                    estimate_output_tokens(
                        int(token_counter(str(item.get("input", ""))))
                    )
                    for item in batch
                )
                if callable(token_counter)
                else None
            )
            request_items_log = [
                {
                    "id": item.get("id"),
                    "preview": _text_preview(item.get("input", ""), api_key),
                    "fragment": _is_fragment_item(item),
                }
                for item in batch
            ]
            if phase in {"repair", "fragment_group_split_retry"}:
                request_state["repair_request_count"] = int(
                    request_state.get("repair_request_count", 0)
                ) + 1
            response = create_completion_adapting(
                instance.client,
                request_state,
                max_output_tokens,
                request_metadata={"phase": phase, "item_count": len(batch),
                                  "estimated_output_tokens": estimated_output_tokens,
                                  "items": [] if phase == "fragment_group_split_retry" else request_items_log},
                api_key=api_key,
                model=instance.model,
                **options,
                messages=[{"role": "user", "content": prompt_text}],
                extra_headers=extra_headers,
                extra_body=instance.extra_body,
            )
            instance.update_token_count(response)
            choice = response.choices[0]
            message = choice.message
            finish_reason = getattr(choice, "finish_reason", None)
            return (
                message.content or "",
                finish_reason,
                getattr(message, "refusal", None),
            )

        request_state["request_batch_callback"] = request_batch
        request_state["openai_translator"] = instance

        try:
            if parsed_prompt:
                def observe_truncated_prefix(
                    input_items: list[dict[str, Any]],
                    output_items: list[dict[str, Any]],
                ) -> None:
                    active_translator = request_state.get("active_llm_translator")
                    token_counter = getattr(
                        active_translator, "calc_token_count", None
                    )
                    if not callable(token_counter):
                        return
                    input_tokens = sum(
                        token_counter(str(item.get("input", "")))
                        for item in input_items
                    )
                    output_tokens = sum(
                        token_counter(str(item.get("output", "")))
                        for item in output_items
                    )
                    request_state["output_expansion_factor"] = update_expansion_factor(
                        request_state.get(
                            "output_expansion_factor", OUTPUT_EXPANSION_FACTOR
                        ),
                        input_tokens,
                        output_tokens,
                    )

                def defer_unconfirmed_suffix(
                    remaining_json_items: list[dict[str, Any]],
                ) -> list[dict[str, Any]]:
                    """Return source placeholders and requeue full paragraph records."""
                    prepared_paragraphs = request_state.get("prepared_paragraphs") or []
                    current_items = request_state.get("current_packed_items") or []
                    items_by_paragraph = {
                        id(item["paragraph"]): item for item in current_items
                    }
                    requeued = request_state.setdefault("deferred_items", [])
                    requeued_ids = {id(item["paragraph"]) for item in requeued}
                    deferred_outputs = []
                    for index, input_item in enumerate(remaining_json_items):
                        try:
                            output_index = int(input_item.get("id", index))
                        except (TypeError, ValueError):
                            output_index = -1
                        paragraph = (
                            prepared_paragraphs[output_index]
                            if 0 <= output_index < len(prepared_paragraphs)
                            else None
                        )
                        paragraph_item = (
                            items_by_paragraph.get(id(paragraph))
                            if paragraph is not None
                            else None
                        )
                        if paragraph_item is None:
                            deferred_outputs.extend(
                                _failed_json_items(
                                    [input_item],
                                    "截断响应中的段落无法关联回原文，已保留原文。",
                                )
                            )
                            continue
                        paragraph_id = id(paragraph)
                        if paragraph_id not in requeued_ids:
                            requeued.append(paragraph_item)
                            requeued_ids.add(paragraph_id)
                        deferred_outputs.append(
                            {
                                "id": input_item.get("id", index),
                                "output": input_item.get("input", ""),
                                "_ztf_deferred": True,
                            }
                        )
                    return deferred_outputs

                def cap_next_request_after_empty_prefix(
                    previous_request_item_count: int,
                ) -> None:
                    # The document loop will repack this half-sized prefix from
                    # the head of its one pending queue. Any suffix from that
                    # request stays adjacent to the unsent document paragraphs.
                    request_state["next_request_item_limit"] = max(
                        1, previous_request_item_count // 2
                    )

                prepared_paragraphs = request_state.get("prepared_paragraphs") or []
                packed_items_by_paragraph = {
                    id(item["paragraph"]): item
                    for item in request_state.get("current_packed_items") or []
                }
                all_prepared_items = request_state.get("all_prepared_items") or []
                positions_by_paragraph = {
                    id(item["paragraph"]): index
                    for index, item in enumerate(all_prepared_items)
                }
                validation_metadata = request_state.setdefault(
                    "validation_metadata", {}
                )
                fragment_paragraph_ids = request_state.setdefault(
                    "fragment_paragraph_ids", set()
                )

                def metadata_for_packed_item(
                    packed_item: dict[str, Any],
                ) -> tuple[Any, dict[str, Any]]:
                    paragraph = packed_item["paragraph"]
                    prepared_result = packed_item.get("prepared_result") or ()
                    translate_input = (
                        prepared_result[1] if len(prepared_result) > 1 else None
                    )
                    expected_placeholders = _expected_placeholder_counts(
                        translate_input
                    )
                    fragment_type = packed_item.get("fragment_type")
                    fragment_group = packed_item.get("fragment_group")
                    fragment_sibling = packed_item.get("fragment_sibling_id")
                    fragment_index = packed_item.get("fragment_index")
                    position = positions_by_paragraph.get(id(paragraph))
                    previous_context = ""
                    next_context = ""
                    if position is not None:
                        if position > 0:
                            previous_context = str(
                                (all_prepared_items[position - 1].get("prepared_result") or ("",))[0]
                            )
                        if position + 1 < len(all_prepared_items):
                            next_context = str(
                                (all_prepared_items[position + 1].get("prepared_result") or ("",))[0]
                            )
                    metadata = {
                        "required_placeholders": [
                            {"token": token, "count": count}
                            for token, count in sorted(expected_placeholders.items())
                        ],
                        "fragment": bool(fragment_type),
                        "fragment_type": fragment_type,
                        "fragment_id": fragment_group,
                        "fragment_part": (
                            ("first" if fragment_index == 0 else "second")
                            if fragment_type
                            else None
                        ),
                        "fragment_sibling_paragraph": packed_item.get(
                            "fragment_sibling_paragraph"
                        ),
                        # Resolved per request to the sibling's item id; see
                        # _link_fragment_items. Never a debug id.
                        "continues_in": None,
                        "continued_from": None,
                        "previous_context": previous_context,
                        "next_context": next_context,
                        "protected_spans": _style_guards().protected_span_specs(
                            getattr(translate_input, "placeholders", ()) or ()
                        ),
                    }
                    packed_item["validation_metadata"] = metadata
                    return translate_input, metadata

                request_entries: list[tuple[dict[str, Any], Any, dict[str, Any]]] = []
                for item_index, input_item in enumerate(parsed_prompt[1]):
                    try:
                        paragraph_index = int(input_item.get("id", item_index))
                    except (TypeError, ValueError):
                        continue
                    if not (0 <= paragraph_index < len(prepared_paragraphs)):
                        continue
                    paragraph = prepared_paragraphs[paragraph_index]
                    packed_item = packed_items_by_paragraph.get(id(paragraph), {})
                    _, metadata = metadata_for_packed_item(packed_item)
                    input_item["layout_label"] = _paragraph_layout_label(paragraph)
                    if metadata["required_placeholders"]:
                        input_item["required_placeholders"] = metadata[
                            "required_placeholders"
                        ]
                    if metadata.get("protected_spans"):
                        input_item["protected_spans"] = metadata["protected_spans"]
                    request_entries.append((input_item, paragraph, metadata))

                _link_fragment_items(
                    [
                        (input_item, id(paragraph), metadata)
                        for input_item, paragraph, metadata in request_entries
                    ]
                )
                for input_item, paragraph, metadata in request_entries:
                    if metadata["fragment"]:
                        fragment_paragraph_ids.add(id(paragraph))
                    validation_metadata[id(paragraph)] = metadata

                outputs = translate_json_items_with_splitting(
                    parsed_prompt[1],
                    request_batch,
                    request_budget,
                    on_truncation=observe_truncated_prefix,
                    defer_remaining=defer_unconfirmed_suffix,
                    on_zero_prefix=cap_next_request_after_empty_prefix,
                )
                group_sizes = {
                    group_id: len(members)
                    for group_id, members in request_state.get(
                        "fragment_group_members", {}
                    ).items()
                }
                member_keys_by_item_id: dict[str, str] = {}
                for item_index, input_item in enumerate(parsed_prompt[1]):
                    try:
                        paragraph_index = int(input_item.get("id", item_index))
                    except (TypeError, ValueError):
                        continue
                    if 0 <= paragraph_index < len(prepared_paragraphs):
                        member_keys_by_item_id[str(input_item.get("id", item_index))] = str(
                            id(prepared_paragraphs[paragraph_index])
                        )
                kept_verbatim_paragraph_ids = request_state.setdefault(
                    "kept_verbatim_paragraph_ids", set()
                )
                outputs_by_item_id = {
                    str(output_item.get("id")): output_item
                    for output_item in outputs
                    if isinstance(output_item, dict) and output_item.get("id") is not None
                }
                for item_index, input_item in enumerate(parsed_prompt[1]):
                    item_id = str(input_item.get("id", item_index))
                    output_item = outputs_by_item_id.get(item_id, {})
                    if output_item.get("_ztf_failed") or output_item.get("_ztf_deferred"):
                        continue
                    if not _verbatim_echo_allowed(
                        input_item.get("input"),
                        output_item.get("output"),
                        input_item.get("layout_label", ""),
                    ):
                        continue
                    try:
                        paragraph_index = int(item_id)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= paragraph_index < len(prepared_paragraphs):
                        kept_paragraph = prepared_paragraphs[paragraph_index]
                        _mark_paragraph_kept_verbatim(
                            request_state, policy, kept_paragraph
                        )
                fragment_group_issues = _fragment_group_output_issues(
                    parsed_prompt[1],
                    outputs,
                    _active_translator_token_counter(request_state),
                    group_sizes,
                    request_state.setdefault("fragment_group_outcomes", {}),
                    member_keys_by_item_id,
                    request_state.setdefault("fragment_member_qualities", {}),
                )
                invalid_fragment_groups = request_state.setdefault(
                    "invalid_fragment_groups", {}
                )
                repair_records = request_state.setdefault("repair_records", {})
                main_group_diagnostic_ids: set[int] = set()
                final_fragment_failure_ids = request_state.setdefault(
                    "final_fragment_failure_ids", set()
                )
                for group_id, reason in fragment_group_issues.items():
                    first_group_failure = group_id not in invalid_fragment_groups
                    invalid_fragment_groups.setdefault(group_id, reason)
                    group_members = request_state.get(
                        "fragment_group_members", {}
                    ).get(group_id, ())
                    group_member_ids = {
                        id(member["paragraph"])
                        for member in group_members
                    }
                    final_group_failure = (
                        not repair_failed or bool(request_state.get("fatal_error"))
                    )
                    if final_group_failure:
                        group_member_ids = rollback_fragment_group(
                            policy,
                            request_state,
                            group_members,
                            reason,
                            exempt_failure_ids=(
                                group_member_ids & kept_verbatim_paragraph_ids
                            ),
                        )
                    else:
                        restore_paragraph_snapshots(
                            request_state.get("document_paragraph_snapshots", {}),
                            group_member_ids,
                        )
                        request_state.get("translated_paragraph_ids", set()).difference_update(
                            group_member_ids
                        )
                    main_group_diagnostic_ids.update(group_member_ids)
                    if not final_group_failure:
                        for group_member in group_members:
                            member_paragraph = group_member["paragraph"]
                            member_key = id(member_paragraph)
                            if member_key in kept_verbatim_paragraph_ids:
                                continue
                            if member_key in repair_records:
                                continue
                            member_translate_input, member_metadata = (
                                metadata_for_packed_item(group_member)
                            )
                            member_prepared_result = group_member.get(
                                "prepared_result"
                            ) or ()
                            repair_records[member_key] = {
                                "paragraph": member_paragraph,
                                "translate_input": member_translate_input,
                                "tracker": group_member.get("tracker"),
                                "source": str(
                                    member_prepared_result[0]
                                    if member_prepared_result
                                    else member_paragraph.unicode or ""
                                ),
                                "reason": reason,
                                "checks": {
                                    **request_state.get("fragment_member_qualities", {}).get(
                                        str(member_key), {}
                                    ).get("checks", {}),
                                    "fragment_group_invalid": True,
                                },
                                "metadata": member_metadata,
                                "layout_label": _paragraph_layout_label(member_paragraph),
                                "fragment": True,
                                "repair_status": "pending",
                            }

                    if not first_group_failure:
                        continue
                    for group_member in group_members:
                        member_paragraph = group_member["paragraph"]
                        if id(member_paragraph) in kept_verbatim_paragraph_ids:
                            continue
                        member_prepared_result = group_member.get(
                            "prepared_result"
                        ) or ()
                        member_metadata = group_member.get(
                            "validation_metadata", {}
                        )
                        member_source = str(
                            member_prepared_result[0]
                            if member_prepared_result
                            else member_paragraph.unicode or ""
                        )
                        main_group_diagnostic_ids.add(id(member_paragraph))
                        _write_job_log(
                            request_state,
                            {
                                "event": "item_outcome",
                                "phase": "main",
                                "id": group_member.get("paragraph_index"),
                                "outcome": "retained_source"
                                if final_group_failure
                                else "needs_repair",
                                "reason": reason,
                                "checks": repair_records.get(id(member_paragraph), {}).get(
                                    "checks", {"fragment_group_invalid": True}
                                ),
                                "fragment": True,
                                "fragment_type": group_member.get("fragment_type"),
                                "fragment_id": group_id,
                                "placeholder_issues": request_state.get("fragment_member_qualities", {}).get(
                                    str(id(member_paragraph)), {}
                                ).get("checks", {}).get("placeholder_issues", []),
                                "preview": _text_preview(member_source, api_key),
                                "output_preview": "",
                            },
                            api_key,
                        )
                active_translator = request_state.get("active_llm_translator")
                failed_paragraph_ids = request_state.get(
                    "failed_batch_paragraph_ids", set()
                )
                records_by_paragraph = {
                    id(record["paragraph"]): record
                    for record in repair_records.values()
                    if record.get("paragraph") is not None
                }
                normalized_outputs = []
                request_state["fragment_translation_pairs"] = []
                for item_index, input_item in enumerate(parsed_prompt[1]):
                    output_index = int(input_item.get("id", item_index))
                    output_item = outputs[item_index] if item_index < len(outputs) else None
                    if not isinstance(output_item, dict):
                        output_item = {
                            "id": input_item.get("id", item_index),
                            "output": input_item.get("input", ""),
                            "_ztf_failed": "模型未返回该段的有效译文，已保留原文。",
                        }
                    source_text = input_item.get("input")
                    translated_text = output_item.get("output")
                    failure_message = output_item.get("_ztf_failed")
                    was_deferred = bool(output_item.get("_ztf_deferred"))
                    if output_index < 0 or output_index >= len(prepared_paragraphs):
                        paragraph = None
                    else:
                        paragraph = prepared_paragraphs[output_index]

                    packed_item = packed_items_by_paragraph.get(id(paragraph), {}) if paragraph else {}
                    prepared_result = packed_item.get("prepared_result") or ()
                    translate_input = prepared_result[1] if len(prepared_result) > 1 else None
                    metadata = validation_metadata.get(id(paragraph), {}) if paragraph else {}
                    fragment_group_failure = (
                        invalid_fragment_groups.get(str(metadata.get("fragment_id")))
                        if metadata.get("fragment_id")
                        and id(paragraph) not in kept_verbatim_paragraph_ids
                        else None
                    )
                    checks: dict[str, Any] = {}
                    item_reason = str(failure_message or "")
                    usable = False
                    if was_deferred:
                        # Truncated suffix items are requeued in document order;
                        # the next main request, not the repair pass, owns them.
                        if paragraph is not None:
                            failed_paragraph_ids.add(id(paragraph))
                    elif fragment_group_failure:
                        checks = {
                            **request_state.get("fragment_member_qualities", {}).get(
                                str(id(paragraph)), {}
                            ).get("checks", {}),
                            "fragment_group_invalid": True,
                        }
                        item_reason = fragment_group_failure
                    elif not failure_message and isinstance(source_text, str):
                        quality = validate_translation_output(
                            source_text,
                            translated_text,
                            input_item,
                            active_translator.calc_token_count
                            if active_translator is not None
                            else len,
                        )
                        usable = bool(quality["usable"])
                        checks = quality["checks"]
                        item_reason = quality["reason"]
                    else:
                        checks = {"non_empty": False}
                        item_reason = item_reason or "模型未返回该段的有效译文，已保留原文。"

                    if not was_deferred and not usable:
                        if paragraph is not None:
                            failed_paragraph_ids.add(id(paragraph))
                        if repair_failed and paragraph is not None and not request_state.get("fatal_error"):
                            paragraph_key = id(paragraph)
                            existing_record = records_by_paragraph.get(paragraph_key)
                            if existing_record is None:
                                record = {
                                    "paragraph": paragraph,
                                    "translate_input": translate_input,
                                    "tracker": packed_item.get("tracker"),
                                    "source": str(source_text or ""),
                                    "reason": item_reason,
                                    "checks": checks,
                                    "metadata": metadata,
                                    "layout_label": _paragraph_layout_label(paragraph),
                                    "fragment": bool(metadata.get("fragment")),
                                    "repair_status": "pending",
                                }
                                repair_records[paragraph_key] = record
                                records_by_paragraph[paragraph_key] = record
                        elif (
                            id(paragraph) not in final_fragment_failure_ids
                            and (not fragment_group_failure or not repair_failed)
                        ):
                            if _is_structural_quality_failure(checks):
                                _record_quality_failure(
                                    request_state,
                                    paragraph,
                                    item_reason,
                                    checks,
                                    api_key,
                                    phase="main",
                                )
                            policy.record_failure(paragraph, item_reason)
                    elif usable and paragraph is not None:
                        if checks.get("kept_verbatim"):
                            kept_verbatim_paragraph_ids.add(id(paragraph))
                        request_state.setdefault("translated_paragraph_ids", set()).add(id(paragraph))
                        # BabelDOC applies the text later and may still reject it
                        # with its own length check; keep what we accepted so the
                        # fallback hook can apply it (or queue repair) and success
                        # is only logged once the text is really in the paragraph.
                        request_state.setdefault("accepted_outputs", {})[id(paragraph)] = {
                            "text": translated_text,
                            "translate_input": translate_input,
                            "source": str(source_text or ""),
                            "metadata": metadata,
                            "tracker": packed_item.get("tracker"),
                            "item_id": input_item.get("id", item_index),
                        }
                        if metadata.get("fragment") and isinstance(source_text, str):
                            normalize_fragment_check_text = lambda value: re.sub(
                                r"[. 。…，]{20,}", ".", str(value)
                            )
                            request_state["fragment_translation_pairs"].append(
                                (
                                    normalize_fragment_check_text(source_text),
                                    normalize_fragment_check_text(translated_text),
                                )
                            )

                    if paragraph is None or id(paragraph) not in main_group_diagnostic_ids:
                        _write_job_log(
                            request_state,
                            {
                                "event": "item_outcome",
                                "phase": "main",
                                "id": input_item.get("id", item_index),
                                # "accepted" = passed our checks; a later
                                # "translated"/"needs_repair" record says whether
                                # BabelDOC actually applied it.
                                "outcome": "deferred" if was_deferred else "accepted" if usable else "needs_repair" if repair_failed else "retained_source",
                                "reason": "" if usable else item_reason,
                                "checks": checks,
                                "fragment": bool(metadata.get("fragment")),
                                "fragment_type": metadata.get("fragment_type"),
                                "fragment_id": metadata.get("fragment_id"),
                                "placeholder_issues": checks.get("placeholder_issues", []),
                                "preview": _text_preview(source_text, api_key),
                                "output_preview": _text_preview(translated_text, api_key)
                                if usable
                                else "",
                            },
                            api_key,
                        )

                    # The private marker is consumed here. BabelDOC receives one
                    # well-formed output item per input and never enters its batch
                    # exception path, which assigns a shared list to paragraph.unicode.
                    normalized_outputs.append(
                        {
                            "id": input_item.get("id", item_index),
                            "output": (
                                source_text
                                if failure_message or was_deferred or not usable
                                else translated_text
                            ),
                        }
                    )
                return json.dumps(normalized_outputs, ensure_ascii=False)

            # Keep any unexpected BabelDOC completion in the same request budget.
            wait_for_split_request(request_index)
            request_index += 1
            response = request_once(
                request_budget,
                lambda: create_completion_adapting(
                    instance.client,
                    request_state,
                    max_output_tokens,
                    model=instance.model,
                    **options,
                    messages=[{"role": "user", "content": text}],
                    extra_headers=extra_headers,
                    extra_body=instance.extra_body,
                ),
            )
            instance.update_token_count(response)
            return response.choices[0].message.content.strip()
        except Exception as error:
            record_request_error(error)
            raise

    def patched_do_translate(
        instance: Any,
        text: str,
        rate_limit_params: dict[str, Any] | None = None,
    ) -> str:
        options, _ = completion_options(instance, rate_limit_params)
        try:
            response = request_once(
                request_budget,
                lambda: create_completion_adapting(
                    instance.client,
                    request_state,
                    max_output_tokens,
                    model=instance.model,
                    **options,
                    messages=instance.prompt(text),
                    extra_body=instance.extra_body,
                ),
            )
            instance.update_token_count(response)
            return response.choices[0].message.content.strip()
        except Exception as error:
            record_request_error(error)
            raise

    def perform_repair_pass(document_translator: Any) -> None:
        """Repair every failed item in one document-wide packed pass at most once."""
        if request_state.get("repair_pass_ran"):
            return
        request_state["repair_pass_ran"] = True
        kept_verbatim_paragraph_ids = request_state.get(
            "kept_verbatim_paragraph_ids", set()
        )
        queued_repair_records = request_state.get("repair_records", {})
        for paragraph_id in kept_verbatim_paragraph_ids:
            queued_repair_records.pop(paragraph_id, None)
        repair_records = list(queued_repair_records.values())
        if not repair_failed or not repair_records:
            return

        # A fragment group is one translation unit for rollback purposes.
        # Ensure every original member is represented in the repair request,
        # even if an earlier per-item failure only queued part of the group.
        records_by_paragraph = {
            id(record.get("paragraph")): record
            for record in repair_records
            if record.get("paragraph") is not None
        }
        repair_records_by_key = request_state.setdefault("repair_records", {})
        fragment_group_members = request_state.get("fragment_group_members", {})
        represented_group_ids = {
            str(record.get("metadata", {}).get("fragment_id"))
            for record in repair_records
            if record.get("metadata", {}).get("fragment_id")
        }
        for group_id in represented_group_ids:
            for member in fragment_group_members.get(group_id, ()):
                paragraph = member["paragraph"]
                if id(paragraph) in kept_verbatim_paragraph_ids:
                    continue
                if id(paragraph) in records_by_paragraph:
                    continue
                prepared_result = member.get("prepared_result") or ()
                translate_input = prepared_result[1] if len(prepared_result) > 1 else None
                expected_placeholders = _expected_placeholder_counts(translate_input)
                fragment_index = member.get("fragment_index")
                metadata = member.get("validation_metadata") or {
                    "required_placeholders": [
                        {"token": token, "count": count}
                        for token, count in sorted(expected_placeholders.items())
                    ],
                    "fragment": True,
                    "fragment_type": member.get("fragment_type"),
                    "fragment_id": group_id,
                    "fragment_part": "first" if fragment_index == 0 else "second",
                    "fragment_sibling_paragraph": member.get("fragment_sibling_paragraph"),
                    "continues_in": None,
                    "continued_from": None,
                    "previous_context": "",
                    "next_context": "",
                }
                record = {
                    "paragraph": paragraph,
                    "translate_input": translate_input,
                    "tracker": member.get("tracker"),
                    "source": str(
                        prepared_result[0]
                        if prepared_result
                        else paragraph.unicode or ""
                    ),
                    "reason": request_state.get("invalid_fragment_groups", {}).get(
                        group_id, "Linked fragment group requires repair."
                    ),
                    "checks": {
                        **request_state.get("fragment_member_qualities", {}).get(
                            str(id(paragraph)), {}
                        ).get("checks", {}),
                        "fragment_group_invalid": True,
                    },
                    "metadata": metadata,
                    "layout_label": _paragraph_layout_label(paragraph),
                    "fragment": True,
                    "repair_status": "pending",
                }
                repair_records_by_key[id(paragraph)] = record
                records_by_paragraph[id(paragraph)] = record
        repair_records = list(repair_records_by_key.values())

        request_batch_callback = request_state.get("request_batch_callback")
        if not callable(request_batch_callback) or document_translator is None:
            for repair_id, record in enumerate(repair_records):
                record["repair_status"] = "unavailable"
                record["repair_reason"] = record.get("reason", "补译不可用。")
                record["repair_checks"] = {"repair_available": False}
                if _is_structural_quality_failure(record.get("checks")):
                    _record_quality_failure(
                        request_state,
                        record.get("paragraph"),
                        record["repair_reason"],
                        record.get("checks", {}),
                        api_key,
                        phase="repair",
                    )
                policy.record_failure(record.get("paragraph"), record["repair_reason"])
                metadata = record.get("metadata", {})
                _write_job_log(
                    request_state,
                    {
                        "event": "item_outcome",
                        "phase": "repair",
                        "id": repair_id,
                        "outcome": "retained_source",
                        "reason": record["repair_reason"],
                        "checks": record["repair_checks"],
                        "fragment": record.get("fragment", False),
                        "fragment_type": metadata.get("fragment_type"),
                        "fragment_id": metadata.get("fragment_id"),
                        "placeholder_issues": [],
                        "preview": _text_preview(record.get("source", ""), api_key),
                        "output_preview": "",
                    },
                    api_key,
                )
            _write_job_log(
                request_state,
                {"event": "repair_summary", "repair_request_count": 0, "failed_items": len(repair_records)},
                api_key,
            )
            return

        request_state["active_llm_translator"] = document_translator
        token_counter = document_translator.calc_token_count
        repair_items: list[dict[str, Any]] = []
        records_by_repair_id: dict[int, dict[str, Any]] = {}
        for repair_id, record in enumerate(repair_records):
            metadata = record.get("metadata", {})
            paragraph = record.get("paragraph")
            original_input = record.get("source", "")
            repair_input = original_input
            repair_translate_input = record.get("translate_input")
            simplified_style = False
            # A model that keeps dropping style tags gets one simpler input in
            # this same repair pass: ordinary local styles are unwrapped to the
            # paragraph body style, while citation styles and formulas stay.
            if repair_translate_input is not None and _style_guards().style_related_issue(
                record.get("checks", {})
            ):
                try:
                    simplified, kept_placeholders, style_report = (
                        _style_guards().simplify_rich_text_source(
                            original_input,
                            getattr(repair_translate_input, "placeholders", ()) or (),
                        )
                    )
                    if style_report["removed_style_tags"] and simplified != original_input:
                        base_style = getattr(paragraph, "pdf_style", None) or getattr(
                            repair_translate_input, "base_style", None
                        )
                        simplified_input = type(repair_translate_input)(
                            simplified, kept_placeholders, base_style
                        )
                        set_tokens = getattr(
                            simplified_input, "set_original_placeholder_tokens", None
                        )
                        if callable(set_tokens):
                            set_tokens({})
                        repair_translate_input = simplified_input
                        repair_input = simplified
                        simplified_style = True
                        record["repair_translate_input"] = simplified_input
                        record["simplified_style"] = True
                        _write_job_log(
                            request_state,
                            {
                                "event": "style_simplified",
                                "phase": "repair",
                                "id": repair_id,
                                "layout_label": record.get("layout_label", "text"),
                                "removed_style_tags": style_report[
                                    "removed_style_tags"
                                ],
                                "kept_style_tags": style_report["kept_style_tags"],
                                "preserved_placeholders": style_report[
                                    "kept_placeholders"
                                ],
                            },
                            api_key,
                        )
                except Exception as error:
                    _write_job_log(
                        request_state,
                        {
                            "event": "style_simplify_error",
                            "phase": "repair",
                            "id": repair_id,
                            "error": log_safe_error(error, api_key),
                        },
                        api_key,
                    )
            required_placeholders = metadata.get("required_placeholders", [])
            if simplified_style and repair_translate_input is not None:
                required_placeholders = [
                    {"token": token, "count": count}
                    for token, count in sorted(
                        _expected_placeholder_counts(repair_translate_input).items()
                    )
                ]
            repair_item: dict[str, Any] = {
                "id": repair_id,
                "input": repair_input,
                "layout_label": record.get("layout_label", "text"),
                "repair_reason": record.get("reason", ""),
                "required_placeholders": required_placeholders,
                "protected_spans": metadata.get("protected_spans", []),
                "previous_context": metadata.get("previous_context", ""),
                "next_context": metadata.get("next_context", ""),
            }
            placeholders_hint = getattr(
                repair_translate_input, "get_placeholders_hint", None
            )
            if callable(placeholders_hint):
                hint = placeholders_hint()
                if hint:
                    repair_item["formula_placeholders_hint"] = hint
            records_by_repair_id[repair_id] = record
            repair_items.append(repair_item)
        # Repair items are renumbered, so fragment links are rebuilt against the
        # new ids (main-pass ids would point at unrelated repair items).
        _link_fragment_items(
            [
                (item, id(records_by_repair_id[item["id"]].get("paragraph")),
                 records_by_repair_id[item["id"]].get("metadata", {}))
                for item in repair_items
            ]
        )

        repair_prompt_prefix = (
            "Translate each input paragraph into Chinese as an independent fixed unit. "
            "This is the one packed repair pass for unusable main-pass outputs. "
            "Do not translate or copy previous_context or next_context; they are read-only "
            "neighboring context only. Preserve each listed required_placeholders token "
            "exactly the specified number of times and keep each formula placeholder inside "
            "the same <style> span as in the input. If fragment_id is present, the item is "
            "one part (fragment_part) of a sentence split across a column or page break, and "
            "continues_in / continued_from name the other part's id when it is in this "
            "request; translate only this item's own fragment; do not move content between "
            "items and do not return an empty output. "
            "Return only a JSON array with one "
            "{id, output} object per input.\n"
            "## Here is the input:\n"
        )

        def pack_repair_items(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
            return pack_items_by_output_budget(
                items,
                max_output_tokens,
                lambda item: token_counter(str(item.get("input", ""))),
                expansion_factor=request_state.get(
                    "output_expansion_factor", OUTPUT_EXPANSION_FACTOR
                ),
            )

        repair_batches = pack_repair_items(repair_items)
        request_budget.add_additional_requests(len(repair_batches))
        _write_job_log(
            request_state,
            {
                "event": "repair_started",
                "item_count": len(repair_items),
                "planned_requests": len(repair_batches),
                "main_minimum_requests": request_state.get(
                    "main_minimum_requests", request_budget.requests
                ),
                "main_requests_at_repair": request_budget.requests,
            },
            api_key,
        )
        def send_repair_batch(batch: list[dict[str, Any]]) -> Any:
            # Links must only name items inside the request actually sent.
            linked = [dict(item) for item in batch]
            _link_fragment_items(
                [
                    (
                        item,
                        id(records_by_repair_id[item["id"]].get("paragraph")),
                        records_by_repair_id[item["id"]].get("metadata", {}),
                    )
                    for item in linked
                    if item.get("id") in records_by_repair_id
                ]
            )
            return request_batch_callback(
                linked,
                prefix_override=repair_prompt_prefix,
                phase="repair",
            )

        def log_repair_batch_error(error: Exception) -> None:
            # 鉴权、配置错误或用尽两次恢复后应立即停止后续批次。
            record_request_error(error)
            _write_job_log(
                request_state,
                {
                    "event": "repair_error",
                    "error": log_safe_error(error, api_key),
                    "repair_request_count": request_state.get("repair_request_count", 0),
                },
                api_key,
            )
            raise error

        try:
            repaired_outputs = translate_json_items_with_splitting(
                repair_items,
                send_repair_batch,
                request_budget,
                repack_remaining=pack_repair_items,
                stop_when_capped=True,
                single_pass=True,
                on_batch_error=log_repair_batch_error,
            )
        except Exception as error:
            _write_job_log(
                request_state,
                {
                    "event": "repair_error",
                    "error": log_safe_error(error, api_key),
                    "repair_request_count": request_state.get("repair_request_count", 0),
                },
                api_key,
            )
            repaired_outputs = []

        # Repair has no later continuation queue. Treat a deferred or missing
        # completion as failed here so a linked group cannot be partially used.
        repair_validation_outputs = []
        for output in repaired_outputs:
            if not isinstance(output, dict):
                continue
            normalized = dict(output)
            if normalized.pop("_ztf_deferred", False):
                normalized["_ztf_failed"] = "Repair output was incomplete; original text retained."
            repair_validation_outputs.append(normalized)
        outputs_by_id = {
            int(item.get("id")): item
            for item in repair_validation_outputs
            if str(item.get("id", "")).isdigit()
        }
        repair_group_sizes = {
            group_id: sum(
                1
                for record in records_by_repair_id.values()
                if str(record.get("metadata", {}).get("fragment_id") or "")
                == group_id
            )
            for group_id in represented_group_ids
        }
        repair_member_keys = {
            str(repair_id): str(id(record["paragraph"]))
            for repair_id, record in records_by_repair_id.items()
        }
        repair_group_issues = _fragment_group_output_issues(
            repair_items,
            repair_validation_outputs,
            token_counter,
            repair_group_sizes,
            {},
            repair_member_keys,
        )
        repair_kept_verbatim_paragraph_ids: set[int] = set()
        for repair_id, record in records_by_repair_id.items():
            output_item = outputs_by_id.get(repair_id, {})
            if output_item.get("_ztf_failed") or output_item.get("_ztf_deferred"):
                continue
            if _verbatim_echo_allowed(
                repair_items[repair_id].get("input"),
                output_item.get("output"),
                repair_items[repair_id].get("layout_label", ""),
            ):
                paragraph_id = id(record["paragraph"])
                repair_kept_verbatim_paragraph_ids.add(paragraph_id)
                _mark_paragraph_kept_verbatim(
                    request_state, policy, record["paragraph"]
                )
        failed_repair_groups = set(repair_group_issues)
        for group_id, reason in repair_group_issues.items():
            rollback_fragment_group(
                policy,
                request_state,
                fragment_group_members.get(group_id, ()),
                reason,
                exempt_failure_ids=kept_verbatim_paragraph_ids,
            )

        repair_quality_by_id: dict[int, dict[str, Any]] = {}
        repair_translation_by_id: dict[int, Any] = {}
        repair_structural_by_id: dict[int, bool] = {}
        for repair_id, record in records_by_repair_id.items():
            repair_item = repair_items[repair_id]
            output_item = outputs_by_id.get(repair_id, {})
            translated = output_item.get("output")
            failure_message = output_item.get("_ztf_failed")
            quality = (
                validate_translation_output(
                    repair_item["input"],
                    translated,
                    repair_item,
                    token_counter,
                )
                if not failure_message
                else {"usable": False, "reason": str(failure_message), "checks": {"non_empty": False}}
            )
            repair_translation_by_id[repair_id] = translated
            repair_structural_by_id[repair_id] = _is_structural_quality_failure(
                quality.get("checks", {})
            )
            group_id = str(record.get("metadata", {}).get("fragment_id") or "")
            if (
                group_id in failed_repair_groups
                and id(record["paragraph"])
                not in repair_kept_verbatim_paragraph_ids
            ):
                quality = {
                    "usable": False,
                    "reason": repair_group_issues[group_id],
                    "checks": {**quality["checks"], "fragment_group_invalid": True},
                }
            repair_quality_by_id[repair_id] = quality

        applied_by_id: dict[int, bool] = {}
        kept_verbatim_by_id: set[int] = set()
        for repair_id, record in records_by_repair_id.items():
            quality = repair_quality_by_id[repair_id]
            translated = repair_translation_by_id.get(repair_id)
            applied = False
            if quality["usable"] and quality["checks"].get("kept_verbatim"):
                kept_verbatim_by_id.add(repair_id)
                request_state.get("translated_paragraph_ids", set()).discard(
                    id(record["paragraph"])
                )
            elif quality["usable"]:
                try:
                    applied = bool(
                        document_translator.il_translator.post_translate_paragraph(
                            record["paragraph"],
                            record["tracker"],
                            record.get("repair_translate_input")
                            or record["translate_input"],
                            str(translated),
                        )
                    )
                except Exception as error:
                    quality = {
                        "usable": False,
                        "reason": "补译结果无法应用，已保留原文。",
                        "checks": quality.get("checks", {}),
                    }
                    _write_job_log(
                        request_state,
                        {"event": "repair_apply_error", "error": log_safe_error(error, api_key)},
                        api_key,
                    )
            if (
                not applied
                and quality.get("usable")
                and not quality.get("checks", {}).get("kept_verbatim")
            ):
                # Accepted text that BabelDOC still refused to apply is a
                # restoration failure, not a paragraph that may keep its source.
                quality.setdefault("checks", {})["restore_failed"] = True
                repair_structural_by_id[repair_id] = True
            applied_by_id[repair_id] = applied
            if applied:
                request_state.setdefault("translated_paragraph_ids", set()).add(
                    id(record["paragraph"])
                )

        # post_translate_paragraph mutates in place. If applying one member of
        # an otherwise-valid group fails, restore and fail every member too.
        for group_id in represented_group_ids - failed_repair_groups:
            group_repair_ids = [
                repair_id
                for repair_id, record in records_by_repair_id.items()
                if str(record.get("metadata", {}).get("fragment_id") or "")
                == group_id
            ]
            if any(
                not applied_by_id.get(repair_id, False)
                and repair_id not in kept_verbatim_by_id
                for repair_id in group_repair_ids
            ):
                reason = "A linked fragment repair could not be applied; the original group was retained."
                repair_group_issues[group_id] = reason
                failed_repair_groups.add(group_id)
                rollback_fragment_group(
                    policy,
                    request_state,
                    fragment_group_members.get(group_id, ()),
                    reason,
                    exempt_failure_ids=kept_verbatim_paragraph_ids,
                )

        # A group that still failed validation or application gets one final,
        # document-wide request as ordinary independent paragraphs. Do not use
        # the repair repacker here: even an oversized batch gets only one shot.
        split_repair_ids = {
            repair_id for repair_id, record in records_by_repair_id.items()
            if str(record.get("metadata", {}).get("fragment_id") or "")
            in failed_repair_groups
            and repair_id not in kept_verbatim_by_id
        }
        if split_repair_ids and not request_state.get("fatal_error"):
            split_items = []
            for repair_id in sorted(split_repair_ids):
                item = dict(repair_items[repair_id])
                for field in (
                    "fragment", "fragment_id", "fragment_type", "fragment_part",
                    "fragment_sibling_paragraph", "continues_in", "continued_from",
                ):
                    item.pop(field, None)
                item.pop("repair_reason", None)
                split_items.append(item)
                paragraph_id = id(records_by_repair_id[repair_id]["paragraph"])
                # Group rollback may have revoked earlier accepted outputs.
                # A split result must never be replaced by one of those texts.
                request_state.get("accepted_outputs", {}).pop(paragraph_id, None)
                applied_by_id[repair_id] = False

            split_prefix = (
                "Translate each input independently into Chinese as an ordinary paragraph, "
                "even if it is an incomplete sentence. Translate only its own input; "
                "previous_context and next_context are read-only context. Preserve every "
                "required_placeholders token exactly as specified and each formula's "
                "original style span. Return only a JSON array of {id, output} objects.\n"
                "## Here is the input:\n"
            )
            requests_before_split = request_budget.requests
            split_outputs = translate_json_items_with_splitting(
                split_items,
                lambda batch: request_batch_callback(
                    batch, prefix_override=split_prefix, phase="fragment_group_split_retry"
                ),
                request_budget,
                stop_when_capped=True,
                single_pass=True,
                # This last rescue never aborts an otherwise exportable PDF.
                on_batch_error=lambda error: None,
            )
            _write_job_log(
                request_state,
                {"event": "fragment_group_split_retry",
                 "group_count": len(failed_repair_groups),
                 "item_count": len(split_items),
                 "request_count": request_budget.requests - requests_before_split},
                api_key,
            )
            split_outputs_by_id = {str(item["id"]): item for item in split_outputs}
            for item in split_items:
                repair_id = item["id"]
                record = records_by_repair_id[repair_id]
                paragraph = record["paragraph"]
                paragraph_id = id(paragraph)
                output = split_outputs_by_id.get(str(repair_id), {})
                translated = output.get("output")
                failure = output.get("_ztf_failed")
                quality = (
                    {"usable": False, "reason": str(failure), "checks": {"non_empty": False}}
                    if failure else validate_translation_output(
                        item["input"], translated, item, token_counter
                    )
                )
                applied = False
                if quality["usable"] and quality["checks"].get("kept_verbatim"):
                    kept_verbatim_by_id.add(repair_id)
                    _mark_paragraph_kept_verbatim(request_state, policy, paragraph)
                elif quality["usable"]:
                    try:
                        applied = bool(document_translator.il_translator.post_translate_paragraph(
                            paragraph, record["tracker"],
                            record.get("repair_translate_input") or record["translate_input"],
                            str(translated),
                        ))
                    except Exception:
                        applied = False
                    if not applied:
                        quality = {"usable": False,
                                   "reason": "独立片段译文无法应用，已保留原文。",
                                   "checks": {**quality["checks"], "restore_failed": True}}
                if applied or repair_id in kept_verbatim_by_id:
                    policy.clear_failure(paragraph)
                    request_state.get("final_fragment_failure_ids", set()).discard(paragraph_id)
                    request_state.get("failed_batch_paragraph_ids", set()).discard(paragraph_id)
                    request_state.get("quality_failures", {}).pop(paragraph_id, None)
                    if applied:
                        request_state.setdefault("translated_paragraph_ids", set()).add(paragraph_id)
                else:
                    restore_paragraph_snapshots(
                        request_state.get("document_paragraph_snapshots", {}), {paragraph_id}
                    )
                    request_state.get("translated_paragraph_ids", set()).discard(paragraph_id)
                    request_state.setdefault("final_fragment_failure_ids", set()).add(paragraph_id)
                applied_by_id[repair_id] = applied
                repair_quality_by_id[repair_id] = quality
                repair_translation_by_id[repair_id] = translated
                repair_structural_by_id[repair_id] = _is_structural_quality_failure(quality["checks"])

            # These members now settle independently, including when the cap
            # prevented the rescue. No later group rollback may undo a sibling.
            for group_id in failed_repair_groups:
                request_state.get("invalid_fragment_groups", {}).pop(group_id, None)
                request_state.get("fragment_group_outcomes", {}).pop(group_id, None)
            failed_repair_groups.clear()

        for repair_id, record in records_by_repair_id.items():
            quality = repair_quality_by_id[repair_id]
            group_id = str(record.get("metadata", {}).get("fragment_id") or "")
            translated = repair_translation_by_id.get(repair_id)
            if repair_id in kept_verbatim_by_id:
                applied = False
                record["repair_status"] = "kept_verbatim"
                record["repair_reason"] = "模型原样返回，保留原段落与排版。"
                record["repair_checks"] = quality["checks"]
            elif group_id in failed_repair_groups:
                applied = False
                record["repair_status"] = "failed"
                record["repair_reason"] = repair_group_issues[group_id]
                record["repair_checks"] = {**quality["checks"], "fragment_group_invalid": True}
            else:
                applied = applied_by_id.get(repair_id, False)
                if applied:
                    record["repair_status"] = "repaired"
                    record["repair_checks"] = quality["checks"]
                else:
                    record["repair_status"] = "failed"
                    record["repair_reason"] = quality.get("reason") or "补译未通过检查，已保留原文。"
                    record["repair_checks"] = quality.get("checks", {})
            if not applied and repair_id not in kept_verbatim_by_id:
                if repair_structural_by_id.get(repair_id) or _is_structural_quality_failure(
                    quality.get("checks")
                ):
                    # The repair pass already ran; do not tell the user it is
                    # about to enter that same pass again.
                    failure_reason = str(record["repair_reason"]).replace(
                        "，已进入合并补译。", "。"
                    )
                    _record_quality_failure(
                        request_state,
                        record.get("paragraph"),
                        failure_reason,
                        quality.get("checks", {}),
                        api_key,
                        phase="repair",
                    )
                policy.record_failure(record.get("paragraph"), record["repair_reason"])

            _write_job_log(
                request_state,
                {
                    "event": "item_outcome",
                    "phase": "repair",
                    "id": repair_id,
                    "outcome": (
                        "kept_verbatim"
                        if repair_id in kept_verbatim_by_id
                        else "repaired" if applied else "retained_source"
                    ),
                    "reason": (
                        ""
                        if applied or repair_id in kept_verbatim_by_id
                        else record.get("repair_reason", "")
                    ),
                    "checks": record.get("repair_checks", {}),
                    "fragment": record.get("fragment", False),
                    "fragment_type": record.get("metadata", {}).get("fragment_type"),
                    "fragment_id": record.get("metadata", {}).get("fragment_id"),
                    "placeholder_issues": record.get("repair_checks", {}).get("placeholder_issues", []),
                    "preview": "" if repair_id in split_repair_ids else _text_preview(record.get("source", ""), api_key),
                    "output_preview": _text_preview(translated, api_key) if applied and repair_id not in split_repair_ids else "",
                },
                api_key,
            )

        _write_job_log(
            request_state,
            {
                "event": "repair_summary",
                "repair_request_count": request_state.get("repair_request_count", 0),
                "repaired_items": sum(record.get("repair_status") == "repaired" for record in repair_records),
                "kept_verbatim_items": sum(
                    record.get("repair_status") == "kept_verbatim"
                    for record in repair_records
                ),
                "failed_items": sum(
                    record.get("repair_status") not in {"repaired", "kept_verbatim"}
                    for record in repair_records
                ),
            },
            api_key,
        )

    # Replacing the decorated methods removes BabelDOC's tenacity retries. The
    # OpenAI SDK client is also constructed with max_retries=0 above. Bypassing
    # BaseTranslator's cache prevents an original-text fallback from becoming a
    # successful-looking cached translation on a later job.
    OpenAITranslator.do_llm_translate = patched_do_llm_translate
    OpenAITranslator.do_translate = patched_do_translate

    def uncached_llm_translate(
        instance: Any,
        text: str,
        ignore_cache: bool = False,
        rate_limit_params: dict[str, Any] | None = None,
    ) -> Any:
        del ignore_cache
        return call_translator_without_cache(
            instance,
            text,
            rate_limit_params,
            llm=True,
            rate_limiter=translator_module._translate_rate_limiter,
        )

    def uncached_translate(
        instance: Any,
        text: str,
        ignore_cache: bool = False,
        rate_limit_params: dict[str, Any] | None = None,
    ) -> Any:
        del ignore_cache
        return call_translator_without_cache(
            instance,
            text,
            rate_limit_params,
            llm=False,
            rate_limiter=translator_module._translate_rate_limiter,
        )

    OpenAITranslator.llm_translate = uncached_llm_translate
    OpenAITranslator.translate = uncached_translate

    class DeferredTranslationExecutor:
        """Collect BabelDOC's per-page submissions, then translate in document order."""

        def __init__(self, max_workers: int | None = None, **kwargs: Any) -> None:
            del max_workers, kwargs
            self.tasks: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []

        def __enter__(self) -> "DeferredTranslationExecutor":
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            if exc_type is None and self.tasks:
                self._translate_document_batches()
            return False

        def submit(self, function: Any, *args: Any, **kwargs: Any) -> None:
            owner = getattr(function, "__self__", None)
            if (
                getattr(function, "__name__", "") == "translate_paragraph"
                and owner is not None
                and hasattr(owner, "il_translator")
                and hasattr(owner, "translate_engine")
            ):
                self.tasks.append((function, args, kwargs))
                return None

            if getattr(owner, "use_as_fallback", False):
                if apply_accepted_after_babeldoc_rejection(owner, args):
                    return None
                paragraph = args[0] if args else None
                policy.record_failure(
                    paragraph,
                    "BabelDOC 无法使用批量翻译结果，已保留原文。",
                )
                pbar = args[2] if len(args) > 2 else None
                if pbar is not None and hasattr(pbar, "advance"):
                    pbar.advance(1)
                return None

            if not request_state.get("fatal_error"):
                request_state["fatal_error"] = (
                    "BabelDOC requested an unsupported translation task."
                )
                request_state["fatal_kind"] = "runner_error"
            return None

        def _translate_document_batches(self) -> None:
            first_function, first_args, _ = self.tasks[0]
            translator = first_function.__self__
            request_state["document_translator"] = translator
            request_state["reference_paragraph_ids"] = collect_reference_paragraph_ids(
                translator.il_translator.docs, translate_references
            )
            request_state["preserved_paragraph_ids"] = set()
            docs = translator.il_translator.docs
            original_paragraph_state = snapshot_paragraph_state(
                docs, request_state.get("figure_background_source_texts")
            )

            # 0.7.0 表格翻译封存：表格布局框内的段落（题注除外）与表注一律保留原文；
            # 题注（table_title/table_caption）与表外正文仍走普通翻译路径。
            # 4 个表格 helper 不再加载/部署，因此这里只做几何判定，不做表头/表体分析。
            table_content_ids = collect_table_content_paragraph_ids(docs)
            request_state["table_content_paragraph_ids"] = table_content_ids
            request_state["table_warnings"] = []
            _write_job_log(
                request_state,
                {
                    "event": "table_translation_suspended",
                    "paragraphs": len(table_content_ids),
                },
                api_key,
            )

            repeated_marginal_ids = collect_repeated_marginal_ids(docs)
            # 分栏双语规划需要区分页眉页脚类保留段落与作者块等其他保留段落。
            request_state["repeated_marginal_ids"] = set(repeated_marginal_ids)
            page_positions: dict[int, tuple[int, int]] = {}
            source_positions: dict[int, tuple[int, int]] = {}
            for page_index, page in enumerate(docs.page):
                source_index = getattr(page, "page_number", None)
                if source_index is None:
                    source_index = page_index
                for paragraph_index, paragraph in enumerate(page.pdf_paragraph):
                    page_positions[id(paragraph)] = (page_index, paragraph_index)
                    source_positions[id(paragraph)] = (source_index, paragraph_index)
            policy.paragraph_locations = source_positions
            request_state["paragraph_positions"] = source_positions

            flattened: list[dict[str, Any]] = []
            seen_paragraphs: set[int] = set()
            for task_index, (function, args, kwargs) in enumerate(self.tasks):
                batch = args[0]
                fragment_kind = None
                fragment_group = None
                fragment_siblings: dict[int, tuple[int, str]] = {}
                fragment_sibling_paragraphs: dict[int, int] = {}
                if len(getattr(batch, "paragraphs", ())) == 2:
                    pair = batch.paragraphs
                    pair_pages = getattr(batch, "pages", ())
                    if len(pair_pages) == 2 and pair_pages[0] is not pair_pages[1]:
                        fragment_kind = "cross-page"
                    elif (
                        len(pair_pages) == 2
                        and pair_pages[0] is pair_pages[1]
                        and all(_is_body_text_paragraph(part) for part in pair)
                    ):
                        first_box = getattr(pair[0], "box", None)
                        second_box = getattr(pair[1], "box", None)
                        try:
                            if (
                                first_box is not None
                                and second_box is not None
                                and float(second_box.y2) - float(first_box.y2) > 20
                            ):
                                fragment_kind = "cross-column"
                        except (TypeError, ValueError, AttributeError):
                            fragment_kind = None
                    if fragment_kind:
                        first_id = str(getattr(pair[0], "debug_id", None) or f"{task_index}-0")
                        second_id = str(getattr(pair[1], "debug_id", None) or f"{task_index}-1")
                        fragment_group = f"{fragment_kind}:{first_id}:{second_id}"
                        fragment_siblings = {
                            id(pair[0]): (0, second_id),
                            id(pair[1]): (1, first_id),
                        }
                        # The model-facing continues_in/continued_from hints must
                        # name the sibling's item id inside each request, so keep
                        # the sibling paragraph itself, not only its debug id.
                        fragment_sibling_paragraphs = {
                            id(pair[0]): id(pair[1]),
                            id(pair[1]): id(pair[0]),
                        }
                page_font_map = args[2] if len(args) > 2 else {}
                xobj_font_map = args[3] if len(args) > 3 else {}
                title_paragraph = args[4] if len(args) > 4 else None
                local_title_paragraph = args[5] if len(args) > 5 else None
                fallback_executor = args[6] if len(args) > 6 else None
                for index, paragraph in enumerate(batch.paragraphs):
                    paragraph_id = id(paragraph)
                    if paragraph_id in seen_paragraphs:
                        continue
                    seen_paragraphs.add(paragraph_id)
                    page = batch.pages[index]
                    tracker = batch.trackers[index]
                    flattened.append(
                        {
                            "paragraph": paragraph,
                            "page": page,
                            "tracker": tracker,
                            "page_font_map": page_font_map,
                            "xobj_font_map": xobj_font_map,
                            "title_paragraph": title_paragraph,
                            "local_title_paragraph": local_title_paragraph,
                            "fallback_executor": fallback_executor,
                            "function": function,
                            "task_index": task_index,
                            "paragraph_index": index,
                            "position": page_positions.get(
                                paragraph_id, (len(docs.page), index)
                            ),
                            "fragment_type": fragment_kind,
                            "fragment_group": fragment_group,
                            "fragment_index": fragment_siblings.get(paragraph_id, (None, None))[0],
                            "fragment_sibling_id": fragment_siblings.get(paragraph_id, (None, None))[1],
                            "fragment_sibling_paragraph": fragment_sibling_paragraphs.get(paragraph_id),
                            "source_tokens": translator.calc_token_count(
                                paragraph.unicode or ""
                            ),
                        }
                    )

            flattened.sort(
                key=lambda item: (
                    item["position"][0],
                    item["position"][1],
                    item["task_index"],
                    item["paragraph_index"],
                )
            )
            pbar = first_args[1] if len(first_args) > 1 else None
            preprocessed_results: dict[int, Any] = {}

            def prepare_paragraph(item: dict[str, Any]) -> Any:
                paragraph = item["paragraph"]
                paragraph_id = id(paragraph)
                if paragraph_id in request_state.get("table_content_paragraph_ids", set()):
                    # 0.7.0 表格内容封存：表头/表体/旋转表头一律保留原文。
                    request_state["preserved_paragraph_ids"].add(paragraph_id)
                    if pbar is not None:
                        pbar.advance(1)
                    return None, None
                if (
                    id(paragraph) in request_state["reference_paragraph_ids"]
                    or id(paragraph) in repeated_marginal_ids
                    or _paragraph_is_marginal_or_stamp(paragraph, item["page"])
                    or _is_first_page_author_block(paragraph, item["position"][0])
                ):
                    request_state["preserved_paragraph_ids"].add(id(paragraph))
                    if pbar is not None:
                        pbar.advance(1)
                    return None, None
                prepare_source_body_style(paragraph)
                result = original_pre_translate(
                    translator.il_translator,
                    paragraph,
                    item["tracker"],
                    item["page_font_map"],
                    item["xobj_font_map"],
                )
                if (
                    isinstance(result, (tuple, list))
                    and result
                    and result[0] is not None
                ):
                    preprocessed_results[id(item["paragraph"])] = result
                elif pbar is not None:
                    pbar.advance(1)
                return result

            prepared_items, packed = prepare_and_pack_items(
                flattened,
                max_output_tokens,
                prepare_paragraph,
                translator.calc_token_count,
            )
            request_budget.set_planned(len(packed))
            request_state["preprocessed_results"] = preprocessed_results
            request_state["all_prepared_items"] = prepared_items
            request_state["document_paragraph_snapshots"] = {
                id(item["paragraph"]): (
                    item["paragraph"],
                    item["paragraph"].unicode,
                    item["paragraph"].pdf_paragraph_composition,
                )
                for item in prepared_items
            }
            request_state["fragment_group_outcomes"] = {}
            fragment_group_members: dict[str, list[dict[str, Any]]] = {}
            for prepared_item in prepared_items:
                group_id = str(prepared_item.get("fragment_group") or "")
                if prepared_item.get("fragment_type") and group_id:
                    fragment_group_members.setdefault(group_id, []).append(
                        prepared_item
                    )
            request_state["fragment_group_members"] = fragment_group_members
            request_state["main_minimum_requests"] = len(packed)
            request_state["output_expansion_factor"] = OUTPUT_EXPANSION_FACTOR
            pending_items = prepared_items[:]

            while pending_items:
                if request_state.get("fatal_error"):
                    break
                next_item_limit = request_state.pop(
                    "next_request_item_limit", None
                )
                expansion_factor = request_state.get(
                    "output_expansion_factor", OUTPUT_EXPANSION_FACTOR
                )
                pending_batches = pack_items_by_output_budget(
                    pending_items,
                    max_output_tokens,
                    lambda item: item["source_tokens"],
                    expansion_factor=expansion_factor,
                    max_items=next_item_limit,
                )
                packed_batch = pending_batches[0]
                pending_items = pending_items[len(packed_batch) :]
                paragraph_batch = llm_module.BatchParagraph.__new__(
                    llm_module.BatchParagraph
                )
                paragraph_batch.paragraphs = [
                    item["paragraph"] for item in packed_batch
                ]
                paragraph_batch.pages = [item["page"] for item in packed_batch]
                paragraph_batch.trackers = [item["tracker"] for item in packed_batch]
                for item in packed_batch:
                    paragraph_font_maps[id(item["paragraph"])] = (
                        item["page_font_map"],
                        item["xobj_font_map"],
                    )

                translator.mid += 1
                source_token_count = sum(item["source_tokens"] for item in packed_batch)
                packed_function = packed_batch[0]["function"]
                fallback_executor = packed_batch[0]["fallback_executor"]
                request_state["prepared_paragraphs"] = []
                request_state["active_llm_translator"] = translator
                paragraph_snapshots = {
                    id(item["paragraph"]): (
                        item["paragraph"],
                        item["paragraph"].unicode,
                        item["paragraph"].pdf_paragraph_composition,
                    )
                    for item in packed_batch
                }
                request_state["paragraph_snapshots"] = paragraph_snapshots
                request_state["failed_batch_paragraph_ids"] = set()
                request_state["submitted_paragraph_ids"] = set()
                request_state["current_packed_items"] = packed_batch
                request_state["deferred_items"] = []
                deferred_items: list[dict[str, Any]] = []
                original_token_counter = translator.calc_token_count

                def fragment_relaxed_token_count(value: str) -> int:
                    normalized = re.sub(r"[. 。…，]{20,}", ".", str(value))
                    for source_fragment, translated_fragment in request_state.get(
                        "fragment_translation_pairs", ()
                    ):
                        if normalized == source_fragment or normalized == translated_fragment:
                            return int(original_token_counter(source_fragment))
                    return int(original_token_counter(value))

                translator.calc_token_count = fragment_relaxed_token_count
                try:
                    packed_function(
                        paragraph_batch,
                        pbar,
                        packed_batch[0]["page_font_map"],
                        packed_batch[0]["xobj_font_map"],
                        packed_batch[0]["title_paragraph"],
                        packed_batch[-1]["local_title_paragraph"],
                        fallback_executor,
                        paragraph_token_count=source_token_count,
                        mp_id=translator.mid,
                    )
                except BaseException:
                    # BabelDOC may assign its shared original-text list to every
                    # paragraph after an outer batch error. Restore the batch before
                    # allowing the API/cap failure to terminate the document.
                    restore_paragraph_snapshots(
                        paragraph_snapshots, set(paragraph_snapshots)
                    )
                    raise
                finally:
                    translator.calc_token_count = original_token_counter
                    deferred_items = request_state.pop("deferred_items", [])
                    failed_ids = request_state.get(
                        "failed_batch_paragraph_ids", set()
                    )
                    if request_state.get("fatal_error"):
                        record_submitted_batch_failures(
                            policy,
                            paragraph_snapshots,
                            request_state.get("submitted_paragraph_ids", set()),
                            str(request_state["fatal_error"]),
                        )
                        failed_ids = set(paragraph_snapshots)
                    # If BabelDOC's error path did run despite a suppressed fallback,
                    # a list-valued unicode is a reliable sign that it assigned the
                    # shared batch snapshot incorrectly.
                    for paragraph_id, snapshot in paragraph_snapshots.items():
                        paragraph = snapshot[0]
                        if not isinstance(paragraph.unicode, str):
                            failed_ids.add(paragraph_id)
                    restore_paragraph_snapshots(paragraph_snapshots, failed_ids)
                    request_state.pop("prepared_paragraphs", None)
                    request_state.pop("active_llm_translator", None)
                    request_state.pop("paragraph_snapshots", None)
                    request_state.pop("failed_batch_paragraph_ids", None)
                    request_state.pop("submitted_paragraph_ids", None)
                    request_state.pop("current_packed_items", None)
                    request_state.pop("fragment_translation_pairs", None)

                if deferred_items and not request_state.get("fatal_error"):
                    # Repack the unconfirmed suffix together with paragraphs that
                    # had not been sent in this request, preserving document order.
                    pending_items = merge_document_pending_items(
                        pending_items, deferred_items
                    )

                expansion_factor = request_state.get(
                    "output_expansion_factor", expansion_factor
                )
                remaining_batches = pack_items_by_output_budget(
                    pending_items,
                    max_output_tokens,
                    lambda item: item["source_tokens"],
                    expansion_factor=expansion_factor,
                    max_items=request_state.get("next_request_item_limit"),
                )
                request_budget.set_planned(
                    request_budget.requests + len(remaining_batches)
                )

            if not request_state.get("fatal_error") and request_state.get("repair_records"):
                perform_repair_pass(translator)

            _write_job_log(
                request_state,
                {
                    "event": "paragraph_classification",
                    "paragraphs": classify_paragraphs(docs, original_paragraph_state, api_key),
                },
                api_key,
            )

            paragraph_font_maps.clear()
            request_state.pop("preprocessed_results", None)
            request_state.pop("output_expansion_factor", None)
            request_state.pop("all_prepared_items", None)

    llm_module.PriorityThreadPoolExecutor = DeferredTranslationExecutor

    if _split_dual_requested():
        # T4 挂接，T5 接入合成
        def precompute_source(document, source_pdf, entries, working):
            snapshots = _split_source_snapshot(document)
            pages = _split_layout_pages(document, snapshots, set())
            for page, original in zip(pages, document.page):
                page['index'] = original.page_number
            layout, _ = _normalize_split_layout_geometry({'version':1,'pages':pages}, str(source_pdf))
            _load_helper('ztf_split_precompute').start(
                str(source_pdf), layout, entries, working,
                log=lambda event: _write_job_log(request_state, event, api_key))

        _load_helper("ztf_split_variants").install(
            lambda event: _write_job_log(request_state, event, api_key),
            precompute_source=precompute_source,
        )


def babeldoc_version_error() -> str | None:
    try:
        installed_version = importlib.metadata.version("BabelDOC")
    except importlib.metadata.PackageNotFoundError:
        installed_version = "未安装"

    if installed_version != EXPECTED_BABELDOC_VERSION:
        return (
            f"需要 BabelDOC {EXPECTED_BABELDOC_VERSION}，当前为 {installed_version}。"
            "请重新翻译或在 Zotero 设置中点击“修复环境”。"
        )
    return None


def _restore_figure_text(
    source_pdf: str, output_pdf: str, request_state: dict[str, Any], api_key: str
) -> None:
    """Restore dropped figure-internal labels in place.

    0.7.0 起表格翻译封存：这里只恢复图内文字，不再翻译/重绘旋转表头。
    """
    try:
        figure_helper = _figure_text_helper()
        figure_stats = figure_helper.restore_figure_text(source_pdf, output_pdf)
        _write_job_log(
            request_state,
            {
                "event": "figure_text_restore",
                "file": os.path.basename(output_pdf),
                **figure_stats,
            },
            api_key,
        )
    except Exception as error:
        _write_job_log(
            request_state,
            {
                "event": "figure_text_restore_error",
                "file": os.path.basename(output_pdf),
                "error": log_safe_error(error, api_key),
            },
            api_key,
        )

    try:
        punctuation_helper = _punctuation_helper()
        punctuation_stats = punctuation_helper.clean_duplicate_punctuation(
            output_pdf, source_pdf
        )
        _write_job_log(
            request_state,
            {
                "event": "punctuation_cleanup",
                "file": os.path.basename(output_pdf),
                **punctuation_stats,
            },
            api_key,
        )
    except Exception as error:
        _write_job_log(
            request_state,
            {
                "event": "punctuation_cleanup_error",
                "file": os.path.basename(output_pdf),
                "error": log_safe_error(error, api_key),
            },
            api_key,
        )


def _postprocess_progress(request_state: dict[str, Any], stage: str,
                          overall: int, current: int = 0, total: int = 0) -> None:
    callback = request_state.get("notify_progress")
    if callable(callback):
        try:
            callback(stage, overall, current, total)
        except TypeError:
            callback(stage, overall)
        except Exception:
            pass


def _postprocess_mono(
    state: dict[str, Any], request_state: dict[str, Any], api_key: str
) -> None:
    """Run mono post-processing on one open document and save at most once."""
    output_pdf = str(state.get("result") or "")
    source_pdf = _argument_value(sys.argv, "--files")
    if not output_pdf or not source_pdf or not os.path.isfile(output_pdf):
        return
    try:
        import pymupdf

        changed = False
        with pymupdf.open(output_pdf) as output, pymupdf.open(source_pdf) as source:
            plans = request_state.get("figure_background_plans") or {}
            _postprocess_progress(request_state, "恢复图表底图", 66)
            if (plans and not request_state.get("figure_background_skipped") and
                    not _figure_background_helper().was_injected(output_pdf)):
                try:
                    snapshot = output.tobytes()
                    helper = _figure_background_helper()
                    inject = getattr(helper, "inject_backgrounds_document", None)
                    if inject is None:
                        raise AttributeError("inject_backgrounds_document")
                    page_numbers = _figure_background_source_pages(
                        source_pdf, request_state.get("figure_background_config"), len(output)
                    )
                    count = inject(output, source, plans, page_numbers=page_numbers)
                    changed = changed or bool(count)
                    request_state["figure_background_injected"] = True
                    _write_job_log(request_state, {
                        "event": "figure_background", "injected": int(count),
                        "source_pages": len(page_numbers)}, api_key)
                except Exception as error:
                    output.close()
                    output = pymupdf.open(stream=snapshot, filetype="pdf")
                    _write_job_log(request_state, {
                        "event": "figure_background_error", "stage": "mono",
                        "error": log_safe_error(error, api_key), "count": 1}, api_key)
                    state["result"] = ""
                    state["dual_result"] = ""
                    state["error"] = "图表底图写入失败，无法交付完整 PDF。"
                    state["error_kind"] = "figure_background"
                    return

            _postprocess_progress(request_state, "恢复图内文字", 72)
            try:
                snapshot = output.tobytes()
                helper = _figure_text_helper()
                restore = getattr(helper, "restore_figure_text_document", None)
                if restore is None:
                    raise AttributeError("restore_figure_text_document")
                stats = restore(source, output)
                changed = changed or bool(stats.get("changed") or stats.get("restored_labels") or
                                         stats.get("aligned_labels") or stats.get("removed_fragments"))
                _write_job_log(request_state, {"event": "figure_text_restore",
                    "file": os.path.basename(output_pdf), **stats}, api_key)
            except Exception as error:
                output.close()
                output = pymupdf.open(stream=snapshot, filetype="pdf")
                _write_job_log(request_state, {"event": "figure_text_restore_error",
                    "file": os.path.basename(output_pdf),
                    "error": log_safe_error(error, api_key)}, api_key)

            _postprocess_progress(request_state, "清理重复标点", 78)
            try:
                snapshot = output.tobytes()
                helper = _punctuation_helper()
                clean = getattr(helper, "clean_duplicate_punctuation_document", None)
                if clean is None:
                    raise AttributeError("clean_duplicate_punctuation_document")
                stats = clean(output, source)
                if stats.get("failed"):
                    raise RuntimeError("punctuation_cleanup_failed")
                changed = changed or bool(stats.get("changed") or stats.get("removed"))
                _write_job_log(request_state, {"event": "punctuation_cleanup",
                    "file": os.path.basename(output_pdf), **stats}, api_key)
            except Exception as error:
                output.close()
                output = pymupdf.open(stream=snapshot, filetype="pdf")
                _write_job_log(request_state, {"event": "punctuation_cleanup_error",
                    "file": os.path.basename(output_pdf),
                    "error": log_safe_error(error, api_key)}, api_key)

            if changed:
                _postprocess_progress(request_state, "保存单语", 80)
                temporary = output_pdf + ".postprocess.tmp"
                timing = _load_helper("ztf_timing")
                timing.call("ztf_babeldoc_runner.mono_postprocess.save",
                             output.save, temporary, garbage=3, deflate=True)
                output.close()
                os.replace(temporary, output_pdf)
                request_state["mono_postprocess_save_count"] = 1
            else:
                request_state["mono_postprocess_save_count"] = 0
            _write_job_log(request_state, {
                "event": "mono_postprocess_summary",
                "save_count": request_state["mono_postprocess_save_count"],
            }, api_key)
    except Exception as error:
        _write_job_log(request_state, {"event": "mono_postprocess_save_error",
            "error": log_safe_error(error, api_key)}, api_key)


def _restore_links_after_layout(
    state: dict[str, Any], request_state: dict[str, Any], api_key: str
) -> dict[str, Any]:
    """Restore source links in the finished monolingual PDF.

    Called after BabelDOC has written the PDF, so the annotations are added to
    the final file and reference the re-typeset text positions.
    """
    output_pdf = str(state.get("result") or "")
    source_pdf = _argument_value(sys.argv, "--files")
    if not output_pdf or not source_pdf:
        summary = {"source": 0, "restored": 0, "unresolved": 0,
                   "unsupported": 0, "skipped": "missing_path"}
        _write_job_log(
            request_state,
            {"event": "links_restore", "skipped": "missing_path"},
            api_key,
        )
        return summary
    # 图内文字必须在链接之前恢复：BabelDOC 会丢弃热图的轴标签，译文图5
    # 行标签会失去右对齐；图内文字恢复只改图区域，链接恢复需要最终排版，
    # 因此顺序不能反。0.7.0 起表格内容封存，不再处理旋转表头。
    _postprocess_progress(request_state, "恢复链接", 82)

    diagnostics = _diagnostics_enabled()
    mapping_path = output_pdf + ".links.json" if diagnostics else output_pdf + ".links.tmp.json"
    try:
        helper = _links_helper()
        stats = helper.restore_links(
            source_pdf,
            output_pdf,
            request_state.get("link_paragraph_map"),
            mapping_path,
        )
    except Exception as error:
        summary = {
            "source": 0,
            "restored": 0,
            "unresolved": 0,
            "unsupported": 0,
            "error": log_safe_error(error, api_key),
        }
        _write_job_log(
            request_state,
            {"event": "links_restore_error", "error": summary["error"]},
            api_key,
        )
        return summary

    records = stats.pop("records", [])
    stats.pop("_paragraphs", None)
    stats["split_layout"] = bool(request_state.get("link_paragraph_map_split"))
    _write_job_log(
        request_state,
        {
            "event": "links_restore",
            "source_links": stats.get("source", 0),
            "restored": stats.get("restored", 0),
            "unresolved": stats.get("unresolved", 0),
            "unsupported": stats.get("unsupported", 0),
            "by_kind": stats.get("by_kind", {}),
            "mapping_path": stats.get("mapping_path", ""),
            "split_layout": stats["split_layout"],
        },
        api_key,
    )
    for record in records:
        if record.get("status") == "restored":
            continue
        _write_job_log(
            request_state,
            {
                "event": "link_restore_failure",
                "page": record.get("source_page", -1) + 1,
                "kind": record.get("kind", ""),
                "anchor": (record.get("anchor") or {}).get("text", ""),
                "source_text": record.get("source_text", ""),
                "status": record.get("status", ""),
                "reason": record.get("reason", ""),
                "destination": record.get("destination", {}),
            },
            api_key,
        )
    _postprocess_progress(request_state, "恢复链接", 84)
    return stats


def _cleanup_link_mapping(link_stats: dict[str, Any] | None) -> None:
    if not link_stats or _diagnostics_enabled():
        return
    path = str(link_stats.get("mapping_path") or "")
    if path:
        try:
            os.remove(path)
        except OSError:
            pass
        link_stats["mapping_path"] = ""


def _restore_dual_links_after_layout(
    state: dict[str, Any],
    request_state: dict[str, Any],
    link_stats: dict[str, Any],
    api_key: str,
) -> dict[str, Any] | None:
    """Restore both halves of the side-by-side bilingual PDF."""
    dual_pdf = str(state.get("dual_result") or "")
    if not dual_pdf or not os.path.isfile(dual_pdf):
        return None
    source_pdf = _argument_value(sys.argv, "--files")
    # 最终交付的双语 PDF 同样需要图内文字恢复；表格内容封存后不再有表头
    # 翻译请求。
    if source_pdf:
        _restore_figure_text(source_pdf, dual_pdf, request_state, api_key)
    mono_mapping = str((link_stats or {}).get("mapping_path") or "")
    if not mono_mapping or not os.path.isfile(mono_mapping) or not source_pdf:
        summary = {"source": 0, "restored": 0, "skipped": "missing_mapping"}
        _write_job_log(
            request_state,
            {"event": "dual_links_restore", "skipped": "missing_mapping"},
            api_key,
        )
        return summary
    try:
        helper = _links_helper()
        stats = helper.restore_dual_links(
            source_pdf, dual_pdf, mono_mapping,
            dual_pdf + (".links.json" if _diagnostics_enabled() else ".links.tmp.json")
        )
    except Exception as error:
        summary = {"source": 0, "restored": 0, "unresolved": 0,
                   "unsupported": 0, "error": log_safe_error(error, api_key)}
        _write_job_log(
            request_state,
            {"event": "dual_links_restore_error", "error": summary["error"]},
            api_key,
        )
        return summary
    stats.pop("records", None)
    _write_job_log(
        request_state,
        {
            "event": "dual_links_restore",
            "source_links": stats.get("source", 0),
            "restored": stats.get("restored", 0),
            "left": stats.get("left", 0),
            "right": stats.get("right", 0),
            "unresolved": stats.get("unresolved", 0),
            "unsupported": stats.get("unsupported", 0),
            "mapping_path": stats.get("mapping_path", ""),
        },
        api_key,
    )
    _postprocess_progress(request_state, "导航", 86)
    return stats


SPLIT_DUAL_ENV = "ZTF_SPLIT_DUAL"


def _split_dual_setting() -> tuple[bool, bool]:
    """读取 ZTF_SPLIT_DUAL：返回 (是否请求分栏双语, 取值是否合法)。

    插件在双语模式下传 ZTF_SPLIT_DUAL=1，此时 BabelDOC 只生成单语 PDF，
    分栏双语 PDF 由 runner 用原文与单语译文合成。
    """
    try:
        return _read_boolean_setting(SPLIT_DUAL_ENV, False), True
    except ValueError:
        return False, False


def _split_dual_requested() -> bool:
    """插件是否请求分栏双语；非法取值视为未请求（由调用方记录日志）。"""
    return _split_dual_setting()[0]


def _split_dual_output_path(mono_pdf: str) -> str:
    """单语产物 ``*.zh.mono.pdf`` 对应的分栏双语产物路径 ``*.zh.dual.pdf``。"""
    lowered = mono_pdf.lower()
    if lowered.endswith(".zh.mono.pdf"):
        return mono_pdf[: -len(".zh.mono.pdf")] + ".zh.dual.pdf"
    return os.path.splitext(mono_pdf)[0] + ".zh.dual.pdf"


def _normalize_split_layout_geometry(
    layout: dict[str, Any], source_pdf: str
) -> tuple[dict[str, Any], Counter[str]]:
    """把 IL 坐标换算到原 PDF 最终页面坐标（PyMuPDF 页面坐标，CropBox 相对、左上原点）。

    BabelDOC 解析前把 MediaBox 归零、清除 CropBox，写出时恢复原值；IL 中的框是
    原 PDF 用户空间坐标（内容流不变）。这里先用 ``il_top`` 还原为用户空间，再用原页
    ``transformation_matrix`` 换算，页面尺寸取原页 ``rect``，旋转取原页 ``rotation``。
    返回新版面与计数（换算页数、缺少原页或几何无效而保持原值的页数、被丢弃的非有限框数）。
    """
    import pymupdf  # BabelDOC 环境自带；仅在合成分栏双语时需要

    counts: Counter[str] = Counter()
    normalized = {"version": layout.get("version", 1), "pages": []}
    document = pymupdf.open(source_pdf)
    try:
        for page_entry in layout.get("pages", []):
            entry = dict(page_entry)
            index = int(entry.get("index", -1))
            top = _finite_or_none(entry.get("il_top"))
            if index < 0 or index >= document.page_count or top is None or top <= 0:
                counts["pages_unchanged"] += 1
                normalized["pages"].append(entry)
                continue
            page = document[index]
            matrix = page.transformation_matrix

            def convert(box: Any) -> list[float] | None:
                if not box or len(box) != 4:
                    counts["malformed_boxes"] += 1
                    return None
                values = [_finite_or_none(v) for v in box]
                if any(v is None for v in values):
                    counts["nonfinite_boxes"] += 1
                    return None
                x0, y0, x1, y1 = values
                user = pymupdf.Rect(x0, top - y1, x1, top - y0)
                rect = user * matrix
                rect.normalize()
                return [round(rect.x0, 3), round(rect.y0, 3),
                        round(rect.x1, 3), round(rect.y1, 3)]

            paragraphs = []
            for paragraph in entry.get("paragraphs", []):
                item = dict(paragraph)
                box = convert(item.get("box"))
                if box is None:
                    counts["dropped_paragraphs"] += 1
                    continue
                item["box"] = box
                if item.get("output_box") is not None:
                    item["output_box"] = convert(item["output_box"])
                    if item["output_box"] is None:
                        counts["dropped_output_boxes"] += 1
                paragraphs.append(item)
            layouts = []
            for layout_item in entry.get("layouts", []):
                item = dict(layout_item)
                box = convert(item.get("box"))
                if box is None:
                    counts["dropped_layouts"] += 1
                    continue
                item["box"] = box
                layouts.append(item)
            entry.update({
                "width": round(page.rect.width, 3),
                "height": round(page.rect.height, 3),
                "rotation": int(page.rotation or 0),
                "paragraphs": paragraphs,
                "layouts": layouts,
            })
            if entry["rotation"]:
                counts["rotated_pages"] += 1
            counts["pages_normalized"] += 1
            normalized["pages"].append(entry)
    finally:
        document.close()
    return normalized, counts


def _compose_split_dual(
    state: dict[str, Any], request_state: dict[str, Any], api_key: str
) -> dict[str, Any] | None:
    """在单语链接恢复之后合成分栏双语 PDF。

    必须在 ``_restore_links_after_layout`` 之后调用，中文侧才带有已恢复的链接。
    任何失败都写结构化日志（脱敏）并保持 ``dual_result`` 为空，插件据此降级导入单语 PDF。
    """
    requested, valid = _split_dual_setting()
    if not valid:
        _write_job_log(
            request_state,
            {"event": "split_dual", "skipped": "invalid_setting", "count": 1},
            api_key,
        )
    if not requested:
        return None
    mono_pdf = str(state.get("result") or "")
    source_pdf = _argument_value(sys.argv, "--files")
    layout = request_state.get("split_layout")
    page_count = len((layout or {}).get("pages") or ())
    skips = request_state.get("split_layout_skips") or Counter()
    if skips:
        _write_job_log(
            request_state,
            {"event": "split_layout_export_skips", **dict(skips)},
            api_key,
        )
    if not mono_pdf or not os.path.isfile(mono_pdf) or not source_pdf:
        _write_job_log(
            request_state,
            {"event": "split_dual", "skipped": "missing_path", "pages": page_count},
            api_key,
        )
        return {"error": "missing_path"}
    if not page_count:
        _write_job_log(
            request_state,
            {"event": "split_dual", "skipped": "missing_layout", "pages": 0},
            api_key,
        )
        return {"error": "missing_layout"}
    output_pdf = _split_dual_output_path(mono_pdf)
    try:
        layout, geometry_counts = _normalize_split_layout_geometry(layout, source_pdf)
        _write_job_log(
            request_state,
            {"event": "split_layout_geometry", **dict(geometry_counts)},
            api_key,
        )
        if _diagnostics_enabled():
            with open(mono_pdf + ".layout.json", "w", encoding="utf-8") as handle:
                json.dump(layout, handle, ensure_ascii=False, allow_nan=False)
        else:
            try:
                os.remove(mono_pdf + ".layout.json")
            except OSError:
                pass
        compose_helper = _load_helper("ztf_split_compose")
        _figure_background_helper().install_source_layer_guard(compose_helper)
        def compose_log(record: dict[str, Any]) -> None:
            _write_job_log(request_state, record, api_key)
            if record.get("event") == "split_compose_page":
                page = int(record.get("page", 0)) + 1
                _postprocess_progress(request_state, f"合成分栏 {page}/{page_count}",
                                      86 + int(6 * page / max(page_count, 1)), page, page_count)
            elif record.get("event") == "split_compose_navigation":
                _postprocess_progress(request_state, "导航", 94)
            elif record.get("event") == "split_compose_save":
                _postprocess_progress(request_state, "保存分栏", 96)
        _postprocess_progress(request_state, "合成分栏", 86, 0, page_count)
        stats = compose_helper.compose_split_document(
            source_pdf, mono_pdf, layout, output_pdf,
            log=compose_log,
        )
    except Exception as error:  # noqa: BLE001 - 失败时回退为导入单语 PDF
        summary = {"error": log_safe_error(error, api_key)}
        _write_job_log(
            request_state,
            {"event": "split_dual_error", "error": summary["error"],
             "pages": page_count},
            api_key,
        )
        try:
            if os.path.exists(output_pdf):
                os.remove(output_pdf)
        except OSError as cleanup_error:
            _write_job_log(
                request_state,
                {"event": "split_dual_cleanup_error",
                 "error": log_safe_error(cleanup_error, api_key), "count": 1},
                api_key,
            )
        return summary
    if not os.path.isfile(output_pdf) or os.path.getsize(output_pdf) <= 0:
        _write_job_log(
            request_state,
            {"event": "split_dual_error", "error": "empty_output", "pages": page_count},
            api_key,
        )
        return {"error": "empty_output"}
    state["dual_result"] = output_pdf
    summary = dict(stats or {})
    summary["pages"] = len(layout["pages"])
    summary.setdefault("fallback_pages", 0)
    _write_job_log(request_state, {"event": "split_dual",
        **{key:value for key,value in summary.items() if key != "page_results"}}, api_key)
    return summary


def _dual_after_layout(
    state: dict[str, Any],
    request_state: dict[str, Any],
    link_stats: dict[str, Any],
    api_key: str,
) -> dict[str, Any] | None:
    """生成双语产物：插件请求分栏双语时合成，否则沿用旧的整页并排双语链接恢复。"""
    requested, valid = _split_dual_setting()
    if requested or not valid:
        return _compose_split_dual(state, request_state, api_key)
    return _restore_dual_links_after_layout(state, request_state, link_stats, api_key)


_LINK_WARNING_REASONS = {
    "empty_uri", "external_file_link", "launch_link", "unsupported",
    "named_destination_unresolved", "target_page_unavailable", "missing_destination",
    "invalid_destination", "output_page_missing", "anchor_not_found",
    "anchor_not_found_region", "anchor_ambiguous", "page_geometry_changed",
    "graphics_outside_page", "graphics_not_preserved", "target_page_missing",
    "target_anchor_ambiguous", "target_anchor_not_found", "target_missing", "restore_error",
}


def _safe_link_warning(stats: dict[str, Any] | None) -> dict[str, Any] | None:
    """导出链接警告：仅计数、白名单原因及源页左上原点 pt 区域，最多 20 条。

    返回 source/unresolved/unsupported、records、omitted 与可选固定 error；
    records 含 kind/reason/count 与可选 page/region。未知位置不猜测。
    """
    if not isinstance(stats, dict):
        return None

    def safe_count(value: Any) -> int:
        return value if type(value) is int and 0 <= value <= 1000000000 else 0

    report = {key: safe_count(stats.get(key)) for key in ("source", "unresolved", "unsupported")}
    if stats.get("error"):
        report["error"] = "restore_error"
    elif stats.get("mapping_error"):
        report["error"] = "mapping_error"
    if not report["unresolved"] and not report["unsupported"] and "error" not in report:
        return None
    candidates = []
    for kind in ("unresolved", "unsupported"):
        values = stats.get(kind + "_records")
        if not isinstance(values, (list, tuple)):
            continue
        for item in values[:report[kind]]:
            if not isinstance(item, dict):
                continue
            reason = item.get("reason")
            safe = {
                "kind": kind,
                "reason": reason if isinstance(reason, str) and reason in _LINK_WARNING_REASONS else "unclassified",
                "count": 1,
            }
            page = item.get("page")
            if safe_count(page) > 0:
                safe["page"] = page
            region = item.get("region")
            if (isinstance(region, (list, tuple)) and len(region) == 4
                    and all(type(value) in (int, float) and abs(value) <= 1000000
                            and math.isfinite(value) for value in region)
                    and region[0] < region[2] and region[1] < region[3]):
                safe["region"] = [round(value, 3) for value in region]
            candidates.append(safe)
    # 先为各个已知页保留一处定位，优先该页已知区域，避免早页挤掉选译页。
    representatives = {}
    for index, item in enumerate(candidates):
        page = item.get("page")
        if page is None:
            continue
        previous = representatives.get(page)
        if previous is None or ("region" not in candidates[previous] and "region" in item):
            representatives[page] = index
    selected = list(representatives.values())[:20]
    chosen = set(selected)
    for index in range(len(candidates)):
        if len(selected) == 20:
            break
        if index not in chosen:
            selected.append(index)
    records = [candidates[index] for index in selected[:20]]
    report["records"] = records
    report["omitted"] = report["unresolved"] + report["unsupported"] - len(records)
    return report


def _link_warning_message(stats: dict[str, Any]) -> str:
    """保留 stdout 兼容摘要；界面使用结构化 link_warning 经 Fluent 显示。"""
    report = _safe_link_warning(stats)
    if report is None:
        return ""
    details = []
    if report.get("error") == "restore_error":
        details.append("译文链接恢复失败，已记录诊断信息。")
    elif report.get("error") == "mapping_error":
        details.append("链接映射文件写入失败，双语复用信息不可用；已记录诊断信息。")
    if report["unresolved"]:
        details.append(f'{report["unresolved"]} 个未能在译文中定位')
    if report["unsupported"]:
        details.append(f'{report["unsupported"]} 个使用了不支持的目的地类型')
    details.extend(f'第 {item["page"]} 页：{item["reason"]}' for item in report["records"] if "page" in item)
    return f'共 {report["source"]} 个原文链接；' + "；".join(details)


def _requested_output_mode(arguments: list[str]) -> str:
    """Which output the caller asked BabelDOC for (mirrors the JS --no-dual flag)."""
    return "mono" if "--no-dual" in arguments else "dual"


def _output_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _discover_output_files(output_directory: str) -> dict[str, str]:
    """Find BabelDOC's mono/dual PDFs when the finish event or exit code is unusable."""
    found: dict[str, str] = {"mono": "", "dual": ""}
    if not output_directory:
        return found
    try:
        names = os.listdir(output_directory)
    except OSError:
        return found
    for name in names:
        lowered = name.lower()
        if lowered.endswith(".zh.mono.pdf"):
            kind = "mono"
        elif lowered.endswith(".zh.dual.pdf"):
            kind = "dual"
        else:
            continue
        path = os.path.join(output_directory, name)
        try:
            if not os.path.isfile(path) or os.path.getsize(path) <= 0:
                continue
        except OSError:
            continue
        if not found[kind] or _output_mtime(path) >= _output_mtime(found[kind]):
            found[kind] = path
    return found


def _can_degrade_output(state: dict[str, Any], translated_paragraphs: int) -> bool:
    """Hard gate for degraded output: a PDF exists and at least one paragraph was translated."""
    return bool(state.get("result") or state.get("dual_result")) and translated_paragraphs > 0


def _degraded_output_failures(
    request_state: dict[str, Any],
    decision: dict[str, Any] | None,
    state: dict[str, Any],
    exit_code: int,
    api_key: str,
    requested_mode: str | None = None,
) -> list[dict[str, Any]]:
    """Collect bounded failure details for a degraded result.

    Paragraph failures are de-duplicated by (page, paragraph) and counted once.
    Errors that cannot be mapped to a paragraph (provider/auth/BabelDOC/mode
    downgrade) are returned with page=None so they are shown to the user without
    inflating the "N 段失败" count. Provider free text is reduced with
    log_safe_error() before it can reach the diagnostics log.
    """
    paragraph_failures: dict[tuple[int, int], str] = {}
    document_errors: list[str] = []

    def add_paragraph(page: Any, paragraph: Any, reason: Any) -> None:
        try:
            key = (int(page), int(paragraph))
        except (TypeError, ValueError):
            return
        text = _bounded_log_reason(reason, api_key)
        if text and key not in paragraph_failures:
            paragraph_failures[key] = text

    def add_document_error(text: str) -> None:
        if text and text not in document_errors:
            document_errors.append(text)

    def add_provider_error(value: Any) -> None:
        summary = log_safe_error(value, api_key)
        if not summary or summary == "unclassified":
            summary = "翻译服务返回错误（详见诊断日志）。"
        add_document_error(summary)

    if decision and decision.get("kind") == "translation_failed":
        for item in decision.get("failures") or []:
            if isinstance(item, dict):
                add_paragraph(
                    item.get("page"), item.get("paragraph"), item.get("reason", "")
                )
        if int(decision.get("failed_paragraphs") or 0) > len(paragraph_failures):
            add_document_error("应译段落未能完成（详见诊断日志）。")
    for failure in (request_state.get("quality_failures") or {}).values():
        if isinstance(failure, dict):
            add_paragraph(
                failure.get("page"),
                failure.get("paragraph"),
                failure.get("reason", ""),
            )
    if request_state.get("fatal_error"):
        add_provider_error(
            request_state.get("fatal_error_log") or request_state["fatal_error"]
        )
    if state.get("error"):
        add_provider_error(state["error"])
    if exit_code:
        add_document_error(f"BabelDOC 退出码 {exit_code}")
    if requested_mode == "dual" and state.get("result") and not state.get("dual_result"):
        add_document_error("未生成双语对照 PDF，已降级导出单语中文译本。")
    elif requested_mode == "mono" and state.get("dual_result") and not state.get("result"):
        add_document_error("未生成单语中文 PDF，已降级导出双语对照译本。")
    failures: list[dict[str, Any]] = [
        {"page": page, "paragraph": paragraph, "reason": reason}
        for (page, paragraph), reason in sorted(paragraph_failures.items())
    ]
    failures.extend(
        {"page": None, "paragraph": None, "reason": reason}
        for reason in document_errors
    )
    return failures


def _degraded_output_failed_count(failures: list[dict[str, Any]]) -> int:
    """Number of distinct paragraphs that kept their source text."""
    return sum(1 for item in failures if item.get("page") is not None)


def _degraded_output_message(
    failures: list[dict[str, Any]],
    translated_paragraphs: int,
    count_summary: str,
) -> str:
    """User-facing message for a PDF that is imported despite section failures."""
    located = [item for item in failures if item.get("page") is not None]
    unlocated = [item for item in failures if item.get("page") is None]
    count = len(located)
    if count:
        parts = [
            f"翻译完成（已翻译 {translated_paragraphs} 段），但有 {count} 段未能安全翻译，"
            "已保留原文后导出 PDF"
        ]
        parts.append(
            "；".join(
                f"第 {item['page']} 页段落 {item['paragraph']}：{item['reason']}"
                for item in located[:5]
            )
        )
    elif unlocated:
        parts = [
            f"翻译完成（已翻译 {translated_paragraphs} 段），但翻译过程中发生错误，"
            "已保留可恢复内容并导出 PDF"
        ]
    else:
        parts = ["翻译完成，已导出 PDF"]
    if unlocated:
        parts.append("；".join(item["reason"] for item in unlocated[:2]))
    if count and count_summary:
        parts.append(count_summary)
    return "；".join(part for part in parts if part) + "。详见诊断日志。"


def _result_payload(
    state: dict[str, Any],
    request_state: dict[str, Any],
    request_budget: Any,
    job_log_path: str,
    link_stats: dict[str, Any] | None,
    dual_link_stats: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build the ZTF_RESULT payload shared by success and degraded exports."""
    return {
        "mono": state.get("result") or "",
        "dual": state.get("dual_result") or None,
        # Lets the plugin remember the provider's token-limit parameter.
        "token_param": request_state.get("token_param"),
        "requests": request_budget.requests,
        "main_minimum_requests": request_state.get(
            "main_minimum_requests", request_budget.requests
        ),
        "planned": request_budget.planned,
        "log_path": job_log_path or None,
        "repair_request_count": request_state.get("repair_request_count", 0),
        "fragment_item_count": len(request_state.get("fragment_paragraph_ids", set())),
        "links": {
            key: link_stats.get(key)
            for key in ("source", "restored", "unresolved", "unsupported",
                        "mapping_path", "error", "split_layout", "paragraphs")
        } if link_stats else None,
        "table_warnings": [],
        "link_warning": _safe_link_warning(link_stats),
        "preservation_warnings": _safe_preservation_warnings(request_state.get("preservation_warnings", [])),
        "dual_links": dual_link_stats,
    }


def _finish_degraded_output(
    request_state: dict[str, Any],
    state: dict[str, Any],
    request_budget: Any,
    failures: list[dict[str, Any]],
    translated_paragraphs: int,
    count_summary: str,
    job_log_path: str,
    api_key: str,
) -> None:
    """Import the produced PDF even though some paragraphs kept the source text."""
    link_stats: dict[str, Any] = {}
    dual_link_stats: dict[str, Any] = {}
    try:
        link_stats = _restore_links_after_layout(state, request_state, api_key)
        request_state["link_stats"] = link_stats
        dual_link_stats = _dual_after_layout(
            state, request_state, link_stats, api_key
        )
        _cleanup_link_mapping(link_stats)
        _cleanup_link_mapping(dual_link_stats)
    except Exception as error:  # noqa: BLE001 - links are best effort in degraded mode
        _cleanup_link_mapping(link_stats)
        _cleanup_link_mapping(dual_link_stats)
        _write_job_log(
            request_state,
            {
                "event": "degraded_link_restore_error",
                "error": log_safe_error(error, api_key),
            },
            api_key,
        )
    failed_paragraphs = _degraded_output_failed_count(failures)
    warning_message = _degraded_output_message(
        failures, translated_paragraphs, count_summary
    )
    link_message = _link_warning_message(link_stats)
    if link_message:
        warning_message += "；" + link_message
    _write_job_log(
        request_state,
        {
            "event": "job_finished",
            "outcome": "warning",
            "degraded": True,
            "kind": "degraded_output",
            "requests": request_budget.requests,
            "planned_requests": request_budget.planned,
            "fragment_item_count": len(
                request_state.get("fragment_paragraph_ids", set())
            ),
            "repair_request_count": request_state.get("repair_request_count", 0),
            "translated_paragraphs": translated_paragraphs,
            "failed_paragraphs": failed_paragraphs,
            "count_summary": count_summary,
            "failures": failures[:20],
            "document_errors": [
                item["reason"] for item in failures if item.get("page") is None
            ],
            "table_warnings": [],
            "link_warning": _safe_link_warning(link_stats),
            "preservation_warnings": _safe_preservation_warnings(request_state.get("preservation_warnings", [])),
            "log_path": job_log_path or None,
        },
        api_key,
    )
    _emit(
        "ZTF_WARNING ",
        {
            "message": warning_message,
            "degraded": True,
            "failed_paragraphs": failed_paragraphs,
            "translated_paragraphs": translated_paragraphs,
            "failures": failures[:20],
            "links_unresolved": link_stats.get("unresolved", 0),
            "links_unsupported": link_stats.get("unsupported", 0),
            "link_warning": _safe_link_warning(link_stats),
            "document_errors": [
                item["reason"] for item in failures if item.get("page") is None
            ],
            "tables": [],
            "requests": request_budget.requests,
            "planned": request_budget.planned,
            "log_path": job_log_path or None,
        },
        api_key,
    )
    _emit(
        "ZTF_RESULT ",
        _result_payload(
            state,
            request_state,
            request_budget,
            job_log_path,
            link_stats,
            dual_link_stats,
        ),
        api_key,
    )


@contextlib.contextmanager
def _timing_lifecycle(state, request_state, api_key):
    timing = _load_helper("ztf_timing")
    session = timing.install(lambda event: _write_job_log(request_state, event, api_key))
    try:
        yield session
    finally:
        _load_helper('ztf_split_precompute').cleanup()
        if session is not None:
            try:
                mono = str(state.get('result') or '')
                session.finish({'mono': mono, 'split': str(state.get('dual_result') or ''),
                                'variants': mono + '.variants.pdf' if mono else ''})
            finally:
                timing.uninstall()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

    # Remove the key before BabelDOC starts multiprocessing children so they do not inherit it.
    api_key = os.environ.pop("ZTF_OPENAI_API_KEY", "")
    if not api_key:
        print("Missing ZTF_OPENAI_API_KEY environment variable.", file=sys.stderr, flush=True)
        return 2

    version_error = babeldoc_version_error()
    if version_error:
        _emit(
            "ZTF_ERROR ",
            {"message": version_error, "kind": "babeldoc_version"},
            api_key,
        )
        return 1

    # The key is added to Python's in-memory argv only. The OS-level command line contains runner.py,
    # never this value; the plugin also asserts the key is absent from Subprocess.call arguments.
    sys.argv[1:1] = ["--openai-api-key", api_key]
    sys.argv = ensure_runner_options(sys.argv)

    try:
        # 历史偏好和旧版插件传入的环境变量均不能改变固定策略。
        max_output_tokens = MAX_OUTPUT_TOKENS
        max_requests = None
        repair_failed = True
        translate_references = _read_boolean_setting(
            "ZTF_TRANSLATE_REFERENCES", False
        )
    except ValueError as error:
        print(_redact(error, api_key), file=sys.stderr, flush=True)
        return 2

    job_log_path = os.environ.get("ZTF_JOB_LOG_PATH", "").strip()
    if job_log_path:
        try:
            log_directory = os.path.dirname(job_log_path)
            if log_directory:
                os.makedirs(log_directory, exist_ok=True)
                log_files = sorted(
                    (
                        os.path.join(log_directory, name)
                        for name in os.listdir(log_directory)
                        if name.lower().endswith(".jsonl")
                        and os.path.join(log_directory, name) != job_log_path
                    ),
                    key=lambda path: os.path.getmtime(path),
                )
                for old_path in log_files[:-19]:
                    try:
                        os.remove(old_path)
                    except OSError:
                        pass
        except OSError:
            # Logging is best-effort and never blocks a document translation.
            job_log_path = ""

    state: dict[str, Any] = {
        "error": "",
        "error_kind": "babeldoc_error",
        "result": "",
        "overall": 0,
        "stage": "正在准备 BabelDOC",
        "current": 0,
        "total": 0,
    }

    def emit_request_progress(requests: int, planned: int) -> None:
        _emit(
            "ZTF_PROGRESS ",
            {
                "overall": state["overall"],
                "stage": state["stage"],
                "current": state["current"],
                "total": state["total"],
                "requests": requests,
                "planned": planned,
            },
            api_key,
        )

    request_budget = RequestBudget(max_requests, emit_request_progress)

    def notify_translation_progress(stage: str, overall: int,
                                    current: int = 0, total: int = 0) -> None:
        """Push a local stage update; no network request is made for progress."""
        state["stage"] = stage
        state["overall"] = max(int(state.get("overall") or 0), int(overall))
        state["current"] = current
        state["total"] = total
        _emit(
            "ZTF_PROGRESS ",
            {
                "overall": state["overall"],
                "stage": state["stage"],
                "current": state["current"],
                "total": state["total"],
                "requests": request_budget.requests,
                "planned": request_budget.planned,
            },
            api_key,
        )

    def notify_request_start() -> None:
        notify_translation_progress("模型正在翻译", 25)

    def notify_request_finish() -> None:
        notify_translation_progress("模型正在翻译", 30)

    token_param = os.environ.pop("ZTF_TOKEN_PARAM", "").strip()
    request_state: dict[str, Any] = {
        "request_budget": request_budget,
        # The provider's token-limit parameter, learned by the plugin's
        # connection test; requests still adapt if the provider rejects it.
        "token_param": token_param if token_param in TOKEN_LIMIT_PARAMETERS else "max_tokens",
        "fatal_error": "",
        "fatal_kind": "",
        "job_log_path": job_log_path,
        "repair_request_count": 0,
        "repair_records": {},
        "translated_paragraph_ids": set(),
        "fragment_paragraph_ids": set(),
        "notify_request_start": notify_request_start,
        "notify_request_finish": notify_request_finish,
        "notify_progress": notify_translation_progress,
    }
    with _timing_lifecycle(state, request_state, api_key) as timing_session, _figure_background_lifecycle(request_state):
        _write_job_log(
            request_state,
            {
                "event": "job_started",
                "repair_failed": repair_failed,
                "translate_references": translate_references,
                "max_requests": max_requests,
                "max_output_tokens": max_output_tokens,
            },
            api_key,
        )

        def create_progress_handler(config: Any, show_log: bool = False):
            del config, show_log

            def handle_event(event: dict[str, Any]) -> None:
                event_type = event.get("type")
                if event_type in ("progress_start", "progress_update", "progress_end"):
                    state["overall"] = event.get("overall_progress", 0)
                    state["stage"] = event.get("stage", "正在翻译")
                    state["current"] = event.get("stage_current", 0)
                    state["total"] = event.get("stage_total", 0)
                    _emit(
                        "ZTF_PROGRESS ",
                        {
                            "overall": state["overall"],
                            "stage": state["stage"],
                            "current": state["current"],
                            "total": state["total"],
                            "requests": request_budget.requests,
                            "planned": request_budget.planned,
                        },
                        api_key,
                    )
                elif event_type == "error":
                    state["error"] = _redact(
                        sanitize_provider_error(
                            event.get("error", "BabelDOC reported an error.")
                        ),
                        api_key,
                    )
                elif event_type == "finish":
                    result = event.get("translate_result") or {}

                    def output_path(*names: str) -> str:
                        if isinstance(result, dict):
                            value = next(
                                (result.get(name) for name in names if result.get(name)), ""
                            )
                        else:
                            value = next(
                                (getattr(result, name, "") for name in names
                                 if getattr(result, name, "")),
                                "",
                            )
                        return str(value) if value else ""

                    mono_path = output_path(
                        "no_watermark_mono_pdf_path", "mono_pdf_path"
                    )
                    if mono_path:
                        state["result"] = mono_path
                    dual_path = output_path(
                        "no_watermark_dual_pdf_path", "dual_pdf_path"
                    )
                    if dual_path:
                        state["dual_result"] = dual_path

            return contextlib.nullcontext(), handle_event

        try:
            import babeldoc.main as babeldoc_main
            from babeldoc.format.pdf.document_il.midend.il_translator import ILTranslator

            babeldoc_main.create_progress_handler = create_progress_handler
            policy = TranslationPolicy()
            # BabelDOC pre-translates every paragraph before submitting any batch;
            # those preparation calls must not count as translation attempts.
            policy.track_pretranslate_attempts = False
            policy.instrument(ILTranslator)
            _install_min_request_patches(
                policy,
                request_budget,
                request_state,
                max_output_tokens,
                repair_failed,
                translate_references,
                api_key,
            )
            _configure_logging(api_key, policy, request_state)
            _install_synchronous_log_capture(babeldoc_main, policy)

            try:
                multiprocessing.set_start_method("spawn")
            except RuntimeError:
                # Importers or test harnesses may have selected spawn already.
                if multiprocessing.get_start_method() != "spawn":
                    raise

            if timing_session is not None:
                timing_session.refresh()
            babeldoc_main.cli()
            exit_code = 0
        except SystemExit as error:
            if error.code is None:
                exit_code = 0
            elif isinstance(error.code, int):
                exit_code = error.code
            else:
                print(_redact(error.code, api_key), file=sys.stderr, flush=True)
                exit_code = 1
        except BaseException:
            # Format before writing, then redact the entire traceback so secrets in
            # exception messages, chained causes, or source excerpts cannot escape.
            formatted_traceback = traceback.format_exc()
            print(_redact(formatted_traceback, api_key), file=sys.stderr, flush=True)
            exit_code = 1

        # 缺少源段快照时没有安全产物；必须在扫描历史文件及后处理前失败。
        if request_state.get("fatal_kind") == "layout_pending":
            failures = [
                {"page": item.get("page"), "paragraph": item.get("paragraph"),
                 "reason": _bounded_log_reason(item.get("reason", ""), api_key)}
                for item in request_state.get("quality_failures", {}).values()
            ]
            details = {
                "kind": "layout_pending", "requests": request_budget.requests,
                "planned": request_budget.planned, "failures": failures,
            }
            _write_job_log(request_state, {"event": "job_finished", "outcome": "failed", **details}, api_key)
            _emit("ZTF_ERROR ", {
                **details, "message": request_state["fatal_error"],
                "failed_paragraphs": len(failures), "log_path": job_log_path or None,
            }, api_key)
            return 1

        output_directory = ""
        arguments = sys.argv[1:]
        if "--output" in arguments:
            output_index = arguments.index("--output")
            if output_index + 1 < len(arguments):
                output_directory = arguments[output_index + 1]
        requested_mode = _requested_output_mode(arguments)
        discovered_output = _discover_output_files(output_directory)
        if not state.get("result") and discovered_output["mono"]:
            state["result"] = discovered_output["mono"]
        if not state.get("dual_result") and discovered_output["dual"]:
            state["dual_result"] = discovered_output["dual"]

        # mono 已写完，先按真实源页号注入底图，再恢复图内文字和链接。
        _postprocess_mono(state, request_state, api_key)

        policy_instance = locals().get("policy")
        decision = policy_instance.decision() if policy_instance else None
        translation_count_summary = (
            policy_instance.count_summary() if policy_instance else ""
        )

        def with_translation_counts(message: str) -> str:
            if translation_count_summary and translation_count_summary not in message:
                return message + "；" + translation_count_summary
            return message

        # 降级输出：BabelDOC 已经产出 PDF 且至少有一段真正翻译成功时，任何
        # 段落级/结构性失败都不再丢弃 PDF；原段落保留原文并给完成警告。
        # 只有“没有产物”或“0 段成功”才继续走下面的硬失败分支。
        kept_verbatim = request_state.get("kept_verbatim_paragraph_ids") or set()
        translated_paragraphs = len(
            set(request_state.get("translated_paragraph_ids") or ()) - set(kept_verbatim)
        )
        if _can_degrade_output(state, translated_paragraphs):
            degraded_failures = _degraded_output_failures(
                request_state, decision, state, exit_code, api_key, requested_mode
            )
            if degraded_failures:
                _finish_degraded_output(
                    request_state,
                    state,
                    request_budget,
                    degraded_failures,
                    translated_paragraphs,
                    translation_count_summary,
                    job_log_path,
                    api_key,
                )
                return 0

        if request_state.get("fatal_error"):
            # 补译批次因鉴权/重试耗尽而失败时，policy 已记录每个受影响段落的
            # 页码和原因；附加这些位置，避免最终错误只剩服务商异常。
            fatal_decision = decision
            fatal_failures = fatal_decision.get("failures", []) if fatal_decision else []
            # reasons 可能带服务商/文档回显；日志与协议只保留有界摘要。
            fatal_failures = [
                {
                    **item,
                    "reason": _bounded_log_reason(item.get("reason", ""), api_key),
                }
                for item in fatal_failures
            ]
            fatal_message = request_state["fatal_error"]
            if fatal_failures:
                # decision.message 已含计数摘要，统一在最后补一次，避免重复。
                fatal_message = fatal_message + "；" + fatal_decision["message"]
            fatal_message = with_translation_counts(fatal_message)
            _write_job_log(
                request_state,
                {
                    "event": "job_finished",
                    "outcome": "failed",
                    "requests": request_budget.requests,
                    "fragment_item_count": len(request_state.get("fragment_paragraph_ids", set())),
                    "repair_request_count": request_state.get("repair_request_count", 0),
                    # The fatal message may carry a provider body (it is shown,
                    # redacted, in the alert); the log only gets the fixed summary.
                    "error": request_state.get("fatal_error_log")
                    or log_safe_error(request_state["fatal_error"], api_key),
                    "failures": fatal_failures,
                },
                api_key,
            )
            _emit(
                "ZTF_ERROR ",
                {
                    "message": fatal_message,
                    "kind": request_state.get("fatal_kind") or "api_error",
                    "failed_paragraphs": len(fatal_failures),
                    "failures": fatal_failures,
                    "requests": request_budget.requests,
                    "planned": request_budget.planned,
                    "log_path": job_log_path or None,
                },
                api_key,
            )
            return 1

        quality_failures = list((request_state.get("quality_failures") or {}).values())
        if quality_failures:
            details = "；".join(
                f"{failure['location']}：{failure['reason']}"
                for failure in quality_failures[:5]
            )
            message = (
                f"整篇翻译失败：{len(quality_failures)} 段应译内容无法安全还原"
                + (f"（{details}）" if details else "")
                + "。"
            )
            failure_details = [
                {
                    "page": failure.get("page"),
                    "paragraph": failure.get("paragraph"),
                    "reason": _bounded_log_reason(
                        str(failure.get("reason", "")), api_key
                    ),
                }
                for failure in quality_failures
            ]
            _write_job_log(
                request_state,
                {
                    "event": "job_finished",
                    "outcome": "failed",
                    "kind": "translation_failed",
                    "requests": request_budget.requests,
                    "fragment_item_count": len(request_state.get("fragment_paragraph_ids", set())),
                    "repair_request_count": request_state.get("repair_request_count", 0),
                    "failures": failure_details,
                },
                api_key,
            )
            _emit(
                "ZTF_ERROR ",
                {
                    "message": with_translation_counts(message),
                    "kind": "translation_failed",
                    "failed_paragraphs": len(quality_failures),
                    "failures": failure_details,
                    "requests": request_budget.requests,
                    "planned": request_budget.planned,
                    "log_path": job_log_path or None,
                },
                api_key,
            )
            return 1

        # BabelDOC can swallow paragraph API errors and still emit a PDF and exit 0.
        if decision and decision["kind"] == "translation_failed":
            _write_job_log(
                request_state,
                {
                    "event": "job_finished",
                    "outcome": "failed",
                    "requests": request_budget.requests,
                    "fragment_item_count": len(request_state.get("fragment_paragraph_ids", set())),
                    "repair_request_count": request_state.get("repair_request_count", 0),
                    "reason": decision["message"],
                },
                api_key,
            )
            _emit(
                "ZTF_ERROR ",
                {
                    "message": with_translation_counts(decision["message"]),
                    "kind": decision["kind"],
                    "failed_paragraphs": decision["failed_paragraphs"],
                    "failures": decision.get("failures", []),
                    "requests": request_budget.requests,
                    "planned": request_budget.planned,
                    "log_path": job_log_path or None,
                },
                api_key,
            )
            return 1

        if state["error"]:
            _write_job_log(
                request_state,
                {
                    "event": "job_finished",
                    "outcome": "failed",
                    "requests": request_budget.requests,
                    "fragment_item_count": len(request_state.get("fragment_paragraph_ids", set())),
                    "repair_request_count": request_state.get("repair_request_count", 0),
                    "reason": state["error"],
                },
                api_key,
            )
            _emit(
                "ZTF_ERROR ",
                {
                    "message": with_translation_counts(state["error"]),
                    "kind": state["error_kind"],
                    "requests": request_budget.requests,
                    "planned": request_budget.planned,
                    "log_path": job_log_path or None,
                },
                api_key,
            )
            return exit_code or 1

        if exit_code != 0 or not (state.get("result") or state.get("dual_result")):
            _write_job_log(
                request_state,
                {
                    "event": "job_finished",
                    "outcome": "failed",
                    "requests": request_budget.requests,
                    "fragment_item_count": len(request_state.get("fragment_paragraph_ids", set())),
                    "repair_request_count": request_state.get("repair_request_count", 0),
                },
                api_key,
            )
            return exit_code or 1

        link_stats = _restore_links_after_layout(state, request_state, api_key)
        request_state["link_stats"] = link_stats
        dual_link_stats = _dual_after_layout(
            state, request_state, link_stats, api_key
        )
        _cleanup_link_mapping(link_stats)
        _cleanup_link_mapping(dual_link_stats)
        warning_messages = []
        warning_failed = 0
        if decision and decision["kind"] == "warning":
            warning_messages.append(str(decision["message"]))
            warning_failed += int(decision.get("failed_paragraphs") or 0)
        link_message = _link_warning_message(link_stats)
        if link_message:
            warning_messages.append(link_message)
        if warning_messages:
            _emit(
                "ZTF_WARNING ",
                {
                    "message": "；".join(warning_messages),
                    "failed_paragraphs": warning_failed,
                    "links_unresolved": link_stats.get("unresolved", 0),
                    "links_unsupported": link_stats.get("unsupported", 0),
                    "link_warning": _safe_link_warning(link_stats),
                    "tables": [],
                    "requests": request_budget.requests,
                    "planned": request_budget.planned,
                },
                api_key,
            )
        _write_job_log(
            request_state,
            {
                "event": "job_finished",
                "outcome": "warning" if warning_messages else "success",
                "requests": request_budget.requests,
                "planned_requests": request_budget.planned,
                "fragment_item_count": len(request_state.get("fragment_paragraph_ids", set())),
                "repair_request_count": request_state.get("repair_request_count", 0),
                "preserved_layout_paragraphs": len(request_state.get("preserved_paragraph_ids", set())),
                "body_font_scale_summary": request_state.get("body_font_scale_summary", {}),
                "table_warnings": [],
                "link_warning": _safe_link_warning(link_stats),
                "preservation_warnings": _safe_preservation_warnings(request_state.get("preservation_warnings", [])),
                "token_param": request_state.get("token_param"),
                "parameter_adaptations": request_state.get("parameter_adaptations", []),
                "links": {
                    key: link_stats.get(key)
                    for key in ("source", "restored", "unresolved", "unsupported",
                                "mapping_path", "error", "split_layout", "paragraphs")
                } if link_stats else None,
            },
            api_key,
        )
        _emit(
            "ZTF_RESULT ",
            _result_payload(
                state,
                request_state,
                request_budget,
                job_log_path,
                link_stats,
                dual_link_stats,
            ),
            api_key,
        )
        return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
