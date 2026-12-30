"""Unit regressions for link anchor extraction and annotation coordinates."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pymupdf


HELPER_PATH = Path(__file__).parents[1] / "addon" / "content" / "python" / "ztf_links.py"
SPEC = importlib.util.spec_from_file_location("ztf_links", HELPER_PATH)
assert SPEC is not None and SPEC.loader is not None
links = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(links)


class LinkAnchorTest(unittest.TestCase):
    def test_repeated_figure_references_skip_identifier_and_table_numbers(self):
        text="图2。layer4_2 表2，用图2所示的方法比较图2和图3。"
        chars=[(c,pymupdf.Rect(5+i*6,55,11+i*6,64))for i,c in enumerate(text)]
        anchor={"type":"number","text":"2","number":"2","label":"figure"}
        indices=[m.start()+1 for m in re.finditer("图2",text)]
        with patch.object(links,"_text_chars",return_value=chars):
            candidates=links._anchor_match_candidates(None,anchor,None)
            self.assertEqual(len(candidates),4)
            for i,n in enumerate(indices):
                box,reason=links._find_anchor_rect(None,anchor,None,pymupdf.Point(16,58),i,3)
                self.assertEqual(reason,"")
                self.assertEqual(box,chars[n][1])
    def test_author_lists_wrap_at_a_real_line_and_keep_discretionary_hyphens(self):
        def record(text,x,y,width):
            return dict(source_page=0,source_text=text,source_from_unrotated=[x,y,x+width,y+11])
        group=[record("Sum-",255,30,25),record("mers, Lee, and Hart",52,43,115),record("2004",170,43,27)]
        self.assertEqual(links._associate_printed_pairs(group),{("Summers","2004")})
        text="Summers、Lee和Hart（2004）"
        chars=[(c,pymupdf.Rect(x,50,x+4,59)) for c,x in zip(text,range(50,300,4))]
        with patch.object(links,"_text_chars",return_value=chars):
            first,tail,year=[links._printed_pair_rect(None,None,r["_printed_pair"]) for r in group]
            self.assertEqual((first.x0,first.x1,tail.x0),(50,62,62))
            self.assertLess(tail.x1,year.x0)
        group=[record("Brown, White, Black, and Hall",40,140,203),record("2023",246,140,24)]
        links._associate_printed_pairs(group)
        text="Brown、White、Black和Hall（2023）"
        chars=[(c,pymupdf.Rect(400+i*5,74,405+i*5,84) if i<6 else
                 pymupdf.Rect(60+i*5,87,65+i*5,97))for i,c in enumerate(text)]
        extra=[]
        with patch.object(links,"_text_chars",return_value=chars):
            box=links._printed_pair_rect(None,None,group[0]["_printed_pair"],continuations=extra)
            self.assertEqual(tuple(box),(400,74,430,84))
            self.assertEqual(len(extra),1)
            self.assertEqual(extra[0].y0,87)
            self.assertIsNone(links._printed_pair_rect(None,None,("Brown, White, Black, and Hall","2022","author")))

    def test_cross_column_citation_does_not_cover_intervening_links(self):
        def link(key,x,y,w):
            return dict(kind=pymupdf.LINK_NAMED,nameddest=key,**{"from":pymupdf.Rect(x,y,x+w,y+11)})
        left=link("cite.Roe",245,403,40)
        right=link("cite.Roe",316,403,62)
        rows=[link("cite.Roe",316,340+i*10.5,232)for i in range(6)]
        other=[link("cite.Doe",377,350,35),link("cite.Zhang",474,372,57)]
        values=[left,*rows,right,*other]
        self.assertEqual(links.obscuring_citations(values,600),set(range(1,7)))
        for ok in (values[:-2],values[1:],values[:7]+other,values[:3]+values[7:],
                   [dict(i,nameddest="section.1") for i in values]):
            self.assertFalse(links.obscuring_citations(ok,600))
        right["from"]+= (0,130,0,130)
        self.assertFalse(links.obscuring_citations(values,600))

    def test_two_authors_with_separate_accents_keep_their_connector_and_bounds(self):
        def find(token, text):
            chars = [(c,pymupdf.Rect(10+i*4,55,14+i*4,63)) for i,c in enumerate(text)]
            with patch.object(links, "_text_chars",return_value=chars):
                return links._anchor_match_candidates(None, {"type":"text","text":token}, None)
        for name, value in (("Hyv ̈arinen & Oja", "Hyv¨arinen &Oja"),
                            ("G ̈ulc ̧ehre & Bengio", "G¨ulc¸ehre 和 Bengio"),
                            ("Müller & Yang", "Muller 与 Yang")):
            with self.subTest(name):
                hits = find(name, "（" + value + "，2002）")
                self.assertEqual(len(hits), 1)
                self.assertEqual(tuple(hits[0]["rect"]), (14,55,14+4*len(value),63))
                for other in (value + "son", "X" + value, value + "，" + value, value.split()[0]):
                    self.assertFalse(find(name, other))

    def test_short_uri_fragment_needs_both_unchanged_text_and_visible_ink(self):
        with pymupdf.open() as src, pymupdf.open() as dst:
            p = src.new_page()
            p.insert_text((42,82), "doi.org/10.1145/anything")
            area = p.search_for("10.")[0]
            for mode in ("same", "replaced", "hidden", "moved", "blank"):
                q = dst.new_page()
                if mode != "blank":
                    q.insert_text((42+(3 if mode=="moved" else 0),82),
                                  "doi.org/11.1145/anything" if mode=="replaced" else "doi.org/10.1145/anything",
                                  color=(1,1,1) if mode=="hidden" else (0,0,0))
                self.assertEqual(links._same_uri_ink(p,q,area),mode=="same",mode)
                self.assertFalse(links._same_uri_ink(p,q,pymupdf.Rect(10,10,30,30)))

    def test_unmapped_math_delimiter_cannot_outvote_the_equation(self):
        # TeX extension fonts may expose a bare control code as the nearest
        # line. A corrected translation maps that glyph to a parenthesis.
        with pymupdf.open() as doc:
            page = doc.new_page()
            original = links._page_extract
            def extracted(p, kind, mode, *args, **kw):
                if kind == "get_text" and mode == "dict":
                    return {"blocks":[{"lines":[
                        {"bbox":(100,60,106,70),"spans":[{"text":"\x12"}]},
                        {"bbox":(50,64,95,75),"spans":[{"text":"accuracy(x)"}]},
                    ]}]}
                return original(p,kind,mode,*args,**kw)
            with patch.object(links,"_page_extract",side_effect=extracted):
                witness=links._target_anchor_text(doc,{"page":page.number,"point":[50,60]})
            self.assertEqual(witness["text"],"accuracy(x)")

    def test_anchor_kinds_cover_references_figures_tables_and_equations(self) -> None:
        self.assertEqual(
            links._anchor_from_text("[40]", "Earlier work [40].")["type"], "bracket"
        )
        self.assertEqual(links._anchor_from_text("[40]", "")["text"], "[40]")

        figure = links._anchor_from_text("6", "The detector in Fig. 6 reaches accuracy.")
        self.assertEqual(figure["type"], "number")
        self.assertEqual(figure["text"], "6")
        self.assertEqual(figure["label"], "figure")
        self.assertEqual(
            links._anchor_from_text("6", "We compare in Table 6 with baselines.")["label"],
            "table",
        )
        equation = links._anchor_from_text("(11)", "Therefore, (11) can be rewritten.")
        self.assertEqual(equation["type"], "paren")
        self.assertEqual(equation["text"], "(11)")
        self.assertEqual(
            links._anchor_from_text("1(d).", "shown in Fig. 1(d).")["text"], "1(d)"
        )

    def test_uri_anchor_keeps_bracketed_citation_text(self) -> None:
        anchor = links._anchor_from_uri("[48]", "https://example.org/code")
        self.assertEqual(anchor["type"], "bracket")
        self.assertEqual(anchor["text"], "[48]")

    def test_uri_anchor_uses_url_text_but_treats_orcid_icon_as_graphics(self) -> None:
        anchor = links._anchor_from_uri(
            "https://example.org/code", "https://example.org/code"
        )
        self.assertEqual(anchor["type"], "text")
        self.assertEqual(anchor["text"], "https://example.org/code")
        icon = links._anchor_from_uri(
            "n ,", "https://orcid.org/0000-0001-0000-0000"
        )
        self.assertEqual(icon["type"], "graphics")

    def test_duplicate_numbers_use_position_and_refuse_ambiguous_guesses(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=500, height=700)
            page.insert_text(
                (60, 100), "See Fig. 6 for the first detector.",
                fontname="tiro", fontsize=11,
            )
            page.insert_text(
                (60, 300), "See Table 6 for the second result.",
                fontname="tiro", fontsize=11,
            )
            first, second = page.search_for("6")[:2]
            anchor = {"type": "number", "text": "6", "number": "6", "label": "figure"}
            region = pymupdf.Rect(0, 0, 500, 700)

            rect, reason = links._find_anchor_rect(
                page, anchor, region, pymupdf.Point(60, 95), None, None
            )
            self.assertEqual(reason, "")
            self.assertAlmostEqual(rect.x0, first.x0, delta=1)
            self.assertAlmostEqual(rect.y0, first.y0, delta=1)

            rect, reason = links._find_anchor_rect(
                page, anchor, region, pymupdf.Point(60, 295), None, None
            )
            self.assertEqual(reason, "")
            self.assertAlmostEqual(rect.x0, second.x0, delta=1)

            midpoint = pymupdf.Point(
                (first.x0 + first.x1 + second.x0 + second.x1) / 4,
                (first.y0 + first.y1 + second.y0 + second.y1) / 4,
            )
            rect, reason = links._find_anchor_rect(
                page, anchor, region, midpoint, None, None
            )
            self.assertIsNone(rect)
            self.assertEqual(reason, "anchor_ambiguous")
        finally:
            doc.close()

    def test_labelled_number_wins_over_compound_in_same_line_band(self) -> None:
        anchor = links._anchor_from_text(
            "3",
            "Figure 3 displays the resulting attack graph. See also Sect. 3.1",
        )
        self.assertEqual(anchor["text"], "3")
        self.assertEqual(anchor["label"], "figure")
        section = links._anchor_from_text(
            "3", "reported in Sect. 3.1, enabling aggregation"
        )
        self.assertEqual(section["text"], "3.1")

    def test_chapter_guide_word_prefers_section_number(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=500, height=700)
            page.insert_text(
                (60, 100), "参见图4 与第4 节的内容。",
                fontname="china-s", fontsize=11,
            )
            page.insert_text(
                (60, 300), "图4 展示结果。", fontname="china-s", fontsize=11
            )
            anchor = {"type": "number", "text": "4", "number": "4", "label": ""}
            rect, reason = links._find_anchor_rect(
                page, anchor, pymupdf.Rect(0, 0, 500, 700), None, None, None
            )
            self.assertEqual(reason, "")
            chapter = page.search_for("第4")[0]
            self.assertAlmostEqual(rect.y0, chapter.y0, delta=3)
            self.assertGreater(rect.x0, chapter.x0)
        finally:
            doc.close()

    def test_clipped_superscript_keeps_the_digit_run(self) -> None:
        anchor = links._anchor_from_text(
            "t10",
            "the Community ID matching strategy 10, which compares protocols",
        )
        self.assertEqual(anchor["type"], "number")
        self.assertEqual(anchor["text"], "10")

    def test_bare_number_does_not_match_inside_section_number(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=500, height=700)
            page.insert_text(
                (60, 100), "See Section 3.1 for the protocol details.",
                fontname="tiro", fontsize=11,
            )
            anchor = {"type": "number", "text": "1", "number": "1", "label": ""}
            rect, reason = links._find_anchor_rect(
                page, anchor, pymupdf.Rect(0, 0, 500, 700), None, None, None
            )
            self.assertIsNone(rect)
            self.assertEqual(reason, "anchor_not_found_region")
        finally:
            doc.close()

    def test_guide_word_selects_equation_number_over_table_number(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=500, height=700)
            page.insert_text(
                (60, 100), "该分数的计算方式，公式 1 描述了该分数的计算方式。",
                fontname="china-s", fontsize=11,
            )
            page.insert_text(
                (60, 300), "1 · 2 12018", fontname="china-s", fontsize=11
            )
            equation = page.search_for("公式 1")[0]
            anchor = {
                "type": "number", "text": "1", "number": "1",
                "label": "equation",
            }
            rect, reason = links._find_anchor_rect(
                page, anchor, pymupdf.Rect(0, 0, 500, 700), None, None, None
            )
            self.assertEqual(reason, "")
            self.assertAlmostEqual(rect.y0, equation.y0, delta=3)
            self.assertGreater(rect.x0, equation.x0)
        finally:
            doc.close()

    def test_rotated_cropped_page_annotation_round_trips_to_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            doc = pymupdf.open()
            try:
                page = doc.new_page(width=300, height=400)
                page.insert_text((50, 80), "hello world", fontname="tiro", fontsize=10)
                page.set_cropbox(pymupdf.Rect(20, 30, 280, 380))
                page.set_rotation(90)
                page = doc[0]
                text_rect = page.search_for("hello")[0]
                xref = links._insert_link(
                    doc, page, text_rect,
                    {"type": "uri", "uri": "https://example.org/code"}, None, None,
                )
                self.assertGreater(xref, 0)
                saved = Path(directory) / "rotated.pdf"
                doc.save(saved)
            finally:
                doc.close()

            with pymupdf.open(saved) as reopened:
                page = reopened[0]
                found = [link for link in page.get_links()
                         if link.get("xref") == xref]
                self.assertEqual(len(found), 1)
                visible = pymupdf.Rect(found[0]["from"])
                unrotated = visible * page.derotation_matrix
                for actual, expected in zip(
                    (unrotated.x0, unrotated.y0, unrotated.x1, unrotated.y1),
                    (text_rect.x0, text_rect.y0, text_rect.x1, text_rect.y1),
                ):
                    self.assertAlmostEqual(actual, expected, delta=1.0)
                self.assertEqual(found[0]["uri"], "https://example.org/code")

    def test_formula_box_fallback_prefers_rendered_citation_area(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=400, height=600)
            page.insert_text((50, 200), "translated sentence", fontname="tiro", fontsize=10)
            paragraph = {
                "output_text_bbox": [50, 190, 300, 210],
                "output_formula_boxes": [[200, 195, 208, 207]],
            }
            rect, mapped_by = links._fallback_anchor_rect(
                paragraph,
                pymupdf.Rect(200, 195, 208, 207),
                pymupdf.Point(202, 200),
                {"type": "number", "text": "6"},
                page,
            )
            self.assertEqual(mapped_by, "formula_box")
            self.assertEqual(tuple(rect), (200.0, 195.0, 208.0, 207.0))
        finally:
            doc.close()

    def test_geometry_fallback_records_that_it_is_not_text_based(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=400, height=600)
            rect, mapped_by = links._fallback_anchor_rect(
                {"output_text_bbox": [50, 190, 300, 210], "output_formula_boxes": []},
                pymupdf.Rect(100, 195, 110, 207),
                pymupdf.Point(200, 200),
                {"type": "roman", "text": "II"},
                page,
            )
            self.assertEqual(mapped_by, "geometry")
            self.assertLessEqual(abs(rect.x0 - 195), 1)
        finally:
            doc.close()

    def test_source_link_rect_is_read_back_in_text_coordinates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rotated.pdf"
            doc = pymupdf.open()
            try:
                page = doc.new_page(width=300, height=400)
                page.insert_text((50, 80), "hello world", fontname="tiro", fontsize=10)
                page.set_cropbox(pymupdf.Rect(20, 30, 280, 380))
                page.set_rotation(90)
                page = doc[0]
                text_rect = page.search_for("hello")[0]
                links._insert_link(
                    doc, page, text_rect,
                    {"type": "uri", "uri": "https://example.org/code"}, None, None,
                )
                doc.save(path)
            finally:
                doc.close()
            with pymupdf.open(path) as reopened:
                records = links._source_links(reopened, [])
            self.assertEqual(len(records), 1)
            actual = pymupdf.Rect(records[0]["source_from_unrotated"])
            for got, expected in zip(
                (actual.x0, actual.y0, actual.x1, actual.y1),
                (text_rect.x0, text_rect.y0, text_rect.x1, text_rect.y1),
            ):
                self.assertAlmostEqual(got, expected, delta=1.0)
            self.assertEqual(records[0]["anchor"]["text"], "hello")


class LinkDestinationTest(unittest.TestCase):
    def test_centered_arabic_heading_and_remote_equation_number_need_visible_support(self):
        with pymupdf.open() as a,pymupdf.open() as b:
            x=a.new_page(width=500,height=620)
            y=b.new_page(width=500,height=620)
            x.insert_text((190,122),"4. A new chapter",fontsize=14)
            y.insert_text((204,122),"4. 中文章节",fontname="china-s",fontsize=14)
            dest={"type":"goto","page":0,"point":[65,110],"nameddest":"section.4"}
            self.assertAlmostEqual(links._numbered_heading(x,y,dest,"4")[0],204)
            self.assertIsNone(links._numbered_heading(x,y,dest,"3"))
            dest={"type":"goto","page":0,"point":[105,180],"nameddest":"equation.4.2"}
            for p in (x,y):
                p.insert_text((264,195),"(2)")
            self.assertIsNone(links._equation_label(x,y,dest,"(2)"))
            for p in (x,y):
                p.insert_text((105,195),"g = f(x) + 1")
            self.assertEqual(links._equation_label(x,y,dest,"(2)"),dest["point"])
            self.assertIsNone(links._equation_label(x,y,dest,"(3)"))
            y.insert_text((310,195),"(2)")
            self.assertIsNone(links._equation_label(x,y,dest,"(2)"))

    def test_subtable_letter_must_match_the_parent_number_and_original_subcaption(self):
        with pymupdf.open() as a,pymupdf.open() as b:
            x=a.new_page(width=500,height=620)
            y=b.new_page(width=500,height=620)
            dest={"type":"goto","page":0,"point":[251,180],"nameddest":"subtable.7.2"}
            for p in (x,y):
                p.insert_text((315,290),"(b) Records")
            x.insert_text((72,332),"Table 7. Results")
            self.assertIsNone(links._subtable_point(x,y,dest,"7(b)"))
            y.insert_text((101,333),"表 7. 统计",fontname="china-s")
            self.assertEqual(links._subtable_point(x,y,dest,"7(b)"),dest["point"])
            for label in ("7(a)","9(b)","7"):
                self.assertIsNone(links._subtable_point(x,y,dest,label))

    def test_horizontal_fit_has_a_real_page_and_y_but_no_defined_x(self):
        with pymupdf.open() as original,pymupdf.open() as translated:
            original.new_page(width=400,height=600)
            original.new_page(width=400,height=600)
            translated.new_page(width=400,height=600)
            translated.new_page(width=400,height=600)
            ref=original.page_xref(1)
            original.xref_set_key(original.pdf_catalog(),"Dests",
                f"<</ref [ {ref} 0 R /FitH 440 ] /empty [ {ref} 0 R /FitH null ]>>")
            with pymupdf.open(stream=original.tobytes(),filetype="pdf") as doc:
                link=dict(kind=pymupdf.LINK_NAMED,nameddest="ref",page=0,to=pymupdf.Point(30,70))
                destination=links._resolve_destination(doc,link)
                self.assertEqual(destination.get('page'),1)
                self.assertEqual(destination["point"],[0,160])
                page,point,reason=links._target_point_for_link(destination,[],translated,{0:0,1:1},doc)
                self.assertEqual((page,point,reason),(1,[0,160],"target_horizontal_fit"))
                for name in ("empty","notpresent"):
                    invalid=links._resolve_destination(doc,dict(link,nameddest=name))
                    self.assertEqual(invalid["type"],"invalid")

    def test_author_year_pair_uses_first_author_even_with_an_ampersand(self):
        self.assertEqual(links._AUTHOR_YEAR_RE.search("See (Clark & Ramos, 2022).").groups(),
                         ("Clark", "2022"))

    def test_reference_year_may_follow_a_long_same_column_author_list(self):
        with pymupdf.open() as doc:
            page=doc.new_page()
            for index in range(4):
                page.insert_text((51 if not index else 66,100+12*index),
                                 ("Chen, T., " if not index else "")+"Xian, R., Smith, B., Lewis, A., Stone, C., Vega, L.,",
                                 fontsize=10)
            page.insert_text((66,148),"Roberts, A. (2022). The paper title.", fontsize=10)
            page.insert_text((51,168),"Chen, X. (2021). Another paper.", fontsize=10)
            self.assertEqual(len(links._reference_candidates(page,("Chen","2022"))),1)
            self.assertEqual(len(links._reference_candidates(page,("Chen","2021"))),1)
            self.assertEqual(len(links._reference_candidates(page,("Chen","2015"))),0)

    def test_colored_sidebar_label_ignores_neighbors_that_just_touch_the_band(self):
        with pymupdf.open() as doc:
            page=doc.new_page()
            for n,t in enumerate(("Review", "Codes", "Download")):
                page.insert_text((41,80+n*13), t, fontsize=10,color=(0,0,1))
            middle=page.search_for("Codes")[0]
            label=links._translated_label(page, middle+(-1,-1,24,1),
                                          ("Repository",255,10),(["Repository"],0))
            self.assertIsNotNone(label)
            self.assertAlmostEqual(label.y0,middle.y0,delta=.1)
            self.assertIsNone(links._translated_label(page,page.rect,
                                ("Repository",255,10),(["Repository"],0)))

    def test_tightly_spaced_publisher_links_ignore_touching_lines(self):
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((52, 62), "Another author, 2002.", fontsize=10)
            p.insert_text((52, 74), "(Green et al., 2023).", fontsize=10)
            p.insert_text((52, 86), "Other words on the line.", fontsize=10)
            box = p.search_for("Green et al.")[0]
            self.assertIn("Other", p.get_textbox(box))
            focused = links._centered_link_text(p, box)
            self.assertEqual(focused[0], "Green et al")
            self.assertNotIn("Other", focused[1])
            self.assertIsNone(links._centered_link_text(p, box + (0, 0, 0, 12)))

    def test_publisher_wrapped_surname_uses_complete_linked_glyphs(self):
        rows = [{"source_page": 0, "source_text": text, "source_from_unrotated": box}
                for text, box in [("Green", [221, 45, 252, 56]), ("et al", [30, 58, 58, 69]),
                                  ("2022", [60, 58, 85, 69])]]
        self.assertEqual(links._associate_printed_pairs(rows), {("Green", "2022")})
        self.assertEqual(rows[2]["_printed_pair"], ("Green et al", "2022", "year"))
        self.assertEqual(rows[1]["_citation_tail"], ("Green", "2022"))
        rows[1]["source_page"] = 1
        self.assertFalse(links._associate_printed_pairs(rows))

    def test_short_organization_entry_needs_both_name_and_year(self):
        dest = {"type": "goto", "page": 0, "nameddest": "PAX@article.pax@2", "point": [50, 87]}
        with pymupdf.open() as src, pymupdf.open() as dst:
            for doc in (src, dst):
                doc.new_page().insert_text((54, 100), "IEEE. 2023.", fontsize=10)
            self.assertTrue(links._reference_unchanged(src[0], dst[0], dest, ("IEEE", "2023")))
            self.assertFalse(links._reference_unchanged(src[0], dst[0], dest, ("IEEE", "2022")))
            self.assertFalse(links._reference_unchanged(src[0], dst[0], dest, ("ACM", "2023")))

    def test_opaque_table_name_requires_same_kind_and_number_on_both_sides(self):
        dest = {"type": "goto", "page": 0, "point": [50, 85], "nameddest": "PAX@article.pax@21"}
        for translation in ("Table 4: Results", "Table 40: Data", "Figure 4: Plot", "Table 5: Text"):
            with self.subTest(translation=translation), pymupdf.open() as src, pymupdf.open() as dst:
                src.new_page().insert_text((55, 102), "Table 4: Scores", fontsize=10)
                dst.new_page().insert_text((55, 107), translation, fontsize=10)
                result = links._publisher_caption(src[0], dst[0], dest, "4", "table")
                self.assertEqual(result is not None, translation == "Table 4: Results")
                self.assertIsNone(links._publisher_caption(src[0], dst[0], dest, "4", "figure"))
                self.assertIsNone(links._publisher_caption(src[0], dst[0], dest, "4"))

    def test_opaque_section_destination_keeps_its_level_and_its_column(self):
        dest = {"type": "goto", "page": 0, "point": [265, 86], "nameddest": "PAX@paper.pax@7"}
        for token, label, before, after in [
                ("B", "section", "B", "B Details"),
                ("D.2", "section", "D.2", "D.2 Results"),
                ("3.1", "section", "3.1", "3.1 Main purpose"),
                ("1", "proposition", "Proposition 1. Facts", "Proposition 1. Review")]:
            with self.subTest(token=token), pymupdf.open() as src, pymupdf.open() as dst:
                src.new_page().insert_text((268, 101), before, fontsize=10)
                page = dst.new_page()
                page.insert_text((45, 98), after, fontsize=10)
                page.insert_text((268, 98), token+".3 A subsection", fontsize=10)
                self.assertIsNone(links._publisher_heading(src[0], dst[0], dest, token, label))
                page.insert_text((268, 118), after, fontsize=10)
                found = links._publisher_heading(src[0], dst[0], dest, token, label)
                self.assertEqual(found[0], 268)
                self.assertIsNone(links._publisher_heading(src[0], dst[0], dest, token, "figure"))

    def test_typed_table_reference_does_not_choose_a_different_figure_number(self):
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((50, 110), "Figure 3 and Table 3 differ.")
            anchor = {"text": "3", "number": "3", "label": "table", "type": "number",
                      "printed_label": "table"}
            box, reason = links._find_anchor_rect(p, anchor, p.rect, None, None, None)
            self.assertEqual(reason, "")
            self.assertEqual(box.x0, p.search_for("3")[1].x0)

    def test_publisher_fragment_numbers_share_printed_pair_only_at_same_destination(self):
        for same in (False, True):
            with pymupdf.open() as doc:
                doc.new_page()
                doc.new_page()
                p = doc[0]
                p.insert_text((45, 80), "Green et al., 2023")
                point=doc.page_xref(1)
                doc.xref_set_key(doc.pdf_catalog(),"Dests",
                    f"<</PAX@sample.pax@1 [{point} 0 R /XYZ 40 500 0] "
                    f"/PAX@sample.pax@2 [{point} 0 R /XYZ 40 {500 if same else 300} 0]>>")
                for i,word in enumerate(("Green et al.", "2023"),1):
                    p.insert_link(dict(kind=pymupdf.LINK_NAMED,nameddest=f"PAX@sample.pax@{i}",
                                       **{"from":p.search_for(word)[0]}))
                with pymupdf.open(stream=doc.tobytes(),filetype="pdf") as entered:
                    records=links._source_links(entered,[])
                    self.assertEqual(len(records),2)
                    self.assertEqual(records[0].get("_printed_pair"),
                                     ("Green et al","2023","author") if same else None)
                    self.assertNotEqual(records[0]["destination"]["nameddest"],
                                        records[1]["destination"]["nameddest"])

    def test_author_link_cannot_borrow_an_unrelated_figure_number_on_its_line(self):
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((50, 82), "Data [rep 2023]. See Figure 7 for details.")
            doc.xref_set_key(doc.pdf_catalog(),"Dests",f"<</cite.repo [{page.xref} 0 R /XYZ 40 500 0]>>")
            page.insert_link({"kind":pymupdf.LINK_NAMED, "nameddest":"cite.repo",
                              "from":page.search_for("rep")[0]})
            with pymupdf.open(stream=doc.tobytes(), filetype="pdf") as pdf:
                row, = links._source_links(pdf, [])
                self.assertEqual(row["anchor"]["text"], "rep")
                self.assertEqual(row["anchor"]["type"], "text")

    def test_single_and_grouped_number_follow_their_own_brackets_after_reordering(self):
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((50, 90), "Earlier studies [1, 8] and a dataset [8] were useful.")
            for r in p.search_for("8"):
                p.insert_link({"kind":pymupdf.LINK_GOTO,"page":0,"to":pymupdf.Point(50,60),"from":r})
            with pymupdf.open(stream=doc.tobytes(), filetype="pdf") as pdf, pymupdf.open() as printed:
                data = links._source_links(pdf, [])
                for row in data:
                    row["source_paragraph"] = {"id": 1}
                links._assign_group_ordinals(data)
                page = printed.new_page()
                page.insert_text((50,80),"Dataset [8] was used in studies [1, 8].")
                expected = page.search_for("8")
                for row, actual in zip(data, reversed(expected), strict=True):
                    box = links._find_cluster_rect(page, page.rect, row["_cluster"])
                    self.assertAlmostEqual(box.x0, actual.x0, delta=.1)

    def test_year_in_paired_names_handles_cluster_of_dates_but_not_the_wrong_first_author(self):
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((42,60), "Chan and Roy 2021, 2023b; Zhao et al. 2023b.")
            box = links._printed_pair_rect(p, p.rect, ("Chan", "2023b", "year"))
            self.assertIsNotNone(box)
            self.assertAlmostEqual(box.x0, p.search_for("2023b")[0].x0, delta=.1)
            self.assertIsNone(links._printed_pair_rect(p, p.rect, ("Cole", "2023b", "year")))

    def _named_fixture(self, directory: Path, bad: bool = False) -> Path:
        path = directory / "source.pdf"
        doc = pymupdf.open()
        try:
            doc.new_page(width=400, height=600)
            doc.new_page(width=400, height=600)
            first = doc[0]
            first.insert_text(
                (50, 100), "See [40] for the reference.",
                fontname="tiro", fontsize=12,
            )
            token = first.search_for("[40]")[0]
            page_xrefs = [doc.page_xref(0), doc.page_xref(1)]
            if bad:
                # No /Dests entry: the destination name cannot be resolved.
                first.insert_link({
                    "kind": pymupdf.LINK_NAMED, "from": token,
                    "nameddest": "missing.dest",
                })
            else:
                doc.xref_set_key(
                    doc.pdf_catalog(), "Dests",
                    "<< /bibr:ref40 [%d 0 R /XYZ 50 300 0] >>" % page_xrefs[1],
                )
                first.insert_link({
                    "kind": pymupdf.LINK_NAMED, "from": token,
                    "nameddest": "bibr:ref40",
                })
            doc.save(path)
        finally:
            doc.close()
        return path

    def test_named_destination_uses_resolved_top_left_coordinates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = self._named_fixture(Path(directory))
            doc = pymupdf.open(source)
            try:
                records = links._source_links(doc, [])
            finally:
                doc.close()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["destination"]["type"], "goto")
        self.assertEqual(records[0]["destination"]["page"], 1)
        self.assertEqual(records[0]["destination"]["point"], [50.0, 300.0])

    def test_missing_named_destination_is_reported_and_never_fabricated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            source = self._named_fixture(directory, bad=True)
            output = directory / "output.pdf"
            doc = pymupdf.open(source)
            try:
                doc.xref_set_key(doc[0].xref, "Annots", "null")
                doc.save(output)
            finally:
                doc.close()

            stats = links.restore_links(
                str(source), str(output), [], str(directory / "map.json")
            )
            self.assertEqual(stats["source"], 1)
            self.assertEqual(stats["restored"], 0)
            self.assertEqual(stats["unresolved"], 1)
            self.assertEqual(
                stats["unresolved_records"][0]["reason"],
                "named_destination_unresolved",
            )
            with pymupdf.open(output) as doc:
                self.assertEqual(doc[0].get_links(), [])


class TargetPointSearchTest(unittest.TestCase):
    def test_footnote_index_is_verified_from_raised_glyph_and_printed_footnote(self):
        with pymupdf.open() as doc:
            p=doc.new_page()
            p.insert_text((50,110),"l",fontsize=11)
            p.insert_text((53,106),"6",fontsize=7)
            p.insert_text((57,110),".",fontsize=11)
            p.insert_text((46,702),"6 An explanation.",fontsize=10)
            dest={"type":"goto","page":0,"point":[50,690],"nameddest":"Hfootnote.1"}
            spot=pymupdf.Rect(51.8,97,57.7,109)
            self.assertEqual(links._footnote_number(p,spot,dest),"6")
            self.assertFalse(links._footnote_number(p,spot,dict(dest,nameddest="section.1")))
            self.assertFalse(links._footnote_number(p,spot,dict(dest,point=[50,407])))

    def test_full_width_link_label_must_match_the_complete_source_and_a_single_output_row(self):
        source="Published under the open license."
        p=dict(source_text=source,source_box=[44,100,242,112],output_text_bbox=[44,100,191,113])
        hit=links._whole_label(p,source,pymupdf.Rect(43,99,242,113))
        self.assertEqual(hit,pymupdf.Rect(44,100,191,113))
        self.assertIsNone(links._whole_label(p,"open license",pymupdf.Rect(142,99,242,113)))
        self.assertIsNone(links._whole_label(dict(p,output_text_bbox=[44,100,242,167]),
                                              source,pymupdf.Rect(43,99,242,113)))

    def test_ams_equation_label_is_verified_by_location_not_internal_counter(self):
        dest={"type":"goto","page":0,"point":[295,82],"nameddest":"AMS.15"}
        with pymupdf.open()as src,pymupdf.open()as dst:
            src.new_page().insert_text((290,98),"(2)",fontsize=10)
            dst.new_page().insert_text((290,98),"(2)",fontsize=10)
            resolved=links._target_point_for_link(dest,[],dst,{0:0},src,"2")
            self.assertEqual(resolved,(0,[295,82],"target_equation_preserved"))
            self.assertIsNone(links._equation_label(src[0],dst[0],dest,"15"))
            self.assertIsNone(links._equation_label(src[0],dst[0],dict(dest,point=[191,82]),"(2)"))

    def test_publisher_figures_link_to_the_top_when_the_caption_is_below(self):
        dest={"type":"goto","page":0,"point":[50,92],"nameddest":"temp:intralink-f4"}
        with pymupdf.open()as src,pymupdf.open()as dst:
            for doc,text in [(src,"FIG. 4. Plot"),(dst,"Figure 4. Data")]:
                page=doc.new_page()
                page.draw_rect((52,98,346,358))
                page.insert_text((52,380),text,fontsize=10)
            outcome=links._target_point_for_link(dest,[],dst,{0:0},src,"4")
            self.assertEqual(outcome[0:2],(0,[50,92]))
            self.assertIsNone(links._publisher_figure(src[0],dst[0],dest,"2"))

    def test_split_first_line_of_named_citation_needs_author_year_in_same_column(self):
        dest={"type":"goto","page":0,"point":[42,85],"nameddest":"cite.simon2019study"}
        with pymupdf.open()as src,pymupdf.open()as dst:
            for doc in (src,dst):
                p=doc.new_page()
                for x,t in [(46,"Laura"),(98,"Simon."),(146,"2019."),(199,"A sample.")]:
                    p.insert_text((x,99),t,fontsize=10)
            self.assertTrue(links._reference_unchanged(src[0],dst[0],dest,("Simon","2019")))
            wrong=dict(dest,nameddest="cite.simon2022study")
            self.assertFalse(links._reference_unchanged(src[0],dst[0],wrong,("Simon","2022")))
    def test_verified_latex_page_target_needs_real_page_number(self):
        with pymupdf.open() as src, pymupdf.open() as dst:
            src.new_page().insert_text((50,85),"Text before translation.")
            dst.new_page().insert_text((50,85),"After translation.")
            dest={"type":"goto","page":0,"point":[42,18],"nameddest":"page.1"}
            result=links._target_point_for_link(dest,[],dst,{0:0},src,"1")
            self.assertEqual(result,(0,[42,0.0],"target_page_start"))
            for bad in (dict(dest,nameddest="page.9"),dict(dest,point=[40,320])):
                self.assertIsNone(links._target_point_for_link(bad,[],dst,{0:0},src,"1")[0])

    def test_numeric_bibliography_and_opaque_publisher_destination_verify_visible_content(self):
        for name, first, identity in [
                ("temp:intralink-c14","[14] J. Kim, A. Kent, A short title. 2011.",None),
                ("PAX@article.pax@19","Erin Kim, Ari Zheng, May Li and Joe Lee.",("Kim","2025d"))]:
            dest={"type":"goto","page":0,"point":[43,85],"nameddest":name}
            with pymupdf.open() as src, pymupdf.open() as dst:
                for doc in (src,dst):
                    page=doc.new_page()
                    page.insert_text((51,100),first,fontsize=10)
                    page.insert_text((61,112),"2025d. A review of assignments.",fontsize=10)
                self.assertTrue(links._reference_unchanged(src[0],dst[0],dest,identity))
                if identity:
                    self.assertFalse(links._reference_unchanged(src[0],dst[0],dest,("Kim","2024a")))
                else:
                    self.assertFalse(links._reference_unchanged(src[0],dst[0],dict(dest,nameddest="temp:intralink-c1")))
                with pymupdf.open() as bad:
                    bad.new_page().insert_text((51,100),"[14] Different record under that number.",fontsize=10)
                    self.assertFalse(links._reference_unchanged(src[0],bad[0],dest,identity))

    def test_year_with_printed_chinese_connector_and_repeated_work(self):
        with pymupdf.open() as doc:
            p = doc.new_page()
            for n in [80,130]:
                p.insert_text((35,n),"Maya 等人（2021）",fontname="china-s",fontsize=11)
            p.insert_text((35,185),"Dale 和 Xin（2022）",fontname="china-s",fontsize=11)
            pair = ("Maya et al", "2021", "year")
            self.assertIsNone(links._printed_pair_rect(p,p.rect,pair))
            second = links._printed_pair_rect(p,p.rect,pair,(1,2))
            self.assertIsNotNone(second)
            self.assertGreater(second.y0,110)
            self.assertIsNone(links._printed_pair_rect(p,p.rect,pair,(1,3)))
            self.assertIsNotNone(links._printed_pair_rect(p,p.rect,("Dale and Xin", "2022","author")))
            self.assertIsNone(links._printed_pair_rect(p,p.rect,("Dale and Li","2022","author")))

    def test_joined_name_keeps_disjoint_click_targets_on_both_fragments(self):
        group = [{"source_page":0,"source_text":text,"source_from_unrotated":box}
                 for text,box in [("(Robin-", [255, 70,290,80]),("son and King,", [35,82,110,92]),
                                  ("1994)", [112,82,142,92])]]
        with pymupdf.open() as doc:
            p=doc.new_page()
            p.insert_text((40,91),"Robinson and King, 1994")
            links._associate_printed_pairs(group)
            hits = [links._printed_pair_rect(p,p.rect,r["_printed_pair"]) for r in group]
            self.assertEqual([p.get_textbox(b).strip() for b in hits],["Robin","son and King","1994"])
            self.assertLessEqual(hits[0].x1,hits[1].x0+.01)

    def test_same_year_links_are_bound_to_printed_author_and_year_pairs(self):
        def records(surname):
            return [{"source_page":1, "source_text":text, "source_from_unrotated":box}
                    for text, box in [(surname+" et al.", [30,80,92,90]), ("2018", [95,80,120,90])]]
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((40,85), "Jo et al. 2018; Chan et al. 2018; Chan et al. 2018b")
            hits = []
            for name in ("Jo", "Chan"):
                group = records(name)
                links._associate_printed_pairs(group)
                pair=group[1].get("_printed_pair")
                self.assertIsNotNone(pair)
                box = links._printed_pair_rect(p, p.rect, pair)
                self.assertIsNotNone(box)
                self.assertEqual(p.get_textbox(box).strip(),"2018")
                hits.append(box.x0)
                author = links._printed_pair_rect(p, p.rect, group[0]["_printed_pair"])
                self.assertIn(name,p.get_textbox(author))
                self.assertLessEqual(author.x1,box.x0)
            self.assertGreater(hits[1],hits[0]+50)
            p.insert_text((42,125), "Chan et al. 2018")
            self.assertIsNone(links._printed_pair_rect(p, p.rect, pair))
            group[1]["source_page"]=3
            group[1].pop("_printed_pair")
            links._associate_printed_pairs(group)
            self.assertNotIn("_printed_pair",group[1])

    def test_hyphenated_author_is_verified_from_adjacent_anchors_only(self):
        pieces = [{"source_page":2, "source_text":text,
                   "source_from_unrotated":[x, y, x+width, y+10]}
                  for text, x, y, width in [("(Oli-", 245, 100, 19), ("ver and Smith,", 45, 112, 76),
                                            ("2021)", 123, 112, 24)]]
        self.assertEqual(links._wrapped_surnames(pieces), {("Oliver", "2021")})
        pieces[1]["source_page"] = 3
        self.assertFalse(links._wrapped_surnames(pieces))
        pieces[1].update(source_page=2, source_from_unrotated=[45, 155, 121, 165])
        self.assertFalse(links._wrapped_surnames(pieces))

    def test_short_surname_needs_verified_hanging_continuation(self):
        dest = {"type":"goto","page":0,"point":[20,85],"nameddest":"cite.ref.40"}
        with pymupdf.open() as src, pymupdf.open() as dst:
            for doc in (src,dst):
                doc.new_page().insert_text((45, 100), "Garcia,", fontsize=10)
            self.assertFalse(links._reference_unchanged(src[0],dst[0],dest,("Garcia","2021")))
            for doc in (src,dst):
                doc[0].insert_text((55,112), "Analysis of output quality, 2021.", fontsize=10)
            self.assertTrue(links._reference_unchanged(src[0],dst[0],dest,("Garcia","2021")))

    def test_end_year_of_hanging_bibliography_item_is_verified_on_both_pages(self):
        dest = {"type":"goto","page":0,"point":[20,85],"nameddest":"cite.ref.40"}
        for mode in ("same", "changed", "next", "wrong_author", "wrong_year", "other_column"):
            with self.subTest(mode=mode), pymupdf.open() as src, pymupdf.open() as dst:
                for doc in (src, dst):
                    page = doc.new_page()
                    page.insert_text((45, 100), "Garcia, J. and Chen, L.: A measurement of", fontsize=10)
                    page.insert_text((55, 112), "risk on a test platform. Journal, 4,", fontsize=10)
                    year = "2021." if mode == "changed" and doc is dst else "2020b."
                    x = 45 if mode == "next" else 304 if mode == "other_column" else 55
                    page.insert_text((x, 124), "123-129, " + year, fontsize=10)
                identity = ("Lee" if mode == "wrong_author" else "Garcia",
                            "2020a" if mode == "wrong_year" else "2020b")
                self.assertEqual(links._reference_unchanged(src[0],dst[0],dest,identity), mode == "same")

    def test_centered_roman_marks_require_both_visible_headings_and_matching_id(self):
        dest = {"type": "goto", "page": 0, "point": [40, 65]}
        for name, before, after in [("table.4", "TABLE IV", "Table IV. Findings"),
                                    ("section.4", "IV. A STUDY", "IV. Results")]:
            dest["nameddest"] = name
            with pymupdf.open() as src, pymupdf.open() as dst:
                src.new_page().insert_text((265, 70), before, fontsize=10)
                dst.new_page().insert_text((221, 68), after, fontsize=10)
                result = links._target_point_for_link(dest, [], dst, {0: 0}, src, "IV")
                self.assertEqual(result[2], "target_number_verified")
                self.assertAlmostEqual(result[1][0], 221)
                self.assertIsNone(links._numbered_heading(src[0], dst[0], dest, "VI"))
                mismatch = dict(dest, nameddest=name.replace("4", "3"))
                self.assertIsNone(links._numbered_heading(src[0], dst[0], mismatch, "IV"))
                dst[0].insert_text((261, 83), after, fontsize=10)
                self.assertIsNone(links._numbered_heading(src[0], dst[0], dest, "IV"))

    def test_subheading_after_floating_table_needs_same_visible_number(self):
        dest = {"type": "goto", "page": 0, "point": [40, 60], "nameddest": "subsection.2.3"}
        with pymupdf.open() as src, pymupdf.open() as dst:
            src.new_page().insert_text((40, 137), "2.3 Discussion", fontsize=10)
            dst.new_page().insert_text((40, 133), "2.31 Discussion", fontsize=10)
            self.assertIsNone(links._numbered_heading(src[0], dst[0], dest, "2.3"))
            dst[0].insert_text((40, 144), "2.3 Results", fontsize=10)
            result = links._target_point_for_link(dest, [], dst, {0: 0}, src, "2.3")
            self.assertEqual(result[2], "target_number_verified")
            self.assertGreater(result[1][1], 120)

    def test_hanging_author_year_destination_keeps_explicit_coordinates(self):
        first = "Alice Blair and Bob North. 2021. A careful study on travel."
        dest = {"type":"goto", "page":0, "point":[20,85], "nameddest":"cite.blair2021travel"}
        with pymupdf.open() as src, pymupdf.open() as dst:
            for doc in (src,dst):
                doc.new_page().insert_text((46,100),first,fontsize=10)
            resolved = links._target_point_for_link(dest,[],dst,{0:0},src,
                                                     reference_identity=("Blair","2021"))
            self.assertEqual(resolved,(0,[20,85],"target_reference_preserved"))
            for changed in ("cite.other2019travel","section.1"):
                bad = dict(dest,nameddest=changed)
                result=links._target_point_for_link(bad,[],dst,{0:0},src,
                                                    reference_identity=("Other","2019"))
                self.assertIsNone(result[0])

    def test_citation_identity_cannot_be_inferred_from_destination_name_alone(self):
        dest = {"type":"goto","page":0,"point":[20,85],"nameddest":"cite.blair2021paper"}
        with pymupdf.open() as src, pymupdf.open() as dst:
            src.new_page().insert_text((46,100),"Alice Blair and Ben Cole. 2021. Example.",fontsize=10)
            dst.new_page().insert_text((46,100),"Jenny Green and Ben Cole. 2021. Example.",fontsize=10)
            target=links._target_point_for_link(dest,[],dst,{0:0},src,
                                                reference_identity=("Blair","2021"))
            self.assertIsNone(target[0])

    def test_destination_normalization_keeps_mathematical_caption_glyphs(self):
        chars = [(char, pymupdf.Rect(i * 10, 20, i * 10 + 10, 32))
                 for i, char in enumerate("Fig. 11. different 𝑤 values")]
        with patch.object(links, "_text_chars", return_value=chars):
            matches = links._target_text_candidates(None, "Fig. 11. different w values",
                                                     pymupdf.Rect(0, 0, 500, 100))
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["rect"], pymupdf.Rect(0, 20, len(chars) * 10, 32))

    def test_section_number_prefers_heading_near_approximate_point(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=400, height=600)
            page.insert_text((50, 100), "3.4 Method", fontname="tiro", fontsize=12)
            page.insert_text((50, 320), "see 3.4 and 3.41", fontname="tiro", fontsize=10)
            page.insert_text((50, 520), "3.4 again", fontname="tiro", fontsize=10)
            destination = {"type": "goto", "page": 0, "point": [50.0, 100.0]}
            target_page, target_point, reason = links._target_point_for_link(
                destination, [], doc, {0: 0}, doc, anchor_text="3.4"
            )
            self.assertEqual(target_page, 0)
            self.assertEqual(reason, "target_anchor_search")
            self.assertGreaterEqual(target_point[1], 70.0)
            self.assertLessEqual(target_point[1], 130.0)
        finally:
            doc.close()

    def test_approximate_point_is_used_when_no_anchor_is_found(self) -> None:
        doc = pymupdf.open()
        try:
            doc.new_page(width=400, height=600)
            destination = {"type": "goto", "page": 0, "point": [100.0, 300.0]}
            target_page, target_point, reason = links._target_point_for_link(
                destination, [], doc, {0: 0}, doc, anchor_text="9.9"
            )
            self.assertEqual(target_page, 0)
            self.assertEqual(reason, "target_point_approximate")
            self.assertAlmostEqual(target_point[0], 100.0, delta=1.0)
            self.assertAlmostEqual(target_point[1], 300.0, delta=1.0)
        finally:
            doc.close()


class CompoundAnchorAndClusterTest(unittest.TestCase):
    def test_clipped_compound_number_is_recovered_from_line(self) -> None:
        for under in (".1", "3", "3.1"):
            with self.subTest(under=under):
                anchor = links._anchor_from_text(
                    under, "See Section 3.1 for details."
                )
                self.assertEqual(anchor["text"], "3.1", anchor)
                self.assertEqual(anchor["label"], "section")

    def test_superscript_and_equation_numbers_keep_full_text(self) -> None:
        self.assertEqual(
            links._anchor_from_text("10", "策略 10 展示了结果。")["text"], "10"
        )
        self.assertEqual(
            links._anchor_from_text("1", "见公式 1。")["text"], "1"
        )
        self.assertEqual(
            links._anchor_from_text("1(d)", "见 Fig. 1(d)。")["text"], "1(d)"
        )

    def test_captions_share_their_number_not_the_spelling_of_the_label(self) -> None:
        records = [{"source_paragraph": {"id": 3},
                    "source_from_unrotated": [100, 20*i, 115, 20*i+10],
                    "anchor": {"type": "label", "label": name, "text": text, "number": number}}
                   for i, (text, name, number) in enumerate([
                       ("Fig.", "figure", "11"), ("Fig.", "figure", "12"),
                       ("Figs", "figure", "11"), ("Table", "table", "11")])]
        self.assertEqual(links._assign_group_ordinals(records), {0: (0, 2), 2: (1, 2)})

    def test_split_et_al_requires_the_right_author_and_year(self):
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((40, 80), "Reed et al., 2020; Kim et al., 2022; Reed et al., 2022")
            rect = links._citation_tail_rect(page, page.rect, ("Reed", "2022"), None)
            self.assertIsNotNone(rect)
            matches = page.search_for("al.")
            self.assertEqual([i for i, box in enumerate(matches)
                              if rect.contains((box.tl + box.br) / 2)], [2])
            self.assertIsNone(links._citation_tail_rect(page, page.rect, ("Reed", "2018"), None))
            self.assertIsNone(links._citation_tail_rect(page, page.rect, ("Lee", "2022"), None))
            self.assertFalse(any(rect.intersects(b) for b in page.search_for("2022")))

    def test_citation_cluster_assigns_source_order(self) -> None:
        records = []
        for number in (4, 7, 18):
            records.append(
                {
                    "source_paragraph": {"id": 1},
                    "anchor": {"type": "number", "text": str(number)},
                    "source_line": "Earlier work [4, 7, 18] showed",
                    "source_from_unrotated": [number, 100, number + 3, 110],
                }
            )
        ordinals = links._assign_group_ordinals(records)
        self.assertEqual(
            [ordinals[index] for index in range(3)],
            [(0, 3), (1, 3), (2, 3)],
        )
        self.assertEqual(
            [record["_cluster"]["index"] for record in records], [0, 1, 2]
        )

    def test_cluster_rect_targets_the_nth_number(self) -> None:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=400, height=200)
            page.insert_text((50, 100), "[4, 7, 18]", fontname="tiro", fontsize=12)
            region = pymupdf.Rect(0, 0, 400, 200)
            for index, number in enumerate((4, 7, 18)):
                cluster = {"numbers": [4, 7, 18], "index": index}
                rect = links._find_cluster_rect(page, region, cluster)
                self.assertIsNotNone(rect, cluster)
                self.assertEqual(page.get_textbox(rect).strip(), str(number))
        finally:
            doc.close()


def _write_moved_reference_fixture(directory: Path, *, ambiguous=False, blank_destination=False,
                                   wrong_destination=False, wrong_author=False, conflicting_identity=False):
    source = directory / "source.pdf"
    output = directory / "output.pdf"
    doc = pymupdf.open()
    try:
        doc.new_page(width=500, height=700)
        doc.new_page(width=500, height=700)
        page = doc[0]
        citation_text = ("We follow Rivera et al., 2018 or Rivera et al., 2019."
                         if conflicting_identity else "We follow Rivera et al., 2018 for the method.")
        page.insert_text((50, 120), citation_text, fontsize=10)
        page.insert_text((50, 250), "The first method uses Fig. 4 for analysis.", fontsize=10)
        page.insert_text((50, 420), "The second method is shown in Fig. 4 below.", fontsize=10)
        page.insert_text((50, 520), "Dataset [99] and code [42] stay visible.", fontsize=10)
        doc[1].insert_text((50, 70), "An unrelated 2018 result precedes the references.", fontsize=10)
        doc[1].insert_text((260, 400), "Rivera, A., 2018. The unique target article.", fontsize=10)
        doc[1].insert_text((50, 570), "Fig. 4. The target figure caption.", fontsize=10)
        target = doc.page_xref(1)
        reference_y = 637 if wrong_destination else 50 if blank_destination else 315
        reference_x = 45 if wrong_destination else 255
        doc.xref_set_key(doc.pdf_catalog(), "Dests", f"<< /cite.rivera [{target} 0 R /XYZ {reference_x} {reference_y} 0] /fig.four [{target} 0 R /XYZ 45 140 0] >>")
        page = doc[0]
        for token in ("Rivera et al.", "2018"):
            page.insert_link({"kind": pymupdf.LINK_NAMED, "from": page.search_for(token)[0], "nameddest": "cite.rivera"})
        for token in ("Fig.", "4"):
            for rect in page.search_for(token, clip=pymupdf.Rect(0, 200, 500, 460)):
                page.insert_link({"kind": pymupdf.LINK_NAMED, "from": rect, "nameddest": "fig.four"})
        page.insert_link({"kind": pymupdf.LINK_NAMED, "from": page.search_for("[99]")[0], "nameddest": "missing.target"})
        page.insert_link({"kind": pymupdf.LINK_URI, "from": page.search_for("[42]")[0], "uri": "https://example.org/code"})
        page.insert_link({"kind": pymupdf.LINK_LAUNCH, "from": pymupdf.Rect(10, 600, 25, 615),
                          "file": "local.pdf"})
        doc.save(source)
    finally:
        doc.close()
    doc = pymupdf.open()
    try:
        doc.new_page(width=500, height=700)
        doc.new_page(width=500, height=700)
        page = doc[0]
        page.insert_text((95, 155), "We now follow Rivera et al., 2018 for the method.", fontsize=10)
        page.insert_text((95, 275), "The first method uses Fig. 4 for analysis.", fontsize=10)
        page.insert_text((165, 435), "图4展示第二种方法，文本仍可定位。", fontname="china-s", fontsize=10)
        page.insert_text((95, 535), "Dataset [99] and code [42] stay visible.", fontsize=10)
        doc[1].insert_text((50, 70), "An unrelated 2018 result precedes the references.", fontsize=10)
        if ambiguous:
            for y in (220, 500):
                doc[1].insert_text((70, y), "Rivera, A., 2018. The unique target article.", fontsize=10)
        elif not blank_destination:
            name = "Other" if wrong_author else "Rivera"
            doc[1].insert_text((260, 400), f"{name}, A., 2018. The unique target article.", fontsize=10)
        doc[1].insert_text((50, 570), "Fig. 4. The target figure caption.", fontsize=10)
        with pymupdf.open(source) as original:
            stale = original[0].search_for("Rivera et al.")[0]
        page = doc[0]
        page.insert_link({"kind": pymupdf.LINK_GOTO, "from": stale, "page": 1, "to": pymupdf.Point(255, 385)})
        page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(10, 10, 35, 25), "uri": "https://example.org/independent"})
        page.add_text_annot((20, 30), "Independent annotation")
        doc.save(output)
    finally:
        doc.close()
    return source, output


class NamedReferenceRestorationTest(unittest.TestCase):
    def run_fixture(self, directory, **options):
        source, output = _write_moved_reference_fixture(directory, **options)
        paragraphs = [
            {"id": 1, "source_page": 0, "output_page": 0,
             "source_box": [40, 230, 430, 260], "output_text_bbox": [90, 260, 460, 290]},
            {"id": 2, "source_page": 0, "output_page": 0,
             "source_box": [40, 400, 430, 440], "output_text_bbox": [160, 420, 460, 450]},
        ]
        stats = links.restore_links(str(source), str(output), paragraphs, str(directory / "links.json"))
        return source, output, stats

    def test_named_author_and_year_share_the_known_reference_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, output, stats = self.run_fixture(Path(tmp))
            citations = [r for r in stats["records"] if r["destination"].get("nameddest") == "cite.rivera"]
            self.assertEqual(len(citations), 2)
            self.assertTrue(all(r["status"] == "restored" for r in citations), citations)
            self.assertEqual(citations[0]["output"]["target_to"], citations[1]["output"]["target_to"])
            with pymupdf.open(output) as doc:
                self.assertFalse(doc.is_repaired)
                for r in citations:
                    point = pymupdf.Point(r["output"]["target_to"])
                    self.assertLess(abs(point.y - 385), 20, r)
                    self.assertGreater(point.x, 230, r)

    def test_both_figure_occurrences_cover_final_text_and_share_caption(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, output, stats = self.run_fixture(Path(tmp))
            figures = [r for r in stats["records"] if r["destination"].get("nameddest") == "fig.four"]
            self.assertEqual(len(figures), 4)
            self.assertTrue(all(r["status"] == "restored" for r in figures), figures)
            with pymupdf.open(output) as doc:
                positions = doc[0].search_for("Fig. 4") + doc[0].search_for("图4")
                self.assertEqual(len(positions), 2)
                for position in positions:
                    hotspots = [pymupdf.Rect(r["output"]["from"]) for r in figures]
                    self.assertTrue(any((hotspot & position).get_area() > 0 for hotspot in hotspots), position)
                    chars = links._text_chars(doc[0], position + (-1, -1, 1, 1))
                    for value, rect in chars:
                        if value in ("F", "图", "4"):
                            center = (rect.tl + rect.br) / 2
                            self.assertEqual(sum(h.contains(center) for h in hotspots), 1,
                                             (value, center, hotspots))
                self.assertEqual(len({tuple(h["output"]["from"]) for h in figures}), 4)
                self.assertEqual(len({tuple(r["output"]["target_to"]) for r in figures}), 1)
                self.assertTrue(all(abs(r["output"]["target_to"][1] - 560) < 20 for r in figures))

    def test_rebuild_removes_stale_rectangles_keeps_uri_and_missing_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output, stats = self.run_fixture(Path(tmp))
            with pymupdf.open(source) as original, pymupdf.open(output) as doc:
                old = original[0].search_for("Rivera et al.")[0]
                self.assertFalse(any((link["from"] & old).get_area() > 0 for link in doc[0].get_links()))
                self.assertEqual(sorted(link["uri"] for link in doc[0].get_links() if link["kind"] == pymupdf.LINK_URI), ["https://example.org/code", "https://example.org/independent"])
                self.assertEqual(len(list(doc[0].annots())), 1)
                self.assertIn("[99]", doc[0].get_text())
            bad = [r for r in stats["records"] if r["destination"].get("nameddest") == "missing.target"]
            self.assertEqual(bad[0]["status"], "unresolved")
            self.assertEqual(bad[0]["reason"], "named_destination_unresolved")
            missing = stats["unresolved_records"][0]
            self.assertEqual(missing["region"], bad[0]["source_from_unrotated"])
            self.assertEqual(stats["unsupported_records"][0]["region"], [10, 600, 25, 615])
            # 相同映射重跑只能替换本插件的热点，不能重复累加或误删其它注释。
            links.restore_links(str(source), str(output), stats["_paragraphs"], str(Path(tmp) / "links.json"))
            with pymupdf.open(output) as doc:
                self.assertEqual(len(doc[0].get_links()), stats["restored"] + 1)
                self.assertEqual(len(list(doc[0].annots())), 1)

    def test_ambiguous_reference_is_reported_without_fabricating_target(self):
        cases = (({"ambiguous": True}, "target_anchor_ambiguous"),
                 ({"blank_destination": True}, "target_anchor_not_found"))
        for options, reason in cases:
            with self.subTest(options=options), tempfile.TemporaryDirectory() as tmp:
                _, output, stats = self.run_fixture(Path(tmp), **options)
                citations = [r for r in stats["records"] if r["destination"].get("nameddest") == "cite.rivera"]
                self.assertTrue(all(r["status"] == "unresolved" for r in citations), citations)
                self.assertTrue(all(r["reason"] == reason for r in citations), citations)
                with pymupdf.open(output) as doc:
                    self.assertIn("Rivera et al., 2018", doc[0].get_text())

    def test_author_and_year_correct_a_destination_on_an_unrelated_same_year(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, stats = self.run_fixture(Path(tmp), wrong_destination=True)
            citations = [r for r in stats["records"] if r["destination"].get("nameddest") == "cite.rivera"]
            self.assertEqual(len(citations), 2)
            for record in citations:
                self.assertEqual(record["status"], "restored", record)
                self.assertGreater(record["output"]["target_to"][0], 230)
                self.assertLess(abs(record["output"]["target_to"][1] - 389), 10)
            self.assertEqual(citations[0]["output"]["target_to"], citations[1]["output"]["target_to"])

    def test_same_year_without_matching_author_stays_unresolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, stats = self.run_fixture(Path(tmp), wrong_destination=True, wrong_author=True)
            citations = [r for r in stats["records"] if r["destination"].get("nameddest") == "cite.rivera"]
            self.assertTrue(all(r["status"] == "unresolved" for r in citations), citations)

    def test_conflicting_source_identities_stay_unresolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, stats = self.run_fixture(Path(tmp), conflicting_identity=True)
            citations = [r for r in stats["records"] if r["destination"].get("nameddest") == "cite.rivera"]
            self.assertTrue(all(r["status"] == "unresolved" for r in citations), citations)
            self.assertTrue(all(r["reason"] == "target_anchor_ambiguous" for r in citations), citations)

    def test_wrapped_citations_keep_the_local_first_author_and_year(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / "source.pdf", Path(tmp) / "output.pdf"
            with pymupdf.open() as doc:
                doc.new_page(width=500, height=700)
                doc.new_page(width=500, height=700)
                page = doc[0]
                for y, text in [(100, "See Lane and\nStone, 2014)."),
                                (160, "Earlier Lane and Stone, 2014."),
                                (220, "See Kim and Gray, 2024, then Kim\net al., 2022)."),
                                (280, "Another Kim et al., 2022.")]:
                    page.insert_text((50, y), text, fontsize=10)
                for y, text in [(100, "Lane, A., Stone, B., 2014. First."),
                                (220, "Kim, G., Gray, B., 2024. Second."),
                                (340, "Kim, G., 2022. Third.")]:
                    doc[1].insert_text((50, y), text, fontsize=10)
                for token, index, y in [("Lane and", 0, 90), ("Stone", 0, 90), ("2014", 0, 90),
                                        ("Lane and Stone", -1, 90), ("2014", 1, 90),
                                        ("Kim and Gray", 0, 210), ("2024", 0, 210),
                                        ("Kim", 1, 330), ("et al.", 0, 330), ("2022", 0, 330),
                                        ("Kim et al.", -1, 330), ("2022", 1, 330)]:
                    box = page.search_for(token)[index] + (0, 4, 0, -3)
                    page.insert_link({"kind": pymupdf.LINK_GOTO, "from": box,
                                      "page": 1, "to": pymupdf.Point(50, y)})
                doc.save(source)
                doc.save(output)
            paragraphs = [{"id": y, "source_page": 0, "output_page": 0,
                           "source_box": [35, y-12, 400, y+20],
                           "output_text_bbox": [35, y-12, 400, y+20]}
                          for y in (100, 160, 220, 280)]
            stats = links.restore_links(str(source), str(output), paragraphs)
            for anchor, y in [("Lane and", 90), ("Stone", 90), ("Kim et al.", 330)]:
                rows = [r for r in stats["records"] if r["source_text"] == anchor]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "restored", rows[0]["reason"])
                self.assertEqual(rows[0]["output"]["target_to"], [50, y])

    def test_translated_author_hotspot_ends_before_its_verified_year(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = _write_moved_reference_fixture(Path(tmp))
            with pymupdf.open(output) as doc:
                page = doc[0]
                page.add_redact_annot(page.search_for("Rivera et al., 2018")[0])
                page.apply_redactions(images=0, graphics=0)
                page.insert_text((100, 175), "Rivera等，2018", fontname="china-s", fontsize=10)
                doc.saveIncr()
            links.restore_links(str(source), str(output), [])
            with pymupdf.open(output) as doc:
                page = doc[0]
                rectangles = [link["from"] for link in page.get_links()
                              if link.get("page") == 1 and abs(link["to"].y - 385) < 1]
                centers = [(box.tl + box.br) / 2 for token in ("Rivera", "等", "2018")
                           for box in [page.search_for(token)[0]]]
                hits = [[i for i, box in enumerate(rectangles) if box.contains(center)]
                        for center in centers]
                self.assertEqual([len(h) for h in hits], [1, 1, 1])
                self.assertEqual(hits[0], hits[1])
                self.assertNotEqual(hits[0], hits[2])

    def test_unchanged_unselected_caption_with_split_text_spans_keeps_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            source, output = directory / "source.pdf", directory / "output.pdf"
            doc = pymupdf.open()
            try:
                doc.new_page(width=500, height=700)
                doc.new_page(width=500, height=700)
                doc[0].insert_text((50, 100), "See Fig. 11 for details.", fontsize=10)
                # 图注同一行被分成两个跨度，目标点位于第二段上方。
                doc[1].insert_text((45, 570), "Fig. 11.", fontsize=10)
                doc[1].insert_text((85, 570), "WUSU caption stays on its original page.", fontsize=10)
                target = doc.page_xref(1)
                doc.xref_set_key(doc.pdf_catalog(), "Dests", f"<< /fig.eleven [{target} 0 R /XYZ 45 140 0] >>")
                doc[0].insert_link({"kind": pymupdf.LINK_NAMED, "from": doc[0].search_for("11")[0], "nameddest": "fig.eleven"})
                doc.save(source)
                doc.save(output)
            finally:
                doc.close()
            stats = links.restore_links(str(source), str(output), [], str(directory / "links.json"))
            self.assertEqual(stats["restored"], 1, stats["records"])
            with pymupdf.open(output) as doc:
                actual = doc[0].get_links()
                self.assertEqual(len(actual), 1)
                self.assertEqual(actual[0]["page"], 1)
                self.assertLess(abs(actual[0]["to"].y - 560), 1)


if __name__ == "__main__":
    unittest.main()
