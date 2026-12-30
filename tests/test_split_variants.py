"""T4：按源段落归属生成独立 IL 页，保留字形位置与原单语页。"""

import copy
import json
import os
import subprocess
import sys
import threading
import tempfile
import time
import unittest
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon/content/python"))

from ztf_split_types import MARGIN, SPANNING, PageColumns
from ztf_split_variants import collect_source_chars, create_variants
import ztf_split_variants as split_variants


class VariantFontUsage(unittest.TestCase):
    def test_regular_western_font_is_subset_only_for_a_generated_resource(self):
        import pymupdf as pdf
        font = Path.home()/".cache/babeldoc/fonts/NotoSerif-Regular.ttf"
        if not font.is_file():
            self.skipTest("Requires the installed BabelDOC Noto font")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"generated.pdf"
            with pdf.open() as doc:
                page = doc.new_page(width=310, height=144)
                page.insert_text((23, 70),"Wavelength 73.2% and ASCII.",fontname=font.name,fontfile=str(font))
                doc.save(path, deflate=True)
            starting = path.read_bytes()
            self.assertEqual(split_variants._subset_variant_fonts(path, {"Other.ttf"}), 0)
            self.assertEqual(path.read_bytes(),starting)
            with pdf.open(path) as before:
                marks = before[0].get_text("words")
                hashes = [before[0].get_pixmap(matrix=pdf.Matrix(i,i)).digest for i in (1,2)]
            self.assertEqual(split_variants._subset_variant_fonts(path, {font.name}), 1)
            self.assertLess(path.stat().st_size, len(starting)*.5)
            with pdf.open(path) as after:
                self.assertEqual(marks, after[0].get_text("words"))
                self.assertEqual(hashes, [after[0].get_pixmap(matrix=pdf.Matrix(i,i)).digest for i in (1,2)])
                self.assertTrue(after[0].search_for("Wavelength"))
            self.assertEqual(split_variants._subset_variant_fonts(path, {font.name}), 0)


def box(x, y, x2, y2):
    return NS(x=x, y=y, x2=x2, y2=y2)


def paragraph(text, bounds):
    return NS(unicode=text, box=box(*bounds), pdf_paragraph_composition=[
        NS(pdf_character=NS(char_unicode=text, box=box(*bounds), xobj_id=0),
           pdf_formula=None)], xobj_id=0)


def page():
    return NS(page_number=0, mediabox=NS(box=box(0, 0, 600, 800)),
              cropbox=NS(box=box(0, 0, 600, 800)),
              pdf_paragraph=[paragraph("左栏译文", (40, 600, 280, 700)),
                             paragraph("右栏译文", (320, 600, 560, 700)),
                             paragraph("跨栏标题", (40, 730, 560, 760))],
              pdf_character=[], pdf_curve=[], pdf_form=[], pdf_rectangle=[],
              pdf_figure=[], pdf_xobject=[], page_layout=[])


def columns():
    return PageColumns(0, 2, "jump", ((300, 300),), (),
                       ((0, 0), (1, 1), (2, SPANNING)))


def _reference_region(bounds, figure_boxes, gutters):
    """测试专用的旧归属规则，不调用生产模块的 object_region。"""
    containing = [candidate for candidate in figure_boxes
                  if candidate[0] <= bounds[0] and candidate[1] <= bounds[1]
                  and bounds[2] <= candidate[2] and bounds[3] <= candidate[3]]
    if containing:
        bounds = min(containing,
                     key=lambda candidate: (candidate[2] - candidate[0])
                     * (candidate[3] - candidate[1]))
    if any(bounds[0] < right and bounds[2] > left for left, right in gutters):
        return SPANNING
    return sum(bounds[0] >= right for _, right in gutters)


def _reference_box(item):
    return (item.box.x, item.box.y, item.box.x2, item.box.y2)


def _object_ids(items):
    return tuple(getattr(item, "marker", getattr(item, "xobj_id", None))
                 for item in items)


def _snapshot(value, seen=None):
    """将测试 IL 转成无身份信息的字段快照，便于比较写出前后状态。"""
    seen = {} if seen is None else seen
    identity = id(value)
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    if identity in seen:
        return ("<cycle>", seen[identity])
    marker = len(seen)
    seen[identity] = marker
    if isinstance(value, dict):
        return ("dict", tuple(sorted((repr(key), _snapshot(item, seen))
                                      for key, item in value.items())))
    if isinstance(value, (list, tuple)):
        return (type(value).__name__, tuple(_snapshot(item, seen) for item in value))
    if hasattr(value, "__dict__"):
        return (type(value).__name__, tuple(sorted(
            (key, _snapshot(item, seen)) for key, item in vars(value).items())))
    return repr(value)


