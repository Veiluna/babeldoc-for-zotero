"""Punctuation cleanup regressions for translated PDF text."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path


RUNNER_PATH = (
    Path(__file__).parents[1] / "addon" / "content" / "python" / "ztf_babeldoc_runner.py"
)
SPEC = importlib.util.spec_from_file_location("ztf_babeldoc_runner", RUNNER_PATH)
assert SPEC is not None and SPEC.loader is not None
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class TranslatedPunctuationTest(unittest.TestCase):
    def test_repeated_cross_reference_keeps_the_styled_link_and_its_number(self):
        from types import SimpleNamespace
        source = SimpleNamespace(unicode="This is illustrated in Fig. 17.", layout_label="plain text")
        styled = "<style id='6'>图</style> <style id='9'>17</style>"
        norm = runner._normalize_translated_punctuation
        self.assertEqual(norm("结论。图"+styled+"展示了结果。", source), "结论。"+styled+"展示了结果。")
        self.assertEqual(norm("如图"+styled, source), "如"+styled)
        self.assertEqual(norm("地图"+styled, source), "地图"+styled)
        self.assertEqual(norm("如图"+styled.replace("17","19"), source), "如图"+styled.replace("17","19"))
        self.assertEqual(norm("图图 17. 结果", source), "图图 17. 结果")

    def test_caption_period_is_removed_only_before_the_verified_source_number(self):
        from types import SimpleNamespace
        cap = SimpleNamespace(unicode="Fig. 13. Results.", layout_label="figure_caption")
        norm = runner._normalize_translated_punctuation
        text = "<style id='1'>图。</style> <style id='2'>13.</style> 结果。"
        self.assertEqual(norm(text, cap), text.replace("图。", "图"))
        self.assertEqual(norm("图。 130. 结果。", cap), "图。 130. 结果。")
        self.assertEqual(norm("图。 13. 结果。"), "图。 13. 结果。")
        self.assertEqual(norm("表。 13. 结果。", cap), "表。 13. 结果。")

    def test_ascii_comma_before_chinese_punctuation_is_removed(self) -> None:
        self.assertEqual(
            runner._normalize_translated_punctuation(
                "取值范围为[0, 1], ；值越接近1越好"
            ),
            "取值范围为[0, 1]；值越接近1越好",
        )
        self.assertEqual(
            runner._normalize_translated_punctuation("区间[0, 1], ，数值越高"),
            "区间[0, 1]，数值越高",
        )

    def test_decimals_citations_and_english_lists_keep_commas(self) -> None:
        for text in ("0.01 alerts", "[4, 7, 18]", "one, two, three", "1, 2, 3"):
            with self.subTest(text=text):
                self.assertEqual(runner._normalize_translated_punctuation(text), text)

    def test_duplicate_chinese_punctuation_is_collapsed(self) -> None:
        self.assertEqual(
            runner._normalize_translated_punctuation("区间[0, 1]，，其中"),
            "区间[0, 1]，其中",
        )
        self.assertEqual(
            runner._normalize_translated_punctuation("结论；；下一步"),
            "结论；下一步",
        )

    def test_non_string_values_pass_through(self) -> None:
        self.assertIsNone(runner._normalize_translated_punctuation(None))
        self.assertEqual(runner._normalize_translated_punctuation(""), "")


if __name__ == "__main__":
    unittest.main()
