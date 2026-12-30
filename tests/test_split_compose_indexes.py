"""T1: 与安装的 PyMuPDF 1.28.2 逐项比较，保留旧循环作参照。"""
import math
import json
from pathlib import Path
import random
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pymupdf as fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addon/content/python'))
import ztf_split_compose as compose
from tests.pdf_delivery_benchmark import layout_entry


class SelectionCompressionTests(unittest.TestCase):
    def test_one_pass_per_layer_matches_separate_navigation_and_selection(self):
        with fitz.open() as doc:
            p=doc.new_page(width=400,height=500)
            p.insert_text((40,82),"Text, math and a link")
            p.insert_text((121,101),"7",fontsize=7)
            p.insert_text((250,253),"横坐标和正文",fontname="china-s")
            p.draw_line((70,95),(156,95),width=.25)
            expected=compose._content_boxes(p),compose._text_boxes(p)
            with patch.object(compose,"_filter",wraps=compose._filter) as measured:
                self.assertEqual(compose._layer_boxes(p),expected)
                self.assertEqual(measured.call_count,1)
            p=doc.new_page(width=400,height=500)
            with patch.object(compose,"_filter",wraps=compose._filter) as measured:
                self.assertEqual(compose._layer_boxes(p),([],[]))
                self.assertEqual(measured.call_count,1)

    def test_invisible_table_rule_cannot_steal_the_opposite_column_destination(self):
        with fitz.open() as doc:
            page=doc.new_page(width=400,height=500)
            ref=doc.get_new_xref()
            doc.update_object(ref,"<<>>")
            doc.update_stream(ref,b"q 200 300 180 180 re W n\n"
                                  b"0.5 w 40 402 m 169 402 l S\n"
                                  b"205 402 m 368 402 l S\n"
                                  b"q 210 330 25 40 re W n 240 360 20 30 re f Q\n"
                                  b"30 350 m 350 350 l S Q\n"
                                  b"40 220 m 169 220 l S")
            page.set_contents(ref)
            self.assertEqual(len(page.get_bboxlog()),5)
            boxes=compose._content_boxes(page)
            self.assertEqual(len(boxes),3)
            self.assertFalse(any(box.contains(fitz.Point(42,98)) for box in boxes))
            self.assertTrue(any(box.contains(fitz.Point(280,98)) for box in boxes))
            self.assertTrue(any(box.contains(fitz.Point(264,150)) for box in boxes))
            self.assertTrue(any(box.contains(fitz.Point(42,280)) for box in boxes))

    def test_layout_string_is_compressed_without_changing_reader_data(self):
        with fitz.open() as doc:
            doc.new_page()
            doc.new_page()
            rows = [(0, "zh", (20, 65+i*.25, 285, 65.21+i*.25)) for i in range(800)]
            compose._write_layout(doc, [dict(source_page=0, safety_net=False, reason="composed")], rows)
            kind, before = layout_entry(doc)
            self.assertEqual(kind, "string")
            packed = doc.tobytes(garbage=4, deflate=True, use_objstms=1)
            self.assertLess(len(packed), len(before)*.6)
        with fitz.open(stream=packed, filetype="pdf") as doc:
            self.assertEqual(doc.xref_get_key(-1, "Info/ZTFSplitLayout")[0], "xref")
            self.assertEqual(layout_entry(doc), ("string", before))
            self.assertEqual(len(json.loads(before)["pages"][0]["regions"]), len(rows))
            _, info = doc.xref_get_key(-1, "Info")
            doc.xref_set_key(int(info.split()[0]), "ZTFSplitLayout", fitz.get_pdf_str(before))
            self.assertEqual(layout_entry(doc), ("string", before))

    def test_empty_graphics_state_pairs_removed_only_from_filtered_forms(self):
        prefix = b"q 1 0 0 -1 0 100 cm 0 0 0 rg "
        suffix = b"9 9 20 31 re f Q"
        chain = b"q Q " * 150
        plain = prefix + chain + suffix
        with fitz.open() as src, fitz.open() as doc:
            p = src.new_page(width=100, height=100)
            p.draw_rect((11,12,57,59), color=(0,0,0))
            dest = doc.new_page(width=100, height=100)
            ref = dest.show_pdf_page(dest.rect, src, 0)
            doc.update_stream(ref, plain)
            before = dest.get_pixmap().digest
            compose._remove_empty_states(dest)
            self.assertEqual(doc.xref_stream(ref), prefix+suffix)
            self.assertEqual(dest.get_pixmap().digest, before)
            for content in (b"BT ("+chain+b") Tj ET", b"BI /W 1 /H 1 ID "+chain+b"EI",
                            b"% "+chain+b"\n", b"q 1 1 5 5 re W n Q "*150):
                doc.update_stream(ref, content)
                compose._remove_empty_states(dest)
                self.assertEqual(doc.xref_stream(ref), content)

    def test_touching_runs_merge_without_filling_gaps_or_changing_span_identity(self):
        regions = [
            ("en", [6., 4., 9., 8.]), ("zh", [6., 4., 9., 8.]),
            ("en", [1., 4., 4., 8.]), ("en", [3., 4., 6., 8.]),
            ("en", [9.0001, 4., 10., 8.]), ("en", [1., 4.01, 4., 8.]),
            ("span", [1., 4., 4., 8.]), ("span", [4., 4., 7., 8.]),
            ("hf", [1., 4., 4., 8.]), ("hf", [4., 4., 7., 8.]),
        ]
        merged=compose._merge_selection_runs(regions)
        self.assertEqual(len(merged),8)
        self.assertIn(("en",[1.,4.,9.,8.]),merged)
        self.assertEqual([x for x in merged if x[0] in ("hf","span")],regions[-4:])
        for x in [0.,1.,2.,3.,4.,6.,7.,8.,9.,9.00005,9.0001,10.]:
            for y in [3.,4.,4.005,4.01,6.,8.,9.]:
                def hit(rows):
                    return {k for k,(x0,y0,x1,y1) in rows if x0<=x<=x1 and y0<=y<=y1}
                self.assertEqual(hit(regions),hit(merged))

    def test_layout_stays_v1_and_uses_exact_pdf_coordinates_per_page(self):
        with fitz.open() as d:
            d.new_page(width=612,height=790)
            d.new_page(width=612,height=810)
            data=[(p, "zh", (x,10,x+1,20))for p in [0,1]for x in range(301,483)]
            compose._write_layout(d,[dict(source_page=0,safety_net=False,reason="composed")],data)
            layout=json.loads(layout_entry(d)[1])
            self.assertEqual(layout["v"],1)
            self.assertEqual([p["part"]for p in layout["pages"]],["a","b"])
            self.assertEqual([p["regions"]for p in layout["pages"]],
                             [[dict(k="zh",r=[301,770,483,780])],[dict(k="zh",r=[301,790,483,800])]])

    def test_binary32_shortening_restores_all_distinct_selection_edges(self):
        import struct
        f32=lambda x:struct.unpack("f",struct.pack("f",x))[0]
        rng = random.Random(87)
        values = [f32(rng.uniform(-12, 845)) for _ in range(2000)]
        compact = [compose._selection_coordinate(x) for x in values]
        self.assertEqual(list(map(f32, compact)), values)
        self.assertLess(len(json.dumps(compact)), .72*len(json.dumps(values)))
        self.assertNotEqual(compose._selection_coordinate(f32(200.00003)),
                            compose._selection_coordinate(f32(200.00005)))
        with fitz.open() as d:
            d.new_page()
            d.new_page()
            compose._write_layout(d,[dict(source_page=0,safety_net=False,reason="composed")],
                                  [(0,"en",(88.4981,99.312,213.84,145.792))])
            meta=json.loads(layout_entry(d)[1])
            self.assertIs(meta["f32"],True)

    def test_zero_advance_mark_cannot_invalidate_the_entire_reader_layout(self):
        with fitz.open() as d:
            d.new_page()
            d.new_page()
            valid=(44,73,226,91)
            boxes=[(0,"en",valid),(0,"en",(230,80,230,92)),(1,"zh",(77,231,243,231))]
            compose._write_layout(d,[dict(source_page=0,safety_net=False,reason="composed")],boxes)
            pages=json.loads(layout_entry(d)[1])["pages"]
            self.assertEqual([len(p["regions"])for p in pages],[1,0])


