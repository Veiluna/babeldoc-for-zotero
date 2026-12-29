"""变体瘦身只能改写排版器添加的字库。"""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import pymupdf as fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon/content/python"))
import ztf_split_variants as variants
from ztf_split_types import SPANNING


class MarginBadges(unittest.TestCase):
    def test_page_edge_badge_stays_out_of_the_translated_title(self):
        gutter = ((306, 306),)
        region = variants.object_region
        for b in ((0, 72, 26, 98), (585, 72, 612, 98)):
            self.assertEqual(region(b, (), gutter, (612, 792)), SPANNING)
        self.assertEqual(region((54, 72, 80, 98), (), gutter, (612, 792)), 0)
        self.assertEqual(region((0, 72, 26, 98), ((0, 60, 200, 218),), gutter, (612, 792)), 0)


class VariantFontsTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "variants.pdf"
        with fitz.open() as doc:
            for text in ("译文 120", "二页，公式 ± 2"):
                page = doc.new_page(width=180, height=140)
                page.insert_font(fontname="Written.ttf", fontbuffer=fitz.Font("cjk").buffer)
                page.insert_text((20, 50), text, fontname="Written.ttf")
                page.insert_font(fontname="Source", fontbuffer=fitz.Font("helv").buffer)
                page.insert_text((20, 110), "source", fontname="Source")
            doc.save(self.path, garbage=4, deflate=True)

    def snapshot(self):
        with fitz.open(self.path) as doc:
            fonts = {f[4]: doc.extract_font(f[0])[3] for f in doc[0].get_fonts()}
            pages = [(page.get_text("words"), hashlib.sha256(
                page.get_pixmap(matrix=fitz.Matrix(2, 2)).samples).digest()) for page in doc]
            return pages, fonts

    def test_only_writer_font_changes_and_all_pages_stay_identical(self):
        pages, fonts = self.snapshot()
        size = self.path.stat().st_size
        self.assertEqual(variants._subset_variant_fonts(self.path, {"Written.ttf"}), 1)
        after, small = self.snapshot()
        self.assertEqual(after, pages)
        self.assertLess(len(small["Written.ttf"]), len(fonts["Written.ttf"]) // 2)
        self.assertEqual(small["Source"], fonts["Source"])
        self.assertLess(self.path.stat().st_size, size)
        self.assertEqual(variants._subset_variant_fonts(self.path, {"Written.ttf"}), 0)

    def test_unknown_font_never_triggers_document_wide_subset(self):
        original = self.path.read_bytes()
        with patch.object(fitz.Document, "subset_fonts", side_effect=AssertionError):
            self.assertEqual(variants._subset_variant_fonts(self.path, {"Other.ttf"}), 0)
        self.assertEqual(self.path.read_bytes(), original)

    def test_write_failure_keeps_the_unmodified_pdf(self):
        original = self.path.read_bytes()
        with patch.object(fitz.Document, "save", side_effect=RuntimeError("disk full")):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                variants._subset_variant_fonts(self.path, {"Written.ttf"})
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