class VariantTests(unittest.TestCase):
    def test_wide_single_column_appendix_inside_two_column_paper(self):
        def run(bounds):
            return NS(layout_label="plain text",box=box(*bounds),unicode="A paragraph or list item")
        def convert(bounds):
            return bounds.x,bounds.y,bounds.x2,bounds.y2
        current=NS(pdf_paragraph=[run((79,140+35*i,526,170+35*i))for i in range(6)])
        current.pdf_paragraph.append(run((79,435,274,458)))
        self.assertTrue(split_variants._single_page_flow(current,600,convert))
        current.pdf_paragraph.append(run((315,435,534,458)))
        self.assertFalse(split_variants._single_page_flow(current,600,convert))
        current.pdf_paragraph = current.pdf_paragraph[:1]
        self.assertFalse(split_variants._single_page_flow(current,600,convert))

    def test_foba_page17_watermark_is_margin_and_absent_from_chinese_variants(self):
        import gzip
        from ztf_split_lines import build_lines
        from ztf_split_margins import classify_margins
        from ztf_split_columns import detect_columns
        from ztf_split_types import DocumentColumns

        fixture = Path(__file__).parent / 'fixtures/foba-watermark.json.gz'
        records = json.loads(gzip.decompress(fixture.read_bytes()))['pages']
        saved = {}

        class Finder:
            def process_page(self, original):
                # Replay measured paragraph membership after BabelDOC spacing:
                # the real spaces with paragraph=-1 disappeared from the IL.
                glyphs = original.pdf_character
                original.pdf_character = []
                for c in glyphs:
                    if c.expected_paragraph >= 0:
                        original.pdf_paragraph[c.expected_paragraph].pdf_paragraph_composition.append(
                            NS(pdf_character=c, pdf_formula=None))

        split_variants._install_paragraph_capture(Finder, saved)
        pages, lines = [], []
        for record in records:
            original = page()
            original.page_number = record['page']
            original.pdf_paragraph = [NS(pdf_paragraph_composition=[]) for _ in range(
                1 + max(c[8] for c in record['chars']))]
            original.pdf_character = [NS(render_order=c[1], sub_render_order=c[2],
                box=box(*c[3:7]), char_unicode=c[7], xobj_id=c[9], expected_paragraph=c[8])
                for c in record['chars']]
            Finder().process_page(original)
            convert = lambda b:(b.x,b.y,b.x2,b.y2)
            chars = collect_source_chars(original, convert, saved.pop(id(original))[1])
            lines.append(build_lines(record['page'], chars))
            pages.append(original)
        margins = classify_margins(lines, [792,792])
        self.assertEqual(len(lines[1]), 1)
        self.assertIn('UTC from IEEE', lines[1][0].text)
        self.assertIn(lines[1][0].index, margins[1])
        assigned = detect_columns(16,612,792,lines[1],margins[1],DocumentColumns(2,'jump'))
        self.assertEqual(assigned.line_column, (MARGIN,))
        self.assertTrue(all(not v.paragraphs for v in create_variants(pages[1],assigned)))
        self.assertFalse(any(c.char_unicode.isspace() and c.expected_paragraph == -1
            for p in pages[1].pdf_paragraph for c in split_variants._paragraph_chars(p)))

        # BabelDOC may share a protected paragraph between a unique copyright
        # line and the repeated watermark. Keep its non-margin source line.
        original = page()
        footer = NS(render_order=8,sub_render_order=0,xobj_id=0,
                    box=box(10,20,100,30),char_unicode='watermark')
        copyright = NS(render_order=7,sub_render_order=0,xobj_id=0,
                       box=box(10,40,100,50),char_unicode='copyright')
        original.pdf_paragraph[2].pdf_paragraph_composition = [
            NS(pdf_character=None,pdf_formula=None,pdf_line=NS(pdf_character=[copyright,footer]))]
        variants = create_variants(original,columns(),{(8,0,0):MARGIN})
        self.assertEqual([c.char_unicode for c in split_variants._paragraph_chars(
            variants[-1].page.pdf_paragraph[0])],['copyright'])
        self.assertEqual(list(split_variants._paragraph_chars(original.pdf_paragraph[2])),[copyright,footer])

    def test_column_count_is_read_from_structural_attributes(self):
        import pymupdf
        for count in (1, 2):
            with self.subTest(count=count), pymupdf.open() as pdf:
                pdf.new_page()
                child = pdf.get_new_xref()
                pdf.update_object(child, f"<< /Type /StructElem /S /Document "
                                        f"/A << /O /Layout /ColumnCount {count} >> >>")
                pdf.xref_set_key(pdf.pdf_catalog(), "StructTreeRoot", f"<< /K [{child} 0 R] >>")
                self.assertEqual(split_variants._column_count_tag(pdf), count)
        with pymupdf.open() as pdf:
            pdf.new_page()
            self.assertIsNone(split_variants._column_count_tag(pdf))

    def test_lazy_graphics_history_is_flattened_without_touching_source_caches(self):
        from babeldoc.format.pdf.document_il.frontend.il_creater_active_support import (
            LazyPassthroughInstruction, PassthroughSnapshot,
            replace_first_passthrough_operator,
        )
        snapshot = PassthroughSnapshot()
        for i in range(600):
            snapshot = replace_first_passthrough_operator(snapshot, "w", ("w", i + 1))
        lazy = LazyPassthroughInstruction(snapshot, suffix_parts=("0 0 1 rg",))
        original = page()
        original.pdf_curve = [NS(box=box(40, 300, 280, 300), xobj_id=0,
                                 graphic_state=NS(passthrough_per_char_instruction=lazy))]
        limit = sys.getrecursionlimit()
        with self.assertRaises(RecursionError):
            copy.deepcopy(original)
        variants = create_variants(original, columns())
        copied = variants[0].page.pdf_curve[0].graphic_state.passthrough_per_char_instruction
        self.assertIs(type(copied), str)
        self.assertEqual(copied, "600 w 0 0 1 rg")
        self.assertIs(original.pdf_curve[0].graphic_state.passthrough_per_char_instruction, lazy)
        self.assertIsNone(lazy._value)
        self.assertEqual(snapshot._render_cache, {})
        self.assertEqual(sys.getrecursionlimit(), limit)

    def test_all_margin_paragraph_is_absent_from_every_variant(self):
        original = page()
        assigned = PageColumns(0, 2, "tag", ((300, 300),), (), ((1, 1), (2, SPANNING)))
        variants = create_variants(original, assigned)
        self.assertFalse(any(0 in variant.paragraphs for variant in variants))

    def test_copy_boundary_preserves_clipping_suffix_shared_lazy_and_mutable_isolation(self):
        from babeldoc.format.pdf.document_il.frontend.il_creater_active_support import (
            LazyPassthroughInstruction, PassthroughSnapshot,
        )
        snapshot = PassthroughSnapshot()
        snapshot._render_cache[True] = "0 0 50 50 re W n"
        lazy = LazyPassthroughInstruction(snapshot, include_clipping=True, suffix_parts=("1 g",))
        original = NS(first=lazy, second=lazy, mutable=[1])
        cloned = split_variants._copy_il(original)
        self.assertEqual(cloned.first, "0 0 50 50 re W n 1 g")
        self.assertIs(cloned.first, cloned.second)
        cloned.mutable.append(2)
        self.assertEqual(original.mutable, [1])
        self.assertIsNone(lazy._value)
        self.assertEqual(snapshot._render_cache, {True: "0 0 50 50 re W n"})

    def test_each_variant_contains_only_its_paragraphs_without_moving_text(self):
        original = page()
        before = copy.deepcopy(original)
        variants = create_variants(original, columns())
        self.assertEqual([v.column for v in variants], [0, 1, SPANNING])
        self.assertEqual([[p.unicode for p in v.page.pdf_paragraph] for v in variants],
                         [["左栏译文"], ["右栏译文"], ["跨栏标题"]])
        self.assertEqual([v.paragraphs for v in variants], [(0,), (1,), (2,)])
        for variant, index in zip(variants, (0, 1, 2)):
            self.assertEqual(variant.page.pdf_paragraph[0], before.pdf_paragraph[index])
            self.assertEqual(variant.page.cropbox, original.cropbox)
        variants[0].page.pdf_paragraph[0].box.y2 = 0
        self.assertEqual(original, before)

    def test_nontext_and_free_characters_follow_regions_and_margin_ownership(self):
        original = page()
        original.page_layout = [NS(class_name="figure", box=box(40, 100, 560, 200))]
        original.pdf_curve = [NS(box=box(40, 300, 280, 300), xobj_id=0),
                              NS(box=box(320, 300, 560, 300), xobj_id=0),
                              NS(box=box(40, 100, 80, 120), xobj_id=0)]
        original.pdf_form = [NS(box=box(320, 400, 560, 500), xobj_id=0,
                                pdf_form_subtype=NS(pdf_xobj_form=None))]
        original.pdf_character = [NS(box=box(40, 740, 50, 750), xobj_id=0,
                                     render_order=99, sub_render_order=0),
                                  NS(box=box(40, 150, 50, 160), xobj_id=0,
                                     render_order=100, sub_render_order=0)]
        variants = create_variants(original, columns(), {(99, 0, 0): MARGIN})
        self.assertEqual([len(v.page.pdf_curve) for v in variants], [1, 1, 1])
        self.assertEqual([len(v.page.pdf_form) for v in variants], [0, 1, 0])
        self.assertEqual([len(v.page.pdf_character) for v in variants], [0, 0, 1])

    def test_variants_match_legacy_objects_and_copy_only_selected_curves(self):
        original = page()
        original.page_layout = [
            NS(class_name="figure", box=box(40, 0, 280, 800), marker="layout-left"),
            NS(class_name="figure", box=box(320, 0, 560, 800), marker="layout-right"),
        ]
        original.pdf_paragraph = [
            paragraph("left", (40, 600, 280, 700)),
            paragraph("right", (320, 600, 560, 700)),
            paragraph("spanning", (40, 730, 560, 760)),
        ]
        original.pdf_character = [
            NS(box=box(50, 500, 60, 510), xobj_id=11, render_order=1,
               sub_render_order=0, marker="char-left"),
            NS(box=box(350, 500, 360, 510), xobj_id=12, render_order=2,
               sub_render_order=0, marker="char-right"),
            NS(box=box(290, 500, 310, 510), xobj_id=13, render_order=3,
               sub_render_order=0, marker="char-spanning"),
        ]
        left_curves = [NS(box=box(40, 300, 280, 301), xobj_id=21, marker=i)
                       for i in range(1000)]
        original.pdf_curve = [
            *left_curves,
            NS(box=box(320, 300, 560, 301), xobj_id=22, marker="curve-right"),
            NS(box=box(290, 300, 310, 301), xobj_id=23, marker="curve-spanning"),
        ]
        original.pdf_rectangle = [
            NS(box=box(50, 250, 80, 260), xobj_id=31, marker="rect-left"),
            NS(box=box(350, 250, 380, 260), xobj_id=32, marker="rect-right"),
        ]
        original.pdf_figure = [
            NS(box=box(60, 150, 120, 200), xobj_id=41, marker="figure-left"),
            NS(box=box(380, 150, 440, 200), xobj_id=42, marker="figure-right"),
        ]
        original.pdf_form = [
            NS(box=box(80, 100, 120, 130), xobj_id=51, marker="form-left",
               pdf_form_subtype=NS(pdf_xobj_form=None)),
            NS(box=box(400, 100, 440, 130), xobj_id=52, marker="form-right",
               pdf_form_subtype=NS(pdf_xobj_form=None)),
        ]
        original.pdf_xobject = [
            NS(xobj_id=xobj_id, xref_id=xobj_id + 100, box=box(*bounds), marker=marker)
            for xobj_id, bounds, marker in (
                (11, (50, 500, 60, 510), "xobj-char-left"),
                (12, (350, 500, 360, 510), "xobj-char-right"),
                (13, (290, 500, 310, 510), "xobj-char-spanning"),
                (21, (40, 300, 280, 301), "xobj-curve-left"),
                (22, (320, 300, 560, 301), "xobj-curve-right"),
                (23, (290, 300, 310, 301), "xobj-curve-spanning"),
                (31, (50, 250, 80, 260), "xobj-rect-left"),
                (32, (350, 250, 380, 260), "xobj-rect-right"),
                (41, (60, 150, 120, 200), "xobj-figure-left"),
                (42, (380, 150, 440, 200), "xobj-figure-right"),
                (51, (80, 100, 120, 130), "xobj-form-left"),
                (52, (400, 100, 440, 130), "xobj-form-right"),
            )
        ]

        figure_boxes = [_reference_box(item) for item in original.page_layout]

        def legacy_variant(column):
            # 旧实现先整页复制，再对各集合按归属过滤；这里保留该逻辑作为独立期望。
            cloned = copy.deepcopy(original)
            assignments = dict(columns().paragraph_column)
            paragraphs = tuple(i for i in range(len(cloned.pdf_paragraph))
                               if assignments.get(i) == column)
            selected = {}
            for name in ("pdf_character", "pdf_curve", "pdf_rectangle", "pdf_figure",
                         "page_layout", "pdf_form"):
                selected[name] = [item for item in getattr(cloned, name)
                                  if _reference_region(_reference_box(item), figure_boxes,
                                                       columns().gutters) == column]
            active = {item.xobj_id for name in ("pdf_character", "pdf_curve", "pdf_rectangle",
                                                "pdf_form") for item in selected[name]}
            for index in paragraphs:
                active.update(char.xobj_id for char in split_variants._paragraph_chars(
                    cloned.pdf_paragraph[index]))
            selected["pdf_xobject"] = [item for item in cloned.pdf_xobject
                                        if item.xobj_id in active]
            return {
                "paragraphs": paragraphs,
                **{name: _object_ids(items) for name, items in selected.items()},
            }

        curve_ids = {id(curve) for curve in original.pdf_curve}
        copy_calls = []
        real_copy = split_variants._copy_il

        def counting_copy(value):
            pending, seen, count = [value], set(), 0
            while pending:
                item = pending.pop()
                if id(item) in seen:
                    continue
                seen.add(id(item))
                if id(item) in curve_ids:
                    count += 1
                if isinstance(item, dict):
                    pending.extend(item.values())
                elif isinstance(item, (list, tuple)):
                    pending.extend(item)
                elif hasattr(item, "__dict__"):
                    pending.extend(vars(item).values())
            copy_calls.append(count)
            return real_copy(value)

        with patch.object(split_variants, "_copy_il", counting_copy):
            variants = create_variants(original, columns())

        self.assertEqual([copy_calls[i] for i in (0, 2, 4)], [1000, 1, 1])
        self.assertEqual(len(copy_calls), 6)  # 每个变体分别复制对象根和页面壳
        for variant in variants:
            actual = {
                "paragraphs": variant.paragraphs,
                **{name: _object_ids(getattr(variant.page, name))
                   for name in ("pdf_character", "pdf_curve", "pdf_rectangle",
                                "pdf_figure", "page_layout", "pdf_form", "pdf_xobject")},
            }
            self.assertEqual(actual, legacy_variant(variant.column))
        self.assertIsNot(variants[0].page.pdf_curve[0], original.pdf_curve[0])

    def test_large_figure_curve_selection_matches_legacy_and_copies_objects(self):
        original = page()
        original.page_layout = [
            NS(class_name="figure", box=box(40, 0, 280, 800), marker="layout-left"),
        ]
        left_curves = [NS(box=box(40, 300, 280, 301), xobj_id=21, marker=i)
                       for i in range(10001)]
        right_curve = NS(box=box(320, 300, 560, 301), xobj_id=22,
                         marker="curve-right")
        original.pdf_curve = [*left_curves, right_curve]

        # This is the independently written legacy expectation for the page
        # geometry: every left curve belongs to column 0, the right curve to
        # column 1, and no curve crosses the gutter into SPANNING.
        expected_markers = {
            0: tuple(range(10001)),
            1: ("curve-right",),
            SPANNING: (),
        }
        variants = create_variants(original, columns())

        self.assertEqual([len(variant.page.pdf_curve) for variant in variants],
                         [10001, 1, 0])
        source_curve_ids = {id(curve) for curve in original.pdf_curve}
        for variant in variants:
            self.assertEqual(tuple(curve.marker for curve in variant.page.pdf_curve),
                             expected_markers[variant.column])
            self.assertTrue(all(id(curve) not in source_curve_ids
                                for curve in variant.page.pdf_curve))

    def test_render_variants_keeps_creator_docs_il_unchanged_after_writer_mutations(self):
        import pymupdf
        import types

        source = page()
        source.pdf_font = []
        source.base_operations = NS(value="source")
        source.pdf_form = []
        creator = NS(
            docs=NS(page=[source]),
            translation_config=NS(raise_if_cancelled=lambda: None),
            original_pdf_path="source.pdf",
            mediabox_data=None,
        )
        variant = split_variants.Variant(0, source, (0,))
        before = _snapshot(creator.docs)
        mutations = []

        class FakeOutput:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def insert_pdf(self, *_args, **_kwargs):
                mutations.append("insert")

            def save(self, *_args, **_kwargs):
                mutations.append("save")

        class FakeSource:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        def fake_open(path=None):
            return FakeOutput() if path is None else FakeSource()

        class FakeDocument:
            def __init__(self, page, total_pages):
                self.page = page
                self.total_pages = total_pages

        class FakeFontMapper:
            def add_font(self, _pdf, document):
                document.page[0].pdf_font.append(NS(name="added-font"))
                mutations.append("font")

        class FakeWriter:
            def __init__(self, _path, document, config, mediabox):
                self.docs = document
                self.translation_config = config
                self.original_pdf_path = _path
                self.mediabox_data = mediabox
                self.font_mapper = FakeFontMapper()

            def update_page_content_stream(self, *_args):
                mutations.append("content")

            def restore_media_box(self, *_args):
                mutations.append("media-box")

        def fake_isolate(render_page, _pdf):
            render_page.base_operations.value = "isolated"
            mutations.append("isolate")

        fake_il = types.ModuleType("babeldoc.format.pdf.document_il.il_version_1")
        fake_il.Document = FakeDocument
        fake_backend = types.ModuleType(
            "babeldoc.format.pdf.document_il.backend.pdf_creater")
        fake_backend.PDFCreater = FakeWriter
        creator = FakeWriter(creator.original_pdf_path, creator.docs,
                             creator.translation_config, creator.mediabox_data)
        with patch.object(pymupdf, "open", side_effect=fake_open), \
                patch.dict(sys.modules, {
                    "babeldoc.format.pdf.document_il.il_version_1": fake_il,
                    "babeldoc.format.pdf.document_il.backend.pdf_creater": fake_backend,
                }), \
                patch.object(split_variants, "_isolate_form_streams", fake_isolate):
            split_variants.render_variants(creator, (variant,), "ignored.pdf")

        self.assertEqual(before, _snapshot(creator.docs))
        self.assertEqual(mutations, ["isolate", "font", "content", "media-box", "insert", "save"])

    def test_single_column_has_no_variants(self):
        original = page()
        single = PageColumns(0, 1, "single", (), (), ((0, 0),))
        self.assertEqual(create_variants(original, single), ())

    def test_carrier_form_is_kept_in_each_variant_with_selected_descendants(self):
        original = page()
        for item in original.pdf_paragraph:
            item.xobj_id = 7
            item.pdf_paragraph_composition[0].pdf_character.xobj_id = 7
        original.pdf_xobject = [NS(xobj_id=7, xref_id=42, box=box(0, 0, 600, 800))]
        original.pdf_form = [NS(box=box(0, 0, 600, 800), xobj_id=0, render_order=1,
                                pdf_form_subtype=NS(pdf_xobj_form=NS(xref_id=42)))]
        variants = create_variants(original, columns())
        self.assertEqual([len(v.page.pdf_form) for v in variants], [1, 1, 1])
        self.assertEqual([len(v.page.pdf_paragraph) for v in variants], [1, 1, 1])

    def test_shading_without_bounds_follows_its_carrier_not_the_zero_placeholder(self):
        # 本机 BabelDOC 的 shading 用零框占位；正常图片/曲线的 box 已是页面坐标。
        original = page()
        original.pdf_xobject = [NS(xobj_id=9, xref_id=18, box=box(320, 300, 560, 470))]
        original.pdf_form = [
            NS(box=box(320, 300, 560, 470), xobj_id=0, render_order=1,
               pdf_form_subtype=NS(pdf_xobj_form=NS(xref_id=18))),
            NS(box=box(330, 320, 360, 350), xobj_id=9,
               pdf_form_subtype=NS(pdf_xobj_form=None)),
        ]
        original.pdf_curve = [NS(box=box(0, 0, 0, 0), xobj_id=9, passthrough_paint=True)]
        variants = create_variants(original, columns())
        self.assertEqual([len(v.page.pdf_form) for v in variants], [0, 2, 0])
        self.assertEqual([len(v.page.pdf_curve) for v in variants], [0, 1, 0])

    def test_removed_chart_form_still_witnesses_the_order_of_retained_calls(self):
        original=page()
        original.pdf_xobject=[NS(xobj_id=i,xref_id=25) for i in (4,6,8)]
        def call(i):
            return NS(xobj_id=0,render_order=i,pdf_form_subtype=NS(pdf_xobj_form=NS(xref_id=25)))
        original.pdf_form=[call(30),call(10)]
        plan=NS(selected_forms=(call(20),))
        with patch.object(split_variants,"remembered",return_value=plan), \
             patch.object(split_variants,"plan_objects_removed",return_value=True):
            self.assertEqual(split_variants._form_carriers(original),{0:8,1:4})
            plan.selected_forms=(call(10),)
            with self.assertRaisesRegex(ValueError,"form_carrier_order_unresolved"):
                split_variants._form_carriers(original)

    def test_repeated_form_xref_keeps_distinct_invocations_and_only_active_streams(self):
        original = page()
        original.pdf_paragraph = []
        bounds = [(40, 300, 100, 400), (330, 300, 390, 400), (430, 300, 490, 400)]
        original.pdf_xobject = [NS(xobj_id=i, xref_id=18, box=box(*b))
                                for i, b in zip((1, 3, 5), bounds)]
        original.pdf_form = [NS(box=box(*b), xobj_id=0, render_order=i,
                                pdf_form_subtype=NS(pdf_xobj_form=NS(xref_id=18)))
                             for i, b in enumerate(bounds)]
        original.pdf_curve = [NS(box=box(b[0] + 5, 310, b[2] - 5, 390), xobj_id=i)
                              for i, b in zip((1, 3, 5), bounds)]
        variants = create_variants(original, columns())
        self.assertEqual([[f.box.x for f in v.page.pdf_form] for v in variants],
                         [[40], [330, 430], []])
        self.assertEqual([[x.xobj_id for x in v.page.pdf_xobject] for v in variants],
                         [[1], [3, 5], []])

    def test_nested_and_spanning_carriers_do_not_turn_unknown_bounds_into_left_column(self):
        original = page()
        original.pdf_paragraph = []
        original.pdf_xobject = [NS(xobj_id=7, xref_id=42, box=box(0, 0, 600, 800)),
                                NS(xobj_id=9, xref_id=18, box=box(330, 300, 560, 470))]
        original.pdf_form = [
            NS(box=box(0, 0, 600, 800), xobj_id=0, render_order=1,
               pdf_form_subtype=NS(pdf_xobj_form=NS(xref_id=42))),
            NS(box=box(330, 300, 560, 470), xobj_id=7, render_order=2,
               pdf_form_subtype=NS(pdf_xobj_form=NS(xref_id=18))),
        ]
        original.pdf_curve = [NS(box=box(0, 0, 0, 0), xobj_id=i, passthrough_paint=True)
                              for i in (0, 7, 9)]
        original.pdf_curve.append(NS(box=box(40, 300, 100, 400), xobj_id=7))
        variants = create_variants(original, columns())
        self.assertEqual([[c.xobj_id for c in v.page.pdf_curve] for v in variants],
                         [[7], [9], [0, 7]])
        self.assertEqual([len(v.page.pdf_form) for v in variants], [1, 2, 1])

    def test_repeated_form_streams_render_distinct_subsets_at_original_positions(self):
        import pymupdf
        from babeldoc.format.pdf.document_il.utils.zstd_helper import zstd_decompress

        cases = [(in_formula, indirect, scale, dx, dy)
                 for in_formula in (False, True) for indirect in (False, True)
                 for scale, dx, dy in ((1, 0, 0), (1, 10, 7), (1.5, 10, 7))]
        for in_formula, indirect, scale, dx, dy in cases:
            with self.subTest(in_formula=in_formula, indirect_resources=indirect,
                              relocation=(scale, dx, dy)), pymupdf.open() as pdf:
                pdf_page = pdf.new_page(width=600, height=800)

                def object_xref(value, stream=None):
                    xref = pdf.get_new_xref()
                    pdf.update_object(xref, value)
                    if stream is not None:
                        pdf.update_stream(xref, stream)
                    return xref

                source_stream = b"0 0 5 5 re f 10 10 5 5 re f"
                source = object_xref("<< /Type /XObject /Subtype /Form /BBox [0 0 20 20] "
                                     "/Matrix [0 1 -1 0 0 0] /Resources <<>> "
                                     "/PTEX.FileName (example file.pdf) >>", source_stream)
                resources = f"<< /XObject << /Fm {source} 0 R >> >>"
                if indirect:
                    names = object_xref(f"<< /Fm {source} 0 R >>")
                    resources = f"{object_xref(f'<< /XObject {names} 0 R >>')} 0 R"
                pdf.xref_set_key(pdf_page.xref, "Resources", resources)
                original = page()
                original.pdf_paragraph = []
                bounds = [(80, 300, 100, 320), (380, 300, 400, 320)]
                original.pdf_xobject = [NS(xobj_id=i, xref_id=source, box=box(*b),
                                           base_operations=NS(value="stale shared inverse"))
                                        for i, b in zip((1, 3), bounds)]
                original.pdf_form = [NS(box=box(*b), xobj_id=0, ctm=[1, 0, 0, 1, x, 300], render_order=i,
                                        pdf_form_subtype=NS(pdf_xobj_form=NS(xref_id=source, do_args="Fm")))
                                     for i, (x, b) in enumerate(zip((100, 400), bounds))]
                forms = original.pdf_form
                relocation = pymupdf.Matrix(scale, 0, 0, scale, dx, dy)
                for form in forms:
                    # BabelDOC 公式搬移改变 box，保留原 ctm/render_order，并另写 relocation。
                    form.box = box(*(pymupdf.Rect(form.box.x, form.box.y, form.box.x2, form.box.y2)
                                     * relocation))
                    form.relocation_transform = list(relocation)
                original.pdf_form = list(reversed(forms))
                if in_formula:
                    original.pdf_paragraph = [NS(pdf_paragraph_composition=[
                        NS(pdf_formula=NS(pdf_form=[form]))]) for form in reversed(forms)]
                    original.pdf_form = []
                split_variants._isolate_form_streams(original, pdf)
                self.assertEqual(pdf.xref_stream(source), source_stream)
                self.assertEqual(pdf.xref_get_key(pdf_page.xref, "Resources/XObject/Fm"),
                                 ("xref", f"{source} 0 R"))
                self.assertEqual(len({x.xref_id for x in original.pdf_xobject}), 2)
                page_operations, expected = [], []
                for index, (xobj, form) in enumerate(zip(original.pdf_xobject, forms)):
                    self.assertEqual(pdf.xref_get_key(xobj.xref_id, "PTEX.FileName"),
                                     ("string", "example file.pdf"))
                    ref = form.pdf_form_subtype.pdf_xobj_form
                    self.assertEqual(pdf.xref_get_key(pdf_page.xref, "Resources/XObject/" + ref.do_args),
                                     ("xref", f"{xobj.xref_id} 0 R"))
                    full_ctm = pymupdf.Matrix(0, 1, -1, 0, 0, 0) * pymupdf.Matrix(form.ctm)
                    # 模拟写出器给两个调用保留不同子集；共享流时后者会覆盖前者。
                    local = index * 10
                    operation = (zstd_decompress(xobj.base_operations.value)
                                 + " ".join(str(v) for v in full_ctm)
                                 + f" cm {local} {local} 5 5 re f")
                    pdf.update_stream(xobj.xref_id, operation.encode())
                    page_operations.append("q " + " ".join(str(v) for v in relocation) + " cm "
                                           + " ".join(str(v) for v in form.ctm)
                                           + f" cm /{ref.do_args} Do Q")
                    expected.append(tuple(pymupdf.Rect(local, local, local + 5, local + 5)
                                          * full_ctm * relocation * pdf_page.transformation_matrix))
                content = object_xref("<<>>", " ".join(page_operations).encode())
                pdf.xref_set_key(pdf_page.xref, "Contents", f"{content} 0 R")
                actual = [tuple(d["rect"]) for d in pdf[0].get_drawings()]
                self.assertEqual(actual, expected)

    def test_carrier_identity_rejects_missing_source_order_instead_of_guessing(self):
        original = page()
        original.pdf_xobject = [NS(xobj_id=7, xref_id=42, box=box(0, 0, 600, 800))]
        original.pdf_form = [NS(box=box(0, 0, 600, 800), xobj_id=0, render_order=None,
                                pdf_form_subtype=NS(pdf_xobj_form=NS(xref_id=42)))]
        with self.assertRaisesRegex(ValueError, "form_carrier_order_unresolved"):
            create_variants(original, columns())

    def test_formula_carriers_keep_child_streams_and_reach_selected_descendants(self):
        for paragraph_index in (1, 2):
            with self.subTest(paragraph_index=paragraph_index):
                original = page()
                carrier = NS(box=box(330, 300, 560, 470), xobj_id=0, render_order=1,
                             pdf_form_subtype=NS(pdf_xobj_form=NS(xref_id=18)))
                formula = NS(pdf_form=[carrier], pdf_curve=[], pdf_character=[])
                original.pdf_paragraph[paragraph_index].pdf_paragraph_composition = [
                    NS(pdf_character=None, pdf_formula=formula)]
                original.pdf_xobject = [NS(xobj_id=9, xref_id=18, box=box(330, 300, 560, 470))]
                original.pdf_curve = [NS(box=box(340, 310, 550, 460), xobj_id=9)]
                variants = create_variants(original, columns())
                right = variants[1].page
                self.assertEqual([x.xobj_id for x in right.pdf_xobject], [9])
                self.assertEqual(len(right.pdf_form), 0 if paragraph_index == 1 else 1)
                selected = variants[1 if paragraph_index == 1 else 2].page
                self.assertEqual([x.xobj_id for x in selected.pdf_xobject], [9])
                self.assertEqual(len(selected.pdf_form), 0)

    def test_split_paragraph_is_reported_instead_of_silently_dropped_or_guessed(self):
        mixed = PageColumns(0, 2, "jump", ((300, 300),), (),
                            ((0, 0), (1, 1)), (2,))
        with self.assertRaisesRegex(ValueError, "split_paragraph_unresolved"):
            create_variants(page(), mixed)

    def test_source_chars_include_nested_formula_and_preserve_stream_order(self):
        original = page()
        glyph = NS(box=box(50, 700, 60, 710), char_unicode="a", render_order=8,
                   sub_render_order=2, xobj_id=7)
        equation = NS(box=box(330, 700, 340, 710), char_unicode="=", render_order=9,
                      sub_render_order=1, xobj_id=7)
        original.pdf_character = [glyph]
        original.pdf_paragraph[0].pdf_paragraph_composition = [
            NS(pdf_line=NS(pdf_character=[glyph]), pdf_character=None,
               pdf_formula=None, pdf_same_style_characters=None),
            NS(pdf_line=None, pdf_character=None,
               pdf_formula=NS(pdf_character=[equation]), pdf_same_style_characters=None)]
        original.pdf_paragraph[1].pdf_paragraph_composition = []
        original.pdf_paragraph[2].pdf_paragraph_composition = []
        chars = collect_source_chars(original)
        self.assertEqual(len(chars), 2)
        self.assertEqual([(c.order, c.sub_order, c.paragraph, c.xobj, c.text) for c in chars],
                         [(8, 2, 0, 7, "a"), (9, 1, 0, 7, "=")])
        self.assertEqual((chars[0].x0, chars[0].y0, chars[0].y1), (50, 90, 100))

    def test_region_assignment_uses_same_crop_coordinates_as_column_detection(self):
        original = page()
        original.pdf_curve = [NS(box=box(320, 300, 340, 300), xobj_id=0)]
        cropped = PageColumns(0, 2, "jump", ((200, 200),), (),
                              ((0, 0), (1, 1), (2, SPANNING)))
        variants = create_variants(original, cropped,
                                   convert_box=lambda b: (b.x - 100, 800 - b.y2,
                                                          b.x2 - 100, 800 - b.y))
        self.assertEqual([len(v.page.pdf_curve) for v in variants], [0, 1, 0])

    def test_generated_spaces_without_content_stream_order_do_not_become_source_chars(self):
        original = page()
        original.pdf_paragraph = []
        original.pdf_character = [NS(box=box(50, 700, 60, 710), char_unicode=" ",
                                     render_order=None, sub_render_order=None, xobj_id=0)]
        self.assertEqual(collect_source_chars(original), ())
        original.pdf_character[0].char_unicode = "x"
        with self.assertRaisesRegex(ValueError, "source_char_order_missing"):
            collect_source_chars(original)