class ContainmentIndexTests(unittest.TestCase):
    def assert_owners(self, boxes, points):
        paragraphs = [{'box': box, 'index': 100-i} for i, box in enumerate(boxes)]
        # 同时覆盖 index 缺省及值不等于枚举序号。
        if paragraphs:
            paragraphs[-1].pop('index')
        index = compose._ParagraphOwners(paragraphs)
        for point in points:
            expected = next((p.get('index', i) for i, p in enumerate(paragraphs)
                             if fitz.Rect(p['box']).contains(fitz.Point(*point))), -1)
            self.assertEqual(index.owner(*point), expected, (boxes, point))

    def test_point_edges_degenerate_and_order(self):
        boxes = [(0, 0, 10, 10), (0, 0, 10, 10), (10, 0, 20, 10),
                 (0, 0, 0, 10), (20, 20, 10, 10), (-1e9, -1e9, 1e9, 1e9)]
        points = [(0, 0), (10, 0), (0, 10), (10, 10), (20, 10), (5, 5),
                  (10-1e-8, 5), (10+1e-8, 5), (-1e-50, 0), (math.nan, 0)]
        self.assert_owners(boxes, points)
        self.assert_owners(list(reversed(boxes)), points)
        self.assert_owners([(0, 0, 0, 10), (5, 5, 2, 2)], points)

    def test_point_float32_rounding(self):
        # Double 中不同的边界进入 MuPDF 后可能成为同一 float32。
        self.assert_owners([(0.100000001, 0, 10.00000001, 32.00000001)],
                           [(x, y) for x in (0.1, 0.100000002, 9.99999999, 10)
                            for y in (0, 31.99999999, 32, 32.00000001)])

    def test_rect_edges_empty_invalid_and_append_order(self):
        initial = [(0, 0, 10, 10), (4, 4, 4, 8), (20, 20, 10, 10)]
        additions = [(0, 0, 10, 10), (10, 10, 10, 10), (99, 99, 99, 99),
                     (0, 0, 10+1e-8, 10), (10, 10, 0, 0),
                     (-10, -10, 50, 50), (30, 30, 40, 40),
                     (0, 32, 1, 32), (math.nan, 0, 1, 1)]
        self.assert_boxes(initial, additions)

    def assert_boxes(self, initial, additions):
        expected = [fitz.Rect(b) for b in initial]
        actual = [fitz.Rect(b) for b in initial]
        index = compose._BoxIndex(actual)
        for coordinates in additions:
            box = fitz.Rect(coordinates)
            old = any(owner.contains(box) for owner in expected)
            self.assertEqual(index.contains(box), old, coordinates)
            if not old:
                expected.append(box)
            if not index.contains(box):
                actual.append(box)
                index.add(box)
            # 对 NaN 比较使用同一对象；其余逐项检查，禁止重排或替换框。
            self.assertEqual([tuple(b) for b in actual], [tuple(b) for b in expected])

    def test_randomized_points_and_rectangles_match_old_loops(self):
        rng = random.Random(821)
        boxes = [tuple(rng.uniform(-200, 400) for _ in range(4)) for _ in range(300)]
        boxes += [(-1e20, -1e20, 1e20, 1e20), (32, 32, 32, 32)]
        points = [tuple(rng.uniform(-200, 400) for _ in range(2)) for _ in range(1000)]
        points += [(b[x], b[y]) for b in boxes for x in (0, 2) for y in (1, 3)]
        self.assert_owners(boxes, points)
        self.assert_boxes(boxes[:30], boxes[30:] + boxes[:30])

    def test_text_boxes_and_selection_match_original_lists(self):
        rng = random.Random(822)
        initial = [fitz.Rect(*(rng.uniform(-80, 120) for _ in range(4))) for _ in range(50)]
        chars = [compose.Char(i, i, 0, *(rng.uniform(-80, 120) for _ in range(4)),
                              'x' if i % 5 else ' ') for i in range(400)]
        # 含循环刚追加的框、重合框和非空文本的退化框。
        chars += [compose.Char(400+i, 400+i, 0, *b, 'x') for i, b in enumerate(
            [(200, 200, 300, 300), (220, 220, 250, 250), (200, 200, 300, 300),
             (320, 320, 320, 320), (0, 32, 1, 32)])]
        expected = initial[:]
        for char in chars:
            box = fitz.Rect(char.x0, char.y0, char.x1, char.y1)
            if char.text.strip() and not any(owner.contains(box) for owner in expected):
                expected.append(box)
        fake = SimpleNamespace(get_text=lambda *a, **kw: {'blocks': [{'lines': [
            {'bbox': tuple(b), 'spans': [{'text': 'x'}]} for b in initial]}]})
        with patch.object(compose, '_filter', return_value=chars):
            actual = compose._text_boxes(fake)
        self.assertEqual([tuple(b) for b in actual], [tuple(b) for b in expected])
        elements = [(180, 180, 310, 310), (0, 0, 0, 0)]
        reference = [fitz.Rect(b) for b in elements]
        for box in expected:
            if not any(owner.contains(box) for owner in reference):
                reference.append(box)
        regions, cache = [], {}
        with patch.object(compose, '_text_boxes', return_value=actual) as text_boxes:
            for page in (0, 1):
                compose._selection(regions, SimpleNamespace(number=page), 'span', [fake],
                                   elements=elements, cache=cache)
            self.assertEqual(text_boxes.call_count, 1)
        self.assertEqual(regions, [(page, 'span', tuple(b+(0,0,0,0)))
                                   for page in (0, 1) for b in reference])


if __name__ == '__main__':
    unittest.main()
