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
    def test_superscript_footnote_cannot_join_the_first_measurement(self):
        from types import SimpleNamespace as NS
        note = NS(layout_label="abandon",unicode="7The 95% confidence interval")
        source = NS(unicode="{v1}The 95% confidence interval")
        fmt = runner._normalize_translated_punctuation
        self.assertEqual(fmt("{v1}95%置信区间",note,source),"{v1} 95%置信区间")
        self.assertEqual(fmt("{v1} 95%置信区间",note,source),"{v1} 95%置信区间")
        self.assertEqual(fmt("{v2}95%置信区间",note,source),"{v2}95%置信区间")
        self.assertEqual(fmt("{v1}90%的区间",note,source),"{v1}90%的区间")
        note.layout_label="plain text"
        self.assertEqual(fmt("{v1}95%置信区间",note,source),"{v1}95%置信区间")

    def test_confirmed_caption_keeps_a_dropped_label_without_duplicating_a_number(self):
        from types import SimpleNamespace
        fmt = runner._normalize_translated_punctuation
        caption = SimpleNamespace(layout_label="figure_caption",unicode="Figure 12. Examples in two groups")
        self.assertEqual(fmt("两组示例",caption),"图 12：两组示例")
        for value in ("图 12：两组示例", "表 12. 两组示例", "图 13. 两组示例", "{v3}两组示例",
                      "<style id='1'>图</style>12. 两组示例"):
            self.assertEqual(fmt(value,caption),value)
        caption.layout_label = "plain text"
        self.assertEqual(fmt("两组示例",caption),"两组示例")

    def test_parameter_condition_and_its_result_remain_distinguishable(self):
        from types import SimpleNamespace
        original = SimpleNamespace(unicode="We use 16 for the N = 2 and 32 for N = 4.")
        prompt = SimpleNamespace(unicode="We use 16 for the {v2}and 32 for {v3}.")
        text = "我们使用{v2}为 16，{v3}为32。"
        norm = runner._normalize_translated_punctuation
        output = norm(text, original, prompt)
        self.assertEqual(output, "我们使用{v2}时为 16，{v3}时为32。")
        self.assertEqual(norm(output, original, prompt), output)
        self.assertEqual(norm("{v2}为32。", original, prompt), "{v2}为32。")
        self.assertEqual(norm(text, SimpleNamespace(unicode="Use 16 for the experiment."), prompt),text)

    def test_enumeration_comma_and_sentence_comma_do_not_stack_after_a_formula(self):
        norm = runner._normalize_translated_punctuation
        self.assertEqual(norm("定义为{v1}、，其中 x 表示权重。"),"定义为{v1}，其中 x 表示权重。")
        self.assertEqual(norm("定义为{v1}，、其中 x 表示权重。"),"定义为{v1}，其中 x 表示权重。")
        self.assertEqual(norm("第一项、第二项，以及第三项"),"第一项、第二项，以及第三项")

    def test_numbered_caption_tag_and_technical_name_have_a_visible_boundary(self):
        from types import SimpleNamespace
        p=SimpleNamespace(layout_label="table_caption",unicode="TABLE III MEASUREMENTS OF TEST GROUPS")
        for tag in ("表 III", "<style id='1'>表 III</style>"):
            self.assertEqual(runner._normalize_translated_punctuation(tag+"FT 数据集",p),tag+"：FT 数据集")
            self.assertEqual(runner._normalize_translated_punctuation(tag+"：数据集",p),tag+"：数据集")
        self.assertEqual(runner._normalize_translated_punctuation("表 IV 测试流程",p),"表 IV 测试流程")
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