class FontReuseTests(unittest.TestCase):
    def test_font_template_for_forms_precedes_per_layer_stream_isolation(self):
        import pymupdf as pdf
        from babeldoc.format.pdf.document_il.utils.fontmap import FontMapper
        source_stream=b"BT /helv 9 Tf 1 2 Td (inside) Tj ET"
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"source.pdf"
            with pdf.open() as doc:
                page0=doc.new_page(width=400,height=540)
                form=doc.get_new_xref()
                doc.update_object(form,"<</Type/XObject/Subtype/Form/BBox[0 0 44 20]/Resources<</Font<<>>>>>>")
                doc.update_stream(form,source_stream)
                doc.xref_set_key(page0.xref,"Resources",f"<</XObject<</Orig {form} 0 R>>>>")
                doc.save(path)
            mapper=NS(fontid2fontpath={"helv":None},
                      fontid2font={"helv":NS(descent_fontmap=-200,ascent_fontmap=800,encoding_length=1,
                                             is_bold=False,is_italic=False,is_serif=False,is_monospaced=False)},
                      stage_name="font",get_used_font_ids=lambda _:{"helv"},
                      translation_config=NS(progress_monitor=NS(stage_start=lambda *_:nullcontext(Mock()))))
            mapper.add_font=Mock(side_effect=lambda pdf,il:FontMapper.add_font(mapper,pdf,il))
            layers=split_variants._LayerFonts(NS(original_pdf_path=str(path),font_mapper=mapper))
            for offset in (33,170,52):
                xobj=NS(xobj_id=1,xref_id=form,pdf_font=[],base_operations=NS(value="unused"))
                ref=NS(xref_id=form,do_args="Orig")
                call=NS(xobj_id=0,ctm=[1,0,0,1,offset,200],render_order=10,
                        pdf_form_subtype=NS(pdf_xobj_form=ref))
                page=NS(pdf_xobject=[xobj],pdf_form=[call],page_number=0,pdf_font=[],pdf_paragraph=[])
                with layers.open(NS(page=[page])) as doc:
                    self.assertNotEqual(xobj.xref_id,form)
                    self.assertEqual(doc.xref_stream(xobj.xref_id),source_stream)
                    self.assertEqual(doc.xref_stream(form),source_stream)
                    self.assertEqual(page.pdf_font[0].font_id,"helv")
                    self.assertEqual(xobj.pdf_font,page.pdf_font)
                    self.assertEqual(doc.xref_get_key(xobj.xref_id,"Resources/Font/helv"),
                                     ("xref",f"{page.pdf_font[0].xref_id} 0 R"))
                    self.assertEqual(ref.xref_id,xobj.xref_id)
                    doc.update_stream(xobj.xref_id,b"q Q")
                    page.pdf_font[0].font_id="mutated"
            self.assertEqual(mapper.add_font.call_count,1)

    def test_shared_mapper_matches_fresh_writers_and_preserves_mono(self):
        """真实字体/写出器：比较内容流、字体对象，并计数循环内的字体加载。"""
        import dataclasses
        import pymupdf
        from babeldoc.format.pdf.document_il import il_version_1 as il
        from babeldoc.format.pdf.document_il.backend import pdf_creater as backend

        root = Path(os.environ.get('ZTF_TEST_OUTPUT',
                    Path(__file__).resolve().parents[1] / '.scratch/t082/t2/unit'))
        root = root / ('font-reuse-' + str(time.time_ns()))
        root.mkdir(parents=True)
        source, output = root / 'source.pdf', root / 'variants.pdf'
        with pymupdf.open() as pdf:
            pdf.new_page(width=200, height=200)
            pdf.new_page(width=220, height=200)
            pdf.save(source)
        config = NS(font=None, primary_font_family=None, lang_out='zh', skip_form_render=False,
                    skip_curve_render=False, ocr_workaround=False, debug=False,
                    progress_monitor=NS(stage_start=lambda *_: nullcontext(Mock())),
                    raise_if_cancelled=lambda: None)
        pages = [il.Page(page_number=n, mediabox=il.Mediabox(box=il.Box(0, 0, 200, 200)),
                         cropbox=il.Cropbox(box=il.Box(0, 0, 200, 200))) for n in (0, 1)]
        document = il.Document(page=pages, total_pages=2)
        creator = backend.PDFCreater(str(source), document, config, {})
        mapper = creator.font_mapper
        original_font = il.PdfFont(bold=False, italic=False, monospace=False, serif=False)
        for p, text in zip(pages, ('中文A', '译文β')):
            for i, char in enumerate(text):
                font = mapper.map(original_font, char)
                self.assertIsNotNone(font)
                p.pdf_character.append(il.PdfCharacter(
                    pdf_style=il.PdfStyle(font_id=font.font_id, font_size=12),
                    box=il.Box(20 + i * 16, 100, 36 + i * 16, 112),
                    pdf_character_id=font.has_glyph(ord(char)), char_unicode=char,
                    xobj_id=0, render_order=i, sub_render_order=0))
        before = dataclasses.asdict(document)
        creator_fields = vars(creator).copy()
        mapper_fields = vars(mapper).copy()
        update = backend.PDFCreater.update_page_content_stream

        def snapshot(pdf, p):
            # 不归一化 xref：同一底稿、相同调用顺序应产生相同的字体对象与流。
            return (dataclasses.asdict(p), [
                (pdf.xref_object(i), pdf.xref_stream_raw(i))
                for i in range(1, pdf.xref_length())])

        def fresh_render(p, font_mapper=None):
            doc = il.Document(page=[split_variants._copy_render_page(p)], total_pages=1)
            writer = backend.PDFCreater(str(source), doc, config, {})
            if font_mapper is not None:
                writer.font_mapper = font_mapper
            for c in p.pdf_character:
                self.assertEqual(writer.font_mapper.map(original_font, c.char_unicode).font_id,
                                 c.pdf_style.font_id)
            with pymupdf.open(source) as pdf:
                split_variants._isolate_form_streams(doc.page[0], pdf)
                writer.font_mapper.add_font(pdf, doc)
                update(writer, False, doc.page[0], pdf, config)
                return snapshot(pdf, doc.page[0])

        # 顺序 A、B、A 检测跨页字体/文档状态泄漏；参考路径每份重新构造。
        sequence = [pages[0], pages[1], pages[0]]
        expected = [fresh_render(p) for p in sequence]
        mono_before = fresh_render(pages[0], mapper)
        actual, render_docs = [], []

        def checked_update(writer, check, p, pdf, cfg):
            self.assertIsNot(writer, creator)
            self.assertIs(writer.font_mapper, mapper)
            self.assertIs(writer.docs.page[0], p)
            render_docs.append(writer.docs)
            update(writer, check, p, pdf, cfg)
            actual.append(snapshot(pdf, p))

        with patch.object(backend, 'FontMapper', wraps=backend.FontMapper) as constructors, \
                patch.object(mapper, 'add_font', wraps=mapper.add_font) as additions, \
                patch.object(backend.PDFCreater, 'update_page_content_stream', checked_update):
            split_variants.render_variants(creator, tuple(
                split_variants.Variant(i, p, ()) for i, p in enumerate(sequence)), str(output))
        self.assertEqual(constructors.call_count, 0)
        self.assertLess(additions.call_count, len(sequence))
        self.assertEqual(actual, expected)
        self.assertEqual(len({id(doc) for doc in render_docs}), 3)
        self.assertEqual(dataclasses.asdict(document), before)
        self.assertTrue(all(vars(creator)[key] is value for key, value in creator_fields.items()))
        self.assertTrue(all(vars(mapper)[key] is value for key, value in mapper_fields.items()))
        self.assertEqual(fresh_render(pages[0], mapper), mono_before)
        with pymupdf.open(output) as pdf:
            self.assertEqual(len(pdf), 3)
            self.assertEqual(pdf[0].get_text('rawdict'), pdf[2].get_text('rawdict'))
            self.assertEqual(pdf[0].get_pixmap().samples, pdf[2].get_pixmap().samples)
            stream = pdf[0].read_contents()
            self.assertEqual(stream.count(b" Tj "), 3)
            self.assertLess(stream.count(b"BT /"), 3)

        # The production caller already deep-copied the selected IL. Giving
        # it up here must not mutate the original document or reorder layers.
        owned = tuple(split_variants.Variant(i, copy.deepcopy(p), ()) for i, p in enumerate(sequence))
        fast = root / 'consumed.pdf'
        with patch.object(split_variants, "_copy_render_page", side_effect=AssertionError):
            split_variants.render_variants(creator, owned, str(fast), consume=True)
        self.assertEqual(dataclasses.asdict(document), before)
        with pymupdf.open(output) as reference, pymupdf.open(fast) as test:
            for a, b in zip(reference, test, strict=True):
                self.assertEqual(a.get_pixmap().samples, b.get_pixmap().samples)
                self.assertEqual(a.get_text('rawdict'), b.get_text('rawdict'))


