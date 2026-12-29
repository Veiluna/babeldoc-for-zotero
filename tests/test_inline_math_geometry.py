"""实测版面衍生的小样，验证行内数学对象所有权和位置。"""
from __future__ import annotations

import atexit
import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class InlineMathGeometryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import babeldoc.const
        temp = tempfile.TemporaryDirectory()
        atexit.register(temp.cleanup)
        with patch.object(babeldoc.const, "CACHE_FOLDER", Path(temp.name)):
            from babeldoc.translator.cache import db
            atexit.register(db.close)
            from babeldoc.format.pdf.document_il import il_version_1 as il
            from babeldoc.format.pdf.document_il.midend.styles_and_formulas import StylesAndFormulas
            from babeldoc.format.pdf.document_il.midend.typesetting import TypesettingUnit
        path = Path(__file__).resolve().parents[1] / "addon/content/python/ztf_inline_formulas.py"
        spec = importlib.util.spec_from_file_location("inline_helper", path)
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        cls.il, cls.unit = il, TypesettingUnit
        cls.handler = StylesAndFormulas.__new__(StylesAndFormulas)
        cls.helper = helper
        for method in ("collect_contained_elements", "_classify_characters_in_composition"):
            cls.addClassCleanup(setattr, StylesAndFormulas, method, getattr(StylesAndFormulas, method))
        with patch.object(helper, "_install_prose_recovery_patch"):
            helper.install_inline_formula_patch()
            once = StylesAndFormulas.collect_contained_elements
            helper.install_inline_formula_patch()
            assert StylesAndFormulas.collect_contained_elements is once

    def glyph(self, value, x, y, width=5, size=8, order=9):
        il = self.il
        return il.PdfCharacter(
            char_unicode=value, pdf_character_id=ord(value), xobj_id=2, render_order=order,
            pdf_style=il.PdfStyle(font_id="math", font_size=size),
            box=il.Box(x, y, x+width, y+size),
            visual_bbox=il.VisualBbox(box=il.Box(x+.1, y, x+width-.1, y+size*.69))
        )

    def stroke(self, left=15, right=20, y=27.36, order=8):
        il = self.il
        return il.PdfCurve(box=il.Box(left, y, right, y), stroke_path=True,
            graphic_state=il.GraphicState(passthrough_per_char_instruction="0.5 w"),
            pdf_path=[il.PdfPath(x=x, y=y, op=op, has_xy=True) for x, op in ((left,"m"),(right,"l"))],
            xobj_id=2, render_order=order, ctm=[1,0,0,1,0,0])

    def fixture(self, chars, curves):
        il = self.il
        formula = il.PdfFormula(pdf_character=chars, line_id=0)
        self.handler.update_formula_data(formula)
        p = il.PdfParagraph(layout_label="plain text", xobj_id=2, box=il.Box(5,10,110,60),
                pdf_paragraph_composition=[il.PdfParagraphComposition(pdf_formula=formula)])
        return il.Page(page_number=0, pdf_paragraph=[p], pdf_curve=curves), p, formula

    def test_line_wrap_keeps_scripts_but_separates_distant_formula_operands(self):
        # Ascenders and descenders can make several physical lines one IL line.
        def string(value, y):
            return [self.glyph(v, 10+i*5, y) for i, v in enumerate(value)]

        first = string("See Fig. 4 for images T", 40)
        first += [self.glyph("a", 124, 38, 3, 6), self.glyph(",", 128, 40)]
        second = string("T and other samples", 30)
        second.insert(1, self.glyph("b", 14, 28, 3, 6))
        last = string("in the data.", 20)
        chars = first + second + last
        lines = self.helper._physical_prose_lines(chars)
        self.assertEqual(lines, [first, second, last])
        self.assertEqual([id(c) for line in lines for c in line], list(map(id, chars)))

    def test_prose_line_recovery_does_not_split_stacked_math_or_tracking_adjustments(self):
        for first, second, y in [("12345", "67890", 20),
                                  ("The line", "continues", 27),
                                  ("Samples:", "Σ1234", 19)]:
            chars = [self.glyph(c, 10+i*5, baseline) for line, baseline in
                     ((first, 30), (second, y)) for i, c in enumerate(line)]
            self.assertEqual(self.helper._physical_prose_lines(chars), [chars])

    def test_colored_footnote_does_not_absorb_ordinary_prose(self):
        chars = [self.glyph(c, 10 + i*5, 20) for i, c in enumerate("set")]
        mark = self.glyph("2", 25, 23, 3, 6)
        for c in chars:
            c.pdf_style.graphic_state = self.il.GraphicState(passthrough_per_char_instruction="0 g")
        mark.pdf_style.graphic_state = self.il.GraphicState(passthrough_per_char_instruction="0 0 1 rg")
        tagged = [(c, False, False) for c in chars] + [(mark, True, False)]
        result = self.helper._complete_inline_atoms(tagged)
        self.assertEqual([is_math for _, is_math, _ in result], [False, False, False, True])
        # 保留带幂的同色标识符。
        mark.pdf_style.graphic_state = chars[0].pdf_style.graphic_state
        self.assertTrue(all(item[1] for item in self.helper._complete_inline_atoms(tagged)))

    def test_math_alphabet_keeps_the_whole_decimal_in_the_formula(self):
        for parameter, relation, value in (("𝑤", "=", "0.9"), ("𝐀", "≥", "12.75"),
                                            ("𝛼", "=", "−0.02"), ("x", "=", "0.5")):
            with self.subTest(parameter=parameter):
                formula = parameter + relation + value
                text = "At " + formula + ", accuracy"
                chars = [self.glyph(c, i*4, 90, width=4) for i,c in enumerate(text)]
                tagged = [(c, 3 <= i < text.index("."), False) for i,c in enumerate(chars)]
                result = self.helper._complete_inline_atoms(tagged)
                self.assertEqual("".join(c.char_unicode for c,f,_ in result if f), formula)
                self.assertEqual([id(c) for c,_,_ in result], list(map(id,chars)))
        # Standard prose numbers and untagged years are not new formula objects.
        tagged = [(self.glyph(c, i*4, 90, width=4), False, False)
                  for i,c in enumerate("Fig. 3. The 0.90 score in 2024.")]
        self.assertEqual(self.helper._complete_inline_atoms(tagged),tagged)

    def test_trailing_comma_moves_out_of_citation_not_fraction(self):
        for text, following, expected in [
                ("[7, 8], ", "，结果", "[7, 8]"), ("[0, 1],", "内，", "[0, 1]"),
                ("[0, 1],", "and", "[0, 1],"), ("2,120", "，结果", "2,120"),
                ("2,120,", "，结果", "2,120,")]:
            with self.subTest(text=text, following=following):
                _, p, f = self.fixture([self.glyph(c, 15 + i*5, 20) for i,c in enumerate(text)], [])
                p.pdf_paragraph_composition.append(self.il.PdfParagraphComposition(
                    pdf_same_style_unicode_characters=self.il.PdfSameStyleUnicodeCharacters(
                        unicode=following)))
                import ztf_body_layout as layout
                layout.clean_citation_boundaries(p)
                result = p.pdf_paragraph_composition[0].pdf_formula
                self.assertEqual("".join(c.char_unicode for c in result.pdf_character), expected)
                self.assertEqual("".join(c.char_unicode for c in f.pdf_character), text)

    def test_overline_follows_base_once_with_or_without_subscript(self):
        for value, tail in (("𝐀", [self.glyph("𝑣",20,18,3,6,10)]), ("𝐅", [])):
            with self.subTest(value=value):
                curve = self.stroke()
                page, _, f = self.fixture([self.glyph(value,15,20), *tail], [curve])
                for _ in range(2):
                    self.handler.collect_contained_elements(page)
                self.assertEqual(page.pdf_curve, [])
                self.assertEqual(f.pdf_curve, [curve])
                shifted = self.unit(formular=f).relocate(f.box.x+10, f.box.y-7, 1.0)
                chars, curves, _ = shifted.render()
                self.assertEqual(len(curves), 1)
                self.assertAlmostEqual(curves[0].box.x, chars[0].box.x)
                self.assertAlmostEqual(curves[0].box.y - chars[0].box.y, 7.36)

    def test_ambiguous_or_unrelated_rules_stay_on_page(self):
        for reason in ("different form","two owners","word","not horizontal","underline",
                       "not stroke","figure","table","isolate_formula","formula label","title"):
            with self.subTest(reason=reason):
                char = self.glyph("𝐅",15,20)
                curve = self.stroke()
                page, p, f = self.fixture([char], [curve])
                if reason == "different form":
                    curve.xobj_id = 3
                elif reason == "two owners":
                    page.pdf_paragraph.append(copy.deepcopy(p))
                elif reason == "word":
                    f.pdf_character.append(self.glyph("r",20,20))
                elif reason == "not horizontal":
                    curve.pdf_path[1].y += 1
                elif reason == "underline":
                    curve.box.y = curve.box.y2 = 19
                elif reason == "not stroke":
                    curve.stroke_path = False
                elif reason in {"figure","table","isolate_formula"}:
                    page.page_layout.append(self.il.PageLayout(id=5, class_name=reason,
                        box=self.il.Box(10,18,40,35), conf=1.0))
                elif reason == "formula label":
                    char.formula_layout_id = 99
                elif reason == "title":
                    p.layout_label = "title"
                self.handler.collect_contained_elements(page)
                self.assertEqual(page.pdf_curve, [curve])
                self.assertEqual(f.pdf_curve, [])

    def test_split_numeric_fraction_keeps_both_rows_and_original_bar(self):
        # 源解析顺序交错，分子 12、分母 30，行内其余字符已被分成公式与文本。
        il = self.il
        left = [self.glyph("−",9,21,4,8,1)]
        middle = [self.glyph("1",15,26,3,6,2), self.glyph("3",15,20,3,6,5),
                  self.glyph("2",18,26,3,6,3)]
        right = [self.glyph("0",18,20,3,6,6), self.glyph("=",23,21,4,8,7)]
        rule = self.stroke(15,21,25,4)
        page, para, _ = self.fixture(left, [rule])
        _, _, end = self.fixture(right, [])
        para.pdf_paragraph_composition.extend([
            il.PdfParagraphComposition(pdf_line=il.PdfLine(pdf_character=middle)),
            il.PdfParagraphComposition(pdf_formula=end)])
        self.handler.collect_contained_elements(page)
        self.assertEqual(len(para.pdf_paragraph_composition), 1)
        formula = para.pdf_paragraph_composition[0].pdf_formula
        self.assertEqual({id(c) for c in formula.pdf_character}, {id(c) for c in left+middle+right})
        self.assertEqual(formula.pdf_curve, [rule])
        self.assertFalse(page.pdf_curve)

    def test_ordinary_digits_and_rules_are_not_converted_to_math(self):
        chars = [self.glyph("1",15,20,3), self.glyph("2",18,20,3)]
        rule = self.stroke(15,21,19)
        page, _, formula = self.fixture(chars, [rule])
        self.handler.collect_contained_elements(page)
        self.assertEqual(page.pdf_curve, [rule])
        self.assertFalse(formula.pdf_curve)


if __name__ == "__main__":
    unittest.main()
