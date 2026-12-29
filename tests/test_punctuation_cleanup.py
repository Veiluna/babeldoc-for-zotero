"""Regression tests for removing duplicate punctuation glyphs from output PDFs."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

import pymupdf


HELPER_PATH = (
    Path(__file__).parents[1] / "addon" / "content" / "python"
    / "ztf_punctuation_cleanup.py"
)
SPEC = importlib.util.spec_from_file_location("ztf_punctuation_cleanup", HELPER_PATH)
assert SPEC is not None and SPEC.loader is not None
cleanup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cleanup)


class RemovalIndexTest(unittest.TestCase):
    def test_removes_comma_before_chinese_punctuation(self) -> None:
        text = "正如综述所指出的[4, 7, 12, 18], ，阻碍研究。"
        removals = cleanup._removal_indices(text)
        self.assertEqual(len(removals), 1)
        self.assertEqual(text[removals[0]], ",")
        # The comma inside the citation cluster must stay untouched.
        self.assertNotIn(text.index("4, 7"), removals)

    def test_collapses_duplicate_comma_runs_keeping_chinese(self) -> None:
        self.assertEqual(
            cleanup._removal_indices("结果是，, 好的"), [4]
        )
        self.assertEqual(
            cleanup._removal_indices("结果是,，好的"), [3]
        )
        self.assertEqual(
            cleanup._removal_indices("数值 12018,,"), [9]
        )

    def test_collapses_repeated_chinese_punctuation(self) -> None:
        self.assertEqual(cleanup._removal_indices("结束。。下一句"), [3])
        self.assertEqual(cleanup._removal_indices("结束，，下一句"), [3])

    def test_keeps_normal_punctuation(self) -> None:
        for text in (
            "参见第 3.1 节，见附录 B。",
            "区间 [0, 1] 与 [4, 7, 18]，还有 A, B 两个。",
            "公式 (1) 与公式 (2)。",
        ):
            with self.subTest(text=text):
                self.assertEqual(cleanup._removal_indices(text), [])


class PdfCleanupTest(unittest.TestCase):
    def test_stacked_commas_in_fractions_are_not_duplicates(self):
        # PDF 写入顺序不等于阅读顺序，两个千位分隔符可能连续绘制。
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((82, 61), "1", fontsize=7)
            page.insert_text((80, 61), ",", fontsize=7)
            page.insert_text((82, 68), ",", fontsize=7)
            page.insert_text((84, 68), "000", fontsize=7)
            before = page.get_text()
            self.assertIn(",,", "".join(before.split()))
            stats = cleanup.clean_duplicate_punctuation_document(doc)
            self.assertEqual(stats["removed"], 0)
            self.assertEqual(page.get_text(), before)

    def test_protects_unrelated_text_and_unapplied_user_redactions(self):
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((40, 80), "retain this")
            p.add_redact_annot(p.search_for("retain")[0])
            p.insert_text((40, 130), "参考[7],，随后", fontname="china-s")
            stats = cleanup.clean_duplicate_punctuation_document(doc)
            self.assertEqual(stats["changed"], 0)
            self.assertIn("retain this", p.get_text())
            self.assertEqual(len(list(p.annots())), 1)

    def test_references_with_source_commas_separated_by_spaces_are_not_changed(self):
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((40, 80), "Smith J., , and Lee P., 2019.")
            self.assertEqual(cleanup.clean_duplicate_punctuation_document(doc)["removed"], 0)

    def test_removes_duplicate_comma_glyph_from_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.pdf"
            output = root / "output.pdf"
            source_doc = pymupdf.open()
            try:
                source_doc.new_page(width=300, height=200).insert_text(
                    (20, 50), "source", fontname="helv", fontsize=9
                )
                source_doc.save(str(source))
            finally:
                source_doc.close()
            output_doc = pymupdf.open()
            try:
                page = output_doc.new_page(width=600, height=200)
                page.insert_text(
                    (320, 50), "正如[4, 7, 12, 18], ，阻碍研究。",
                    fontname="china-s", fontsize=9,
                )
                page.insert_text(
                    (320, 100), "数值 12018,, 结束。",
                    fontname="china-s", fontsize=9,
                )
                output_doc.save(str(output))
            finally:
                output_doc.close()

            stats = cleanup.clean_duplicate_punctuation(
                str(output), str(source)
            )
            self.assertGreaterEqual(stats["removed"], 2)
            document = pymupdf.open(str(output))
            try:
                text = document[0].get_text("text")
            finally:
                document.close()
            compact = "".join(text.split())
            self.assertNotIn(",，", compact)
            self.assertNotIn(",,", compact)
            self.assertIn("[4,7,12,18]，阻碍研究", compact)
            self.assertIn("12018,", compact)

    def test_monolingual_output_is_cleaned_too(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "mono.pdf"
            document = pymupdf.open()
            try:
                page = document.new_page(width=300, height=200)
                page.insert_text(
                    (20, 50), "区间 [0, 1], ；结束。",
                    fontname="china-s", fontsize=9,
                )
                document.save(str(output))
            finally:
                document.close()
            stats = cleanup.clean_duplicate_punctuation(str(output))
            self.assertGreaterEqual(stats["removed"], 1)
            document = pymupdf.open(str(output))
            try:
                text = document[0].get_text("text")
            finally:
                document.close()
            compact = "".join(text.split())
            self.assertNotIn(",；", compact)
            self.assertIn("[0,1]；结束", compact)


    def test_mixed_page_width_uses_source_width_as_translation_start(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.pdf"
            output = root / "output.pdf"
            source_doc = pymupdf.open()
            try:
                source_doc.new_page(width=300, height=200).insert_text(
                    (20, 50), "source", fontname="helv", fontsize=9
                )
                source_doc.save(str(source))
            finally:
                source_doc.close()
            output_doc = pymupdf.open()
            try:
                # The left half is the untouched source page; the whole page is
                # wider than twice the source width, so half of it is not the
                # start of the translation.
                page = output_doc.new_page(width=700, height=200)
                page.insert_text(
                    (40, 50), "12018,,", fontname="china-s", fontsize=9
                )
                page.insert_text(
                    (300, 50), "12018,,", fontname="china-s", fontsize=9
                )
                output_doc.save(str(output))
            finally:
                output_doc.close()

            stats = cleanup.clean_duplicate_punctuation(
                str(output), str(source)
            )
            self.assertGreaterEqual(stats["removed"], 1)
            document = pymupdf.open(str(output))
            try:
                left = document[0].get_text(
                    "text", clip=pymupdf.Rect(0, 0, 300, 200)
                )
                right = document[0].get_text(
                    "text", clip=pymupdf.Rect(300, 0, 700, 200)
                )
            finally:
                document.close()
            self.assertIn("12018,,", "".join(left.split()))
            self.assertNotIn("12018,,", "".join(right.split()))


if __name__ == "__main__":
    unittest.main()
