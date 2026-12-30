"""术语/标识符原样返回的回归测试。

覆盖 2026-10-20T16-59-45-017Z-GRASRNS3 日志中补译后仍被误判的四段
（F1、Adaboost、http、https），普通句子与常见标题词的反例，
table_header 中通用表头必须翻译、术语与标识符仍可保留的规则，
以及全大写变体、正文单 token 收紧和主译/补译调用点 layout_label 的回归。
"""

from __future__ import annotations

import ast
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace


RUNNER_PATH = (
    Path(__file__).parents[1] / "addon" / "content" / "python" / "ztf_babeldoc_runner.py"
)
SPEC = importlib.util.spec_from_file_location("ztf_babeldoc_runner", RUNNER_PATH)
assert SPEC is not None and SPEC.loader is not None
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class TermVerbatimTest(unittest.TestCase):
    def test_positive_ranges_and_dataset_subsets_are_not_metric_swaps(self):
        expected = runner._percentages("10% 至 20%")
        for text in ("10%-20%", "10%–20%", "10% - 20%", "10%—20%"):
            self.assertEqual(runner._percentages(text), expected)
        self.assertNotEqual(runner._percentages("Loss was -20%."), runner._percentages("20%"))
        result = runner.validate_translation_output(
            "We trained on 10% of the dataset.", "我们在10%数据集上训练。",
            {"layout_label":"plain text"}, len)
        self.assertTrue(result["usable"],result)

    def test_visible_reference_year_is_mandatory_before_an_equation(self):
        for text in ("We get the following result (Holder 1950):",
                     "We get the following result (Holder <style id='1'>1950</style>):"):
            answer = "可得以下结论（Holder 1950）：" if "<style" not in text else "可得以下结论（Holder <style id='1'>1950</style>）："
            def check(x):
                return runner.validate_translation_output(text, x, {"layout_label":"plain text"},len)
            self.assertTrue(check(answer)["usable"])
            self.assertEqual(check(answer.replace("1950","1951"))["checks"]["missing_reference_years"],1)
        self.assertFalse(runner._reference_years("From 1960 to 2020, no formal change occurred."))

    def test_metric_and_dataset_cannot_swap_roles_while_counts_stay_equal(self):
        src = "We reached 72.5% accuracy and an F1-score of 0.694 on DATA2024."
        def check(text):
            return runner.validate_translation_output(src,text,{"layout_label":"plain text"},len)
        self.assertTrue(check("在 DATA2024 数据集上，准确率为 72.5%，F1 得分为 0.694。")["usable"])
        for x in ("在 0.694 数据集上的 F1 得分为 DATA2024，准确率为72.5%。",
                  "在72.5%数据集上的准确率为0.694，F1 为 DATA2024。"):
            self.assertTrue(check(x)["checks"]["metric_mismatch"])

    def test_repeated_fractional_scores_survive_paragraph_repair(self):
        src = "The baseline reached 70.84% with an F1-score of 0.694 and the other F1 was 0.694."
        def check(text):
            return runner.validate_translation_output(src, text, {"layout_label":"plain text"}, len)
        good = "基线达到70.84%，F1分数为0.694，另一组的F1也为0.6940。"
        self.assertTrue(check(good)["usable"])
        for output in (good.replace("0.6940", "0.649"), "基线达到70.84%，另一组为0.694。"):
            result = check(output)
            self.assertFalse(result["usable"])
            self.assertEqual(result["checks"]["missing_decimals"], 1)
        self.assertFalse(runner._decimal_scores("v0.12.1 in section 3.1.2, 0.23 million and 0.25%."))
        self.assertNotEqual(runner._decimal_scores("r = -0.321."), runner._decimal_scores("相关性为0.321。"))

    def test_numbered_byline_and_numbered_affiliation_sheet_are_not_translation_batches(self):
        names="Anna Zhang,1,2,3∗ Pedro van der Meer,1,2,4,5 Jose ́ Lopez1,2,4"
        institutes=("1Independent Researcher, London, UK 2Department of Computing, North University, USA "
                    "3Center for Information, Coast University 4Institute of Design, South University "
                    "5Data Science Lab, Northern Institute. contact@example.org")
        symbols="∗The University of Example, Australia"
        for line in (names,institutes,symbols):
            para=SimpleNamespace(layout_label="plain text",unicode=line)
            self.assertTrue(runner._is_first_page_author_block(para,0),line)
            self.assertFalse(runner._is_first_page_author_block(para,1))
            para.unicode+=" We describe our methods below."
            self.assertFalse(runner._is_first_page_author_block(para,0))
        for text in ("University data were collected from three cities.",
                     "Table 1,2,3 lists Dataset 1,2,3 and Experiments 3,4,5.",
                     "2 Training parts and 3 Evaluation options"):
            self.assertFalse(runner._is_first_page_author_block(SimpleNamespace(unicode=text),0))

    def test_verified_continuation_name_is_also_preserved_during_writeback(self):
        def forbidden():
            self.fail("A verified name should keep its original glyphs.")
        self.assertEqual(runner._apply_translation_output("PyArray.","PyArray。",forbidden,
                                                         kept_verbatim=True),("kept_verbatim",False))
        self.assertEqual(runner._apply_translation_output("Methods.","方法。",lambda:42),
                         ("translated",42))

    def test_citation_footer_and_proper_name_on_a_continued_line_keep_the_original(self):
        row=SimpleNamespace(unicode="Sanchez 2015).",layout_label="abandon")
        self.assertTrue(runner._paragraph_is_marginal_or_stamp(row,None))
        row.unicode="See Sanchez 2015)."
        self.assertFalse(runner._paragraph_is_marginal_or_stamp(row,None))
        for output in ("Matplotlib。","Matplotlib."):
            meta={"fragment_id":"u","fragment_part":"second","layout_label":"text"}
            accepted=runner.validate_translation_output("Matplotlib.",output,meta,lambda _:4)
            self.assertTrue(accepted["usable"])
            self.assertTrue(accepted["checks"]["kept_verbatim"])
            for word in ("Methods.","ecosystem."):
                res=runner.validate_translation_output(word,word,meta,lambda _:4)
                self.assertFalse(res["checks"]["kept_verbatim"])

    def test_reference_notes_and_standalone_methods_after_a_bibliography(self):
        def row(text,label="plain text"):
            return SimpleNamespace(unicode=text,layout_label=label)
        before=row("References and notes for this model are shown below.")
        head=row("References and Notes","title")
        refs=[row("1. A. Writer (2011) Results."),row("Methods"),
              row("2. B. Artist (2010) Other Methods.")]
        end=row("Methods","title")
        doc=SimpleNamespace(page=[SimpleNamespace(pdf_paragraph=[before,head,*refs,end,row("We used two sources.")])])
        self.assertEqual(runner.collect_reference_paragraph_ids(doc,False),{id(r)for r in (head,*refs)})
        self.assertEqual(runner.collect_reference_paragraph_ids(doc,True),set())
        for heading in ("Online Methods","Materials and Methods","Author contributions",
                        "Data availability","Supporting information","Funding","Ethics declarations"):
            end.unicode=heading
            self.assertNotIn(id(end),runner.collect_reference_paragraph_ids(doc,False))

    def test_program_examples_retain_syntax_without_hiding_a_sentence_about_imports(self):
        for value in (
            "from palette . tool import (Read, Store, ) a = Read (12) b = Store(a)",
            "f(x_local) # returns a table f(x_distr) # returns a graph",
            "(cid:136) R (lm()): y ~ a + b. (cid:136) SAS (PROC GLM): y = a + b.",
            "• R (lm()): y ~ x + b. • Stata (regress): y x b c#d.",
        ):
            self.assertTrue(runner._literal_training_example(value),value)
        for value in ("We use f(x_local) and f(test) in this example.",
                      "from this source import errors can arise when filenames change.",
                      "In R (lm()): the label y ~ x is an example.",
                      "from tools import read to see how this value is used."):
            self.assertFalse(runner._literal_training_example(value),value)

    def test_equations_and_symbol_sequences_have_no_sentence_to_translate(self):
        for text in ("METRIC-A = argmaxi METRIC-A(ri,s)", "F(x) = argmin x D(a,x)",
                     "1 C(4,2) = 4!/(2!*2!) = 6.", "X: [A B C D] Y1: [A B E F] Y2: [G D B C]"):
            self.assertTrue(runner._literal_training_example(text),text)
            self.assertFalse(runner._literal_training_example(text+" Here is a sentence."),text)
        for text in ("The loss = argmax score for our models.", "A: [the authors report] B: [a mistake]",
                     "We see that C(4,2) = 6.", "Training pipeline: [A B C]"):
            self.assertFalse(runner._literal_training_example(text),text)

    def test_symbol_affiliations_keep_the_complete_author_list_on_the_first_page(self):
        row=SimpleNamespace(unicode="Aria Yang∗, Salem A. Park†, Jeong Kim∗, Lee Mei‡")
        self.assertTrue(runner._is_first_page_author_block(row,0))
        self.assertFalse(runner._is_first_page_author_block(row,3))
        for text in ("Model Design∗, Results and Method†",
                     "Ada Wong∗, methods in analysis†", "Aria Yang, Salem Park"):
            self.assertFalse(runner._is_first_page_author_block(SimpleNamespace(unicode=text),0))

    def test_continuation_must_not_collapse_a_clause_to_punctuation(self):
        item={"fragment_id":"s","fragment_part":"second","layout_label":"text"}
        source="evaluation under the conditions of our first experiment."
        for answer in ("。","；","..."):
            self.assertFalse(runner.validate_translation_output(source,answer,item,len)["usable"])
        self.assertTrue(runner.validate_translation_output(source,"按照第一个实验的条件进行评估。",item,len)["usable"])
        self.assertTrue(runner.validate_translation_output("2018.","2018。",item,len)["usable"])
        self.assertFalse(runner.validate_translation_output("approaches.","。",{},lambda _:3)["usable"])
        self.assertFalse(runner.validate_translation_output("collection.","。",item,lambda _:3)["usable"])

    def test_rejoin_a_proved_magnitude_and_uppercase_unit(self):
        text="Model A requires 3.6 billionFLOPs, with 25 millionMACs per image."
        self.assertEqual(runner._technical_spacing(text),"Model A requires 3.6 billion FLOPs, with 25 million MACs per image.")
        for example in ("millionaire", "1 millionRecords", "1 billionth", "Cost 12 billion points"):
            self.assertEqual(runner._technical_spacing(example),example)

    def test_delayed_graphics_instructions_are_materialized_before_tokenizing(self):
        guards=runner._style_guards()
        class Deferred:
            def __init__(self,value):
                self.value=value
            def __str__(self):
                return self.value
        self.assertTrue(guards._plain_black(Deferred("0 g 0 G")))
        self.assertFalse(guards._plain_black(Deferred("0 0 1 rg")))
        self.assertFalse(guards._plain_black(Deferred("0 g 1 w")))
    def test_unnamed_numbered_bibliography_stays_out_of_the_model(self):
        def p(text,label="plain text"):
            return SimpleNamespace(unicode=text,layout_label=label)
        body=p("We compare three systems [1], [2] and [3] and include [4].")
        final=p("We thank our collaborators.")
        entries = [f"[{i}] J. Example, P. Reader, Journal volume 5, 22 ({2000+i})."
                   for i in range(1,7)]
        authors = p("N. Smith,78 J. Lee,98 W. Garcia,98 X. Doe,1 and P. Zhang.1")
        head=p("Appendix A. Measurements","title")
        appendix=p("We define the measures used for each dataset.")
        for refs in ([p(" ".join(entries))], [p(s) for s in entries]):
            doc=SimpleNamespace(page=[SimpleNamespace(pdf_paragraph=[body]),
                                      SimpleNamespace(pdf_paragraph=[final,*refs,authors]),
                                      SimpleNamespace(pdf_paragraph=[head,appendix])])
            self.assertEqual(runner.collect_reference_paragraph_ids(doc, False),
                             {id(t)for t in [*refs,authors]})
            self.assertFalse(runner.collect_reference_paragraph_ids(doc, True))
        claims=[p(f"[{i}] We used the model built in 2024 for the following reason.") for i in range(1,6)]
        control=SimpleNamespace(page=[SimpleNamespace(pdf_paragraph=[body]),SimpleNamespace(pdf_paragraph=claims)])
        self.assertFalse(runner.collect_reference_paragraph_ids(control,False))

    def test_caption_after_bibliography_and_short_bylines_near_an_email(self):
        def p(text, label="plain text"):
            return SimpleNamespace(unicode=text,layout_label=label)
        ref=p("[19] A. Young. 2018. A study.")
        figure=p("Figure 4: A closer view of the resulting data.","figure_caption")
        doc=SimpleNamespace(page=[SimpleNamespace(pdf_paragraph=[p("References","title"),ref]),
                                  SimpleNamespace(pdf_paragraph=[figure])])
        ids=runner.collect_reference_paragraph_ids(doc, False)
        self.assertIn(id(ref),ids)
        self.assertNotIn(id(figure),ids)
        self.assertTrue(runner._is_first_page_author_block(p("Alan George∗","title"),0))
        for text in ("Normal Title", "Related Work", "INTRODUCTION", "Method*"):
            self.assertFalse(runner._is_first_page_author_block(p(text,"title"),0))

    def test_appendix_letter_after_citations_needs_a_heading_not_an_author(self):
        for heading in ["A Further Findings","A.2 Supplementary Details","B Method Settings","C.1.1 Extra examples"]:
            ref=SimpleNamespace(layout_label="title",unicode="References")
            name=SimpleNamespace(layout_label="plain text",unicode="A Smith and B Jones. A new method. 2024")
            a=SimpleNamespace(layout_label="title",unicode=heading)
            body=SimpleNamespace(layout_label="plain text",unicode="Here we describe the additional experiments.")
            doc=SimpleNamespace(page=[SimpleNamespace(pdf_paragraph=[ref,name]),SimpleNamespace(pdf_paragraph=[a,body])])
            self.assertEqual(runner.collect_reference_paragraph_ids(doc,False),{id(name),id(ref)})

    def test_biography_paragraph_after_an_unlabelled_list_of_references(self):
        title=SimpleNamespace(layout_label="title",unicode="References")
        ref=SimpleNamespace(layout_label="plain text",unicode="J. Hall. Transactions of the IEEE, 2024.")
        bio=SimpleNamespace(layout_label="plain text",unicode="Julie Hall (Member, IEEE) received the Ph.D. degree from the University of Iowa.")
        doc=SimpleNamespace(page=[SimpleNamespace(pdf_paragraph=[title,ref,bio])])
        self.assertEqual(runner.collect_reference_paragraph_ids(doc,False),{id(ref),id(title)})

    def test_decimal_stop_is_corrected_only_for_the_same_source_value(self):
        plain=SimpleNamespace(unicode="The final figure was 0.43, not 0.17.")
        for a,b in [
            ("检出率为 0。43。","检出率为 0.43。"),
            ("比例为0。样本43个。","比例为0。样本43个。"),
            ("达到了0。42秒后结束。","达到了0。42秒后结束。"),
            ("为<style id='2'>0</style><style id='4'>。</style>43。",
             "为<style id='2'>0</style><style id='4'>.</style>43。")]:
            self.assertEqual(runner._normalize_translated_punctuation(a,plain),b)

    def test_ieee_byline_and_recommended_citation_are_specific_to_cover_matter(self):
        for text in ("Abe Black, Student Member, IEEE, Lee Green, Member, IEEE",
                     "Tim White1†, StudentMember, IEEE, Lee Green2†, Fellow, IEEE",
                     "Jim Black, William Young. Research in Systems. Proceedings of the Test Conference, "
                     "2022, pp. 14-33. ⟨10.1007/978-3-030-11111-8_5⟩"):
            obj=SimpleNamespace(unicode=text,layout_label="plain text")
            self.assertTrue(runner._is_first_page_author_block(obj,0),text)
            self.assertFalse(runner._is_first_page_author_block(obj,2))
        for text in ("The IEEE Member, IEEE, will be selected by Jane Doe and John Smith.",
                     "Our new model improves on the results from 2022, pp. 21. See 10.1109/test.12"):
            obj=SimpleNamespace(unicode=text,layout_label="plain text")
            self.assertFalse(runner._is_first_page_author_block(obj,0),text)

    def test_marked_heading_that_contains_only_an_identifier_can_be_preserved(self):
        self.assertTrue(self.validate("<style id='2'>B. </style>ARC<style id='4'>-</style>ML")["usable"])
        self.assertFalse(self.validate("B. METHODS")["usable"])
        self.assertFalse(self.validate("B. Results of ARC-ML")["usable"])

    def test_standalone_reference_url_and_timestamp_example_stay_literal(self):
        self.assertTrue(runner._literal_training_example("https://example.org/reports-1234v1"))
        self.assertTrue(runner._literal_training_example("DOI: 10.9999/Study.5.2022"))
        self.assertFalse(runner._literal_training_example("DOI: 10.9999/Study.5.2022 is our latest article."))
        self.assertFalse(runner._literal_training_example("https://example.org/ provides test examples."))
        self.assertTrue(runner._literal_training_example("15:45:30.347074IP 192.0.2.8.name > 192.0.2.3: details"))
        self.assertFalse(runner._literal_training_example("The event happened at 15:45:30.347074IP 192.0.2.8."))
    def test_numbered_affiliations_with_a_shared_email_list_are_one_byline(self):
        block = ("1Institute of Engineering, National Academy of Sciences, Shanghai, China "
                 "2School of Computing, University of Engineering, Beijing, China "
                 "{alice, ben, chen, delia, eric}@example.edu")
        p = SimpleNamespace(unicode=block,layout_label="plain text")
        self.assertTrue(runner._is_first_page_author_block(p, 0))
        self.assertFalse(runner._is_first_page_author_block(p, 1))
        p.unicode = block.replace("Beijing, China", "Beijing. We report the results of a new study.")
        self.assertFalse(runner._is_first_page_author_block(p, 0))

    def test_fullwidth_colon_after_standalone_acronym_is_not_a_translation(self):
        def check(x):
            return runner.validate_translation_output(x+":", x+"：", {"layout_label":"title"}, len)
        self.assertTrue(check("GNN")["checks"]["kept_verbatim"])
        self.assertFalse(check("METHOD")["checks"]["kept_verbatim"])

    def test_decimal_latency_and_its_unit_have_to_stay_paired(self):
        source = "Mean delay was 1.73ms, versus 0.13 ms, 0.12 ms and 0.09 ms."
        good = "平均时间为 1.73 毫秒，另外三组为 0.13、0.12 和 0.09 毫秒。"
        for result in (good, good.replace("1.73 毫秒", "1.730ms")):
            check = runner.validate_translation_output(source,result,{"layout_label":"plain text"},len)
            self.assertTrue(check["usable"], check)
        for result in (good.replace("1.73 毫秒", "1 秒 73 毫秒"),
                       good.replace("1.73 毫秒", "1.73 秒"), good.replace("0.12", "0.13")):
            check = runner.validate_translation_output(source,result,{"layout_label":"plain text"},len)
            self.assertFalse(check["usable"], check)
            self.assertGreater(check["checks"]["missing_units"],0)

    def test_numeric_symbol_must_keep_attached_suffixes_in_the_correct_order(self):
        source = "We obtained {v1}M groups, including {v2}% of the windows."
        check = runner._quantity_anchors
        baseline = check(source)
        self.assertTrue(baseline)
        self.assertEqual(baseline,check("得到 {v1} M 组，包含 {v2}％ 的所有窗口。"))
        self.assertNotEqual(baseline,check("得到 {v1} 组，包含 {v2}％ 的所有窗口。"))
        self.assertNotEqual(baseline,check("得到 {v2} M 组，包含 {v1}％ 的所有窗口。"))
        self.assertFalse(check("Section {v4}Method. Train for {v6}steps."))
        self.assertEqual(check("Delay 1<style id='1'>.</style>73ms"),check("延时 1.73 毫秒"))

    def test_percentages_are_checked_per_paragraph_with_multiplicity(self):
        self.assertTrue(runner._literal_training_example("IF IsValid(value) AND HasData(row) THEN ACCEPT"))
        self.assertFalse(runner._literal_training_example("If validation fails, then the entire manuscript is rejected."))
        self.assertTrue(runner._literal_training_example(
            "Input: Training set {x}. Output: Labels y. 1: initialize 2: for k = 1..K do "
            "3: compute f(x) 4: end for 5: return y"))
        self.assertFalse(runner._literal_training_example("Input: Training data. Output: A prediction with a short explanation."))
        self.assertTrue(runner._literal_training_example(
            "1https://site.example/scores/2015/ and http://data.example/#benchmark."))
        self.assertFalse(runner._literal_training_example(
            "1https://site.example/ and our new results are discussed at https://lab.example/"))
        src = "Groups achieved 72.50% and 27.5%, the second group again reached 27.5%."
        def check(text):
            return runner.validate_translation_output(src, text, {"layout_label":"plain text"}, len)
        good = "两组分别达到 72.5％ 和 27.50 %，第二组再次达到 27.5%。"
        self.assertTrue(check(good)["usable"])
        for text in ("两组均取得进展，第二组也再次达到这个结果。", good.replace("27.50 %", "27.6%")):
            result = check(text)
            self.assertFalse(result["usable"])
            self.assertGreater(result["checks"]["missing_percentages"], 0)
        self.assertEqual(runner._percentages("See <style id='3'>17</style>. The rate is -4.7 %."),
                         runner._percentages("参见 17，比例为 −4.70％。"))
        self.assertNotEqual(runner._percentages("Loss -4.7%"), runner._percentages("4.7%"))
        self.assertEqual(runner._percentages("An absolute 7.7% point gain"),
                         runner._percentages("绝对提升 7.7 个百分点"))

    def test_acronym_headings_and_literal_pairs_are_not_english_prose(self):
        for value in ("3.1 SQuAD v2.0","4.2 AbCDe v1.1"):
            self.assertTrue(self.validate(value)["usable"])
        for text in ("2.5 Results v2.0","4.5 Accuracy of SQuAD v2.0"):
            self.assertFalse(self.validate(text)["usable"])
        literal="Input = [CLS] bring [MASK] home [SEP] Label = A"
        self.assertTrue(runner._literal_training_example(literal))
        self.assertTrue(runner._literal_training_example(
            "2024-01-12 09:31:22.400 INFO app.Reader$Pool: task 482 returned 6 bytes"))
        self.assertFalse(runner._literal_training_example(
            "Our 2024-01-12 09:31:22 INFO app.Reader: test only appears in the raw logs."))
        self.assertFalse(runner._literal_training_example("2024-01-12 09:31:22 the data reveal an increase."))
        for text in ("Input = measurements are different", "We use "+literal,
                     "The [MASK] token is placed before [SEP]."):
            self.assertFalse(runner._literal_training_example(text))

    def test_proceedings_footer_needs_both_geometry_and_publication_evidence(self):
        page=SimpleNamespace(cropbox=SimpleNamespace(box=SimpleNamespace(y=0, y2=800)))
        p=SimpleNamespace(box=SimpleNamespace(y=22,y2=58),layout_label="abandon")
        p.unicode="Published by the Society for Scientific Reports"
        self.assertTrue(runner._paragraph_is_marginal_or_stamp(p,page))
        p.unicode="Published by the society in 2022, this dataset is now used to test several hypotheses."
        self.assertFalse(runner._paragraph_is_marginal_or_stamp(p,page))
        for text in ("401 Proceedings of the conference 2023, pages 401–408. City",
                     "Workshop on Speech 2022 New York Copyright held by authors."):
            p.unicode=text
            self.assertTrue(runner._paragraph_is_marginal_or_stamp(p,page))
        p.unicode="Proceedings of these meetings have grown by 20 percent in 2021."
        self.assertFalse(runner._paragraph_is_marginal_or_stamp(p,page))
        p.unicode="Proceedings of the conference 2023, pages 401–420."
        p.box.y2=200
        self.assertFalse(runner._paragraph_is_marginal_or_stamp(p,page))
    def validate(
        self, source: str, translated: str | None = None, layout_label: str = "title"
    ):
        return runner.validate_translation_output(
            source,
            source if translated is None else translated,
            {"layout_label": layout_label},
            len,
        )

    def assert_kept(self, source: str, layout_label: str) -> dict:
        self.assertTrue(runner._term_like_source(source, layout_label))
        result = self.validate(source, layout_label=layout_label)
        self.assertIs(result["usable"], True)
        self.assertIs(result["checks"]["kept_verbatim"], True)
        self.assertIs(result["checks"]["identical_english"], False)
        return result

    def assert_must_translate(self, source: str, layout_label: str) -> dict:
        self.assertFalse(runner._term_like_source(source, layout_label))
        result = self.validate(source, layout_label=layout_label)
        self.assertIs(result["usable"], False)
        self.assertIs(result["checks"]["kept_verbatim"], False)
        self.assertIs(result["checks"]["identical_english"], True)
        return result

    def test_user_logged_terms_keep_the_original(self) -> None:
        # F1/http/https are tight identifiers, so any layout label may keep them.
        for term in ("F1", "http", "https"):
            with self.subTest(term=term):
                self.assertTrue(runner._term_like_source(term))
                self.assert_kept(term, "title")
        # Adaboost is a loose single-word term: only table roles keep it.
        self.assertFalse(runner._term_like_source("Adaboost", "title"))
        self.assert_kept("Adaboost", "table_header")

    def test_titles_must_translate(self) -> None:
        # Regression from HEAD: the loose single-word/all-caps fallback let
        # these titles through as kept_verbatim.
        for word in (
            "Security",
            "Overview",
            "Analysis",
            "Method",
            "Result",
            "Evaluation",
            "Performance",
            "Dataset",
            "Model",
            "Data",
            "System",
            "Approach",
            "Framework",
            "Experiments",
            "MACHINE LEARNING",
        ):
            with self.subTest(word=word):
                self.assert_must_translate(word, "title")
                self.assertFalse(runner._term_like_source(word, "heading"))
        result = runner.validate_translation_output(
            "Method", "Method", {"layout_label": "title"}, len
        )
        self.assertIs(result["usable"], False)

    def test_all_caps_variants_do_not_bypass_translation_rules(self) -> None:
        # 全大写快捷曾先于表头黑名单和标题词表执行，YEAR/METHOD 等被当成
        # 缩写保留；规则顺序调整后这些通用表头/标题必须翻译。
        for word in ("YEAR", "TITLE", "METHOD", "TASK", "RANK", "NUMBER"):
            with self.subTest(layout="table_header", word=word):
                self.assert_must_translate(word, "table_header")
        for word in (
            "METHOD",
            "RESULT",
            "YEAR",
            "TITLE",
            "TASK",
            "RANK",
            "NUMBER",
        ):
            with self.subTest(layout="title", word=word):
                self.assert_must_translate(word, "title")
        result = runner.validate_translation_output(
            "METHOD", "METHOD", {"layout_label": "title"}, len
        )
        self.assertIs(result["usable"], False)

    def test_ordinary_sentences_still_fail(self) -> None:
        for sentence in ("of the system", "Our method is accurate."):
            with self.subTest(sentence=sentence):
                self.assertFalse(runner._term_like_source(sentence))
                result = self.validate(sentence, layout_label="text")
                self.assertIs(result["usable"], False)
                self.assertIs(result["checks"]["identical_english"], True)

    def test_common_title_words_are_not_terms(self) -> None:
        for word in (
            "Abstract",
            "Introduction",
            "Conclusion",
            "Keywords",
            "References",
            "Acknowledgements",
            "Appendix",
            "Table",
            "Figure",
            "Section",
            "Results",
            "Discussion",
            "Methods",
            "CONCLUSION",
        ):
            with self.subTest(word=word):
                self.assertFalse(runner._term_like_source(word))
        result = self.validate("Conclusion")
        self.assertIs(result["usable"], False)
        self.assertIs(result["checks"]["identical_english"], True)

    def test_table_header_common_words_must_translate(self) -> None:
        for word in (
            "Label",
            "Labels",
            "Feature",
            "Features",
            "Weight",
            "Network",
            "Traffic",
            "Email",
            "Browser",
            "Other",
            "Method",
            "Precision",
            "Recall",
            "Accuracy",
            "Year",
            "Title",
            "Authors",
            "Number",
            "Task",
            "Rank",
            "NETWORK TRAFFIC",
            "Date",
            "Pages",
            "Volume",
            "Issue",
            "Journal",
            "Conference",
            "Booktitle",
            "Publisher",
            "Address",
            "Edition",
            "Chapter",
            "Section",
            "Figure",
            "Note",
            "Machine Learning",
            "Attack Type",
            "Time",
            "Day",
            "Hour",
            "Percentage",
        ):
            with self.subTest(word=word):
                self.assert_must_translate(word, "table_header")
        self.assertFalse(
            runner._verbatim_echo_allowed("Label", "Label", "table_header")
        )

    def test_marked_table_headers_must_translate(self) -> None:
        # 表头常带显著性/脚注标记（*、†、‡、#）。整串匹配前必须剥离标记，
        # 否则 Method* 等会落入单首字母大写的宽松回退，未翻译却计为保留；
        # ztf_table_headers 会把这些列标题送译。
        for word in ("Method*", "YEAR*", "Label*", "Recall*", "Feature*"):
            with self.subTest(word=word):
                self.assert_must_translate(word, "table_header")
        for word in ("Method†", "Label‡", "Recall#"):
            with self.subTest(word=word):
                self.assertFalse(runner._term_like_source(word, "table_header"))
        # 专名剥离标记后仍是术语，可以在表格角色中保留。
        self.assert_kept("Adaboost*", "table_header")

    def test_numeric_values_are_not_untranslated(self) -> None:
        # 数值、百分比与区间不需要翻译，回显不算失败；小数点不能把
        # "12.7%"、"0.912" 判成句子标点。
        for value in ("12.7%", "0.912", "1,024", "3–5", "±0.3", "0.5"):
            with self.subTest(value=value):
                self.assertIs(runner._term_like_source(value, "body"), True)
                self.assert_kept(value, "body")
        result = runner.validate_translation_output(
            "12.7%", "12.7%", {"layout_label": "body"}, len
        )
        self.assertIs(result["usable"], True)
        self.assertIs(result["checks"]["kept_verbatim"], True)
        self.assertIs(result["checks"]["identical_english"], False)
        # 数字标题同样不需要翻译。
        self.assert_kept("12.7%", "title")
        # 数值规则不得放过普通句子或“数字 + 英文单词”。
        for sentence in ("of the system", "5 models"):
            with self.subTest(sentence=sentence):
                self.assertFalse(runner._term_like_source(sentence, "body"))

    def test_table_header_identifiers_keep_the_original(self) -> None:
        # Tight identifiers/abbreviations win over the header blacklist; only
        # the loose single-word fallback is filtered by it.
        for term in (
            "Adaboost",
            "SECOND",
            "Swin",
            "F1",
            "http",
            "https",
            "AUC",
            "TP",
        ):
            with self.subTest(term=term):
                self.assertTrue(runner._term_like_source(term, "table_header"))
        self.assert_kept("Adaboost", "table_header")
        self.assert_kept("SECOND", "table_header")
        self.assert_kept("Swin", "table_header")
        self.assert_kept("AUC", "table_header")
        self.assert_kept("TP", "table_header")

    def test_tight_identifiers_work_in_body(self) -> None:
        for term in ("http", "https", "F1", "CIC-IDS-2017", "IEEE 754"):
            with self.subTest(term=term):
                self.assertTrue(runner._term_like_source(term, "body"))
                self.assert_kept(term, "body")
        # Loose fallback (single capitalized short word) is not allowed here.
        self.assertFalse(runner._term_like_source("Security", "body"))

    def test_body_single_word_ordinary_english_must_translate(self) -> None:
        # 正文单 token 兜底曾直接返回 True，Security/Adaboost 被当成保留；
        # 现在只允许中文、链接/邮箱或 _term_like_source 认可的术语。
        for word in ("Security", "Adaboost"):
            with self.subTest(word=word):
                self.assertFalse(runner._term_like_source(word, "body"))
                result = self.validate(word, layout_label="body")
                self.assertIs(result["usable"], False)
                self.assertIs(result["checks"]["identical_english"], True)
        result = runner.validate_translation_output(
            "Security", "Security", {"layout_label": "body"}, len
        )
        self.assertIs(result["usable"], False)

    def test_digit_shortcut_requires_no_ordinary_words(self) -> None:
        # “含数字”不能单独作为术语证据，否则 "5 models" 会被原样保留。
        self.assertFalse(runner._term_like_source("5 models", "body"))
        result = self.validate("5 models", layout_label="body")
        self.assertIs(result["usable"], False)
        self.assertIs(result["checks"]["identical_english"], True)

    def test_repair_verbatim_echo_uses_layout_label(self) -> None:
        # The main and repair passes share _verbatim_echo_allowed; a table
        # header must not be kept just because its repair label was dropped.
        self.assertFalse(
            runner._verbatim_echo_allowed("Label", "Label", "table_header")
        )
        self.assertFalse(
            runner._verbatim_echo_allowed("Year", "Year", "table_header")
        )
        # 这些用例捕获主译/补译调用点把 layout_label 传空的回归：没有版式
        # 上下文时，表格宽松回退与未知角色的短标签回退都不得生效。
        self.assertTrue(
            runner._verbatim_echo_allowed("Adaboost", "Adaboost", "table_header")
        )
        self.assertFalse(
            runner._verbatim_echo_allowed("Adaboost", "Adaboost", "")
        )
        self.assertFalse(
            runner._verbatim_echo_allowed("Label", "Label", "")
        )
        self.assertTrue(
            runner._verbatim_echo_allowed("SECOND", "SECOND", "table_header")
        )

    def test_verbatim_echo_call_sites_pass_layout_label(self) -> None:
        # 只测 helper 发现不了 runner 主译/补译调用点把 layout_label 置空；
        # 直接检查两处 _verbatim_echo_allowed 调用的第三个实参。
        source = RUNNER_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_verbatim_echo_allowed"
        ]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(len(call.args), 3)
            argument = ast.get_source_segment(source, call.args[2]) or ""
            self.assertIn("layout_label", argument)

    def test_repair_kept_verbatim_does_not_count_as_failure(self) -> None:
        request_state: dict[str, object] = {}
        policy = runner.TranslationPolicy()
        term = SimpleNamespace(layout_label="table_header", unicode="Adaboost")
        policy.record_failure(term, "provisional failure before its output arrived")
        self.assertEqual(policy.failed_paragraphs, 1)

        quality = self.validate("Adaboost", layout_label="table_header")
        self.assertIs(quality["checks"]["kept_verbatim"], True)
        runner._mark_paragraph_kept_verbatim(request_state, policy, term)

        self.assertEqual(policy.failed_paragraphs, 0)
        self.assertIsNone(policy.decision())
        self.assertEqual(request_state["kept_verbatim_paragraph_ids"], {id(term)})

    def test_chinese_output_is_a_translation_not_kept_verbatim(self) -> None:
        self.assertFalse(runner._term_like_source("中文"))
        result = self.validate("Adaboost", "Adaboost 算法")
        self.assertIs(result["usable"], True)
        self.assertIs(result["checks"]["kept_verbatim"], False)

    def test_identifier_shapes(self) -> None:
        for term in (
            "CIC-IDS-2017",
            "IEEE 754",
            "HTTP",
            "URL",
            "IDS",
            "api",
            "PDF",
            "AUC",
            "TP",
        ):
            with self.subTest(term=term):
                self.assertTrue(runner._term_like_source(term))
        for text in (
            "A Novel Method",
            "Precision",
            "F1.",
            "Design, implementation",
            "a" * 41,
        ):
            with self.subTest(text=text):
                self.assertFalse(runner._term_like_source(text))


if __name__ == "__main__":
    unittest.main()
