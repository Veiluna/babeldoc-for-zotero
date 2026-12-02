"""Regression tests for restoring figure labels and row-label alignment."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pymupdf

HELPER_PATH = (
    Path(__file__).parents[1] / "addon" / "content" / "python" / "ztf_figure_text.py"
)
SPEC = importlib.util.spec_from_file_location("ztf_figure_text", HELPER_PATH)
assert SPEC is not None and SPEC.loader is not None
figure_text = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(figure_text)


def _add_ticks(page, boundary, offset=0):
    """两枚已存在的横轴刻度给折线提供独立的图归属证据。"""
    for fraction, text in ((0.1, "0"), (0.8, "10")):
        page.insert_text((boundary.x0 + boundary.width * fraction + offset, boundary.y1 - 3),
                         text, fontsize=6)


def _native_label_fixture(source, output, width, angle, mode, clipping):
    """将图形和两条标签合成一条内容流，同时保留可独立渲染的原始绘制指令。"""
    page = source.new_page(width=width, height=220)
    dx = page.rect.width
    target = output.new_page(width=2 * dx, height=220)
    boundary = pymupdf.Rect(35, 30, 260, 185)
    page.draw_rect(boundary)
    page.draw_polyline([(35, 167), (118, 51), (260, 143)])
    _add_ticks(page, boundary)
    _add_ticks(target, boundary, dx)
    streams = []
    for x, text in ((70, "WWWWWWWW"), (132, "MMMM")):
        point = pymupdf.Point(x + (0.068 if angle else 0), 105)
        page.insert_text(point, text, fontsize=10, render_mode=mode,
                         morph=(point, pymupdf.Matrix(angle)) if angle else None)
        xref = page.get_contents()[-1]
        streams.append(b"q " + clipping + b"\n" + source.xref_stream(xref) + b" Q\n")
    all_xrefs = page.get_contents()
    merged = b"\n".join(source.xref_stream(xref) for xref in all_xrefs[:-2])
    labels = b"".join(streams)
    if mode == 2:
        # 两个 Tj 在同一 BT 内。MuPDF 将两条标签合为一份 fill 和一份 stroke。
        labels = (b"q BT /helv 10 Tf 2 Tr .5 w 1 M "
                  b"1 0 0 1 70 115 Tm (WWWWWWWW) Tj "
                  b"1 0 0 1 132 115 Tm (MMMM) Tj ET Q")
    source.update_stream(all_xrefs[0], merged + b"\n" + labels)
    page.set_contents(all_xrefs[0])
    return streams


def _native_intersection(document, commands, offset):
    # 在副本中替换整页内容，直接走原生 PDF 栅格器；保留原字体和图形状态。
    with pymupdf.open(stream=document.tobytes(), filetype="pdf") as probe:
        single = probe[0]
        xref = single.get_contents()[0]
        single.set_contents(xref)
        masks = []
        for command in commands:
            probe.update_stream(xref, command)
            pix = single.get_pixmap(matrix=pymupdf.Matrix(8, 8).pretranslate(-offset, 0),
                                    clip=(60 + offset, 80, 185 + offset, 120),
                                    colorspace=pymupdf.csGRAY, alpha=True)
            masks.append({(pix.x + i % pix.width, pix.y + i // pix.width)
                          for i, alpha in enumerate(pix.samples[1::2]) if alpha > 127})
        return masks[0] & masks[1]


class FigureTextRestoreTest(unittest.TestCase):
    def test_native_label_overlap_after_clipping_stroking_and_bilingual_translation(self) -> None:
        # 两条源标签与图形共享一个内容流。另存每条原始绘制指令作独立像素对照。
        for width, angle, mode, clipping in (
            (300.3, 0, 0, b"0 118 300 102 re W n"),
            (300.3, 0, 0, b"0 0 300 220 re 133 80 10 60 re W* n"),
            (612, 3, 0, b""), (595.2756, 3, 0, b""), (300.3, 0, 2, b""),
        ):
            with (self.subTest(width=width, angle=angle, mode=mode, clipping=clipping),
                  pymupdf.open() as source, pymupdf.open() as output):
                streams = _native_label_fixture(source, output, width, angle, mode, clipping)
                page, target = source[0], output[0]
                dx = page.rect.width
                if mode == 2:
                    self.assertEqual(["".join(chr(ch[0]) for ch in item["chars"])
                                      for item in page.get_texttrace()[-2:]], ["WWWWWWWWMMMM"] * 2)

                original_ink = _native_intersection(source, streams, 0)
                before = target.get_pixmap().samples
                with (self.assertLogs(figure_text.__name__, level="WARNING") if clipping
                      else self.assertNoLogs(figure_text.__name__, level="WARNING")) as logs:
                    result = figure_text.restore_figure_text_document(source, output)
                with pymupdf.open(stream=output.tobytes(), filetype="pdf") as saved:
                    if clipping:
                        self.assertEqual(result["changed"], 0)
                        self.assertIn("label_target_occupied", logs.output[-1])
                        self.assertEqual(saved[0].get_pixmap().samples, before)
                        full_ink = _native_intersection(source, [cmd.replace(clipping, b"") for cmd in streams], 0)
                        self.assertGreater(len(full_ink - original_ink), 0)
                    else:
                        self.assertEqual(result["restored_labels"], 2)
                        painted = [saved.xref_stream(ref) for ref in saved[0].get_contents()[-2:]]
                        overlap = _native_intersection(saved, painted, dx)
                        self.assertTrue(overlap)
                        self.assertFalse(overlap - original_ink)

    def test_document_rolls_back_new_ink_collision_between_missing_labels(self) -> None:
        with pymupdf.open() as source, pymupdf.open() as output:
            page = source.new_page(width=300, height=220)
            target = output.new_page(width=300, height=220)
            boundary = pymupdf.Rect(35, 30, 260, 185)
            page.draw_rect(boundary)
            page.draw_polyline([(35, 167), (118, 51), (260, 143)])
            for item in (page, target):
                _add_ticks(item, boundary)
            page.insert_font(fontname="CustomMono", fontbuffer=pymupdf.Font("cour").buffer)
            page.insert_text((70, 105), "WWWWWWWW", fontname="CustomMono", fontsize=10)
            page.insert_text((132, 105), "MMMM", fontname="CustomMono", fontsize=10)
            left, right = [pymupdf.Rect(box) for kind, box in page.get_bboxlog()[-2:]]
            self.assertLess(left.x1, right.x0)
            before = target.get_pixmap(matrix=pymupdf.Matrix(3, 3)).samples
            with self.assertLogs(figure_text.__name__, level="WARNING") as captured:
                result = figure_text.restore_figure_text_document(source, output)
            self.assertEqual(result["regions"], 1)
            self.assertEqual(result["restored_labels"], 0)
            self.assertEqual(result["changed"], 0)
            self.assertEqual(json.loads(captured.records[-1].getMessage())["reason"],
                             "label_target_occupied")
            with pymupdf.open(stream=output.tobytes(), filetype="pdf") as saved:
                self.assertEqual(saved[0].get_pixmap(matrix=pymupdf.Matrix(3, 3)).samples, before)

    def test_document_restores_existing_source_ink_overlap_into_bilingual_page(self) -> None:
        with pymupdf.open() as source, pymupdf.open() as output, pymupdf.open() as isolated:
            page = source.new_page(width=300.3, height=220)
            target = output.new_page(width=600.6, height=220)
            boundary = pymupdf.Rect(35, 30, 260, 185)
            page.draw_rect(boundary)
            page.draw_polyline([(35, 167), (118, 51), (260, 143)])
            _add_ticks(page, boundary)
            _add_ticks(target, boundary, page.rect.width)
            masks = []
            for x, text in ((70, "WWWWWWWW"), (132, "MMMM")):
                page.insert_text((x, 105), text, fontsize=10)
                separate = isolated.new_page(width=300.3, height=220)
                separate.insert_text((x, 105), text, fontsize=10)
                pix = separate.get_pixmap(matrix=pymupdf.Matrix(8, 8), alpha=True,
                                          colorspace=pymupdf.csGRAY, clip=(125, 94, 150, 109))
                masks.append(pix.samples[1::2])
            self.assertTrue(any(a > 127 and b > 127 for a, b in zip(*masks)))
            with self.assertNoLogs(figure_text.__name__, level="WARNING"):
                stats = figure_text.restore_figure_text_document(source, output)
            self.assertEqual(stats["restored_labels"], 2)
            with pymupdf.open(stream=output.tobytes(), filetype="pdf") as saved:
                self.assertEqual([span["chars"][0][2][0] for span in saved[0].get_texttrace()[-2:]],
                                 [pymupdf.Point(x + page.rect.width, 105).x for x in (70, 132)])

    def test_checkmark_in_decorative_box_does_not_own_ordinary_text(self) -> None:
        with pymupdf.open() as source, pymupdf.open() as output:
            page = source.new_page()
            page.draw_rect((40, 40, 240, 180))
            page.draw_polyline([(50, 75), (90, 110), (190, 58)])
            page.insert_text((90, 80), "This is ordinary text")
            target = output.new_page()
            with self.assertLogs(figure_text.__name__, level="WARNING") as captured:
                stats = figure_text.restore_figure_text_document(source, output)
            self.assertEqual(stats["changed"], 0)
            self.assertEqual(target.get_text(), "")
            self.assertIn("unconfirmed_graphic_ownership", captured.output[0])

    def test_actual_label_extent_preserves_nearby_text_and_outside_pixels(self) -> None:
        for right_edge, protected_x in ((240, 242), (285, 250)):
            with self.subTest(right_edge=right_edge), pymupdf.open() as source, pymupdf.open() as output:
                page = source.new_page(width=340, height=230)
                target = output.new_page(width=340, height=230)
                region = pymupdf.Rect(40, 40, right_edge, 180)
                page.draw_rect(region)
                page.draw_polyline([(40, 155), (110, 55), (right_edge, 125)])
                for item in (page, target):
                    _add_ticks(item, region)
                page.insert_font(fontname="CustomMono", fontbuffer=pymupdf.Font("cour").buffer)
                page.insert_text((190, 115), "WWWWWWWW", fontname="CustomMono", fontsize=10)
                target.insert_text((protected_x, 115), "Body", fontsize=10)
                clip = pymupdf.Rect(protected_x - 1, 98, 330, 122)
                pixels = target.get_pixmap(matrix=pymupdf.Matrix(3, 3), clip=clip).samples
                with self.assertLogs(figure_text.__name__, level="WARNING") as captured:
                    stats = figure_text.restore_figure_text_document(source, output)
                self.assertEqual(stats["regions"], 1)
                self.assertEqual(stats["changed"], 0)
                reason = "label_target_outside_figure" if right_edge == 240 else "label_target_occupied"
                self.assertIn(reason, captured.output[-1])
                with pymupdf.open(stream=output.tobytes(), filetype="pdf") as saved:
                    self.assertEqual(saved[0].get_pixmap(matrix=pymupdf.Matrix(3, 3), clip=clip).samples,
                                     pixels)
                    for rect in saved[0].search_for("WWWWWWWW"):
                        self.assertIn(rect, region)

    def test_shallow_source_angle_is_preserved_in_finished_pdf(self) -> None:
        with pymupdf.open() as source, pymupdf.open() as output:
            page = source.new_page()
            target = output.new_page()
            region = pymupdf.Rect(40, 40, 240, 180)
            page.draw_rect(region)
            page.draw_polyline([(40, 155), (110, 55), (240, 125)])
            for item in (page, target):
                _add_ticks(item, region)
            origin = pymupdf.Point(92, 100)
            page.insert_text(origin, "Score", fontname="cour", fontsize=3, morph=(origin, pymupdf.Matrix(3)))
            expected = page.get_texttrace()[-1]
            self.assertEqual(figure_text.restore_figure_text_document(source, output)["restored_labels"], 1)
            with pymupdf.open(stream=output.tobytes(), filetype="pdf") as saved:
                restored = saved[0].get_texttrace()[-1]
                self.assertEqual(restored["font"], expected["font"])
                self.assertAlmostEqual(restored["size"], expected["size"], places=3)
                for actual, wanted in zip(restored["dir"], expected["dir"]):
                    self.assertAlmostEqual(actual, wanted, places=4)
                with self.assertNoLogs(figure_text.__name__, level="WARNING"):
                    self.assertEqual(figure_text.restore_figure_text_document(source, saved)["changed"], 0)

    def test_zero_or_partial_writes_restore_the_whole_region(self) -> None:
        native = pymupdf.Page.insert_text
        for fail_at, partial in (("扫描", False), ("Extra", False), ("Extra", True)):
            with self.subTest(fail_at=fail_at, partial=partial), pymupdf.open() as source, pymupdf.open() as output:
                page = source.new_page()
                page.insert_text((150, 125), "RightLabel", fontsize=8)
                page.insert_text((80, 85), "Extra", fontsize=8)
                target = output.new_page()
                target.insert_text((95, 125), "Web扫描", fontname="china-s", fontsize=8)
                region = pymupdf.Rect(40, 40, 240, 190)
                before = target.get_text("rawdict")
                pixels = target.get_pixmap().samples
                def injected(item, point, text, *, fail_at=fail_at, partial=partial, **kwargs):
                    if text == fail_at:
                        return native(item, point, text[:2], **kwargs) if partial else 0
                    return native(item, point, text, **kwargs)

                with (mock.patch.object(pymupdf.Page, "insert_text", new=injected),
                      self.assertLogs(figure_text.__name__, level="WARNING") as captured):
                    stats = figure_text._restore_region(page, target, region, 0)
                self.assertIn("region_write_failed_rolled_back", captured.output[-1])
                self.assertFalse(any(stats.values()))
                with pymupdf.open(stream=output.tobytes(garbage=3), filetype="pdf") as saved:
                    self.assertEqual(saved[0].get_text("rawdict"), before)
                    self.assertEqual(saved[0].get_pixmap().samples, pixels)

    def test_box_table_and_bitmap_do_not_alone_establish_figure_ownership(self) -> None:
        for kind in ("box", "table", "bitmap"):
            with self.subTest(kind=kind), pymupdf.open() as source, pymupdf.open() as output:
                page = source.new_page(width=300, height=300)
                if kind == "bitmap":
                    image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 10, 10))
                    image.clear_with(240)
                    page.insert_image((40, 40, 220, 190), pixmap=image)
                else:
                    page.draw_rect((40, 40, 220, 190), fill=(0.9, 0.9, 0.9))
                if kind == "table":
                    page.draw_line((40, 100), (220, 100))
                    page.draw_line((130, 40), (130, 190))
                page.insert_text((60, 80), "This is ordinary text", fontsize=8)
                page.insert_text((60, 130), "Another body line", fontsize=8)
                translated = output.new_page(width=300, height=300)
                translated.insert_text((80, 130), "正文文字", fontname="china-s", fontsize=8)
                before = translated.get_text("rawdict")
                pixels = translated.get_pixmap().samples
                with self.assertLogs(figure_text.__name__, level="WARNING"):
                    stats = figure_text.restore_figure_text_document(source, output)
                self.assertEqual(stats["changed"], 0)
                self.assertEqual(before, translated.get_text("rawdict"))
                self.assertEqual(pixels, translated.get_pixmap().samples)

    def test_ambiguous_rows_preserve_region_before_any_label_insertion(self) -> None:
        with pymupdf.open() as source, pymupdf.open() as output:
            page = source.new_page(width=300, height=300)
            page.insert_text((70, 120), "ValA", fontsize=8)
            page.insert_text((110, 120), "ValB", fontsize=8)
            translated = output.new_page(width=300, height=300)
            translated.insert_text((80, 120), "标签", fontname="china-s", fontsize=8)
            before = translated.get_text("rawdict")
            pixels = translated.get_pixmap().samples
            with self.assertLogs(figure_text.__name__, level="WARNING"):
                stats = figure_text._restore_region(page, translated, pymupdf.Rect(40, 40, 220, 190), 0)
            self.assertFalse(any(stats.values()))
            self.assertEqual(before, translated.get_text("rawdict"))
            self.assertEqual(pixels, translated.get_pixmap().samples)

    def test_redaction_preserves_cross_boundary_body_and_rotated_non_targets(self) -> None:
        for rotated in (False, True):
            with self.subTest(rotated=rotated), pymupdf.open() as source, pymupdf.open() as output:
                page = source.new_page(width=300, height=300)
                page.insert_text((120, 120), "RightLabel", fontsize=8)
                translated = output.new_page(width=300, height=300)
                translated.insert_text((120, 120), "网络扫描", fontname="china-s", fontsize=8)
                if rotated:
                    translated.insert_text((135, 124), "7777", fontsize=8, rotate=90)
                else:
                    translated.insert_text((5, 120), "Body text crossing the figure boundary.", fontsize=8)
                before = translated.get_text("rawdict")
                pixels = translated.get_pixmap().samples
                with self.assertLogs(figure_text.__name__, level="WARNING"):
                    stats = figure_text._restore_region(page, translated, pymupdf.Rect(100, 60, 230, 170), 0)
                self.assertFalse(any(stats.values()))
                self.assertEqual(before, translated.get_text("rawdict"))
                self.assertEqual(pixels, translated.get_pixmap().samples)

    def test_repeated_tick_is_matched_by_position_and_direction(self) -> None:
        with pymupdf.open() as source, pymupdf.open() as output:
            page = source.new_page(width=300, height=300)
            page.insert_text((60, 100), "0-10", fontsize=8)
            page.insert_text((150, 160), "0-10", fontsize=8, rotate=90)
            translated = output.new_page(width=300, height=300)
            translated.insert_text((60, 100), "0-10", fontsize=8)
            region = pymupdf.Rect(40, 40, 220, 190)
            stats = figure_text._restore_region(page, translated, region, 0)
            self.assertEqual(stats["restored_labels"], 1)
            lines = [line for block in translated.get_text("dict")["blocks"] for line in block.get("lines", [])]
            self.assertEqual(len(lines), 2)
            self.assertTrue(any(abs(line["dir"][1] + 1) < 0.001 for line in lines))
            self.assertFalse(any(figure_text._restore_region(page, translated, region, 0).values()))

    def test_partial_write_failure_rolls_back_text_pixels_and_annotations(self) -> None:
        with pymupdf.open() as source, pymupdf.open() as output:
            page = source.new_page(width=300, height=300)
            page.insert_text((120, 120), "RightLabel", fontsize=8)
            translated = output.new_page(width=300, height=300)
            translated.insert_text((70, 120), "网络扫描", fontname="china-s", fontsize=8)
            translated.add_text_annot((250, 220), "keep")
            translated.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(240, 200, 260, 210), "uri": "https://example.com"})
            for xref in translated.get_contents():
                output.update_stream(xref, output.xref_stream(xref) + b" " * 512, compress=True)
            self.assertTrue(any("FlateDecode" in output.xref_object(xref)
                                for xref in translated.get_contents()))
            before = translated.get_text("rawdict")
            pixels = translated.get_pixmap().samples
            translated = output.reload_page(translated)
            links = translated.get_links()

            def fail_after_partial_write(target, point, text, size):
                target.insert_text(point, "partial", fontsize=size)
                raise RuntimeError("injected")

            with (mock.patch.object(figure_text, "_insert_mixed_text", side_effect=fail_after_partial_write),
                  self.assertLogs(figure_text.__name__, level="WARNING") as captured):
                stats = figure_text._restore_region(page, translated, pymupdf.Rect(40, 40, 220, 190), 0)
            self.assertFalse(any(stats.values()))
            self.assertEqual(json.loads(captured.records[-1].getMessage())["reason"],
                             "region_write_failed_rolled_back")
            self.assertEqual(before, translated.get_text("rawdict"))
            self.assertEqual(pixels, translated.get_pixmap().samples)
            self.assertEqual(links, translated.get_links())
            self.assertEqual(len(list(translated.annots())), 1)
            with pymupdf.open(stream=output.tobytes(garbage=3), filetype="pdf") as recovered:
                self.assertEqual(before, recovered[0].get_text("rawdict"))
                self.assertEqual(pixels, recovered[0].get_pixmap().samples)
                self.assertEqual(recovered[0].get_links()[0]["uri"], "https://example.com")
                self.assertEqual(len(list(recovered[0].annots())), 1)
            # 后续 helper 仍可直接写入，不能遗留必须显式开启操作的 journal 状态。
            translated.insert_text((40, 250), "retry", fontsize=8)
            self.assertTrue(translated.search_for("retry"))

    def test_document_preserves_two_column_text_without_figure_boundary(self) -> None:
        source = pymupdf.open()
        output = pymupdf.open()
        try:
            page = source.new_page(width=600, height=400)
            for index in range(16):
                page.insert_text((150 + index % 2 * 280, 110 + index * 7),
                                 "DiceLoss" if index % 2 else "(5)", fontsize=8)
            page = output.new_page(width=600, height=400)
            page.insert_text((430, 135), "引用与公式保持原位", fontname="china-s", fontsize=8)
            before = page.get_text("dict")
            pixels = page.get_pixmap().samples
            with self.assertLogs(figure_text.__name__, level="WARNING") as captured:
                stats = figure_text.restore_figure_text_document(source, output)
            self.assertEqual(stats["changed"], 0)
            diagnostic = json.loads(captured.records[0].getMessage())
            self.assertEqual(diagnostic["page"], 1)
            self.assertEqual(diagnostic["reason"], "unconfirmed_text_band")
            self.assertEqual(len(diagnostic["region"]), 4)
            self.assertEqual(page.get_text("dict"), before)
            self.assertEqual(page.get_pixmap().samples, pixels)
        finally:
            output.close()
            source.close()

    def test_document_restores_labels_with_plot_evidence_in_vector_or_bitmap(self) -> None:
        for bitmap in (False, True):
            with self.subTest(bitmap=bitmap):
                source = pymupdf.open()
                output = pymupdf.open()
                try:
                    page = source.new_page(width=300, height=300)
                    boundary = pymupdf.Rect(40, 40, 150, 160)
                    if bitmap:
                        image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 10, 10))
                        image.clear_with(240)
                        page.insert_image(boundary, pixmap=image)
                    else:
                        page.draw_rect(boundary)
                    page.draw_polyline([(40, 150), (90, 70), (140, 110)])
                    origin = pymupdf.Point(65, 130)
                    page.insert_text(origin, "A-Acc-Chr1", fontsize=6,
                                     morph=(origin, pymupdf.Matrix(45)))
                    page.insert_text((190, 130), "Milletari", fontsize=8)
                    expected = page.get_text("dict")["blocks"][-2]["lines"][0]
                    translated = output.new_page(width=600, height=300)
                    translated.insert_text((490, 130), "右栏引用", fontname="china-s", fontsize=8)
                    outside_before = translated.get_text("dict")["blocks"]
                    _add_ticks(page, boundary)
                    _add_ticks(translated, boundary, 300)
                    stats = figure_text.restore_figure_text_document(source, output)
                    self.assertEqual(stats["restored_labels"], 1)
                    self.assertFalse(translated.search_for("Milletari"))
                    actual = next(line for block in translated.get_text("dict")["blocks"]
                                  for line in block.get("lines", [])
                                  if line["spans"][0]["text"] == "A-Acc-Chr1")
                    for found, wanted in zip(actual["spans"][0]["origin"],
                                             (origin.x + 300, origin.y)):
                        self.assertAlmostEqual(found, wanted, delta=0.01)
                    for found, wanted in zip(actual["dir"], expected["dir"]):
                        self.assertAlmostEqual(found, wanted, delta=0.001)
                    self.assertEqual(translated.get_text("dict")["blocks"][:1], outside_before)
                    self.assertEqual(figure_text.restore_figure_text_document(source, output)["changed"], 0)
                finally:
                    output.close()
                    source.close()

    def test_boundary_does_not_restore_clipped_body_text(self) -> None:
        source = pymupdf.open()
        output = pymupdf.open()
        try:
            page = source.new_page(width=300, height=300)
            page.draw_rect(pymupdf.Rect(100, 60, 220, 170))
            page.draw_polyline([(100, 160), (160, 65), (220, 150)])
            page.insert_text((50, 110), "A long body sentence crosses this boundary", fontsize=8)
            translated = output.new_page(width=300, height=300)
            for item in (page, translated):
                _add_ticks(item, pymupdf.Rect(100, 60, 220, 170))
            before = translated.get_text()
            stats = figure_text.restore_figure_text_document(source, output)
            self.assertEqual(stats["regions"], 1)
            self.assertEqual(stats["changed"], 0)
            self.assertEqual(translated.get_text(), before)
        finally:
            output.close()
            source.close()

    def test_restores_labels_and_realigns_chinese_row_labels(self) -> None:
        source = pymupdf.open()
        output = pymupdf.open()
        try:
            source_page = source.new_page(width=300, height=400)
            for index in range(8):
                source_page.insert_text(
                    (40 + index * 16, 100 + index * 4),
                    f"A-Acc-{index + 1}",
                    fontname="helv",
                    fontsize=6,
                )
            source_page.insert_text(
                (170, 160), "RightLabel", fontname="helv", fontsize=6
            )
            output_page = output.new_page(width=600, height=400)
            output_page.insert_text(
                (430, 160), "网络扫描", fontname="china-s", fontsize=8
            )
            region = pymupdf.Rect(30, 90, 230, 200)
            stats = figure_text._restore_region(
                source_page, output_page, region, 300.0
            )
            self.assertGreaterEqual(stats["restored_labels"], 8)
            right = pymupdf.Rect(300, 80, 600, 220)
            self.assertTrue(
                output_page.search_for("A-Acc-1", clip=right),
                "dropped axis labels must be restored on the translated side",
            )
            chinese = [
                word for word in output_page.get_text("words")
                if "网络扫描" in word[4]
            ]
            self.assertTrue(chinese)
            self.assertGreaterEqual(
                chinese[0][2], 480,
                "Chinese row label must be anchored to the source right edge",
            )
            self.assertGreaterEqual(stats["aligned_labels"], 1)
        finally:
            output.close()
            source.close()

    def test_removes_english_fragments_overlapping_chinese_labels(self) -> None:
        source = pymupdf.open()
        output = pymupdf.open()
        try:
            source_page = source.new_page(width=300, height=400)
            for index in range(4):
                source_page.insert_text(
                    (40 + index * 16, 100 + index * 4),
                    f"A-Acc-{index + 1}",
                    fontname="helv",
                    fontsize=6,
                )
            source_page.insert_text(
                (170, 160), "RightLabel", fontname="helv", fontsize=6
            )
            source_right = source_page.search_for("RightLabel")[0].x1 + 300.0

            output_page = output.new_page(width=600, height=400)
            # 同名字串出现在其他位置，不作为当前行的判重依据。
            output_page.insert_text(
                (340, 85), "RightLabel", fontname="helv", fontsize=6
            )
            output_page.insert_text(
                (430, 160), "网络扫描", fontname="china-s", fontsize=8
            )
            # English fragment ending at the translated right edge: it only
            # overlaps the Chinese label after that label is re-anchored.
            fragment = "RightLabel"
            fragment_width = pymupdf.get_text_length(
                fragment, fontname="helv", fontsize=6
            )
            output_page.insert_text(
                (source_right - fragment_width, 160),
                fragment,
                fontname="helv",
                fontsize=6,
            )
            # Rotated heat-map content and detector labels share the region
            # and must survive the fragment cleanup, even where their boxes
            # touch the re-anchored Chinese label.
            output_page.insert_text(
                (520, 160), "7777", fontname="helv", fontsize=8, rotate=90
            )
            output_page.insert_text(
                (535, 160), "Zz45", fontname="helv", fontsize=8,
                morph=(pymupdf.Point(535, 160), pymupdf.Matrix(45)),
            )
            output_page.insert_text(
                (550, 158), "Attack phase", fontname="helv", fontsize=8, rotate=90
            )

            region = pymupdf.Rect(30, 90, 230, 200)
            stats = figure_text._restore_region(
                source_page, output_page, region, 300.0
            )

            self.assertGreaterEqual(stats["removed_fragments"], 1)
            self.assertEqual(
                [rect for rect in output_page.search_for("RightLabel") if rect.y0 > 140],
                [],
                "English fragment overlapping a Chinese row label "
                "must be removed",
            )
            chinese = output_page.search_for("网络扫描")
            self.assertTrue(chinese)
            self.assertGreaterEqual(chinese[0].x1, source_right - 2.0)
            self.assertLessEqual(
                chinese[0].x1, source_right + 2.0,
                "the Chinese row label must stay right-aligned",
            )
            self.assertTrue(
                output_page.search_for("7777"),
                "rotated heat-map numbers must not be removed",
            )
            self.assertTrue(
                output_page.search_for("Zz45"),
                "45-degree detector labels must not be removed",
            )
            self.assertTrue(
                output_page.search_for("Attack phase"),
                "rotated phase labels must not be removed",
            )
        finally:
            output.close()
            source.close()


def _write_figure_pdfs(directory: Path) -> tuple[Path, Path]:
    source_path = directory / "source.pdf"
    output_path = directory / "output.pdf"
    source = pymupdf.open()
    try:
        page = source.new_page(width=300, height=400)
        page.draw_rect(pymupdf.Rect(30, 90, 230, 200))
        page.draw_polyline([(30, 190), (140, 95), (230, 180)])
        _add_ticks(page, pymupdf.Rect(30, 90, 230, 200))
        for index in range(8):
            page.insert_text(
                (40 + index * 16, 100 + index * 4),
                f"A-Acc-{index + 1}",
                fontname="helv",
                fontsize=6,
            )
        page.insert_text((170, 160), "RightLabel", fontname="helv", fontsize=6)
        source.save(str(source_path))
    finally:
        source.close()
    output = pymupdf.open()
    try:
        page = output.new_page(width=600, height=400)
        _add_ticks(page, pymupdf.Rect(30, 90, 230, 200), 300)
        for index in range(8):
            page.insert_text(
                (340 + index * 16, 100 + index * 4),
                f"A-Acc-{index + 1}",
                fontname="helv",
                fontsize=6,
            )
        page.insert_text((430, 160), "网络扫描", fontname="china-s", fontsize=8)
        output.save(str(output_path))
    finally:
        output.close()
    return source_path, output_path


class RestoreFigureTextFileTest(unittest.TestCase):
    def test_saves_output_and_removes_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source_path, output_path = _write_figure_pdfs(Path(temporary))
            stats = figure_text.restore_figure_text(
                str(source_path), str(output_path)
            )
            self.assertGreaterEqual(stats["regions"], 1)
            self.assertFalse(
                Path(str(output_path) + ".figuretmp").exists(),
                "temporary file must be replaced by the final PDF",
            )
            document = pymupdf.open(str(output_path))
            try:
                self.assertGreaterEqual(document.page_count, 1)
            finally:
                document.close()

    def test_removes_temporary_file_when_save_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source_path, output_path = _write_figure_pdfs(Path(temporary))
            with mock.patch.object(
                pymupdf.Document, "save", side_effect=RuntimeError("disk full")
            ), self.assertRaises(RuntimeError):
                figure_text.restore_figure_text(
                    str(source_path), str(output_path)
                )
            self.assertFalse(Path(str(output_path) + ".figuretmp").exists())


if __name__ == "__main__":
    unittest.main()
