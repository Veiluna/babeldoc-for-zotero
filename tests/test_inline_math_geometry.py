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

    def test_version_suffix_never_leaves_a_hyphenated_method_name_behind(self):
        def kinds(name, suffix, gap=0):
            values=[]
            for i,v in enumerate(name+suffix+" test"):
                start=i*4+(gap if i>=len(name) else 0)
                c=self.glyph(v,start,20,width=4)
                values.append((c, len(name)<=i<len(name)+len(suffix) and (v.isdigit() or v=="-"),False))
            result=self.helper._complete_inline_atoms(values)
            return "".join(c.char_unicode for c,f,_ in result if f)
        for name,suffix in (("ABC","-12"),("SmallNet","-101"),("Light","2.0-3B"),
                            ("Other","-3.0-4B"),("Name","-1M")):
            with self.subTest(name=name):
                self.assertEqual(kinds(name,suffix),name+suffix)
                self.assertNotIn(name,kinds(name,suffix,3))
        for text in ("layer","columns","from","Figure","Table"):
            self.assertNotIn(text,kinds(text,"-2"))

    def test_comparison_symbols_keep_their_embedded_font_glyphs(self):
        for sign in "✓✔✗✘":
            glyphs = [self.glyph(c,10+i*6,20,order=i+1) for i,c in enumerate("x("+sign+")")]
            tagged = [(c,False,False) for c in glyphs]
            result = self.helper._complete_inline_atoms(tagged)
            self.assertEqual([c[1] for c in result],[False,False,True,False])
            self.assertIs(result[2][0],glyphs[2])

    def test_two_rules_follow_two_radicals_in_the_same_inline_expression(self):
        chars=[self.glyph(v,x,y,width=5,size=10,order=n) for v,x,y,n in (
            ("Y",10,20,1),("=",15,20,2),("√",20,28,3),("a",25,20,5),("b",30,20,6),
            ("√",35,28,7),("u",40,20,9),("−",45,20,10),("v",50,20,11))]
        for root in (chars[2],chars[5]):
            root.visual_bbox.box.y,root.visual_bbox.box.y2=18,28.4
        first=self.stroke(25,35,28.2,4)
        second=self.stroke(40,55,28.2,8)
        duplicate=self.stroke(40,55,28.2,90)
        unrelated=self.stroke(41,54,32,8)
        page,_,formula=self.fixture(chars,[first,second,duplicate,unrelated])
        self.helper._bind_inline_rules(self.handler,page)
        self.assertEqual([id(r)for r in formula.pdf_curve],[id(first),id(second)])
        self.assertEqual(page.pdf_curve,[duplicate,unrelated])

    def test_reverse_drawn_math_punctuation_and_a_zero_width_symbol_travel_together(self):
        il=self.il
        for defect in ("none","font","position","order"):
            with self.subTest(defect):
                cs=[self.glyph(v,x,y,width=4,size=10 if v!="i"else 7,order=n+10)
                    for n,(v,x,y)in enumerate(zip("),(CrABCi",[75,65,54,70,58,36,40,44,61],
                                                    [20]*8+[17]))]
                mark=self.glyph("¨",49 if defect!="position"else 94,17,0,7,19 if defect!="order"else 20)
                mark.pdf_style.font_id="symbol"
                line=il.PdfLine(pdf_character=[self.glyph("x",27,20,order=9),*cs,self.glyph("z",85,20,order=21)])
                self.handler.update_line_data(line)
                part=il.PdfParagraphComposition(pdf_line=line)
                p=il.PdfParagraph(layout_label="plain text",pdf_paragraph_composition=[part])
                page=il.Page(pdf_paragraph=[p],pdf_character=[mark],
                    pdf_font=[il.PdfFont(font_id="symbol",name="Symbol"if defect!="font"else"Regular")])
                self.helper._join_reversed_math(self.handler,page)
                if defect!="none":
                    self.assertEqual(page.pdf_character,[mark])
                    self.assertEqual(len(p.pdf_paragraph_composition),1)
                else:
                    left,formula,right=p.pdf_paragraph_composition
                    self.assertEqual("".join(c.char_unicode for c in formula.pdf_formula.pdf_character),"ABC¨(ri,C)")
                    self.assertEqual(page.pdf_character,[])
                    self.assertEqual([left.pdf_line.pdf_character[0].char_unicode,
                                      right.pdf_line.pdf_character[0].char_unicode],["x","z"])
                    self.assertEqual({id(c)for c in formula.pdf_formula.pdf_character},
                                     {id(c)for c in [*cs,mark]})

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

    def test_stacked_expression_rejoins_math_and_internal_brackets_only(self):
        il = self.il
        for problem in ("", "rule_after", "outside", "word", "table", "other_form", "two_owners"):
            with self.subTest(problem=problem):
                rule = self.stroke(15, 39, 30, 8)
                left = [self.glyph("=", 8, 27, 5, 9, 1), self.glyph("2", 15, 32, 4, 7, 2),
                        self.glyph("×", 19, 32, 4, 7, 3), self.glyph("𝑓", 23, 32, 4, 7, 4)]
                a = self.glyph("(", 27, 32, 3, 7, 5)
                x = self.glyph("𝑥", 30, 32, 5, 7, 6)
                z = self.glyph(")", 35, 32, 4, 7, 7)
                bottom = [self.glyph("𝑦", 21, 24, 6, 7, 9), self.glyph("𝑖", 27, 24, 5, 7, 10)]
                stop = self.glyph(",", 42, 27, 2, 9, 11)
                if problem == "rule_after":
                    rule.render_order = 12
                elif problem == "word":
                    z.char_unicode = "a"
                elif problem == "other_form":
                    x.xobj_id = 4
                elif problem == "outside":
                    bottom[0].visual_bbox.box.y = 5
                page, para, _ = self.fixture(left, [rule])
                for glyphs, is_formula in (([a], False), ([x], True), ([z], False),
                                           (bottom, True), ([stop], False)):
                    part = il.PdfParagraphComposition()
                    if is_formula:
                        part.pdf_formula = self.fixture(glyphs, [])[2]
                    else:
                        part.pdf_line = il.PdfLine(pdf_character=glyphs)
                    para.pdf_paragraph_composition.append(part)
                if problem == "table":
                    page.page_layout.append(il.PageLayout(class_name="table", box=il.Box(14, 20, 50, 43)))
                if problem == "two_owners":
                    page.pdf_paragraph.append(copy.deepcopy(para))
                for _ in range(2):
                    self.handler.collect_contained_elements(page)
                parts = para.pdf_paragraph_composition
                if problem:
                    self.assertEqual(len(parts), 6)
                    self.assertEqual(page.pdf_curve, [rule])
                    continue
                self.assertEqual(len(parts), 2)
                self.assertEqual(parts[0].pdf_formula.pdf_character, left + [a, x, z] + bottom)
                self.assertEqual(parts[0].pdf_formula.pdf_curve, [rule])
                self.assertEqual(parts[1].pdf_line.pdf_character, [stop])
                self.assertFalse(page.pdf_curve)

    def test_symbolic_derivative_keeps_its_operator_line_and_leaves_prose_outside(self):
        il = self.il
        for mode in ("plain", "gap", "prefix", "not_math", "outside", "conflicting"):
            with self.subTest(mode=mode):
                bar = self.stroke(15, 39, 30, 10)
                top = [self.glyph(c, 15+3*i, 32, 3, 7, i+1 if mode=="gap" and i<5 else i+2)
                       for i,c in enumerate("∂Norm(x)")]
                prefix = [self.glyph("=", 8, 28, 4, 9, 1)] if mode=="prefix" else []
                bottom = [self.glyph("∂" if mode!="not_math" else "y", 24, 24, 3, 7, 11),
                          self.glyph("x", 27, 24, 3, 7, 12)]
                if mode=="outside":
                    bottom[-1].visual_bbox.box.x2=44
                trailing = [self.glyph(c, 44+i*5, 28, 5, 9, 13+i) for i,c in enumerate("and")]
                page, para, _ = self.fixture(prefix+top[:1], [bar])
                para.pdf_paragraph_composition.extend([
                    il.PdfParagraphComposition(pdf_line=il.PdfLine(pdf_character=top[1:])),
                    il.PdfParagraphComposition(pdf_formula=self.fixture(bottom[:1], [])[2]),
                    il.PdfParagraphComposition(pdf_line=il.PdfLine(pdf_character=bottom[1:]+trailing)),
                ])
                if mode == "conflicting":
                    page.pdf_paragraph.append(copy.deepcopy(para))
                self.handler.collect_contained_elements(page)
                if mode in ("not_math", "outside", "conflicting"):
                    self.assertEqual(page.pdf_curve,[bar])
                    self.assertEqual(len(para.pdf_paragraph_composition),4)
                    continue
                self.assertFalse(page.pdf_curve)
                pieces = para.pdf_paragraph_composition
                self.assertEqual(pieces[-1].pdf_line.pdf_character, trailing)
                math = next(p.pdf_formula for p in pieces if p.pdf_formula and bar in p.pdf_formula.pdf_curve)
                self.assertTrue(all(c in math.pdf_character for c in top+bottom))
                self.assertEqual(list(self.helper._composition_characters(pieces)),prefix+top+bottom+trailing)
                self.assertEqual(len(self.unit(formular=math).relocate(65,22,1).formular.pdf_curve),1)

    def test_named_math_expression_carries_its_original_fraction_line(self):
        for mode in ("valid", "no_operator", "intersects"):
            prefix = [self.glyph(c, 4+i*4, 28, 4, 8, 1+i) for i,c in enumerate("𝑅𝑎𝑡𝑒=")]
            body = [self.glyph("𝑥", 28, 32, 4, 7, 6), self.glyph("𝑎", 26, 24, 4, 7, 8),
                    self.glyph("𝑏", 30, 24, 4, 7, 9)]
            if mode=="no_operator":prefix[-1].char_unicode="a"
            if mode=="intersects":prefix[0].box.x2=34
            rule = self.stroke(26,34,30,7)
            page,_,formula = self.fixture(prefix+body,[rule])
            self.handler.collect_contained_elements(page)
            self.assertEqual(formula.pdf_curve,[rule] if mode=="valid" else [])

    def test_inline_fraction_followed_by_a_factor_in_the_same_expression(self):
        chars=[self.glyph("v",12,28,4,8,1),self.glyph("=",16,28,4,8,2),
               self.glyph("t",24,32,6,7,3),self.glyph("(",23,24,3,9,5),
               self.glyph("k",26,24,3,7,6),self.glyph(")",29,24,3,9,7),
               self.glyph("r",34,28,4,9,8)]
        rule=self.stroke(23,32,30,4)
        page,_,formula = self.fixture(chars,[rule])
        self.handler.collect_contained_elements(page)
        self.assertEqual(formula.pdf_curve,[rule])
        self.assertEqual(formula.pdf_character,chars)

    def test_extensible_radical_is_one_math_unit_and_does_not_eat_following_words(self):
        il=self.il
        for mode in ("ok", "line_above", "other_face", "short", "letter", "ordinary"):
            bar=[self.glyph("ﬃ",20+2*i,40,2,9,i+1)for i in range(7)]
            body=[self.glyph("𝑦",20,31,5,9,8),self.glyph("+",25,31,4,9,9),
                  self.glyph("1",29,31,4,9,10)]
            root=self.glyph("p",11,40,9,9,11)
            root.visual_bbox.box=il.Box(11,30,20.5,43)
            following=[self.glyph(",",37,31,2,9,12), self.glyph("a",42,31,4,9,13)]
            if mode=="line_above":
                for c in bar:c.box.y+=12;c.box.y2+=12
            elif mode=="other_face":root.pdf_style.font_id="other"
            elif mode=="short":bar=bar[:3]
            elif mode=="letter":root.visual_bbox.box.y=40
            elif mode=="ordinary":
                for c in bar:c.char_unicode="a"
            page,p,formula=self.fixture(body,[])
            def text(chars):
                line=il.PdfLine(pdf_character=chars)
                self.handler.update_line_data(line)
                return il.PdfParagraphComposition(pdf_line=line)
            p.pdf_paragraph_composition=[text(bar),p.pdf_paragraph_composition[0],text([root]+following)]
            self.handler.collect_contained_elements(page)
            if mode!="ok":
                self.assertEqual(len(p.pdf_paragraph_composition),3)
                continue
            self.assertEqual(len(p.pdf_paragraph_composition),2)
            self.assertEqual(p.pdf_paragraph_composition[0].pdf_formula.pdf_character,bar+body+[root])
            self.assertEqual(p.pdf_paragraph_composition[1].pdf_line.pdf_character,following)

    def test_short_prose_word_before_symbolic_fraction_remains_translatable(self):
        prefix = [self.glyph("a", 9, 28, 4, 8, 1), self.glyph("s", 13, 28, 4, 8, 2),
                  self.glyph(" ", 17, 28, 3, 8, None)]
        chars = [self.glyph("𝑁", 20, 32, 6, 7, 3), self.glyph("𝑐", 26, 31, 3, 5, 4),
                 self.glyph("𝑁", 20, 24, 6, 7, 6), self.glyph("𝑝", 26, 22, 3, 5, 7)]
        rule = self.stroke(20, 29, 30, 5)
        page, para, formula = self.fixture(prefix + chars, [rule])
        self.handler.collect_contained_elements(page)
        self.assertFalse(page.pdf_curve)
        self.assertEqual(para.pdf_paragraph_composition[0].pdf_line.pdf_character, prefix)
        self.assertEqual(formula.pdf_curve, [rule])
        self.assertEqual(formula.pdf_character, chars)
        self.assertEqual(para.pdf_paragraph_composition[1].pdf_formula, formula)

    def test_a_split_symbolic_denominator_stays_with_its_numerator(self):
        il = self.il
        for mode in ("near", "different_form", "different_order", "below", "table", "prose"):
            with self.subTest(mode=mode):
                rule = self.stroke(15,36,30,4)
                top = [self.glyph("=",8,27,5,8,1), self.glyph("x",22,32,5,7,2),
                       self.glyph("∑",15,22,6,8,5)]
                sub = [self.glyph("i",21,19,3,5,6)]
                end = [self.glyph("y",25,23,5,7,7),self.glyph("k",30,25,5,5,8)]
                page, first, formula = self.fixture(top,[rule])
                _,one,_ = self.fixture(sub,[])
                _,two,_ = self.fixture(end,[])
                stop = self.glyph(".",37,27,2,8,9)
                two.pdf_paragraph_composition.append(il.PdfParagraphComposition(pdf_line=il.PdfLine(pdf_character=[stop])))
                page.pdf_paragraph.extend([one,two])
                if mode=="different_form":sub[0].xobj_id=4
                if mode=="different_order":sub[0].render_order=24
                if mode=="below":end[0].visual_bbox.box.y=1;end[0].visual_bbox.box.y2=5
                if mode=="table":page.page_layout.append(il.PageLayout(class_name="table",box=il.Box(8,17,55,40)))
                if mode=="prose":stop.char_unicode="T"
                self.handler.collect_contained_elements(page)
                if mode!="near":
                    self.assertEqual(len(page.pdf_paragraph),3)
                    self.assertEqual(formula.pdf_character,top)
                    continue
                self.handler.collect_contained_elements(page)
                self.assertEqual(len(page.pdf_paragraph),1)
                self.assertEqual(formula.pdf_character,top+sub+end)
                self.assertEqual(first.pdf_paragraph_composition[-1].pdf_line.pdf_character,[stop])
                self.assertEqual(formula.pdf_curve,[rule])
                self.assertFalse(page.pdf_curve)


if __name__ == "__main__":
    unittest.main()
