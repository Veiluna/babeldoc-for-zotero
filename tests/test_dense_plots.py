"""密集曲线加速必须只替换独立的数据点层。"""
from pathlib import Path
import os
import sys
import unittest
from unittest.mock import patch

import pymupdf as pdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon/content/python"))
import ztf_dense_plots as plots
import ztf_split_variants as variants


def fixture(paths=20001, opacity="1", extra=b""):
    doc = pdf.open()
    page = doc.new_page(width=240, height=200)
    obj = doc.get_new_xref()
    doc.update_object(obj, "<</Type/XObject/Subtype/Form/BBox[0 0 240 200]"
                      f"/Resources<</ExtGState<</a0<</CA {opacity}/ca 1>>>>"
                      "/Font<</F<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>>>>>>>")
    drawing = (b"q 1 0 0 -1 0 200 cm .2 .6 .4 RG/a0 gs 1 J 1 j .7 w[]0 d "
               + extra + b"10 30 m 70 45 l S " * paths
               + b"0 0 0 rg BT/F 1 Tf 11 0 0 -11 20 18 Tm (Detector)Tj ET Q")
    doc.update_stream(obj, drawing)
    content = doc.get_new_xref()
    doc.update_object(content, "<<>>")
    doc.update_stream(content, b"q /Plot Do Q")
    doc.xref_set_key(page.xref, "Resources", f"<</XObject<</Plot {obj} 0 R>>>>")
    page.set_contents(content)
    return doc, obj


class DensePlots(unittest.TestCase):
    def test_same_style_strokes_are_grouped_without_flattening_or_repainting(self):
        d, x = fixture(paths=1)
        black = b"q 1 J 1 j .708661 w[]0 d 13 15 m 20 24 l S Q"
        blue = b"q 0 0 1 RG 1 J 1 j .708661 w[]0 d 20 20 14 9 re S Q"
        fence = b"q 1 0 0 rg 60 60 10 10 re f Q"
        with d:
            raw = b" ".join([black]*1600+[fence]+[blue]*1600)
            d.update_stream(x, raw)
            pixels = d[0].get_pixmap(matrix=pdf.Matrix(2,2)).samples
            self.assertEqual(plots.optimize_page(d[0]), 1)
            updated = d.xref_stream(x)
            self.assertEqual(updated.count(b" S"), 3200)
            self.assertEqual(updated.count(b"q "), 3)
            self.assertIn(fence, updated)
            self.assertFalse(d[0].get_images())
            self.assertEqual(d[0].get_pixmap(matrix=pdf.Matrix(2,2)).samples, pixels)

    def test_never_fold_strings_inline_images_or_distinct_states(self):
        command = b"q 0 J 0 j 1 w[]0 d 0 0 m 10 10 l S Q "
        strokes = command * 3001
        for raw in (b"BT/F 1 Tf (label " + strokes + b")Tj ET",
                    b"BI /H 9 /W 9 ID " + strokes + b" EI",
                    (command + command.replace(b"1 w", b"2 w")) * 1600,
                    (command + b"0 g ") * 3001):
            self.assertEqual(plots._fold_strokes(raw), raw)

    def test_unreadable_resources_do_not_cancel_original_vector_export(self):
        d, _ = fixture(paths=10)
        with d:
            with patch.object(pdf.Page, "get_xobjects", side_effect=RuntimeError("unavailable")):
                self.assertEqual(plots.optimize_page(d[0]), 0)
            with patch.object(pdf.Page, "read_contents", side_effect=RuntimeError("unavailable")):
                self.assertFalse(variants._drop_unused_forms(d[0]))

    def test_text_remains_live_and_ink_is_present(self):
        d, x = fixture()
        with d:
            words = d[0].get_text("words")
            self.assertEqual(words[0][4], "Detector")
            self.assertEqual(plots.optimize_page(d[0]), 1)
            self.assertEqual(plots.optimize_page(d[0]), 0)
            with pdf.open(stream=d.tobytes(garbage=4, deflate=True), filetype="pdf") as result:
                self.assertEqual(result[0].get_text("words"), words)
                self.assertEqual(len(result[0].get_image_info()), 1)
                image = result[0].get_pixmap(matrix=pdf.Matrix(3, 3))
                self.assertLess(min(image.pixel(120, 112)), 160)

    def test_ordinary_translucent_and_mixed_layers_are_never_converted(self):
        for kwargs in ({"paths": 30}, {"opacity": ".3"},
                       {"extra": b"0 0 1 1 re W n "}, {"extra": b"BT (ABC) Tj ET "}):
            d, x = fixture(**kwargs)
            with self.subTest(kwargs=kwargs), d:
                before = d.xref_stream(x)
                self.assertEqual(plots.optimize_page(d[0]), 0)
                self.assertEqual(before, d.xref_stream(x))

    def test_user_can_keep_all_vectors_and_render_failure_is_safe(self):
        d, x = fixture()
        with d:
            before = d.xref_stream(x)
            with patch.dict(os.environ, {"ZTF_PRESERVE_DENSE_VECTORS": "1"}):
                self.assertEqual(plots.optimize_page(d[0]), 0)
            with patch.object(plots, "_raster", side_effect=RuntimeError("test")) as rendering:
                self.assertEqual(plots.optimize_page(d[0]), 0)
                rendering.assert_called_once()
            self.assertEqual(d.xref_stream(x), before)

    def test_unused_resource_cleanup_skips_called_forms(self):
        d, x = fixture(paths=10)
        with d:
            self.assertFalse(variants._drop_unused_forms(d[0]))
            d.update_stream(d[0].get_contents()[0], b"q Q")
            self.assertTrue(variants._drop_unused_forms(d[0]))
            self.assertEqual(d.xref_get_key(d[0].xref, "Resources/XObject")[0], "null")


if __name__ == "__main__":
    unittest.main()
