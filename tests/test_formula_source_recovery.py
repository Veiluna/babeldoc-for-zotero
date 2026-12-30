"""覆盖正常补丁入口中的正文恢复、公式保留及歧义拒绝；无网络请求。"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

if os.environ.get("ZTF_FORMULA_SOURCE_WORKER") == "1":
    ROOT = Path(__file__).resolve().parents[1]
    SPEC = importlib.util.spec_from_file_location(
        "formula_source_helper", ROOT / "addon/content/python/ztf_inline_formulas.py")
    helper = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(helper)

    # BabelDOC 导入会初始化 SQLite，仅将该测试的缓存隔离到临时目录。
    import babeldoc.const

    _asset_cache = babeldoc.const.CACHE_FOLDER
    _cache = tempfile.TemporaryDirectory(prefix="formula-source-")
    babeldoc.const.CACHE_FOLDER = Path(_cache.name)
    from babeldoc.translator.cache import db

    babeldoc.const.CACHE_FOLDER = _asset_cache
    from babeldoc.format.pdf.document_il import (
        Box,
        Mediabox,
        Page,
        PageLayout,
        PdfCharacter,
        PdfLine,
        PdfParagraph,
        PdfParagraphComposition,
        PdfStyle,
        VisualBbox,
    )
    from babeldoc.format.pdf.document_il.midend.paragraph_finder import ParagraphFinder
    from babeldoc.format.pdf.document_il.utils.layout_helper import (
        build_layout_index,
        get_paragraph_unicode,
    )


    def tearDownModule():
        db.close()
        _cache.cleanup()


    def fixture(ambiguous=False, text="We further employ the semantic consistency loss"):
        chars = []
        for index, value in enumerate(text):
            # 模拟原样本：只有高字形的顶部约 1 pt 伸入上方独立公式框。
            height = 9 if value in "Wfhli " else 6
            chars.append(PdfCharacter(char_unicode=value, pdf_style=PdfStyle(font_id="body", font_size=10),
                box=Box(10 + index * 4, 20, 14 + index * 4, 30),
                visual_bbox=VisualBbox(Box(10 + index * 4, 20, 14 + index * 4, 20 + height)),
                xobj_id=1, vertical=False, render_order=index))
        # 同段行内变量及下标必须与正文一起保留，不能掉到相邻独立公式中。
        for value, size, y in (("𝑦", 10, 20), ("i", 7, 18)):
            x = 10 + len(chars) * 4
            chars.append(PdfCharacter(char_unicode=value, pdf_style=PdfStyle(font_id="math", font_size=size),
                box=Box(x, y, x + 4, y + size), visual_bbox=VisualBbox(Box(x, y, x + 4, y + 4)),
                xobj_id=1, vertical=False, render_order=len(chars)))
        formula = PdfCharacter(char_unicode="x", pdf_style=PdfStyle(font_id="math", font_size=10),
            box=Box(20, 35, 25, 45), visual_bbox=VisualBbox(Box(20, 35, 25, 43)),
            xobj_id=1, vertical=False, render_order=len(chars))
        layouts = [PageLayout(id=1, class_name="plain text", box=Box(0, 18, 210, 30)),
            PageLayout(id=2, class_name="isolate_formula", box=Box(0, 28, 210, 50))]
        if ambiguous:
            layouts.append(PageLayout(id=3, class_name="plain text", box=Box(0, 18, 210, 30)))
        return Page(page_number=4, mediabox=Mediabox(Box(0, 0, 220, 100)),
                    page_layout=layouts, pdf_character=chars + [formula]), chars, formula


    class FormulaSourceRecoveryTest(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            helper.install_inline_formula_patch()

        def group(self, page):
            finder = object.__new__(ParagraphFinder)
            index, mapping = build_layout_index(page)
            return finder._group_characters_into_paragraphs(page, index, mapping)

        def test_fallback_ends_and_different_height_title_fragments_keep_one_run(self):
            def sample(values):
                rows, source = [], []
                for zone, label, word, x, y in values:
                    pcs=[]
                    for j,letter in enumerate(word):
                        box=Box(x+5*j,y,x+5*j+5,y+10)
                        c=PdfCharacter(char_unicode=letter,box=box,visual_bbox=VisualBbox(box),
                                       pdf_style=PdfStyle(font_id="body",font_size=10),vertical=False,
                                       render_order=len(source)+1,xobj_id=1)
                        source.append(c)
                        pcs.append(PdfParagraphComposition(pdf_character=c))
                    rows.append(PdfParagraph(layout_label=label,layout_id=zone,
                                             pdf_paragraph_composition=pcs))
                return rows,source
            def values(rows):
                return ["".join(c.char_unicode for c in helper._composition_characters(
                    p.pdf_paragraph_composition)) for p in rows]
            from unittest.mock import Mock
            title=(1,"title","Long title",42,85)
            fragments=[(3,"plain text","Wearet",40,73),(1,"title","h",70,73),
                       (3,"plain text","an",75,73),(1,"title","kf",85,73),
                       (3,"plain text","u",95,73),(1,"title","l",100,73),(3,"plain text","to",108,73)]
            rows,source=sample([title,*fragments])
            helper._join_word_endings(Mock(),rows,source)
            self.assertEqual(values(rows),["Long title","Wearethankfulto"])
            self.assertEqual([id(c)for p in rows for c in helper._composition_characters(
                             p.pdf_paragraph_composition)],list(map(id,source)))
            rows,source=sample([(10,"fallback_line","Thevi",20,80),
                                (3,"plain text","sualizationisspeciﬁ",45,80),
                                (10,"fallback_line","c",140,80)])
            helper._join_word_endings(Mock(),rows,source)
            self.assertEqual(values(rows),["Thevisualizationisspeciﬁc"])
            rows,source=sample([title,(1,"title","T",40,73),(3,"plain text","omakethepoint",45,73)])
            rows[0].pdf_paragraph_composition.extend(rows.pop(1).pdf_paragraph_composition)
            helper._join_word_endings(Mock(),rows,source)
            self.assertEqual(values(rows),["Long title","Tomakethepoint"])
            for changes in (dict(xobj_id=3),dict(vertical=True),dict(formula_layout_id=1),
                            dict(pdf_style=PdfStyle(font_id="math",font_size=10))):
                rows,source=sample(fragments[:3])
                for key,value in changes.items():
                    setattr(source[6],key,value)
                helper._join_word_endings(Mock(),rows,source)
                self.assertEqual(values(rows),["Wearet","h","an"])

        def test_trailing_fallback_glyph_reunites_a_source_word_and_its_paragraph(self):
            letters = "classification"
            page, chars, _ = fixture(text=letters)
            page.pdf_character = chars[:-2]
            end = page.pdf_character[-1]
            page.page_layout = [
                PageLayout(id=1, class_name="plain text", box=Box(0, 15, end.box.x-.1, 31)),
                PageLayout(id=2, class_name="fallback_line", box=Box(8, 18, end.box.x2+2, 31)),
            ]
            for j, value in enumerate("next"):
                x = 10 + j * 4
                page.pdf_character.append(PdfCharacter(char_unicode=value,
                    pdf_style=PdfStyle(font_id="body", font_size=10),
                    box=Box(x, 16, x+4, 26), visual_bbox=VisualBbox(Box(x, 16, x+4, 20)),
                    xobj_id=1, vertical=False, render_order=len(page.pdf_character)))
            expected = list(page.pdf_character)
            paragraphs = self.group(page)
            self.assertEqual(len(paragraphs), 1)
            self.assertEqual(list(helper._composition_characters(paragraphs[0].pdf_paragraph_composition)), expected)

        def test_separate_table_label_or_math_symbol_cannot_extend_prose(self):
            for why in ("gap", "formula", "font", "xobject", "upper", "baseline"):
                page, chars, _ = fixture(text="classification")
                page.pdf_character = chars[:-2]
                end = page.pdf_character[-1]
                page.page_layout = [
                    PageLayout(id=1, class_name="plain text", box=Box(0, 15, end.box.x-.1, 31)),
                    PageLayout(id=2, class_name="fallback_line", box=Box(8, 15, end.box.x2+10, 32))]
                if why=="gap":
                    end.box.x+=4
                    end.box.x2+=4
                if why=="font": end.pdf_style.font_id="symbol"
                if why=="xobject": end.xobj_id=2
                if why=="upper": end.char_unicode="N"
                if why=="formula": end.formula_layout_id=9
                if why=="baseline": end.box.y+=3
                self.assertEqual(len(self.group(page)),2,why)

        def test_complete_sentence_is_restored_once_and_display_formula_stays(self):
            page, source, formula = fixture()
            paragraphs = self.group(page)
            recovered = [comp.pdf_character for p in paragraphs for comp in p.pdf_paragraph_composition]
            self.assertEqual(recovered, source)
            self.assertEqual(page.pdf_character, [formula])
            self.assertEqual(len({id(c) for c in recovered}), len(source))

        def test_ambiguous_prose_ownership_preserves_original_objects(self):
            page, source, formula = fixture(ambiguous=True)
            paragraphs = self.group(page)
            recovered = [comp.pdf_character for p in paragraphs for comp in p.pdf_paragraph_composition]
            self.assertEqual(recovered, [], "歧义段不能以残句形式送译")
            self.assertEqual(page.pdf_character, source + [formula], "整段连同行内字形保留且独立公式一次")
            self.assertEqual({id(c) for c in recovered + page.pdf_character},
                             {id(c) for c in source + [formula]})

        def test_contiguous_prefix_beyond_original_anchors_holds_entire_paragraph(self):
            for length in (8, 10):
                with self.subTest(length=length):
                    page, source, formula = fixture()
                    for index, char in enumerate(source):
                        if char.pdf_style.font_id == "body":
                            char.visual_bbox.box.y2 = 29 if index < length else 26
                    with self.assertLogs(helper._LOGGER, level="INFO") as captured:
                        paragraphs = self.group(page)
                    submitted = ["".join(c.pdf_character.char_unicode for c in p.pdf_paragraph_composition)
                                 for p in paragraphs]
                    self.assertEqual(submitted, [], "不能把连续缺口的近端拼成短句送译")
                    self.assertEqual(page.pdf_character, source + [formula])
                    events = [json.loads(row.split(":", 2)[2]) for row in captured.output]
                    self.assertEqual([(e["event"], e["page"], e["region"]) for e in events],
                                     [("formula_source_pending", 5, [10, 71, 206, 82])])

        def test_positioned_word_spaces_protect_the_full_source_prefix_and_report_region(self):
            for gap in (4.0, 4.5):
                for boundary in (2, 10):
                    for overlap in (False, True):
                        with self.subTest(gap=gap, boundary=boundary, overlap=overlap):
                            page, source, formula = fixture()
                            # 只移除指定的源空格，保持后续正文与行内公式的相对位置。
                            self.assertEqual(source[boundary].char_unicode, " ")
                            del source[boundary]
                            for char in source[boundary:]:
                                for box in (char.box, char.visual_bbox.box):
                                    box.x += gap - 4
                                    box.x2 += gap - 4
                            for i, char in enumerate(source):
                                if char.pdf_style.font_id == "body":
                                    char.visual_bbox.box.y2 = 29 if overlap and i < 14 else 26
                            page.pdf_character = source + [formula]
                            original = [(id(c), c.box.x, c.box.y, c.visual_bbox.box.y2)
                                        for c in page.pdf_character]
                            if not overlap:
                                paragraph, = self.group(page)
                                self.assertTrue(get_paragraph_unicode(paragraph).startswith(
                                    "We further employ the semantic consistency loss"))
                                self.assertEqual(page.pdf_character, [formula])
                                continue
                            with self.assertLogs(helper._LOGGER, level="INFO") as captured:
                                submitted = [get_paragraph_unicode(p) for p in self.group(page)]
                            self.assertEqual(submitted, [])
                            self.assertEqual([(id(c), c.box.x, c.box.y, c.visual_bbox.box.y2)
                                              for c in page.pdf_character], original)
                            events = [json.loads(row.split(":", 2)[2]) for row in captured.output]
                            self.assertEqual([(e["event"], e["page"], e["region"]) for e in events],
                                             [("formula_source_pending", 5, [10, 71, 206 + gap - 4, 82])])

        def test_positioned_space_does_not_connect_a_discrete_variable_or_explicit_formula(self):
            for label in ("x", "xy"):
                with self.subTest(label=label):
                    page, source, formula = fixture()
                    # 去掉 "We further "，留下原位的 "employ ..."。最近的原段锚点为 o。
                    body = source[11:]
                    for i, char in enumerate(body):
                        if char.pdf_style.font_id == "body":
                            char.visual_bbox.box.y2 = 29 if i < 4 else 26
                    separate = source[:len(label)]
                    for i, (char, value) in enumerate(zip(separate, label)):
                        x = body[0].box.x - 4.5 - 4 * (len(label) - i)
                        char.char_unicode = value
                        char.formula_layout_id = 2 if label == "xy" else None
                        char.box.x = char.visual_bbox.box.x = x
                        char.box.x2 = char.visual_bbox.box.x2 = x + 4
                        char.visual_bbox.box.y2 = 29
                    page.pdf_character = separate + body + [formula]
                    paragraph, = self.group(page)
                    self.assertTrue(get_paragraph_unicode(paragraph).startswith("employ the semantic"))
                    self.assertEqual([c.pdf_character for c in paragraph.pdf_paragraph_composition], body)
                    self.assertEqual(page.pdf_character, separate + [formula])

        def test_positioned_space_next_to_a_single_letter_word_or_punctuation_keeps_the_prefix(self):
            for phrase in ("I further", "a further", "We, further", "We (further)", "We further a result"):
                with self.subTest(phrase=phrase):
                    text = phrase + " employ the semantic loss"
                    page, source, formula = fixture(text=text)
                    boundary = phrase.rindex(" a ") if " a " in phrase else phrase.index(" ")
                    del source[boundary]
                    for char in source[boundary:]:
                        for box in (char.box, char.visual_bbox.box):
                            box.x += .5
                            box.x2 += .5
                    for i, char in enumerate(source):
                        if char.pdf_style.font_id == "body":
                            char.visual_bbox.box.y2 = 29 if i < 14 else 26
                    page.pdf_character = source + [formula]
                    with self.assertLogs(helper._LOGGER, level="INFO") as captured:
                        submitted = [get_paragraph_unicode(p) for p in self.group(page)]
                    self.assertEqual(submitted, [])
                    self.assertEqual(page.pdf_character, source + [formula])
                    event, = [json.loads(row.split(":", 2)[2]) for row in captured.output]
                    self.assertEqual((event["event"], event["region"][0]), ("formula_source_pending", 10))

        def test_recovery_uses_fixed_original_anchors_in_both_orders(self):
            for reverse in (False, True):
                with self.subTest(reverse=reverse):
                    page, source, formula = fixture()
                    anchors = [c for c in source[4:] if c.char_unicode in "eotr"][:4]
                    for index, char in enumerate(anchors):
                        char.box.x = char.visual_bbox.box.x = 10 + index * 4
                        char.box.x2 = char.visual_bbox.box.x2 = 14 + index * 4
                    missing = source[:3]
                    for char, x in zip(missing, (40, 55, 70)):
                        char.char_unicode = "x"
                        char.box.x = char.visual_bbox.box.x = x
                        char.box.x2 = char.visual_bbox.box.x2 = x + 4
                        char.visual_bbox.box.y2 = 29
                    page.pdf_character = anchors + (list(reversed(missing)) if reverse else missing) + [formula]
                    paragraphs = self.group(page)
                    recovered = [comp.pdf_character for p in paragraphs for comp in p.pdf_paragraph_composition]
                    self.assertIn(missing[0], recovered)
                    self.assertNotIn(missing[1], recovered)
                    self.assertNotIn(missing[2], recovered, "独立变量不能靠新锚点逐步吞入正文")
                    self.assertEqual({id(c) for c in recovered + page.pdf_character},
                                     {id(c) for c in anchors + missing + [formula]})

        def test_prefix_with_deeper_overlap_at_the_anchor_end_is_not_silently_skipped(self):
            page, source, formula = fixture()
            for char in source:
                if char.pdf_style.font_id == "body":
                    char.visual_bbox.box.y2 = 26
            for char in source[:4]:
                char.visual_bbox.box.y2 = 29
            for char in source[4:10]:
                char.visual_bbox.box.y2 = 31
            with self.assertLogs(helper._LOGGER, level="WARNING") as captured:
                paragraphs = self.group(page)
            self.assertEqual(len(paragraphs), 0, "远端有正文边缘证据，近端公式覆盖过深时须保留整段")
            self.assertEqual(page.pdf_character, source + [formula])
            event, = [json.loads(row.split(":", 2)[2]) for row in captured.output]
            self.assertEqual((event["event"], event["region"]), ("formula_source_pending", [10, 69, 206, 82]))

        def test_mixed_font_and_opening_quote_never_submit_a_fragment(self):
            for variant in ("font", "quote", "formula"):
                with self.subTest(variant=variant):
                    page, source, formula = fixture()
                    if variant == "font":
                        source[0].pdf_style.font_id = "other-body"
                    elif variant == "quote":
                        source[0].char_unicode = '"'
                    else:
                        source[0].formula_layout_id = 99
                    with self.assertLogs(helper._LOGGER, level="WARNING") as captured:
                        paragraphs = self.group(page)
                    self.assertEqual(paragraphs, [], "不安全的正文不能留下残句送译")
                    self.assertEqual(page.pdf_character, source + [formula])
                    events = [json.loads(line.split(":", 2)[2]) for line in captured.output]
                    self.assertTrue(events)
                    for event in events:
                        self.assertIn(event["event"], ("formula_source_preserved", "formula_source_pending"))
                        self.assertEqual(event["page"], 5)
                        self.assertEqual(event["region"], [10, 71, 206, 82],
                                         "定位必须使用源页左上角坐标")
                        self.assertNotIn("paragraph_start", event)
                        self.assertNotIn("We further", json.dumps(event))

        def test_too_few_anchors_produces_pending_without_submitting_fragment(self):
            page, source, formula = fixture(ambiguous=True)
            for char in source:
                if char.char_unicode not in "et𝑦i":
                    char.visual_bbox.box.y2 = 29
            with self.assertLogs(helper._LOGGER, level="WARNING") as captured:
                paragraphs = self.group(page)
            self.assertEqual(paragraphs, [])
            self.assertEqual(page.pdf_character, source + [formula])
            self.assertTrue(any('"event": "formula_source_pending"' in row for row in captured.output))

        def test_two_baseline_anchors_are_pending_even_without_overlapping_layouts(self):
            page, source, formula = fixture()
            for char in source:
                if char.char_unicode.isascii():
                    char.visual_bbox.box.y2 = 29
            for char in (source[1], source[5]):
                char.visual_bbox.box.y2 = 26
            with self.assertLogs(helper._LOGGER, level="WARNING") as captured:
                paragraphs = self.group(page)
            self.assertEqual(paragraphs, [])
            self.assertEqual(page.pdf_character, source + [formula])
            self.assertTrue(any('insufficient_prose_anchors' in row for row in captured.output))

        def test_pdf_word_spaces_may_use_a_separate_font_without_preserving_body(self):
            page, source, formula = fixture()
            for char in source:
                if (char.char_unicode or "").isspace():
                    char.pdf_style.font_id = "space-font"
                    char.pdf_style.font_size = 12
            paragraphs = self.group(page)
            recovered = [comp.pdf_character for p in paragraphs for comp in p.pdf_paragraph_composition]
            spaces = [char for char in source if (char.char_unicode or "").isspace()]
            self.assertEqual(recovered, [char for char in source if char not in spaces])
            self.assertEqual(page.pdf_character, spaces + [formula])

        def test_existing_line_composition_is_preserved_as_source_glyphs(self):
            page, source, formula = fixture()
            anchors = source[4:10]
            page.pdf_paragraph = [PdfParagraph(layout_id=1, xobj_id=1,
                pdf_paragraph_composition=[PdfParagraphComposition(pdf_line=PdfLine(pdf_character=anchors))])]
            page.pdf_character = [char for char in page.pdf_character if id(char) not in {id(c) for c in anchors}]
            with self.assertLogs(helper._LOGGER, level="WARNING") as captured:
                paragraphs = self.group(page)
            self.assertEqual(paragraphs, [])
            self.assertEqual({id(c) for c in page.pdf_character}, {id(c) for c in source + [formula]})
            self.assertEqual(len(page.pdf_character), len(source) + 1)
            self.assertTrue(any('formula_source_pending' in row for row in captured.output))

else:
    class FormulaSourceIsolationTest(unittest.TestCase):
        def test_source_recovery_in_isolated_process(self):
            """导入和 SQLite 生命周期只发生在子进程，不改宿主缓存全局状态。"""
            environment = dict(os.environ, ZTF_FORMULA_SOURCE_WORKER="1")
            completed = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "unittest", "-v",
                 "tests.test_formula_source_recovery.FormulaSourceRecoveryTest"],
                cwd=Path(__file__).resolve().parents[1], env=environment,
                capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            print(completed.stderr, end="")


if __name__ == "__main__":
    unittest.main()
