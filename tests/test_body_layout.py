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
    def test_embedded_page_number_is_not_part_of_a_caption_year(self):
        from babeldoc.format.pdf.document_il import il_version_1 as il

        def fixture(printed="3", floor=29, previous=True):
            style=il.PdfStyle(font_id="caption",font_size=12)
            def glyph(c,x,y,n):
                box=il.Box(x,y,x+6,y+12)
                return il.PdfCharacter(char_unicode=c,pdf_style=style,xobj_id=0,
                    render_order=n,sub_render_order=0,box=box,visual_bbox=il.VisualBbox(box=box))
            def line(value,x,y,order):
                chars=[glyph(c,x+i*6,y,order+i)for i,c in enumerate(value)]
                item=il.PdfSameStyleCharacters(pdf_style=style,pdf_character=chars,
                                               box=il.Box(x,y,x+6*len(value),y+12))
                return il.PdfParagraphComposition(pdf_same_style_characters=item)
            def page(n,para):
                return il.Page(page_number=n,cropbox=il.Cropbox(box=il.Box(0,0,600,800)),pdf_paragraph=[para])
            def witness(n):
                return page(n,il.PdfParagraph(box=il.Box(297,55,303,65),unicode=str(n+1),layout_label="abandon"))
            number=glyph(printed,297,54,999)
            formula=il.PdfParagraphComposition(pdf_formula=il.PdfFormula(
                pdf_character=[number],box=number.box))
            body=il.PdfParagraph(unicode="Figure 1, "+printed+" 1984.",layout_label="figure_caption",
                box=il.Box(54,floor,546,96),pdf_style=style,xobj_id=0,
                pdf_paragraph_composition=[line("Figure 1, ",427,54,0),formula,line("1984.",54,37,40)])
            return ([witness(0),witness(1)] if previous else []) + [page(2,body),witness(3)]

        for bad in ({"printed":"8"},{"floor":8},{"previous":False}):
            pages=fixture(**bad)
            self.assertEqual(layout.separate_caption_folios(pages),0)
            self.assertEqual(len(pages[-2].pdf_paragraph[0].pdf_paragraph_composition),3)
        pages=fixture()
        self.assertEqual(layout.separate_caption_folios(pages),1)
        p=pages[2]
        self.assertEqual(len(p.pdf_paragraph[0].pdf_paragraph_composition),2)
        self.assertNotIn("3",p.pdf_paragraph[0].unicode)
        self.assertIn("1984",p.pdf_paragraph[0].unicode.replace(" ",""))
        mark,=p.pdf_character
        self.assertEqual((mark.char_unicode,mark.render_order,mark.box.x),("3",999,297))
        self.assertLess(mark.box.y2,p.pdf_paragraph[0].box.y)
        self.assertGreater(mark.box.y,0)
        self.assertEqual(mark.visual_bbox.box.y,mark.box.y)
        self.assertEqual(layout.separate_caption_folios(pages),0)

    def test_centered_folio_reserves_its_height_across_both_output_columns(self):
        page_no=Obj(layout_label="abandon",unicode="3746")
        repeated=Obj(layout_label="plain text",unicode="Page 12 of 18")
        table_cell=Obj(layout_label="table",unicode="11")
        unrelated=Obj(layout_label="plain text",unicode="2025")
        caption=Obj(layout_label="abandon",unicode="8.5%")
        rows=[page_no,repeated,table_cell,unrelated,caption]
        source={id(i):_box(289,47,311,57) for i in rows}
        source[id(repeated)]=_box(269,744,329,754)
        state={id(repeated)}
        bands=layout._folio_bands(rows,source,(0,0,600,800),state)
        self.assertEqual(len(bands),2)
        bottom,top=sorted(bands,key=lambda b:b.y)
        self.assertEqual((bottom.x,bottom.y,bottom.x2),(0,0,600))
        self.assertGreater(bottom.y2,57)
        self.assertLessEqual(bottom.y2,62)
        self.assertEqual((top.x,top.x2,top.y2),(0,600,800))
        self.assertLess(top.y,744)
        source[id(page_no)]=_box(289,234,311,244)
        source[id(repeated)]=_box(40,744,80,754)
        self.assertFalse(layout._folio_bands(rows,source,(0,0,600,800),state))

    def test_code_like_comparands_keep_glyphs_but_labels_and_explanation_remain_translatable(self):
        from babeldoc.format.pdf.document_il import il_version_1 as il

        def part(value,x,y,font,order):
            style=il.PdfStyle(font_id=font,font_size=10)
            run=il.PdfSameStyleCharacters(pdf_style=style,box=il.Box(x,y,x+5*len(value),y+10),
                    pdf_character=[il.PdfCharacter(pdf_style=style,char_unicode=c,render_order=order+i,
                         box=il.Box(x+i*5,y,x+(i+1)*5,y+10)) for i,c in enumerate(value)])
            return il.PdfParagraphComposition(pdf_same_style_characters=run)

        for font in ("QWERTY+CMTT10","CourierNewPSMT","Times-Roman"):
            pieces = [part("Candidate:",45,410,"main",1),part("it it it it.",100,410,"item",20),
                      part("Reference 1:",45,390,"main",42),part("It is outside.",112,390,"item",64),
                      part("The score is lower.",45,370,"main",100)]
            p = il.PdfParagraph(pdf_paragraph_composition=pieces,box=il.Box(45,370,185,420),
                                layout_label="plain text",debug_id="p",render_order=1,
                                unicode="Candidate: it it it it. Reference 1: It is outside. The score is lower.")
            page = il.Page(pdf_paragraph=[p],pdf_font=[il.PdfFont(font_id="item",name=font)])
            fixed = layout.split_labeled_examples(page)
            if font == "Times-Roman":
                self.assertFalse(fixed)
                self.assertEqual(page.pdf_paragraph,[p])
                continue
            self.assertEqual([v.unicode for v in page.pdf_paragraph if id(v) in fixed],
                             ["it it it it.", "It is outside."])
            self.assertEqual([v.unicode for v in page.pdf_paragraph if id(v) not in fixed],
                             ["Candidate:", "Reference 1:", "The score is lower."])
            self.assertEqual([v.render_order for v in page.pdf_paragraph], [1,20,42,64,100])
            self.assertEqual([id(c)for v in page.pdf_paragraph for c in v.pdf_paragraph_composition],
                             [id(c)for c in pieces])
            self.assertFalse(layout.split_labeled_examples(page))

    def test_printed_table_title_outside_the_table_is_not_a_note(self):
        for text, kind in (("Table 9. Detection results.", "table_caption"),
                           ("Table 8: Ablation experiments", "table_caption"),
                           ("Source: Tables 2 and 3.", "table_footnote"),
                           ("Table 1 shows the main result", "table_footnote")):
            p=Obj(layout_label="table_footnote",unicode=text)
            layout.join_caption_edges(Obj(pdf_paragraph=[p]))
            self.assertEqual(p.layout_label,kind)

    def test_separate_consecutive_superscript_notes_at_same_left_edge(self):
        from babeldoc.format.pdf.document_il import il_version_1 as il

        def run(value, x, y, size, raised):
            style = il.PdfStyle(font_id="Base", font_size=size)
            chars = [il.PdfCharacter(char_unicode=c, pdf_style=style, xobj_id=1,
                                     box=il.Box(x+3*i, y, x+3*i+3, y+size), render_order=i)
                     for i, c in enumerate(value)]
            rect = il.Box(x, y, x+3*len(value), y+size)
            if raised:
                return il.PdfParagraphComposition(pdf_formula=il.PdfFormula(box=rect, pdf_character=chars))
            return il.PdfParagraphComposition(pdf_same_style_characters=il.PdfSameStyleCharacters(
                box=rect, pdf_style=style, pdf_character=chars))

        for fault in ("none", "same line", "ordinary number", "different column", "unrelated"):
            number = "12" if fault == "unrelated" else "10"
            x = 320 if fault == "different column" else 54
            y = 99 if fault == "same line" else 86
            size = 9 if fault == "ordinary number" else 6
            runs = [run("9", 57, 103, 6, True), run("Values end at 1024.", 60, 99, 9, False),
                    run(number, x, y+4, size, True), run("https://example.com", x+6, y, 9, False)]
            runs[0].pdf_formula.pdf_character[0].render_order = 411
            runs[2].pdf_formula.pdf_character[0].render_order = 435
            p = il.PdfParagraph(box=il.Box(54, 86, 230, 109), pdf_style=il.PdfStyle(font_size=9),
                                layout_label="abandon", pdf_paragraph_composition=runs,
                                unicode="9Values end at 1024.10https://example.com", debug_id="test",
                                render_order=411)
            page = il.Page(pdf_paragraph=[p], cropbox=il.Cropbox(box=il.Box(0, 0, 600, 800)))
            count = layout.split_numbered_notes(page)
            if fault != "none":
                self.assertEqual(count, 0, fault)
                self.assertIs(page.pdf_paragraph[0], p)
                continue
            self.assertEqual(count, 1)
            a, b = page.pdf_paragraph
            self.assertEqual(a.unicode, "9Values end at 1024.")
            self.assertEqual(b.unicode, "10https://example.com")
            self.assertNotEqual(a.debug_id, b.debug_id)
            self.assertEqual([a.render_order, b.render_order], [411, 435])
            self.assertGreater(a.box.y, b.box.y2)
            self.assertEqual([id(c) for q in page.pdf_paragraph for c in q.pdf_paragraph_composition],
                             [id(c) for c in runs])
            self.assertEqual(layout.split_numbered_notes(page), 0)

    def test_raise_small_caps_caption_only_when_it_has_spare_height_and_width(self):
        for width, height, kind, expect in [(336,21,"table_caption",7.6),(160,9,"table_caption",6.4),
                                            (336,21,"plain text",6.4),(95,21,"figure_caption",6.4)]:
            original=Obj(font_size=6.4)
            text="小字号图题应在有效空间内保持清晰"
            piece=Obj(unicode=text,pdf_style=original)
            p=Obj(layout_label=kind,box=_box(0,200,width,200+height),pdf_style=original,unicode=text,
                  pdf_paragraph_composition=[Obj(pdf_same_style_unicode_characters=piece)])
            layout.fit_small_caption(p)
            self.assertEqual(piece.pdf_style.font_size,expect)
            self.assertEqual(original.font_size,6.4)
            self.assertEqual(p.pdf_style.font_size,expect)
    def test_short_line_overhangs_and_middle_of_footnote_are_recovered_before_splitting(self):
        def region(kind, left,bottom,right,top):
            return Obj(class_name=kind,box=_box(left,bottom,right,top))
        for kind in ("plain text", "abandon"):
            mask = region(kind,54 if kind=="plain text" else 125,100,430 if kind=="plain text" else 354,110)
            line = region("fallback_line",40,100,436,110)
            page = Obj(page_layout=[line,mask])
            self.assertEqual(layout.extend_prose_edges(page),1)
            self.assertEqual((mask.box.x,mask.box.x2),(40,436))
            self.assertEqual(layout.extend_prose_edges(page),0)
        for extra in ("plain text","figure","table","title","isolate_formula"):
            primary = region("plain text",55,75,210,110)
            page=Obj(page_layout=[primary,region("fallback_line",42,96,210,108),
                                  region(extra,22,90,49,110)])
            self.assertEqual(layout.extend_prose_edges(page),0,extra)
            self.assertEqual(primary.box.x,55)
    def test_single_column_detector_keeps_mixed_pages_independent(self):
        wide = _box(28, 680, 540, 745)
        body = _box(28, 220, 540, 670)
        left = _box(28, 190, 287, 480)
        right = _box(315, 200, 541, 440)
        self.assertTrue(layout._single_flow([wide, body], 600))
        self.assertFalse(layout._single_flow([wide, left, right], 600))
        self.assertFalse(layout._single_flow([left, right], 600))

    def test_fast_intersection_matches_first_glyph_pair_including_empty_space(self):
        ink = [_box(5,10,9,16), _box(5,25,9,31)]
        white = _box(3,17,12,24)
        edge = _box(3,12,5,13)
        hit = _box(4,28,8,29)
        other = _box(4,11,9,15)
        for obstacles in ([], [white,edge], [edge,hit], [hit,other,white], [white]*200+[hit]):
            expected = next(((b,t) for b in ink for t in obstacles if layout._overlaps(b,t)),None)
            self.assertEqual(layout._first_overlap(ink,obstacles),expected)

    @staticmethod
    def numeric_piece(text, x, label="plain text", y=44, owner=1, layout_id=7):
        style = Obj(font_id="Times", font_size=9, graphic_state=None)
        chars = [Obj(char_unicode=c, box=_box(x+4*i,y,x+4*i+4,y+9), render_order=int(x/4)+i)
                 for i,c in enumerate(text)]
        rect = _box(x,y,x+4*len(text),y+9)
        run = Obj(pdf_style=style, pdf_character=chars, box=rect)
        return Obj(unicode=text, box=rect, layout_label=label, layout_id=layout_id, xobj_id=owner,
                   pdf_paragraph_composition=[Obj(pdf_same_style_characters=run)])

    def test_lowercase_letter_split_out_by_a_second_layout_box(self):
        piece = self.numeric_piece
        for mode in ("ok","column","vertical","order","unrelated","math"):
            left = piece("Readin", 32)
            mark = piece("g", 56,layout_id=22)
            right = piece("and writin", 62)
            second = piece("g", 102,layout_id=22)
            stop = piece(".", 106)
            page = Obj(pdf_paragraph=[left,mark,right,second,stop])
            if mode == "column":
                right.pdf_paragraph_composition[0].pdf_same_style_characters.pdf_character[0].box.x += 84
            if mode == "vertical":
                mark.pdf_paragraph_composition[0].pdf_same_style_characters.pdf_character[0].box.y -= 6
            if mode == "order":
                mark.pdf_paragraph_composition[0].pdf_same_style_characters.pdf_character[0].render_order = 919
            if mode == "unrelated":
                right.layout_id = 33
            if mode == "math":
                mark.layout_label = "isolate_formula"
            before = sum(len(r.pdf_same_style_characters.pdf_character) for p in page.pdf_paragraph
                         for r in p.pdf_paragraph_composition)
            joined = layout.join_detached_words(page)
            if mode == "ok":
                self.assertEqual(joined, 2)
                self.assertEqual(len(page.pdf_paragraph),1)
                self.assertEqual(page.pdf_paragraph[0].unicode, "Reading and writing.")
                self.assertEqual(layout.join_detached_words(page),0)
            else:
                self.assertIs(page.pdf_paragraph[0],left)
                self.assertIs(page.pdf_paragraph[1],mark)
            after = sum(len(r.pdf_same_style_characters.pdf_character) for p in page.pdf_paragraph
                        for r in p.pdf_paragraph_composition)
            self.assertEqual(before, after)

    def test_detached_final_title_letter_uses_the_physical_baseline_and_glyph_order(self):
        for mode in ("same", "gap", "next", "other"):
            title = self.numeric_piece("4.1 Experimental protoco",40,"title")
            last = self.numeric_piece("l",title.box.x2,"fallback_line",layout_id=8)
            if mode=="gap":
                last.pdf_paragraph_composition[0].pdf_same_style_characters.pdf_character[0].box.x+=7
            if mode=="next":last.layout_label="plain text"
            if mode=="other":last.xobj_id=4
            page=Obj(pdf_paragraph=[title,last])
            changed=layout.join_detached_words(page)
            self.assertEqual(changed,int(mode=="same"))
            if changed:
                self.assertEqual(page.pdf_paragraph[0].unicode,"4.1 Experimental protocol")
                self.assertEqual(page.pdf_paragraph[0].layout_label,"title")

    def test_acronym_and_superscript_rejoin_title_without_removing_the_footnote(self):
        for defect in ("none", "different font", "large gap", "different line"):
            brand = self.numeric_piece("EXA:", 20, "fallback_line")
            title = self.numeric_piece("New Experimental Metho", 40, "title")
            tail = self.numeric_piece("d", title.box.x2, "fallback_line")
            tail.unicode = "d∗"
            symbol = Obj(pdf_same_style_characters=None, pdf_formula=Obj())
            tail.pdf_paragraph_composition.append(symbol)
            first = brand.pdf_paragraph_composition[0].pdf_same_style_characters
            first.pdf_character[-1].render_order += 1
            if defect == "different font":
                first.pdf_style.font_id = "Else"
            elif defect == "large gap":
                first.pdf_character[-1].box.x2 -= 22
            elif defect == "different line":
                first.pdf_character[-1].box.y -= 12
            page = Obj(pdf_paragraph=[brand, title, tail])
            self.assertEqual(layout.join_detached_words(page), 2 if defect == "none" else 1)
            p = page.pdf_paragraph[-1]
            self.assertEqual(p.unicode, ("EXA: " if defect == "none" else "")+"New Experimental Method∗")
            self.assertIs(p.pdf_paragraph_composition[-1], symbol)
            self.assertEqual(p.layout_label, "title")
            self.assertEqual(layout.join_detached_words(page), 0)

    def test_detached_initial_letter_rejoins_a_title_in_the_same_font(self):
        first = self.numeric_piece("R", 20, "fallback_line",layout_id=22)
        head = self.numeric_piece("esearch Method",24,"title")
        page=Obj(pdf_paragraph=[first,head])
        self.assertEqual(layout.join_detached_words(page),1)
        self.assertEqual(page.pdf_paragraph[0].unicode, "Research Method")
        self.assertEqual(page.pdf_paragraph[0].layout_label,"title")
        self.assertEqual(page.pdf_paragraph[0].box.x,20)

    def test_section_number_and_tail_of_two_words_join_the_same_heading(self):
        first = self.numeric_piece("3.3",20,"fallback_line")
        title = self.numeric_piece(". Higher learnin",first.box.x2,"title")
        last = self.numeric_piece("g rates",title.box.x2,"fallback_line")
        page = Obj(pdf_paragraph=[first,title,last])
        self.assertEqual(layout.join_detached_words(page),2)
        self.assertEqual(page.pdf_paragraph[0].unicode,"3.3. Higher learning rates")
        self.assertEqual(page.pdf_paragraph[0].layout_label,"title")

    def test_thin_image_below_a_printed_word_is_not_a_column_divider(self):
        chars = [Obj(char_unicode=c,render_order=8+i,box=_box(10+i*5,80,15+i*5,90),
                     pdf_style=Obj(font_size=10),xobj_id=1)for i,c in enumerate("TASK")]
        line = Obj(box=_box(10,77,30,77.5),render_order=12,xobj_id=1,form_type="image")
        comp = Obj(pdf_same_style_characters=Obj(pdf_character=chars),pdf_line=None,
                   pdf_character=None,pdf_formula=None)
        owner=Obj(layout_label="plain text")
        snaps={id(owner):(owner,"TASK",[comp])}
        page=Obj(pdf_form=[line])
        self.assertEqual(layout.vector_separators(page,snaps,[owner]),{id(line):id(owner)})
        for obj in (dict(render_order=20),dict(box=_box(9,76,48,76.5)),dict(xobj_id=0),
                    dict(form_type="form"),dict(box=_box(10,70,30,79))):
            page.pdf_form=[Obj(**(vars(line)|obj))]
            self.assertFalse(layout.vector_separators(page,snaps,[owner]))

    def test_code_identifier_with_drawn_underscores_on_a_wrap(self):
        def ch(letter,x,y,order):
            return Obj(char_unicode=letter,render_order=order,box=_box(x,y,x+5.25,y+10),
                       pdf_style=Obj(font_size=10,font_id="Mono"),xobj_id=0)
        chars=[ch("Y",67,90,8),ch("Z",73,90,9),ch("T",10,78,11),ch("S",16,78,12)]
        def line(x,y):
            return Obj(box=_box(x,y,x+6,y),stroke_path=True,fill_background=False,
                       pdf_path=[Obj(op="m"),Obj(op="l")],render_order=10,xobj_id=0)
        owner=Obj(box=_box(10,68,85,130))
        comp=Obj(pdf_same_style_characters=Obj(pdf_character=chars),pdf_character=None,
                 pdf_line=None,pdf_formula=None)
        scene=Obj(pdf_curve=[line(79,87.65)])
        source={id(owner):(owner,"YZ TS",[comp])}
        self.assertEqual(layout.vector_separators(scene,source,[owner]),{id(scene.pdf_curve[0]):id(owner)})
        chars[2].box=_box(85.9,90,91.15,100)
        self.assertTrue(layout.vector_separators(scene,source,[owner]))
        scene.pdf_curve[0] = line(79,85)
        self.assertFalse(layout.vector_separators(scene,source,[owner]))

    def test_mid_number_punctuation_can_belong_to_the_neighbouring_heading(self):
        part = self.numeric_piece
        for text, dot, tail in [("Section 5", ".", "2 explains why."), ("Count 1", ",", "200 rows")]:
            x = 40 + len(text)*4
            left = part(text,40)
            right = part(tail,x+4)
            page = Obj(pdf_paragraph=[left,part(dot,x,"title",layout_id=10),right])
            self.assertEqual(layout.join_detached_stops(page), 2)
            self.assertEqual(layout.join_detached_stops(page), 0)
            joined, = page.pdf_paragraph
            self.assertEqual(joined.unicode, text+dot+tail)
            cells, = joined.pdf_paragraph_composition
            self.assertEqual("".join(c.char_unicode for c in cells.pdf_same_style_characters.pdf_character),
                             joined.unicode)
            self.assertEqual(joined.box.x2,right.box.x2)
            self.assertEqual(left.unicode,text)
            self.assertEqual(left.box.x2,x)

    def test_do_not_join_unrelated_columns_table_or_equations(self):
        part = self.numeric_piece
        for mark,right in [(part(".",76),part("2 follows",80,y=34)),
                           (part(".",76),part("2 follows",80,owner=4)),
                           (part(".",76),part("2 follows",80,layout_id=8)),
                           (part(".",76),part("2 follows",93)),
                           (part(".",76,"table"),part("2 follows",80)),
                           (part(".",76),part("2 follows",80,"formula")),
                           (part(",",76),part("2 follows",80))]:
            page=Obj(pdf_paragraph=[part("Section 5",40),mark,right])
            self.assertEqual(layout.join_detached_stops(page),0)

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

    def test_complete_table_number_may_precede_several_detached_word_fragments(self):
        parts = []
        x = 40
        for idx, text in enumerate(("Table 2. Compar", "ison of summ", "aries", "Table 3. Another caption")):
            p = self.numeric_piece(text, x, "table_caption",layout_id=idx)
            parts.append(p)
            x = p.box.x2
        page = Obj(pdf_paragraph=parts)
        self.assertEqual(layout.join_caption_edges(page), 2)
        self.assertEqual([p.unicode for p in page.pdf_paragraph],
                         ["Table 2. Comparison of summaries","Table 3. Another caption"])
        self.assertEqual(layout.join_caption_edges(page),0)
        a = self.numeric_piece("Figure 4. Baseli",20,"figure_caption")
        b = self.numeric_piece("ne", a.box.x2+32,"figure_caption")
        self.assertEqual(layout.join_caption_edges(Obj(pdf_paragraph=[a,b])),0)
        lead = self.numeric_piece("Table 4. Several",20,"table_caption")
        end = self.numeric_piece("experiments",lead.box.x2+2,"table_caption")
        page = Obj(pdf_paragraph=[lead,end])
        self.assertEqual(layout.join_caption_edges(page),1)
        self.assertEqual(page.pdf_paragraph[0].unicode,"Table 4. Several experiments")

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

    def test_raised_reference_digit_is_separated_from_following_number(self):
        digit = Obj(char_unicode="4", pdf_style=Obj(font_size=7.2))
        formula = Obj(y_offset=3.2, pdf_character=[digit])
        left = Obj(formular=formula, is_space=False)
        right = Obj(formular=None, is_space=False, try_get_unicode=lambda:"2")
        self.assertGreaterEqual(layout._mixed_gap(left, right, 9), 2)
        for amount, char in [(0,"2"),(-2,"2"),(3.2,"。"),(3.2,"年")]:
            formula.y_offset=amount
            right.try_get_unicode=lambda:char
            self.assertEqual(layout._mixed_gap(left,right,9),0)
        right.try_get_unicode=lambda:"2"
        digit.char_unicode="x"
        self.assertEqual(layout._mixed_gap(left,right,9),0)

    def test_short_inline_result_moves_with_operand_when_both_fit_next_line(self):
        def unit(text, width=5, math=False):
            value = Obj(pdf_character=[Obj(char_unicode=c) for c in text]) if math else None
            u=Obj(formular=value, is_space=False, is_cjk_char=not text.isascii(),
                  mixed_character_blacklist=False, try_get_unicode=lambda:None if math else text,
                  width=width, height=10, is_cannot_appear_in_line_end_punctuation=False)
            u.relocate=lambda x,y,s:Obj(box=_box(x,y,x+width,y+10), text=text)
            return u
        units=[unit(c,10)for c in "这是一个公式，其值为"]
        units.extend([unit("s",8,True),*[unit(c)for c in "（T-A）"],
                      unit("=0.71",23,True),unit("。",10)])
        para=Obj(pdf_style=Obj(font_size=10),first_line_indent=False)
        placed,ok=layout.layout_body(units,_box(0,0,144,48),para)
        self.assertTrue(ok)
        self.assertEqual(placed[-8].box.y,placed[-1].box.y)
        self.assertEqual("".join(a.text for a in placed),"这是一个公式，其值为s（T-A）=0.71。")
        # A very narrow column may still break at a mathematical boundary.
        placed,ok=layout.layout_body(units,_box(0,0,38,165),para)
        self.assertTrue(ok)
        self.assertEqual(len(placed),len(units))
        self.assertTrue(all(a.box.x2<=38 for a in placed))

    def test_whitespace_after_a_styled_link_must_not_strand_following_punctuation(self):
        for text in ["参见附录B ，其中有例子。","参考文献[3]  。下面继续。",
                     "第一组  ）用于对照。","测试图2\u00a0，位置正确。"]:
            def unit(c):
                w = 2 if c.isspace() else 8
                return Obj(formular=None,is_space=c.isspace(),is_cjk_char=True,
                    mixed_character_blacklist=False,try_get_unicode=lambda:c,width=w,height=8,
                    is_cannot_appear_in_line_end_punctuation=False,
                    relocate=lambda x,y,s:Obj(box=_box(x,y,x+w,y+8), text=c))
            units = [unit(c) for c in text]
            para = Obj(pdf_style=Obj(font_size=8),first_line_indent=False)
            for width in range(36,90,3):
                placed,ok=layout.layout_body(units,_box(0,0,width,250),para)
                self.assertTrue(ok, (text,width))
                rows={}
                for c in placed:
                    rows.setdefault(c.box.y,[]).append(c.text)
                self.assertTrue(all("".join(row).lstrip()[:1] not in "，。）]" for row in rows.values()),
                                (width,rows))
                self.assertEqual("".join(c.text for c in placed if not c.text.isspace()),
                                 "".join(text.split()))

    def test_tiny_visual_box_cannot_advance_a_math_letter_by_a_fraction_of_its_width(self):
        glyph = Obj(char_unicode="𝑌", pdf_style=Obj(font_size=10), box=_box(2, 0, 7.5, 10),
                    visual_bbox=Obj(box=_box(2.6, 0, 3.6, 1)))
        moved = Obj(box=glyph.visual_bbox.box, formular=Obj(pdf_character=[glyph]))
        unit = Obj(formular=moved.formular, relocate=lambda *_:moved)
        self.assertGreaterEqual(layout._extent(unit).advance, 7.5)
        for text, box in ((".", _box(2.6, 0, 3.6, 1)), ("𝑌", _box(2.1, 0, 7.3, 7))):
            glyph.char_unicode = text
            moved.box = glyph.visual_bbox.box = box
            self.assertAlmostEqual(layout._extent(unit).advance, box.x2)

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

    def test_magnitudes_in_math_fonts_keep_the_decimal_or_group_separator(self):
        for value,suffix in (("节省13.\ufffc","5×"),("共有2,\ufffc","700×"),
                             ("达到12.\ufffc","4%")):
            units=[Obj(is_space=False,is_cannot_appear_in_line_end_punctuation=False) for _ in value]
            units[-1].formular=Obj(pdf_character=[Obj(char_unicode=c)for c in suffix])
            self.assertEqual(layout._break_costs(value,units)[-2],4)
            units[-1].formular.pdf_character=[Obj(char_unicode="x")]
            self.assertNotEqual(layout._break_costs(value,units)[-2],4)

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

    def test_short_final_line_of_a_centered_title_is_balanced_at_the_same_size(self):
        text = "多模态方法在可解释知识检索中的应用研究"
        chars=[]
        for i, letter in enumerate(text):
            last=i==len(text)-1
            x=120 if last else 120+18*i
            y=675 if last else 701
            chars.append(Obj(char_unicode=letter,box=_box(x,y,x+18,y+18),vertical=False,
                             visual_bbox=Obj(box=_box(x+1,y+1,x+17,y+17))))
        p=Obj(layout_label="title",pdf_style=Obj(font_size=18),
              pdf_paragraph_composition=[Obj(pdf_character=c)for c in chars])
        page=Obj(page_number=0,cropbox=Obj(box=_box()))
        layout.center_headline(page,p,_box(120,670,480,722))
        for y in (701,675):
            line=[c for c in chars if c.box.y==y]
            self.assertGreaterEqual(len(line),6)
            self.assertAlmostEqual((line[0].box.x+line[-1].box.x2)/2,300)
            self.assertTrue(all(c.box.x2-c.box.x==18 and c.visual_bbox.box.y==c.box.y+1 for c in line))
        self.assertEqual("".join(c.char_unicode for c in chars),text)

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

    def test_drawn_separator_after_layer_number_needs_glyph_and_identifier_evidence(self):
        for prefix,after,valid in (("layer2","x",True),("block3","1",True),("2","x",False),
                                     ("layer2","evidence",False)):
            start=20+4*len(prefix)
            seq=[Obj(char_unicode=c,render_order=i+1,box=_box(20+4*i,80,24+4*i,90),
                     pdf_style=Obj(font_id="f",font_size=10),xobj_id=0) for i,c in enumerate(prefix)]
            right=[Obj(char_unicode=c,render_order=i+len(prefix)+2,box=_box(start+4+i*4,80,start+8+i*4,90),
                       pdf_style=seq[0].pdf_style,xobj_id=0)for i,c in enumerate(after)]
            rule=Obj(box=_box(start+.6,80.2,start+3.6,80.2),stroke_path=True,fill_background=False,
                     pdf_path=[Obj(op="m"),Obj(op="l")],render_order=len(prefix)+1,xobj_id=0)
            part=Obj(pdf_same_style_characters=Obj(pdf_character=seq+right),pdf_formula=None)
            text=Obj(unicode="采用 "+prefix+" "+after+" 网络")
            p=Obj(unicode=text.unicode,pdf_paragraph_composition=[Obj(pdf_same_style_unicode_characters=text)])
            marks=layout.vector_separators(Obj(pdf_curve=[rule]),{id(p):(p,"",[part])},[p])
            self.assertEqual(bool(marks),valid)
            self.assertEqual(text.unicode,"采用 "+prefix+("_"if valid else " ")+after+" 网络")
            self.assertEqual(p.unicode,text.unicode)
            rule.box.y=rule.box.y2=83
            self.assertFalse(layout.vector_separators(Obj(pdf_curve=[rule]),{id(p):(p,"",[part])},[p]))

    def test_implicit_font_gaps_delimit_identifier_prefix_and_suffix(self):
        run=Obj(unicode="使用 layer4 x 和其他层")
        p=Obj(unicode=run.unicode,pdf_paragraph_composition=[Obj(pdf_same_style_unicode_characters=run)])
        raw="andlayer4xand"
        letters=[]
        for i,v in enumerate(raw):
            x=5*i+(2.5 if i>=3 else 0)+(3 if i>=9 else 0)+(2.5 if i>=10 else 0)
            letters.append(Obj(char_unicode=v,box=_box(x,50,x+5,60),pdf_style=Obj(font_size=10)))
        self.assertTrue(layout._restore_identifier(p,letters,9,numbered=True))
        self.assertEqual(p.unicode,"使用 layer4_x 和其他层")
        for i,c in enumerate(letters):
            c.render_order=i+1+(i>=9)
            c.pdf_style.font_id="f"
            c.xobj_id=0
        mark=Obj(box=_box(47.5,50.2,50.5,50.2),stroke_path=True,fill_background=False,
                 pdf_path=[Obj(op="m"),Obj(op="l")],render_order=10,xobj_id=0)
        part=Obj(pdf_same_style_characters=Obj(pdf_character=letters),pdf_formula=None)
        original=Obj(pdf_paragraph_composition=[part],unicode=raw)
        page=Obj(pdf_curve=[mark],pdf_paragraph=[original])
        proof=layout.drawn_identifiers(page)
        self.assertEqual(layout.prepare_identifiers(raw,proof[id(original)]),"and layer4_x and")
        self.assertEqual(layout.prepare_identifiers("layer4 x pair",proof[id(original)]),"layer4_x pair")
        self.assertEqual(layout.prepare_identifiers("layer4x layer4x",proof[id(original)]),"layer4x layer4x")
        self.assertEqual(original.unicode,raw)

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

    def test_only_a_confirmed_prose_underline_leaves_its_old_position(self):
        chars = [Obj(char_unicode=c, render_order=j+5, box=_box(20+j*4,80,24+j*4,90),
                     pdf_style=Obj(font_size=10), xobj_id=1) for j,c in enumerate("Later,")]
        comp = Obj(pdf_same_style_characters=Obj(pdf_character=chars), pdf_line=None,
                   pdf_character=None, pdf_formula=None)
        owner = Obj(layout_label="plain text")
        rule = Obj(box=_box(19.8,77.6,40.2,77.6), render_order=4,xobj_id=1,
                   stroke_path=True,fill_background=False,pdf_path=[Obj(op="m"),Obj(op="l")])
        page = Obj(pdf_curve=[rule])
        source = {id(owner):(owner,"Later,",[comp])}
        self.assertEqual(layout.vector_separators(page,source,[owner]),{id(rule):id(owner)})
        for changed in [dict(render_order=9),dict(xobj_id=2),dict(box=_box(20,82,40,82)),
                        dict(box=_box(10,77.6,70,77.6))]:
            page.pdf_curve = [Obj(**(vars(rule) | changed))]
            self.assertFalse(layout.vector_separators(page,source,[owner]))

    def test_underline_painted_after_one_initial_is_tied_to_that_letter(self):
        a = Obj(char_unicode="A",render_order=8,box=_box(10,80,16,90),
                pdf_style=Obj(font_size=10),xobj_id=0)
        rule = Obj(box=_box(10,78,16,78),render_order=9,xobj_id=0,stroke_path=True,
                   fill_background=False,pdf_path=[Obj(op="m"),Obj(op="l")])
        comp = Obj(pdf_same_style_characters=Obj(pdf_character=[a]),pdf_line=None,
                   pdf_character=None,pdf_formula=None)
        owner = Obj(layout_label="plain text")
        snaps = {id(owner):(owner,"Alpha",[comp])}
        page = Obj(pdf_curve=[rule])
        self.assertEqual(layout.vector_separators(page,snaps,[owner]),{id(rule):id(owner)})
        for changes in [dict(render_order=10),dict(box=_box(10,80,16,80)),dict(box=_box(11,78,22,78))]:
            page.pdf_curve = [Obj(**(vars(rule)|changes))]
            self.assertFalse(layout.vector_separators(page,snaps,[owner]))

    def test_keep_grouped_values_and_percentage_point_words_intact_across_line_wraps(self):
        for text in ("增长7.7个百分点", "增长7.7 个百分点", "样本数为128,000", "样本数为\ufffc,000"):
            units = [Obj(is_space=c.isspace(), is_cannot_appear_in_line_end_punctuation=False,
                         formular=None) for c in text]
            if "\ufffc" in text:
                units[text.index("\ufffc")].formular = Obj(pdf_character=[Obj(char_unicode=c) for c in "≈12"])
            costs = layout._break_costs(text, units)
            tail = text.index("7") if "7" in text else text.index(",")-1
            self.assertTrue(all(costs[i]>=3 for i in range(tail+1,len(text))), (text,costs))

    def test_numeric_tail_stored_as_an_inline_formula_stays_with_its_integer(self):
        for value in ("90,", "90，", "0."):
            text = "下载" + value + "\ufffc次"
            units = [Obj(is_space=False, is_cannot_appear_in_line_end_punctuation=False,
                         formular=None) for _ in text]
            index = text.index("\ufffc")
            for end in ("000+", "75%", "6σ", "73km"):
                units[index].formular = Obj(pdf_character=[Obj(char_unicode=c) for c in end])
                self.assertEqual(layout._break_costs(text, units)[index], 4)
            units[index].formular = Obj(pdf_character=[Obj(char_unicode="x")])
            self.assertNotEqual(layout._break_costs(text, units)[index], 4)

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