class MockRunnerTests(unittest.TestCase):
    def test_chen_two_pages_with_local_synthetic_translation(self):
        # 第七页含严格回跳证据；前两页在新规则下本身不足以判定全文双栏。
        self.run_sample("chen2026", (0, 6))

    def test_foba_page10_with_local_synthetic_translation(self):
        # 首页提供全文双栏依据；第十页保留原图形历史，真正进入两次整页复制。
        self.run_sample("foba", (0, 9))

    def run_sample(self, name, numbers):
        """真实 IL/写出器、环回 mock；关闭开关和开启开关各跑一次。"""
        sample_name = name
        import pymupdf
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from mock_openai_server import MockOpenAIHandler, MockOpenAIServer
        from run_split_mock_e2e import isolated_environment

        root = Path(__file__).resolve().parents[1]
        sample = Path(os.environ.get(
            "ZTF_T4_CHEN_SAMPLE" if name == "chen2026" else "ZTF_T62_FOBA_SAMPLE",
            f"G:/ProgramData/zotero-translate-files/ztest/samples/0.8.0/{name}.pdf"))
        if not sample.is_file():
            self.skipTest(f"缺少 {name} 本地原文样本")
        run = root / "build/t5d/unit-variants" / (name + '-' + time.strftime("%Y%m%d-%H%M%S"))
        run.mkdir(parents=True)
        source = run / (name + "-two-pages.pdf")
        with pymupdf.open(sample) as full, pymupdf.open() as two:
            for number in numbers:
                two.insert_pdf(full, from_page=number, to_page=number)
            two.save(source)
        environment = isolated_environment(root / "build/t5d/unit-resources")
        server = MockOpenAIServer(("127.0.0.1", 0), MockOpenAIHandler, synthetic=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        # 仅测试驱动采集预写出 IL 的字符，正文证据只放 build/t5d，不进入生产日志。
        harness = run / "run.py"
        harness.write_text('''import copy, dataclasses, hashlib, json, os, sys, traceback
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0, sys.argv[1])
sys.argv = sys.argv[2:]
import ztf_split_variants as variants
import ztf_babeldoc_runner as runner
runner._HELPER_MODULES["ztf_split_variants"] = variants
original = variants.create_variants
collect = variants.collect_source_chars
render = variants.render_variants
records = []
reference_variants = []

def lazy_objects(root):
    from babeldoc.format.pdf.document_il.frontend.il_creater_active_support import LazyPassthroughInstruction
    pending, seen, result = [root], set(), []
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, LazyPassthroughInstruction):
            result.append(item)
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif dataclasses.is_dataclass(item):
            pending.extend(getattr(item, f.name) for f in dataclasses.fields(item))
    return result

def reference_copy(root):
    # 对照保留 lazy 渲染语义，memo 仅隔离包装及缓存，不展开历史链。
    memo = {}
    for item in lazy_objects(root):
        detached = copy.copy(item)
        detached.snapshot = copy.copy(item.snapshot)
        detached.snapshot._render_cache = dict(item.snapshot._render_cache)
        memo[id(item)] = detached
    return copy.deepcopy(root, memo)

def render_checked(*args, **kwargs):
    try:
        result = render(*args, **kwargs)
        reference_path = args[2] + '.reference.pdf'
        with patch.object(variants, '_copy_il', reference_copy):
            # Vary only the IL copy strategy. The comparison also checks exact
            # extracted words, so both writers need the same ToUnicode fixes.
            render(args[0], tuple(reference_variants), reference_path, **dict(kwargs,consume=False))
        import pymupdf
        hashes = []
        with pymupdf.open(args[2]) as actual, pymupdf.open(reference_path) as reference:
            assert len(actual) == len(reference)
            for a, b in zip(actual, reference):
                ap, bp = a.get_pixmap(), b.get_pixmap()
                assert (ap.width, ap.height, ap.samples) == (bp.width, bp.height, bp.samples)
                hashes.append(hashlib.sha256(ap.samples).hexdigest())
        Path(os.environ['T4_EXPECTED']).with_suffix('.render-equivalence.json').write_text(
            json.dumps({'pixel_equal': True, 'page_hashes': hashes}), encoding='utf-8')
        return result
    except Exception:
        Path(os.environ["T4_EXPECTED"]).with_suffix(".render-diagnostic.txt").write_text(
            traceback.format_exc(), encoding="utf-8")
        raise
variants.render_variants = render_checked
def collect_checked(*args, **kwargs):
    try:
        return collect(*args, **kwargs)
    except Exception:
        Path(os.environ["T4_EXPECTED"]).with_suffix(".diagnostic.txt").write_text(
            traceback.format_exc(), encoding="utf-8")
        raise
variants.collect_source_chars = collect_checked
def glyphs(paragraph, char_columns):
    text = []
    for c in paragraph.pdf_paragraph_composition:
        if c.pdf_character is not None:
            text.append(c.pdf_character)
        elif c.pdf_formula is not None:
            text.extend(c.pdf_formula.pdf_character)
    return "".join(c.char_unicode for c in text
        if char_columns.get((getattr(c, "render_order", None),
            getattr(c, "sub_render_order", None), getattr(c, "xobj_id", None))) != variants.MARGIN)
def checked(page, columns, *args, **kwargs):
    geometry = {"forms": [{"xobj_id": f.xobj_id,
                           "box": [f.box.x, f.box.y, f.box.x2, f.box.y2],
                           "ctm": f.ctm,
                           "inline": f.pdf_form_subtype.pdf_inline_form is not None,
                           "xref": (f.pdf_form_subtype.pdf_xobj_form.xref_id
                                    if f.pdf_form_subtype.pdf_xobj_form else None)}
                          for f in page.pdf_form],
                "xobjects": [{"id": x.xobj_id, "xref": x.xref_id,
                              "box": [x.box.x, x.box.y, x.box.x2, x.box.y2]}
                             for x in page.pdf_xobject]}
    Path(os.environ["T4_EXPECTED"]).with_name(f"geometry-{page.page_number}.json").write_text(
        json.dumps(geometry, indent=2), encoding="utf-8")
    lazy = lazy_objects(page)
    before = [(item._value, dict(item.snapshot._render_cache)) for item in lazy]
    result = original(page, columns, *args, **kwargs)
    assert before == [(item._value, dict(item.snapshot._render_cache)) for item in lazy]
    with patch.object(variants, '_copy_il', reference_copy):
        reference_variants.extend(original(page, columns, *args, **kwargs))
    assert before == [(item._value, dict(item.snapshot._render_cache)) for item in lazy]
    Path(os.environ['T4_EXPECTED']).with_name(f'source-lazy-{page.page_number}.json').write_text(
        json.dumps({'lazy_count': len(lazy), 'source_caches_unchanged': True}), encoding='utf-8')
    assignment = dict(columns.paragraph_column)
    char_columns = args[0] if args else kwargs.get("char_columns", {})
    for variant in result:
        from ztf_figure_background import remembered
        background = remembered(variant.page)
        expected = "".join(glyphs(p, char_columns) for i, p in enumerate(page.pdf_paragraph)
                           if assignment.get(i) == variant.column)
        expected += "".join(c.char_unicode for c in variant.page.pdf_character)
        records.append({"source_page": page.page_number, "column": variant.column,
                        "expected": expected,
                        "background_regions": background.clip_regions if background else (),
                        "excluded_figure_boxes": background.excluded_figure_boxes if background else (),
                        "figure_boxes": background.figure_boxes if background else ()})
    Path(os.environ["T4_EXPECTED"]).write_text(json.dumps(records), encoding="utf-8")
    return result
variants.create_variants = checked
if __name__ == "__main__":
    sys.exit(runner.main())
''', encoding="utf-8")
        results = {}
        try:
            for enabled in (False, True):
                name = "enabled" if enabled else "disabled"
                directory = run / name
                directory.mkdir()
                expected = directory / "expected.json"
                env = dict(environment, ZTF_TIMING="1", ZTF_SPLIT_DUAL=str(int(enabled)),
                           ZTF_JOB_LOG_PATH=str(directory / "runner.jsonl"),
                           T4_EXPECTED=str(expected))
                command = [sys.executable, "-B", "-X", "utf8", str(harness),
                           str(root / "addon/content/python"),
                           str(root / "addon/content/python/ztf_babeldoc_runner.py"),
                           "--files", str(source), "--output", str(directory / "out"),
                           "--working-dir", str(directory / "work"), "--openai",
                           "--openai-model", "mock-model", "--openai-base-url",
                           f"http://127.0.0.1:{server.server_port}/v1", "--lang-in", "en",
                           "--lang-out", "zh", "--no-dual", "--no-auto-extract-glossary",
                           "--disable-same-text-fallback", "--ignore-cache",
                           "--watermark-output-mode", "no_watermark"]
                started = time.monotonic()
                requests_before = server.request_count
                completed = subprocess.run(command, cwd=directory, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           timeout=600, check=False)
                self.assertEqual(completed.returncode, 0, str(directory / "runner.jsonl"))
                mono, = (directory / "out").glob("*.mono.pdf")
                with pymupdf.open(mono) as pdf:
                    font_xrefs = {font[0] for page in pdf for font in page.get_fonts(full=True)}
                    font_sizes = [len(pdf.extract_font(xref)[3]) for xref in font_xrefs]
                    # 真实 write 链路必须完成子集化，不能只验证最终页面能打开。
                    # 样本只用少量 CJK 字符，整份 14–25MB 字体会触发此断言。
                    self.assertLess(max(font_sizes, default=0), 2_000_000,
                                    (name, "mono font was not subset", max(font_sizes, default=0)))
                    results[name] = {"texts": [p.get_text() for p in pdf],
                                     "nontext_counts": [{"images": len(p.get_image_info()),
                                                         "drawings": len(p.get_drawings())}
                                                        for p in pdf],
                                     "nontext_boxes": [{"images": [list(i["bbox"]) for i in p.get_image_info()],
                                                        "drawings": [list(d["rect"]) for d in p.get_drawings()]}
                                                       for p in pdf],
                                     "requests": server.request_count - requests_before,
                                     "elapsed_seconds": round(time.monotonic() - started, 3)}
                if not enabled:
                    self.assertFalse(list((directory / "out").glob("*.variants.*")))
                    continue
                metadata = json.loads(Path(str(mono) + ".variants.json").read_text(encoding="utf-8"))
                results[name]["variants"] = metadata
                self.assertFalse([p for p in metadata["pages"] if p.get("error")])
                self.assertTrue(metadata["pdf_path"])
                expected_records = json.loads(expected.read_text(encoding="utf-8"))

                scale = 150 / 72

                def pixels(page, clip=None):
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale),
                                          clip=clip, alpha=False)
                    return pix.width, pix.height, pix.samples

                def outside_pixels(page, regions):
                    import math
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                    data = bytearray(pix.samples)
                    for x0, y0, x1, y1 in regions:
                        left = max(0, math.floor(x0*scale)-1)
                        top = max(0, math.floor(y0*scale)-1)
                        right = min(pix.width, math.ceil(x1*scale)+1)
                        bottom = min(pix.height, math.ceil(y1*scale)+1)
                        for y in range(top, bottom):
                            start = (y*pix.width+left)*pix.n
                            data[start:start+(right-left)*pix.n] = bytes((right-left)*pix.n)
                    return pix.width, pix.height, data

                def positioned_words(page, regions=(), inside=False):
                    result = Counter()
                    for word in page.get_text("words"):
                        in_region = any(pymupdf.Rect(word[:4]).intersects(pymupdf.Rect(r))
                                        for r in regions)
                        if in_region == inside:
                            result[(word[4], *(round(x, 1) for x in word[:4]))] += 1
                    return result

                with pymupdf.open(metadata["pdf_path"]) as pdf:
                    results[name]["nontext"] = []
                    reference_path = (run / "enabled" / "work"
                                      / f"{sample_name}-two-pages"
                                      / "split-variants.pdf.reference.pdf")

                    self.assertEqual(len(pdf), len(expected_records))
                    for item in metadata["pages"]:
                        if item["columns"] > 1:
                            self.assertEqual([v["column"] for v in item["variants"]],
                                             [*range(item["columns"]), SPANNING])
                        for variant in item["variants"]:
                            variant_page = pdf[variant["pdf_page"]]
                            images = [list(image["bbox"]) for image in variant_page.get_image_info()]
                            drawings = [list(drawing["rect"]) for drawing in variant_page.get_drawings()]
                            results[name]["nontext"].append({
                                "source_page": item["source_page"], **variant,
                                "images": images, "drawings": drawings})
                            record = expected_records[variant["pdf_page"]]
                            self.assertEqual((record["source_page"], record["column"]),
                                             (item["source_page"], variant["column"]))
                            # 每个变体都验证所属图表与独立原页的 150 dpi 像素，
                            # 并验证底图以外与注入前一致，覆盖所有嵌套 Form。
                            with pymupdf.open(reference_path) as reference, pymupdf.open(source) as original:
                                ref = reference[variant["pdf_page"]]
                                src = original[item["source_page"]]
                                for region in record["figure_boxes"]:
                                    self.assertEqual(pixels(variant_page, region), pixels(src, region),
                                                     (sample_name, item["source_page"],
                                                      variant["column"], region))
                                    self.assertEqual(positioned_words(variant_page, (region,), True),
                                                     positioned_words(src, (region,), True))
                                excluded = record["excluded_figure_boxes"]
                                for region in excluded:
                                    inner = pymupdf.Rect(region) + (1, 1, -1, -1)
                                    if not inner.is_empty:
                                        pix = variant_page.get_pixmap(clip=inner, alpha=False)
                                        self.assertEqual(set(pix.samples), {255},
                                                         (sample_name, variant["column"], "unowned figure", region))
                                regions = [*record["background_regions"], *excluded]
                                self.assertEqual(outside_pixels(variant_page, regions),
                                                 outside_pixels(ref, regions),
                                                 (sample_name, item["source_page"], variant["column"]))
                                self.assertEqual(positioned_words(variant_page, regions),
                                                 positioned_words(ref, regions))
                self.assertTrue(any(p["columns"] == 2 for p in metadata["pages"]))
                equivalence = json.loads(expected.with_suffix(".render-equivalence.json").read_text())
                self.assertTrue(equivalence["pixel_equal"])
                if sample_name == "foba":
                    lazy = json.loads(expected.with_name("source-lazy-1.json").read_text())
                    # Figure curves are intentionally removed from IL before
                    # variant creation; zero remaining lazy curves is valid.
                    self.assertTrue(lazy["source_caches_unchanged"])
            # 框外译文仍与未启用底图的 mono 一致；图内原文由上面的源页断言覆盖。
            disabled_mono, = (run / "disabled" / "out").glob("*.mono.pdf")
            enabled_mono, = (run / "enabled" / "out").glob("*.mono.pdf")
            layout = json.loads(Path(str(enabled_mono) + ".layout.json").read_text(encoding="utf-8"))
            with pymupdf.open(disabled_mono) as disabled_pdf, pymupdf.open(enabled_mono) as enabled_pdf:
                self.assertEqual(len(disabled_pdf), len(enabled_pdf))
                for index, (old, new) in enumerate(zip(disabled_pdf, enabled_pdf)):
                    regions = [x["box"] for x in layout["pages"][index]["layouts"]
                               if x["class"] in ("figure", "table")]
                    self.assertEqual(positioned_words(old, regions), positioned_words(new, regions))
            self.assertGreater(results["disabled"]["requests"], 0)
            self.assertEqual(results["enabled"]["requests"], results["disabled"]["requests"])
        finally:
            server.shutdown()
            thread.join(timeout=10)
            server.server_close()
            # 不把正文复制进汇总；正文证据保留在本地 expected.json/PDF。
            summary = {name: {key: value for key, value in data.items() if key != "texts"}
                       for name, data in results.items()}
            summary["mock_requests"] = server.request_count
            summary["server_thread_alive"] = thread.is_alive()
            summary["server_closed"] = server.socket.fileno() == -1
            summary["subprocesses_reaped"] = True
            (run / "result.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
            print("T4 artifacts: " + str(run), flush=True)


class HookFailureTests(unittest.TestCase):
    def setUp(self):
        import pymupdf
        self.pymupdf = pymupdf
        root = Path(os.environ.get('ZTF_TEST_OUTPUT',
            Path(__file__).resolve().parents[1] / "build/t62/t4"))
        root.mkdir(parents=True, exist_ok=True)
        # 当前 Windows 沙箱不允许访问 tempfile 创建的私有 ACL 目录。
        self.directory = root / f"unit-{time.time_ns()}"
        self.directory.mkdir()
        self.temporary = self.directory / "split-variants.pdf"
        self.mono = self.directory / "mono.pdf"
        self.result = NS(mono_pdf_path=self.mono)
        self.original_write = Mock(return_value=self.result)
        self.writer = type("Writer", (), {"write": self.original_write})
        self.translator = type("Translator", (), {"translate": lambda *_: None})
        modules = {
            "babeldoc.format.pdf.document_il.midend.il_translator": NS(ILTranslator=self.translator),
            "babeldoc.format.pdf.document_il.midend.il_translator_llm_only": NS(ILTranslatorLLMOnly=NS()),
            "babeldoc.format.pdf.document_il.backend.pdf_creater": NS(PDFCreater=self.writer),
            "pymupdf": NS(open=lambda _: nullcontext({
                17: NS(transformation_matrix=None, cropbox=NS(width=600, height=800))})),
        }
        patches = [patch.dict(sys.modules, modules),
                   patch("ztf_split_margins.read_pdf_evidence", return_value=({}, {})),
                   patch("ztf_split_columns.detect_columns", return_value=columns()),
                   patch.object(split_variants, "_column_count_tag", return_value=None)]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.events = []
        self.config = NS(input_file="unused.pdf",
                         get_working_file_path=lambda _: self.temporary)
        self.page = page()
        self.page.page_number = 17
        self.document = NS(page=[self.page])
        self.creator = NS(docs=self.document)
        split_variants.install(self.events.append)

    def capture(self):
        self.translator().translate(self.document)

    def test_precompute_releases_capture_chars_before_first_translation(self):
        import weakref
        from ztf_split_types import Char
        refs, order, observed = [], [], {}
        def collect(*_):
            char = Char(0, 0, 0, 30, 100, 35, 110, 'A')
            refs.append(weakref.ref(char))
            return (char,)
        def precompute(document, source, entries, working):
            observed.update(document=document, source=source, entries=entries,
                            working=working, alive=refs[0]() is not None)
            order.append('precompute')
        self.translator.translate = lambda *_: order.append('translate')
        self.translator.translation_config = self.config
        with patch.object(split_variants, 'collect_source_chars', side_effect=collect), \
                patch('ztf_split_columns.detect_columns', new=lambda *args: columns()):
            split_variants.install(self.events.append, precompute_source=precompute)
            self.capture()
        self.assertEqual(order, ['precompute', 'translate'], self.events)
        self.assertIs(observed['document'], self.document)
        self.assertEqual(observed['entries'][0]['source_page'], 17)
        self.assertEqual(observed['working'], self.directory)
        self.assertFalse(observed['alive'])

    def test_mono_background_survives_split_fallback_after_il_removal(self):
        import ztf_figure_background as background

        source_path = self.directory / "source.pdf"
        region = self.pymupdf.Rect(100, 100, 240, 180)
        with self.pymupdf.open() as source:
            source.new_page(width=600, height=800).draw_rect(
                region, color=None, fill=(1, 0, 0))
            source.save(source_path)
        self.config.input_file = str(source_path)
        self.creator.original_pdf_path = str(source_path)
        self.page.page_number = 0
        self.page.page_layout = [NS(class_name="figure", box=box(100, 620, 240, 700))]
        self.translator.translation_config = self.config

        def write_mono(*_):
            # 模拟写出已移除图表的 IL，底图必须由真实注入函数恢复。
            self.assertEqual(self.page.pdf_curve, [])
            with self.pymupdf.open() as mono:
                mono.new_page(width=600, height=800)
                mono.save(self.mono)
            return self.result

        self.original_write.side_effect = write_mono
        for reason in ("split_paragraph_unresolved", "paragraph_identity_changed"):
            with self.subTest(reason=reason), \
                    patch.dict(sys.modules, {"pymupdf": self.pymupdf}):
                self.page.pdf_curve = [NS(box=box(100, 620, 240, 700), xobj_id=0)]
                detected = (PageColumns(0, 2, "jump", ((300, 300),), (),
                                        ((0, 0), (1, 1)), (2,))
                            if reason == "split_paragraph_unresolved" else columns())
                with patch("ztf_split_columns.detect_columns", return_value=detected), \
                        patch.object(split_variants, "collect_source_chars", return_value=()):
                    # 每次安装时绑定真实 PDF 与本次的分栏结果，避免叠加钩子。
                    self.translator.translate = lambda *_: None
                    self.writer.write = self.original_write
                    split_variants.install(self.events.append)
                    self.capture()
                self.assertEqual(self.page.pdf_curve, [], self.events)
                self.addCleanup(background.forget, self.page)
                if reason == "paragraph_identity_changed":
                    self.page.pdf_paragraph = [copy.deepcopy(p) for p in self.page.pdf_paragraph]
                with patch.object(split_variants, "inject_backgrounds",
                                  wraps=split_variants.inject_backgrounds) as injecting, \
                        patch.object(split_variants, "render_variants") as rendering:
                    self.assertIs(self.writer.write(self.creator, self.config), self.result)
                injecting.assert_called_once()
                plans = injecting.call_args.args[2]
                self.assertEqual(tuple(plans), (0,))
                self.assertEqual(len(plans[0].selected_curves), 1)
                rendering.assert_not_called()
                metadata = json.loads(Path(str(self.mono) + ".variants.json").read_text(encoding="utf-8"))
                self.assertEqual(metadata["pages"][0]["error"], reason)
                self.assertEqual(metadata["pages"][0]["variants"], [])
                with self.pymupdf.open(source_path) as source, self.pymupdf.open(self.mono) as mono:
                    expected = source[0].get_pixmap(dpi=150, clip=region, alpha=False)
                    actual = mono[0].get_pixmap(dpi=150, clip=region, alpha=False)
                    self.assertNotEqual(expected.samples, b"\xff" * len(expected.samples))
                    self.assertEqual(actual.samples, expected.samples)

    def test_source_error_keeps_reason_and_page_without_interrupting_mono(self):
        self.page.pdf_character = [NS(box=box(40, 700, 50, 710), char_unicode="x",
                                      render_order=None, sub_render_order=None, xobj_id=0)]
        # 设置 translator 的配置，源字符采集在读取 box 前即报告缺少内容流顺序。
        self.translator.translation_config = self.config
        self.capture()
        self.assertIs(self.writer.write(self.creator, self.config), self.result)
        metadata = json.loads(Path(str(self.mono) + ".variants.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["pages"], [{"source_page": 17, "variants": [],
                                             "error": "source_char_order_missing"}])
        self.assertTrue(any(e.get("page") == 17 and e.get("reason") == "source_char_order_missing"
                            for e in self.events))
        self.original_write.assert_called_once()

    def test_render_move_and_mono_failures_remove_partial_temporary_pdf(self):
        for failure in ("render", "move", "mono", "no_mono"):
            with self.subTest(failure=failure):
                self.original_write.reset_mock()
                self.original_write.side_effect = OSError("private") if failure == "mono" else None
                self.result.mono_pdf_path = None if failure == "no_mono" else self.mono
                self.translator.translation_config = self.config
                with patch.object(split_variants, "collect_source_chars", return_value=()):
                    self.capture()

                def render(*_, **options):
                    self.assertTrue(options["consume"])
                    self.temporary.write_bytes(b"partial PDF")
                    if failure == "render":
                        raise OSError("private")

                replacement = patch.object(Path, "replace", side_effect=OSError("private"))
                with patch.object(split_variants, "render_variants", side_effect=render) as rendering, \
                        replacement if failure == "move" else nullcontext():
                    if failure == "mono":
                        with self.assertRaises(OSError):
                            self.writer.write(self.creator, self.config)
                    else:
                        self.assertIs(self.writer.write(self.creator, self.config), self.result)
                rendering.assert_called_once()
                self.assertFalse(self.temporary.exists())
                self.original_write.assert_called_once()
                self.assertNotIn("private", json.dumps(self.events))


if __name__ == "__main__":
    unittest.main()
