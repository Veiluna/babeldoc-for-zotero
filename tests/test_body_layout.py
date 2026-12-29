"""仅测试本地版式规则，不加载模型，不发送请求。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace as Obj
import unittest

import pymupdf


def _module():
    path = Path(__file__).resolve().parents[1] / "addon/content/python/ztf_body_layout.py"
    spec = importlib.util.spec_from_file_location("body_layout", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


layout = _module()


def _box(x=0, y=0, x2=600, y2=800):
    return Obj(x=x, y=y, x2=x2, y2=y2)


def _form(xref, area, kind="image", parent=0):
    return Obj(pdf_form_subtype=Obj(pdf_xobj_form=Obj(xref_id=xref)), form_type=kind,
               xobj_id=parent, box=area)


class PageObstaclesTest(unittest.TestCase):
    def test_attach_only_a_same_baseline_period_detached_from_prose(self):
        def part(text, x, y, label, owner=2):
            style = Obj(font_id="Times", font_size=8, graphic_state=None)
            chars = [Obj(char_unicode=c, box=_box(x+4*i, y, x+4*i+4, y+8))
                     for i,c in enumerate(text)]
            run = Obj(pdf_character=chars, pdf_style=style)
            return Obj(unicode=text, layout_label=label, box=_box(x, y, x+4*len(text), y+8),
                       xobj_id=owner, pdf_paragraph_composition=[Obj(pdf_same_style_characters=run)])

        head = part("The results", 10, 80, "plain text")
        for tail in (part(".", 54, 60, "fallback_line"), part(".", 61, 80, "fallback_line"),
                     part(".", 54, 80, "table"), part(".", 54, 80, "fallback_line", 3)):
            self.assertEqual(layout.join_detached_stops(Obj(pdf_paragraph=[head, tail])), 0)
        page = Obj(pdf_paragraph=[head, part(".", 54, 80, "fallback_line")])
        self.assertEqual(layout.join_detached_stops(page), 1)
        self.assertEqual(layout.join_detached_stops(page), 0)
        self.assertEqual(page.pdf_paragraph[0].unicode, "The results.")
        self.assertEqual(len(page.pdf_paragraph[0].pdf_paragraph_composition), 1)
        self.assertEqual(head.unicode, "The results")

    def test_reunite_caption_split_in_the_middle_of_two_words(self):
        def frag(text, x, end, kind, y=406, owner=0):
            return Obj(unicode=text, layout_label=kind, box=_box(x, y, end, y+8),
                       xobj_id=owner, pdf_paragraph_composition=[text])
        head = frag("Fi", 166, 173, "fallback_line")
        main = frag("g. 17. Results of the s", 173.1, 329, "figure_caption")
        tail = frag("canning.", 329, 357, "fallback_line")
        other = frag("next line.", 357, 405, "plain text", y=390)
        page = Obj(pdf_paragraph=[head, main, tail, other])
        self.assertEqual(layout.join_caption_edges(page), 2)
        joined, next_line = page.pdf_paragraph
        self.assertIs(next_line, other)
        self.assertEqual(joined.unicode, "Fig. 17. Results of the scanning.")
        self.assertEqual("".join(joined.pdf_paragraph_composition), joined.unicode)
        self.assertEqual((joined.box.x, joined.box.x2), (166,357))
        self.assertEqual(joined.layout_label, "figure_caption")
        self.assertEqual(layout.join_caption_edges(page), 0)
        for unknown in (frag("g. 1. Result", 186, 279, "figure_caption"),
                        frag("g. 1. Result", 173, 279, "figure_caption", owner=2),
                        frag("gure 1 shows results.", 173, 279, "plain text"),
                        frag("g. 1. Result", 173, 279, "table_body")):
            self.assertEqual(layout.join_caption_edges(Obj(pdf_paragraph=[head, unknown])), 0)

    def test_join_discretionary_break_before_translation_without_dropping_source_glyphs(self):
        def frag(value, x, y, width, face="Text"):
            glyphs = [Obj(char_unicode=c) for c in value]
            run = Obj(pdf_character=glyphs, pdf_style=Obj(font_id=face,font_size=8,graphic_state=None))
            return Obj(unicode=value, layout_label="plain text", box=_box(x,y,x+width,y+8),
                       xobj_id=5, pdf_paragraph_composition=[Obj(pdf_same_style_characters=run)])
        a = frag("The first experi", 15, 90, 76)
        mark = frag("-", 91, 90, 2)
        for wrong in (frag("ment.", 15, 67, 44), frag("ment.", 15, 80, 44, "Math"),
                      frag("X + Y", 15, 80, 44)):
            self.assertEqual(layout.join_detached_words(Obj(pdf_paragraph=[a,mark,wrong])), 0)
        b = frag("ment.", 15, 80, 44)
        page = Obj(pdf_paragraph=[a,mark,b])
        self.assertEqual(layout.join_detached_words(page), 1)
        self.assertEqual(len(page.pdf_paragraph), 1)
        joined = page.pdf_paragraph[0]
        self.assertEqual((joined.box.y,joined.box.x2), (80,93))
        self.assertEqual(joined.unicode, "The first experi-ment.")
        self.assertEqual("".join(g.char_unicode for c in joined.pdf_paragraph_composition
                                  for g in c.pdf_same_style_characters.pdf_character), joined.unicode)
        self.assertEqual(a.box.y,90)
        middle = frag("mental condi", 15, 80, 76)
        end = frag("tions.", 15, 70, 34)
        page = Obj(pdf_paragraph=[a, mark, middle, frag("-", 91, 80, 2), end])
        self.assertEqual(layout.join_detached_words(page), 2)
        self.assertEqual([p.unicode for p in page.pdf_paragraph], ["The first experi-mental condi-tions."])
        self.assertEqual((page.pdf_paragraph[0].box.y, page.pdf_paragraph[0].box.y2), (70,98))

    def test_merged_one_line_caption_can_have_tall_font_metrics(self):
        page = Obj(page_number=5, cropbox=Obj(box=_box()))
        glyph = Obj(box=_box(190,450,305,457))
        p = Obj(layout_label="figure_caption", pdf_style=Obj(font_size=7.2),
                pdf_paragraph_composition=[Obj(pdf_character=glyph)])
        layout.center_headline(page,p,_box(190,448,410,460),"Fig. 7. Results.")
        self.assertEqual((glyph.box.x+glyph.box.x2)/2,300)

    def test_caption_typography_does_not_split_one_word_into_two_prompts(self):
        def fragment(value, x, face):
            chars = [Obj(char_unicode=c) for c in value]
            run = Obj(pdf_character=chars, pdf_style=Obj(font_id=face,font_size=9,graphic_state=None))
            return Obj(unicode=value, box=_box(x, 491, x+len(value)*5, 500),
                       pdf_paragraph_composition=[Obj(pdf_same_style_characters=run)],
                       layout_label="figure_caption")
        for f, count in (("Bold",1), ("Italic",2)):
            a, b = fragment("Fi", 25, "Bold"), fragment("g. 2. Details.", 35, f)
            page = Obj(pdf_paragraph=[a, b])
            self.assertEqual(layout.join_caption_edges(page), 1)
            output = page.pdf_paragraph[0].pdf_paragraph_composition
            self.assertEqual(len(output), count)
            self.assertEqual("".join(c.char_unicode for o in output
                                      for c in o.pdf_same_style_characters.pdf_character), "Fig. 2. Details.")
            self.assertEqual(len(a.pdf_paragraph_composition[0].pdf_same_style_characters.pdf_character),2)

    def test_inline_formula_reserves_its_negative_left_bearing_within_a_line(self):
        def unit(symbol, width, left=0):
            obj = Obj(formular=symbol is None, is_space=False,
                      is_cjk_char=symbol is not None, mixed_character_blacklist=False,
                      try_get_unicode=lambda: symbol, width=width, height=10,
                      is_cannot_appear_in_line_end_punctuation=False)
            obj.relocate = lambda x, y, s: Obj(box=_box(x + left, y, x + left + width, y+10))
            return obj
        units = [unit("中", 10), unit(None, 18, -3), unit("文", 10)]
        para = Obj(pdf_style=Obj(font_size=10), first_line_indent=False)
        placed, ok = layout.layout_body(units, _box(0, 0, 38, 20), para)
        self.assertTrue(ok)
        self.assertEqual([u.box.x for u in placed], [0, 10, 28])
        self.assertEqual(placed[-1].box.x2, 38)

    def test_full_line_equation_can_share_space_with_a_final_punctuation_bearing(self):
        from unittest.mock import patch
        def unit(text, width):
            return Obj(formular=text is None, is_space=False, is_cjk_char=text is not None,
                       mixed_character_blacklist=False, try_get_unicode=lambda: text,
                       is_cannot_appear_in_line_end_punctuation=False, font_size=8, font=None,
                       width=width, height=8, relocate=lambda x, y, scale: Obj(
                           box=_box(x, y, x+width, y+8), is_space=False))
        u = [unit(None, 256.4), unit("。", 8)]
        para = Obj(pdf_style=Obj(font_size=8), first_line_indent=False)
        with patch.object(layout, "_ink_right", return_value=4.1):
            placed, ok = layout.layout_body(u, _box(0, 0, 263, 20), para)
            self.assertTrue(ok)
            self.assertEqual(len(placed), 2)
            self.assertEqual(placed[0].box.y, placed[1].box.y)
            self.assertEqual(placed[1].box.x, placed[0].box.x2)
            self.assertFalse(layout.layout_body(u, _box(0, 0, 260, 20), para)[1])
        # A full-width mark must still fit if its glyph actually takes the space.
        with patch.object(layout, "_ink_right", return_value=7.6):
            self.assertFalse(layout.layout_body(u, _box(0, 0, 263, 20), para)[1])

    def test_heading_inside_text_form_can_use_column_width_but_not_an_overlaid_image(self):
        # 某些会议论文把整页包在一个 Form 里，3.1 这类小标题扩展宽度时仍需避开插图。
        title = Obj(box=_box(54,311,132,322), layout_label="title", xobj_id=0,
                    pdf_style=Obj(font_size=10.91), optimal_scale=.65)
        body = Obj(box=_box(54,120,295,307), layout_label="plain text", xobj_id=0)
        page = Obj(pdf_paragraph=[title, body], cropbox=Obj(box=_box()),
                   pdf_form=[_form(30, _box(), "form", -1)],
                   pdf_xobject=[Obj(xref_id=30, xobj_id=0, box=_box())])
        boxes = {id(p):p.box for p in page.pdf_paragraph}
        layout.expand_heading(page, title, boxes)
        self.assertEqual(title.box.x2, 295)
        self.assertEqual(title.optimal_scale, 1.0)
        title.box, title.optimal_scale = boxes[id(title)], .65
        page.pdf_form.append(_form(39, _box(152,300,266,330)))
        layout.expand_heading(page, title, boxes)
        self.assertLess(title.box.x2, 152)
        title.box, title.optimal_scale = boxes[id(title)], .65
        page.pdf_xobject.clear()
        layout.expand_heading(page, title, boxes)
        self.assertEqual(title.box.x2, 132)

    def test_heading_space_stops_at_neighbor_and_does_not_cross_columns(self):
        title = Obj(box=_box(54,312,132,324), layout_label="title", xobj_id=-1,
                    pdf_style=Obj(font_size=11), optimal_scale=0.65, vertical=False)
        below = Obj(box=_box(53,150,296,307),layout_label="plain text", xobj_id=-1)
        obstacle = Obj(box=_box(190,310,215,324),layout_label="formula",xobj_id=-1)
        page = Obj(pdf_paragraph=[title,below,obstacle], cropbox=Obj(box=_box()),
                   page_layout=[],pdf_form=[],pdf_curve=[],pdf_figure=[])
        boxes = {id(p):p.box for p in page.pdf_paragraph}
        layout.expand_heading(page,title,boxes)
        self.assertLess(title.box.x2,190)
        self.assertEqual(title.box.x,54)
        self.assertEqual(title.box.y,312)
        self.assertEqual(title.box.y2,324)
        self.assertEqual(boxes[id(title)].x2,132)
        below.box = _box(316,150,558,307)
        boxes[id(below)] = below.box
        title.box, title.optimal_scale = boxes[id(title)], .65
        layout.expand_heading(page,title,boxes)
        self.assertEqual(title.box.x2,132)

    def test_model_and_dataset_identifiers_keep_leading_numbers(self):
        text = "利用3D-STS计算"
        costs = layout._break_costs(text,[Obj(is_cannot_appear_in_line_end_punctuation=False)]*len(text))
        self.assertEqual(costs[2],0)
        self.assertGreater(costs[3],0)

    def test_centering_is_limited_to_a_centered_headline_and_moves_visible_boxes(self):
        def glyph(x):
            return Obj(box=_box(x,690,x+15,705), visual_bbox=Obj(box=_box(x+1,691,x+14,704)))
        chars = [glyph(60),glyph(75)]
        p = Obj(layout_label="title", pdf_style=Obj(font_size=15),
                pdf_paragraph_composition=[Obj(pdf_character=c) for c in chars])
        page = Obj(page_number=0, cropbox=Obj(box=_box()))
        layout.center_headline(page, p, _box(60,685,330,705))
        self.assertEqual(chars[0].box.x, 60)
        layout.center_headline(page, p, _box(60,680,540,705))
        self.assertEqual(chars[0].box.x, 285)
        self.assertEqual(chars[1].visual_bbox.box.x2, 314)
        self.assertEqual(chars[1].box.y, 690)

    def test_centered_single_line_caption_stays_on_original_axis_after_translation(self):
        page = Obj(page_number=9, cropbox=Obj(box=_box(0,0,612,792)))
        for label, original, translated, center in (
            ("figure_caption", "Figure 4: Alert counts", "图 4　告警数", True),
            ("table_caption", "Table 1: Counts", "表 1　统计", True),
            ("fallback_line", "Figure 4: Alert counts", "图 4　告警数", True),
            ("plain text", "Figure 4 shows these results", "图 4 给出了结果", False),
            ("plain text", "Results of the experiment", "实验结果", False),
        ):
            with self.subTest(label=label):
                glyph = Obj(box=_box(121,566,265,575))
                p = Obj(layout_label=label, unicode=translated, pdf_style=Obj(font_size=9),
                        pdf_paragraph_composition=[Obj(pdf_character=glyph)])
                for source in (_box(121,560,491,580), _box(50,565,420,575)):
                    layout.center_headline(page,p,source,original)
                    self.assertEqual(glyph.box.x,121)
                layout.center_headline(page,p,_box(121,565,491,575),original)
                self.assertEqual(glyph.box.x,234 if center else 121)
                self.assertEqual(glyph.box.y,566)

    def test_detached_discretionary_hyphen_needs_both_translated_neighbors(self):
        first = Obj(unicode="前半句", layout_label="plain text", box=_box(40, 450, 238, 460), xobj_id=2)
        mark = Obj(unicode="-", layout_label="plain text", box=_box(239, 453, 242, 454), xobj_id=2)
        last = Obj(unicode="后半句", layout_label="plain text", box=_box(40, 420, 241, 449), xobj_id=2)
        page = Obj(pdf_paragraph=[first, mark, last])
        text = {id(first): "This is an illus", id(last): "trative example."}
        translated = {id(first), id(last)}
        self.assertEqual(layout.detached_breaks(page, text, translated), {id(mark): (id(first), id(last))})
        first.box.x2 = mark.box.x2 + 1
        self.assertEqual(layout.detached_breaks(page, text, translated), {id(mark): (id(first), id(last))})
        self.assertFalse(layout.detached_breaks(page, text, {id(first)}))
        last.xobj_id = 3
        self.assertFalse(layout.detached_breaks(page, text, translated))
        last.xobj_id = 2
        text[id(last)] = "42 test."
        self.assertFalse(layout.detached_breaks(page, text, translated))

    def test_vector_word_separator_needs_original_adjacent_letters(self):
        def glyph(letter, order, x):
            return Obj(char_unicode=letter, render_order=order, box=_box(x, 80, x+4, 90),
                       pdf_style=Obj(font_size=10), xobj_id=2)
        chars = [glyph("s", 4, 10), glyph("D", 6, 17)]
        comp = Obj(pdf_same_style_characters=Obj(pdf_character=chars), pdf_character=None,
                   pdf_line=None, pdf_formula=None)
        owner = Obj(layout_label="plain text")
        rule = Obj(box=_box(14,80.2,17,80.2), render_order=5, xobj_id=2,
                   stroke_path=True, fill_background=False,
                   pdf_path=[Obj(op="m"),Obj(op="l")])
        page = Obj(pdf_curve=[rule])
        snaps = {id(owner): (owner, "s D", [comp])}
        self.assertEqual(layout.vector_separators(page, snaps, [owner]), {id(rule):id(owner)})
        rule.box = _box(14, 87, 17, 87)
        self.assertFalse(layout.vector_separators(page, snaps, [owner]))
        rule.box = _box(14, 80, 17, 80)
        chars[0].char_unicode = "2"
        self.assertFalse(layout.vector_separators(page, snaps, [owner]))

    def test_form_needs_matching_page_extent_and_text_ownership(self):
        forms = [_form(30, _box(), "form"), _form(31, _box(), "form"),
                 _form(32, _box(), "image"), _form(33, _box(20, 300, 200, 430), "form")]
        objects = [Obj(xref_id=30+i, xobj_id=i+1, box=f.box) for i, f in enumerate(forms)]
        page = Obj(pdf_form=forms, pdf_xobject=objects, pdf_paragraph=[Obj(xobj_id=n) for n in (1,3,4)])
        self.assertEqual(layout.page_text_containers(page, (0, 0, 600, 800)), {id(forms[0])})

    def test_only_repeated_translucent_images_under_source_text_are_backgrounds(self):
        with pymupdf.open() as pdf:
            sample = pymupdf.Pixmap(pymupdf.csRGB, 12, 12, bytes((0,0,0))*144, False)
            masks = [pymupdf.Pixmap(pymupdf.csGRAY, 12, 12, bytes([alpha])*144, False)
                     for alpha in (26, 255, 17)]
            pages = []
            for index in range(3):
                real = pdf.new_page(width=600, height=800)
                forms = []
                for which, mask in enumerate(masks):
                    if which == 2 and index:
                        continue
                    xref = real.insert_image(pymupdf.Rect(60, 270, 540, 530),
                                             stream=sample.tobytes("png"), mask=mask.tobytes("png"),
                                             keep_proportion=False)
                    forms.append(_form(xref, _box(60,270,540,530)))
                pages.append(Obj(page_number=index, pdf_form=forms,
                                 pdf_paragraph=[Obj(box=_box(70,200,270,540), layout_label="plain text",
                                                    unicode="a sentence from the original " * 10)],
                                 cropbox=Obj(box=_box())))
            self.assertEqual(layout.repeated_text_backgrounds(pages, pdf),
                             {id(p.pdf_form[0]) for p in pages})
            for page in pages:
                page.pdf_paragraph[0].box = _box(70, 650, 300, 760)
            self.assertEqual(layout.repeated_text_backgrounds(pages, pdf), set())


if __name__ == "__main__":
    unittest.main()
