"""Synthetic layout regressions. No API, account, local library, or stored translation."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

import pymupdf as pdf

if __package__:
    from . import pdf_delivery_audit as audit
else:
    import pdf_delivery_audit as audit


TEXT = "实验结果表明方法稳定有效"


def paragraph(page, x=40, y=64, text=TEXT, **opts):
    page.insert_text((x, y), text, fontsize=opts.pop("size", 10), fontname="china-s", **opts)


class Layout(unittest.TestCase):
    def test_raised_note_glued_to_a_percentage_is_a_copy_fault_not_a_missing_value(self):
        for raised in (True,False):
            with pdf.open() as doc:
                p=doc.new_page()
                p.insert_text((32,60 if raised else 63),"7",fontsize=6 if raised else 9)
                p.insert_text((35.4 if raised else 37,63),"95%",fontsize=9)
                self.assertIn("795%",p.get_text())
                issues=[]
                values=audit.split_measurements(p,"7The 95% confidence interval is ...",issues)
                self.assertEqual(values,audit.measurements("95%") if raised else {})
                self.assertEqual([i["code"]for i in issues],["footnote_join"] if raised else [])

    def test_a_dataset_name_as_an_f1_result_is_incorrect_even_with_all_numbers(self):
        issues = []
        audit._metric_roles("在 0.787 数据集上，准确率为 59.8%，F1 分数为 IDS2020。", 5, issues)
        self.assertEqual([(x["code"],x["severity"]) for x in issues], [("metric_mismatch","block")])
        audit._metric_roles("使用 IDS2020 数据集的 59.8% 进行训练，F1 为 0.787。",5,issues)
        audit._metric_roles("我们在10%数据集上训练，留出其余样本。",5,issues)
        self.assertEqual(len(issues),1)

    def test_only_a_publisher_strip_moved_into_the_body_is_an_intrusion(self):
        text = "Proceedings 2025  ISBN 979-8-1234-5678-0 | DOI: 10.1109/TEST.2025"
        with pdf.open() as doc:
            doc.new_page(width=600,height=800)
            doc.new_page(width=600,height=800)
            source, page = doc[0],doc[1]
            source.insert_text((16,675),text,fontsize=9,rotate=90)
            source.insert_text((46,675),"Number of events per second",fontsize=10,rotate=90)
            page.insert_text((16,675),text,fontsize=9,rotate=90)
            page.insert_text((421,706),"Number of events per second",fontsize=10,rotate=90)
            page.insert_text((180,539),"Reproducible results "*3,fontsize=11)
            sides = audit._vertical_margins(source)
            self.assertEqual(len(sides),1)
            issues = []
            audit._vertical_duplicates(page,sides,issues)
            self.assertFalse(issues)
            page.insert_text((278,675),text[:44],fontsize=9,rotate=90)
            audit._vertical_duplicates(page,sides,issues)
            self.assertEqual([(r["code"],r["severity"])for r in issues],[("vertical_intrusion","block")])
            self.assertNotIn("Proceedings",json.dumps(issues))

    def test_verified_missing_fraction_gets_a_block_even_when_the_paragraph_matches(self):
        issues = []
        lost = audit.measurements("0.694 and 2025")
        audit._quantity_issues(issues, "translated_numeric_loss", 4, lost, "F1 score of 0.694 and 2025.")
        self.assertEqual([(x["severity"],x["count"])for x in issues], [("block",1),("review",1)])
        issues = []
        audit._quantity_issues(issues,"translated_numeric_loss",7,
                               audit.measurements("1950"),"Hamiltonian (Goldstein 1950):")
        self.assertEqual(issues[0]["severity"],"block")

    def test_uri_boxes_must_follow_visible_lines_without_leaking_urls(self):
        head, tail = "https://example.invalid/long/", "chapter2"
        address = head + tail
        with pdf.open() as d:
            page = d.new_page()
            page.insert_text((12, 40), "Caption")
            page.insert_text((85, 40), head)
            page.insert_text((12, 54), tail)
            a, b = [page.search_for(t)[0] for t in (head, tail)]
            caption = page.search_for("Caption")[0]
            for boxes, bad in (([a,b],False),([a,a|caption],True),([a],True),([caption],False)):
                issues = []
                audit._check_uri_text(page, {address:boxes}, issues)
                self.assertEqual([x["code"] for x in issues], ["link_text"] if bad else [])
                self.assertNotIn("example.invalid", json.dumps(issues))
            original = audit._check_uri_text(page,{address:[a]},None)
            self.assertNotIn("example.invalid",repr(original))
            for box,code in ((a,"source_link_text"),(b,"link_text"),(a|caption,"link_text")):
                issues = []
                audit._check_uri_text(page,{address:[box]},issues,original)
                self.assertEqual([x["code"] for x in issues],[code])
            issues = []
            longer = pdf.Rect(b.x0,b.y0,b.x0+b.width*.4,b.y1)
            audit._check_uri_text(page,{address:[a,longer]},issues,original)
            self.assertEqual([i["code"]for i in issues],["source_link_text"])

    def test_in_line_identifier_and_line_wrapped_factor_require_source_evidence(self):
        with pdf.open()as d:
            p=d.new_page(width=310,height=400)
            paragraph(p,text="实际为1,",x=32,y=52)
            paragraph(p,text="800×条记录",x=32,y=66)
            paragraph(p,text="压缩了103.",x=31,y=112)
            paragraph(p,text="8×的占用。",x=32,y=126)
            issues=[]
            values=audit.split_measurements(p,"Measured 1,800× faster at 103.8×.",issues)
            self.assertEqual(values,audit.measurements("1,800 and 103.8"))
            self.assertEqual([(i["code"],i["severity"])for i in issues],
                             [("split_measurement","review")]*2)
            self.assertFalse(audit.split_measurements(p,"Measured 1,860× at 103.6×.",[]))
        def source(p):
            p.insert_text((29,74),"This experiment uses the ABC-42 baseline.")
        bad=self.pair(lambda p,_:paragraph(p,text="测试了ABC的-42模型。"),source=source)
        self.assertIn("tech_identifier",self.codes(bad))
        good=self.pair(lambda p,_:paragraph(p,text="测试了ABC-42模型。"),source=source)
        self.assertNotIn("tech_identifier",self.codes(good))

    def test_shared_chart_over_body_is_visible_even_without_character_collisions(self):
        for offset,hidden in ((0,False),(0,True),(120,False)):
            with self.subTest(offset=offset,hidden=hidden),pdf.open()as doc:
                p=doc.new_page(width=420,height=410)
                shape=p.new_shape()
                for y in range(50,105,6):
                    shape.draw_line((27,y+offset),(190,y+offset+8))
                shape.finish(color=(.1,.2,.8),width=.8)
                shape.commit()
                xref=p.get_contents()[0]
                clip=b"240 0 160 410 re W n\n" if hidden else b""
                doc.update_stream(xref,b"/ZTFSplit_span BMC\nq\n"+clip+doc.xref_stream(xref)+b"\nQ EMC")
                for y in (63,77,91,105):
                    p.insert_text((34,y),"Normal text continues below this chart.",fontsize=9)
                original=p.read_contents()
                issues=[]
                audit._shared_ink_conflicts(p,[("en",pdf.Rect(25,40,198,120))],issues)
                self.assertEqual(p.read_contents(),original)
                if not hidden and not offset:
                    self.assertEqual([(x["code"],x["severity"])for x in issues],[("cross_layer_ink","block")])
                else:
                    self.assertFalse(issues)

    def test_repeated_link_overlay_is_identified_by_conflicting_visible_targets(self):
        rows=[(pdf.Rect(310,150+n*10,533,161+n*10),["goto",2,[30,44]]) for n in range(9)]
        small=[(pdf.Rect(367,163,410,172),["goto",2,[30,88]]),
               (pdf.Rect(418,216,451,222),["goto",2,[30,129]])]
        self.assertEqual(audit._covering_links(rows+small,600),set(range(9)))
        rows[-1][0].y0+=13
        rows[-1][0].y1+=13
        self.assertEqual(audit._covering_links(rows+small,600),set(range(9)))
        self.assertFalse(audit._covering_links(rows,600))
        self.assertFalse(audit._covering_links(rows+small[:1],600))
        self.assertFalse(audit._covering_links(rows[:2]+small,600))
        self.assertFalse(audit._covering_links([(r,["uri","a"])for r,d in rows]+small,600))

    def test_one_digit_on_top_of_body_text_blocks_a_proved_shared_folio(self):
        import numpy as np
        with pdf.open() as doc:
            p=doc.new_page(width=400,height=500)
            p.insert_text((184,473),"9876",fontsize=11)
            paragraph(p,x=201,y=474,text="译文与页码相撞")
            pixels=p.get_pixmap(matrix=pdf.Matrix(2,2),colorspace=pdf.csGRAY)
            gray=np.frombuffer(pixels.samples,dtype=np.uint8).reshape(pixels.height,pixels.width)
            for role in ("hf","zh"):
                issues=[]
                audit.geometry(p,gray,issues,[(role,pdf.Rect(181,458,214,479))])
                blocked={v["code"] for v in issues if v["severity"]=="block"}
                self.assertEqual("folio_overlap" in blocked,role=="hf")

    def test_displaced_symbol_uses_painted_shape_and_must_reach_this_line(self):
        trace={"type":0,"opacity":1,"dir":(1,0),"size":10,"seqno":1,
               "chars":[(65533,2,(40,58),(40,50,45,60))]}
        for box,good in [((40,57,45,72),True),((40,51,45,59),False),
                         ((7,57,14,72),False),((40,76,45,90),False)]:
            operations=[("fill-path",(35,57,45,72)),("fill-text",box)]
            self.assertEqual(audit._after_shifted_glyph([trace],operations,47,67,10),good)
            self.assertFalse(audit._after_shifted_glyph([dict(trace,opacity=0)],operations,47,67,10))

    def test_right_sheet_does_not_demand_left_table_just_because_rules_line_up(self):
        import numpy as np
        with pdf.open() as doc:
            doc.new_page(width=400,height=500)
            p=doc.new_page(width=400,height=500)
            p.draw_line((30,80),(187,80),width=.8)
            p.insert_text((33,97),"Right header")
            gray=np.full((500,400),255,dtype=np.uint8)
            gray[80,30:187]=0
            gray[92:95,33:111]=0
            left = (30,187,80,"header",[(37,89,65,100,"Left")])
            word = p.get_text("words")[0]
            right = (225,382,80,"header",[(word[0]+195,word[1],word[2]+195,word[3],word[4])])
            seen=set()
            issues=[]
            audit._check_tables([left,right],p,gray,issues,True,seen,paired=True)
            self.assertEqual(seen,{1})
            self.assertNotIn("table_header",self.codes({"issues":issues}))
            self.assertFalse(issues)
    def test_degraded_delivery_counts_retained_source_once_for_both_failure_stages(self):
        # Metadata is collected before typesetting. An earlier failed request
        # says "kept", a later layout rollback can still say "translated".
        for decision, expected in (("kept", 1), ("translated", 2)):
            with self.subTest(decision=decision), TemporaryDirectory() as tmp:
                log = Path(tmp) / "run.jsonl"
                rows = [
                    {"event": "paragraph_classification", "paragraphs": [
                        {"page": 2, "index": 1, "decision": decision},
                        {"page": 3, "index": 3, "decision": "translated"}]},
                    {"event": "job_finished", "degraded": True, "translated_paragraphs": 1,
                     "failed_paragraphs": 1, "failures": [{"page": 2, "paragraph": 2, "reason": "private"}]},
                ]
                log.write_text("".join(json.dumps(e)+"\n" for e in rows), encoding="utf8")
                _, warnings = audit.logged_evidence(log)
                report = {"issues": [], "dual": True,
                          "coverage": {"expected": expected, "matched": 1, "reversed": 0}}
                audit.apply_log_warnings(report, warnings)
                self.assertEqual(report["coverage"], {"expected": 2, "matched": 1, "retained": 1, "reversed": 0})
                self.assertEqual(report["issues"], [{"code": "retained_source", "page": 3, "severity": "block",
                                                     "source_page": 2, "paragraph": 2, "count": 1}])
                self.assertNotIn("private", json.dumps(report))

    def test_truncated_details_do_not_shrink_the_final_failure_count(self):
        report = {"issues": [], "dual": False, "coverage": {"expected": 19, "matched": 19, "reversed": 0}}
        audit.apply_log_warnings(report, [{"event": "job_finished", "degraded": True,
            "failed_paragraphs": 25, "translated_paragraphs": 19,
            "failures": [{"page": 3, "paragraph": 8}, {"page": 3, "paragraph": 8}, {"page": None}]}])
        self.assertEqual(report["coverage"]["expected"], 44)
        self.assertEqual(report["coverage"]["matched"], 19)
        self.assertEqual([i["count"] for i in report["issues"]], [1, 24])
        self.assertIsNone(report["issues"][-1]["page"])

    def test_printed_ligature_debris_is_blocked_even_when_copied_from_a_font(self):
        def draw(p,i):
            paragraph(p)
            p.insert_text((40,93), "ffi"*15, fontsize=10)
        q=self.pair(draw)
        self.assertTrue(any(x["code"]=="expanded_glyph" and x["severity"]=="block" for x in q["issues"]))

    def test_whole_english_appendix_page_is_a_block_even_with_perfect_logged_coverage(self):
        content = ("We describe the additional experiments in detail. Our results show that the "
                   "same model can use all of the observations for the comparison. ")
        def passage(p):
            p.insert_text((29,52),"A Supplementary Data",fontsize=14)
            p.insert_textbox((30,80,270,190),content,fontsize=10)
        result=self.pair(lambda p,i:passage(p),source=passage)
        issues = [(v["code"],v["severity"])for v in result["issues"]]
        self.assertIn(("page_untranslated","block"),issues)

    def test_shaded_summary_is_checked_against_actual_text_ink_inside_the_panel(self):
        def panel(p):
            p.draw_rect((30,124,290,174), color=None, fill=(.89,.89,.89))

        def source(p):
            panel(p)
            p.insert_text((36,140), "We found a significant gain across all the", fontsize=10)
            p.insert_text((36,154), "datasets. This is the answer to the first question.", fontsize=10)

        for mode in ("inside", "above", "covered"):
            def draw(p, _):
                panel(p)
                paragraph(p, y=106 if mode=="above" else 145, text=TEXT+TEXT)
                if mode == "covered":
                    panel(p)
            q = self.pair(draw, source=source)
            self.assertEqual("callout_empty" in self.codes(q), mode != "inside")

    def test_inline_fraction_bar_is_not_left_in_empty_space(self):
        def fraction(page, x=96, bar_only=False):
            if not bar_only:
                page.insert_text((x+1,94), "25", fontsize=8)
                page.insert_text((x+1,105), "87", fontsize=8)
            page.draw_line((x,96),(x+12,96),width=.5)

        def draw(page, _):
            paragraph(page)
            fraction(page, bar_only=True)
            fraction(page, x=165)

        bad = self.pair(draw, source=fraction)
        self.assertIn("stranded_rule", self.codes(bad))
        self.assertEqual(next(i for i in bad["issues"] if i["code"]=="stranded_rule")["severity"],"block")
        good = self.pair(lambda p,_: fraction(p,x=153), source=fraction)
        self.assertNotIn("stranded_rule", self.codes(good))

    def test_bad_decimal_mark_is_detected_with_printed_source_evidence(self):
        def src(p):
            p.insert_text((30,75), "The rate was 0.01.")
        bad = self.pair(lambda p,_:paragraph(p,text="权重衰减为0。01"), source=src)
        self.assertIn("decimal_mark", self.codes(bad))
        good = self.pair(lambda p,_:paragraph(p,text="取值为0。02号是第二个样本。"),source=src)
        self.assertNotIn("decimal_mark", self.codes(good))

    def test_repeated_numbered_captions_on_the_same_baseline_are_not_independent_translations(self):
        def source(p):
            p.insert_text((66,78),"Table 3. Comparison between multiple methods.")
        def draw(p,_):
            for x in (20,115,210):
                paragraph(p,x=x,y=78,text="表 3. 结果比较",size=8)
        report = self.pair(draw, source=source)
        issue = next(x for x in report["issues"] if x["code"]=="caption_duplicate")
        self.assertEqual(issue["severity"],"block")
        self.assertEqual(issue["count"],2)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.src, self.out = self.tmp / "src.pdf", self.tmp / "out.pdf"

    def pair(self, draw, count=1, *, source=None):
        with pdf.open() as before, pdf.open() as after:
            for i in range(count):
                original = before.new_page(width=320, height=412)
                if source:
                    source(original)
                else:
                    original.insert_text((40, 64), "The experiment confirms our results.", fontsize=10)
                draw(after.new_page(width=320, height=412), i)
            before.save(self.src)
            after.save(self.out)
        return audit.inspect(self.src, self.out)

    def codes(self, report):
        return {i["code"] for i in report["issues"]}

    def test_legible_rows_and_source_watermark_are_not_obstructions(self):
        def draw(p, _):
            p.draw_rect((35, 40, 200, 100), color=None, fill=(0.87, 0.87, 0.87))
            paragraph(p)
            paragraph(p, y=77)

        report = self.pair(draw)
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["pages"][0]["han"], len(TEXT) * 2)
        payload = json.dumps(report, ensure_ascii=False)
        for private in (TEXT, "The experiment", str(self.tmp)):
            self.assertNotIn(private, payload)

    def test_first_page_repeated_identifier_and_detached_marked_letter_are_not_clean(self):
        def before(p):
            p.insert_text((25,55), "SAMPLE: A new cache*", fontsize=13)
        def after(p, _):
            p.insert_text((25,55), "SAMPLE: SAMPLE:", fontsize=13)
            x = 25 + pdf.get_text_length("SAMPLE: A new cach", fontsize=13)
            p.insert_text((x,55), "e*", fontsize=13)
        report = self.pair(after, source=before)
        self.assertIn("title_duplicate", {i["code"] for i in report["issues"] if i["severity"] == "block"})
        self.assertIn("orphan_suffix", self.codes(report))
        self.assertNotIn("title_duplicate", self.codes(self.pair(lambda p,i: before(p), source=before)))

    def test_width_only_references_cannot_hide_a_lost_navigation_layer(self):
        def source(page):
            doc = page.parent
            page.insert_text((38,80),"Refer to this section.")
            doc.xref_set_key(doc.pdf_catalog(), "Dests", f"<</ref [{page.xref} 0 R /FitH 300]>>")
            for ix, name in enumerate(("ref","missing")):
                page.insert_link({"kind":pdf.LINK_NAMED,"nameddest":name,
                                  "from":pdf.Rect(38+52*ix,66,86+52*ix,82)})
        q = self.pair(lambda p,i: paragraph(p),source=source)
        self.assertEqual(q["links"]["source_total"],2)
        self.assertEqual(q["links"]["source_unresolved"],1)
        self.assertEqual(q["links"]["expected"],1)
        self.assertEqual(q["links"]["missing"],1)
        self.assertIn("source_link_unresolved",self.codes(q))


    def test_diagram_sample_needs_two_nodes_and_a_matching_source_caption(self):
        prose = ("We show that the model can find the same objects in all of the examples. "
                 "The results show that the system can do this in the same way.")
        def diagram(p, boxes=True, caption=True):
            if boxes:
                p.draw_rect((27,89,210,187), fill=(.86,.94,.98))
                p.draw_rect((232,96,289,145), fill=(.84,.88,.93))
            p.insert_textbox((31,95,208,185), prose, fontsize=8)
            if caption:
                p.insert_text((56,210), "Fig. 3. System workflow.", fontsize=9)
        for boxes, caption in [(True, True), (False, True), (True, False)]:
            def draw(p):
                diagram(p, boxes, caption)
            def printed(p, _):
                draw(p)
                paragraph(p)
            q = self.pair(printed, source=draw)
            self.assertIn("figure_example" if boxes and caption else "source_prose", self.codes(q))
            if boxes and caption:
                self.assertNotIn("source_prose", self.codes(q))

    def test_one_bad_page_cannot_be_diluted_by_clean_pages(self):
        def draw(p, i):
            paragraph(p)
            if i == 13:
                paragraph(p, x=41, y=66, text="这一行不应覆盖上一行文字")

        report = self.pair(draw, 26)
        self.assertIn("collision", self.codes(report))
        issue = next(x for x in report["issues"] if x["code"] == "collision")
        self.assertEqual(issue["page"], 14)
        self.assertEqual(issue["severity"], "block")
        self.assertEqual(len(issue["rect"]), 4)
        self.assertLess(report["pages"][13]["layout"], report["pages"][0]["layout"])

    def test_text_layer_present_but_painted_over(self):
        def draw(p, _):
            paragraph(p)
            p.draw_rect((39, 48, 96, 70), color=None, fill=(1, 1, 1))

        report = self.pair(draw)
        self.assertEqual(report["pages"][0]["han"], len(TEXT))
        self.assertIn("invisible", self.codes(report))

    def test_nonprinting_han_is_not_counted_as_visible(self):
        report = self.pair(lambda p, i: paragraph(p, render_mode=3))
        self.assertIn("invisible", self.codes(report))

    def test_partially_clipped_glyphs_and_raw_placeholders(self):
        def draw(p, _):
            paragraph(p, x=239)
            p.insert_text((40, 90), "missing {v12} <style id='3'>", fontsize=11)

        report = self.pair(draw)
        self.assertTrue({"clipped", "placeholder"} <= self.codes(report))

    def test_detached_latin_word_ending_at_source_position(self):
        def src(page):
            page.insert_text((40, 64), "Classification")
            page.insert_text((212, 102), "a")

        def draw(page, _):
            paragraph(page, x=160, y=130)
            page.insert_text((40 + pdf.get_text_length("Classificatio"), 64), "n")
            page.insert_text((212, 102), "a")

        report = self.pair(draw, source=src)
        fragments = [i for i in report["issues"] if i["code"] == "orphan_suffix"]
        self.assertEqual(len(fragments), 1)
        self.assertLess(fragments[0]["rect"][0], 140)

    def test_font_size_punctuation_and_blank_page(self):
        def draw(p, i):
            if i == 0:
                for y in (62, 72, 82):
                    paragraph(p, y=y, size=6, text="。" + TEXT)

        report = self.pair(draw, 2)
        self.assertTrue({"small_body", "line_start", "blank"} <= self.codes(report))

    def test_number_and_repeated_comparison_are_independent(self):
        def src(p):
            p.insert_text((40, 64), "Our measurements showed 96.19% improvement.")

        def draw(p, _):
            paragraph(p)
            p.insert_text((40, 90), "99.19%")
            paragraph(p, y=110, text="准确率＝0为0.12")

        report = self.pair(draw, source=src)
        self.assertTrue({"numeric_loss", "repeated_relation"} <= self.codes(report))

    def test_short_orphaned_relation_is_not_a_display_equation(self):
        def draw(p, _):
            paragraph(p)
            p.insert_text((40, 79), "= 0.79")
            paragraph(p, x=71, y=79, text="。")
            p.insert_text((90, 165), "x = 0.79")

        result = self.pair(draw)
        self.assertEqual(sum(i["count"] for i in result["issues"] if i["code"] == "orphan_result"), 1)

    def test_decimal_scaling_and_thousands_do_not_create_false_losses(self):
        a = audit.measurements("2.6 million records. 4,662 pairs. 97.24 % agreed.")
        b = audit.measurements("260 万条记录。4662 对。97.24% 一致。")
        self.assertEqual(a, b)
        self.assertNotEqual(a, audit.measurements("26 万条记录。4662 对。97.24% 一致。"))

    def test_shared_number_requires_an_explicit_distribution_over_two_quantities(self):
        first = "Each batch has 42000 source records and 42000 target records."
        for text, ok in (("源记录和目标记录各约 42000 条。",True),
                         ("源记录和目标记录合计 42000 条。",False),
                         ("源记录共有 42000 条。",False),
                         ("源记录和目标记录各约 4200 条。",False)):
            self.assertEqual(bool(audit.paired_quantities(first,text)),ok)
        self.assertFalse(audit.paired_quantities("42000 samples and 32000 tests.",
                                                 "样本与测试各有 42000 个。"))

    def test_periods_match_only_the_explicit_decade(self):
        self.assertEqual(audit.measurements("1960s and 1970s"),
                         audit.measurements("20 世纪 60 年代和 20 世纪 70 年代"))
        self.assertNotEqual(audit.measurements("1950s"),audit.measurements("21 世纪 50 年代"))
        text = "20 世纪 60 年代 [13] 和 70 年代 [16]提出，到21世纪初有新进展。"
        source = "The 1960s [13] and the 1970s [16]. By the early 2000s, new progress was made."
        self.assertEqual(audit.equivalent_decades(source,text),audit.measurements("1970s 2000s"))
        self.assertFalse(audit.equivalent_decades("1970 and 2000",text))
        self.assertFalse(audit.equivalent_decades(source,"70 年代开始，21世纪中期有进展"))
        self.assertFalse(audit.equivalent_decades(source,"19 世纪 60 年代和 70 年代"))
        self.assertFalse(audit.equivalent_decades(source,"20 世纪 60 年代。另一项在 70 年代提出。"))
        self.assertEqual(audit.measurements("1 in 1000"),audit.paired_quantities("1 in 1000","例如千分之一"))
        self.assertFalse(audit.paired_quantities("1 in 1000","例如百分之一"))
        self.assertFalse(audit.paired_quantities("1000 samples","例如千分之一"))

    def test_author_punctuation_does_not_hide_a_year(self):
        self.assertEqual(audit.measurements("102 million alerts and 1.2 billion words"),
                         audit.measurements("102 百万条警报和 1.2 十亿词"))
        self.assertNotEqual(audit.measurements("102 million alerts"),audit.measurements("102 万条警报"))
        self.assertEqual(audit.measurements("a batch of 8K. A vocabulary of 30K, using 125K steps."),
                         audit.measurements("批量为8K个序列，训练125K步，使用 30K 规模的词表。"))
        self.assertEqual(audit.measurements("8K sequences and 125K steps"),
                         audit.measurements("8,000 个序列和 125,000 步"))
        self.assertFalse(audit.measurements("128MB; 90km; 25kHz"))
        self.assertEqual(audit.measurements("Lee et al. 2023"), audit.measurements("Lee et al.2023"))
        self.assertNotEqual(audit.measurements("Lee et al.2023"), audit.measurements("Lee et al.2022"))
        self.assertEqual(len(audit.measurements("0.12345")), 1)
        self.assertEqual(audit.measurements("2,500M words. A 7.7% point gain"),
                         audit.measurements("25 亿词。提高 7.7 个百分点"))
        self.assertEqual(audit.measurements("140M parameters"),audit.measurements("参数量为 140M。"))
        self.assertEqual(audit.measurements("5.1 point absolute gain"),audit.measurements("提升 5.1 个百分点"))
        self.assertNotEqual(audit.measurements("2.74 MB"),audit.measurements("274万"))
        self.assertNotEqual(audit.measurements("2,500M words"), audit.measurements("25 万词"))

    def test_blank_number_behind_a_white_plot_is_reported_separately(self):
        def source(p):
            p.insert_text((42, 99), "25.8%")
            p.draw_rect((36, 73, 172, 119), fill=(1, 1, 1), color=None)
            p.insert_text((42, 150), "22.5%")

        report = self.pair(lambda p, _: paragraph(p), source=source)
        flags = {item["code"]: item["count"] for item in report["issues"]}
        self.assertEqual(flags["numeric_loss"], 1)
        self.assertEqual(flags["unpainted_source_value"], 1)

    def test_clipped_latin_form_text_is_not_a_collision_with_visible_han(self):
        def draw(p, _):
            paragraph(p)
            p.insert_text((40, 64), "Book title", fontsize=10)
            ix = p.get_contents()[-1]
            p.parent.update_stream(ix, b"q 0 0 10 10 re W n " + p.parent.xref_stream(ix) + b" Q")

        self.assertNotIn("collision", self.codes(self.pair(draw)))
        def overlap(p, i):
            paragraph(p)
            p.insert_text((40, 64), "Book title", fontsize=10)
        self.assertIn("collision", self.codes(self.pair(overlap)))

    def test_blank_band_is_evidence_for_distinct_baselines_only(self):
        import numpy as np
        gray = np.full((66,48), 242, dtype=np.uint8)
        gray[5:22,18:33]=21
        gray[30:54,18:33]=21
        first = (8,1,18,11)
        second = (8,8,18,18)
        self.assertTrue(audit._ink_gap(gray, first, second, 2, 2, 10))
        gray[18:36,22:25]=15
        self.assertFalse(audit._ink_gap(gray, first, second, 2, 2, 10))

    def test_line_start_check_uses_ink_to_the_left_of_separately_drawn_math(self):
        def draw(p, _):
            p.insert_text((58,69),"x = 24",fontsize=10)
            start=58+pdf.get_text_length("x = 24",fontsize=10)
            paragraph(p,x=start+1.2,y=69,text="，其中给出各项的值。")
        self.assertNotIn("line_start",self.codes(self.pair(draw)))
        def starts(p,_):
            p.insert_text((58,69),"x = 24",fontsize=10)
            paragraph(p,x=130,y=69,text="，其中给出各项的值。")
        self.assertIn("line_start",self.codes(self.pair(starts)))

    def test_punctuation_after_a_fraction_needs_a_bar_and_two_ink_bands(self):
        def case(top=True, bar=True, bottom=True, gap=2):
            def draw(p, _):
                if top:
                    p.insert_text((65,64),"x + y",fontsize=7)
                if bar:
                    p.draw_line((60,66.5),(87,66.5),width=.4)
                if bottom:
                    p.insert_text((71,73),"z",fontsize=7)
                paragraph(p,x=87+gap,y=69,text="，其中给出各项的值。")
            return self.codes(self.pair(draw))
        self.assertNotIn("line_start",case())
        for changes in (dict(top=False),dict(bottom=False),dict(bar=False),dict(gap=12)):
            with self.subTest(changes):
                self.assertIn("line_start",case(**changes))

    def test_completely_clipped_content_does_not_demand_phantom_values(self):
        def source(p):
            p.insert_text((40, 60), "Research with 64.5% accuracy.")
            p.insert_text((40, 120), "Internal sheet 21.5%")
            ix = p.get_contents()[-1]
            p.parent.update_stream(ix, b"q 0 0 6 6 re W n " + p.parent.xref_stream(ix) + b" Q")

        def draw(p, i):
            paragraph(p, text="准确率")
            p.insert_text((84, 64), "64.5%")

        report = self.pair(draw, source=source)
        self.assertNotIn("numeric_loss", self.codes(report))
        self.assertIn("numeric_loss", self.codes(self.pair(lambda p, i: paragraph(p), source=source)))

    def test_english_half_cannot_cover_for_missing_numbers_in_a_translation(self):
        with pdf.open() as doc:
            p = doc.new_page(width=400, height=500)
            en = ("en", pdf.Rect(15, 20, 195, 460))
            zh = ("zh", pdf.Rect(205, 20, 395, 460))
            p.insert_text((36, 64), "We gained 35.6%, then 13.9%.")
            p.insert_text((228, 64), "35.6%")
            self.assertEqual(audit._paired_loss([(p, [en, zh])]), {"13.9%": 1})
            p.insert_text((228, 100), "13.9%")
            self.assertEqual(audit._paired_loss([(p, [en, zh])]), {})
            p.insert_text((65, 142), "Shared title: 1974")
            self.assertEqual(audit._paired_loss([(p, [en, zh, ("span", pdf.Rect(30, 110, 348, 150))])]), {})

    def test_quantity_check_counts_each_language_across_one_original_page(self):
        with pdf.open() as doc:
            doc.new_page(width=400, height=500)
            doc.new_page(width=400, height=500)
            pages = [doc[0], doc[1]]
            halves = [("en", pdf.Rect(0,0,200,500)), ("zh", pdf.Rect(200,0,400,500))]
            pages[0].insert_text((222, 200), "2022; 2025; 54.3%")
            pages[1].insert_text((30, 64), "2022; 2025; 54.3%")
            pages[1].insert_text((30, 80), "54.3%")
            self.assertEqual(audit._paired_loss(zip(pages, [halves]*2)), {"54.3%": 1})
            # In full-page bilingual output the English and Chinese have
            # different physical pages. Missing numbers still need a flag.
            pages[1].insert_text((300, 145), "18.7%")
            sides = [[("zh", pages[0].rect)], [("en", pages[1].rect)]]
            self.assertEqual(audit._paired_loss(zip(pages, sides)), {"54.3%": 1, "18.7%": 1})

    def test_shared_year_requires_explicit_month_day_pairs_in_the_translated_column(self):
        original="30 January 2024 and 2 February 2024, and early 2000s."
        for text,lost in (
                ("2024年 1 月 30 日和 2 月 2 日，21 世纪初",{}),
                ("2024年1月30日和2月3日，21世纪初",{"2024":1}),
                ("2024年1月30日和2月2日，20世纪初",{"2E+3":1}),
                ("2024年1月30日及下一次取样，21世纪初",{"2024":1})):
            with self.subTest(text=text),pdf.open()as doc:
                p=doc.new_page(width=670,height=460)
                p.insert_text((15,80),original,fontsize=10)
                paragraph(p,x=362,y=80,text=text)
                sides=[("en",pdf.Rect(0,0,335,460)),("zh",pdf.Rect(335,0,670,460))]
                self.assertEqual(audit._paired_loss([(p,sides)]),lost)
        self.assertFalse(audit.paired_quantities("30 January 2023 and 2 February 2024",
                                                 "2024年1月30日和2月2日"))

    def test_published_margin_and_body_values_are_checked_separately(self):
        self.assertEqual(audit.measurements("2.83 M flows"),audit.measurements("2.83M 条流"))
        self.assertEqual(audit.measurements("2.83 M 条记录"),audit.measurements("283万条记录"))
        self.assertNotEqual(audit.measurements("2.83 M flows"),audit.measurements("2.83 条流"))
        self.assertEqual(audit.measurements("1.46 M five-tuple groups and 630 k windows"),
                         audit.measurements("146 万个五元组和 63 万个窗口"))
        self.assertNotEqual(audit.measurements("1.46 M five-tuple groups"),
                            audit.measurements("1.46 个五元组"))
        self.assertEqual(audit.measurements("1.46 M 个五元组"), audit.measurements("146 万组"))
        self.assertEqual(audit.measurements("10 K temperature"),audit.measurements("10 K 的温度"))
        self.assertEqual(audit.measurements("7.7 个百分\n点"), audit.measurements("7.7%"))
        self.assertEqual(audit.measurements("7.7 百\n分点"), audit.measurements("7.7%"))
        self.assertNotEqual(audit.measurements("7.7 个百分"), audit.measurements("7.7%"))
        self.assertEqual(audit.measurements("2,500M 个\n词"), audit.measurements("2,500M words"))
        self.assertNotEqual(audit.measurements("250M 个词"), audit.measurements("2,500M words"))
        with pdf.open() as doc:
            p=doc.new_page(width=400,height=500)
            halves=[("en",pdf.Rect(0,0,200,500)),("zh",pdf.Rect(200,0,400,500))]
            p.insert_text((15,402),"arXiv:2212.00001v1 [test] 20 Dec 2022",rotate=90)
            p.insert_text((23,480),"https://doi.org/10.7777/abc-2023", fontsize=8)
            p.insert_text((23,20),"Journ. of Science 34, 1041-1042, 2023",fontsize=8)
            p.insert_text((10,455),"Accuracy is 54.3%")
            self.assertEqual(audit._paired_loss([(p,halves)]),{"54.3%":1})
            self.assertEqual(audit.measurements("A = 16，355M 个参数"),audit.measurements("A = 16, 355M parameters"))

    def test_copy_order_has_its_own_diagnostic_not_missing_numbers(self):
        def src(p):
            p.insert_text((40, 64), "2,120")

        def dst(p, i):
            # Emit a thousands separator at the right coordinate after the digits.
            p.insert_text((40, 64), "2")
            p.insert_text((40 + pdf.get_text_length("2,"), 64), "120")
            p.insert_text((40 + pdf.get_text_length("2"), 64), ",")

        report = self.pair(dst, source=src)
        self.assertIn("numeric_copy", self.codes(report))
        self.assertNotIn("numeric_loss", self.codes(report))
        self.assertNotIn("numeric_copy", self.codes(self.pair(lambda p, i: src(p), source=src)))

    def test_link_diagnostics_do_not_disappear_when_totals_match(self):
        q = self.pair(lambda p, i: paragraph(p))
        audit.apply_log_warnings(
            q,
            [
                {
                    "event": "split_navigation_fallback",
                    "reason": "target_unmapped",
                    "source_index": 0,
                    "side": "en",
                    "link_index": 2,
                    "uri": "https://example.invalid",
                },
                {
                    "event": "split_navigation_unresolved",
                    "reason": "anchor_unmapped",
                    "source_index": 0,
                    "side": "zh",
                    "link_index": 5,
                },
                {"event": "split_dual", "links_unresolved": 1, "links_fallback": 1},
            ],
        )
        self.assertIn("anchor_unresolved", self.codes(q))
        self.assertIn("target_fallback", self.codes(q))
        self.assertEqual(len(q["issues"]), 2)
        self.assertNotIn("example.invalid", json.dumps(q))

    def test_only_two_visible_shared_copies_can_replace_an_original_caption_link(self):
        def test(value, landing, shared=True):
            with pdf.open() as src, pdf.open() as out:
                p=src.new_page()
                p.insert_text((100,84),"See Table 5")
                p.insert_link({"kind":pdf.LINK_GOTO,"page":0,"to":pdf.Point(40,160),
                               "from":p.search_for("5")[0]})
                src.reload_page(p)
                for i,token in enumerate(("5",value)):
                    q=out.new_page()
                    q.insert_text((160,83),token)
                    q.insert_link({"kind":pdf.LINK_GOTO,"page":0,"to":pdf.Point(55,landing if i else 160),
                                   "from":q.search_for(token)[0]})
                    out.reload_page(q)
                boxes=[[("span" if shared else "zh",pdf.Rect(30,30,250,125))]]*2
                return audit._shared_caption_links(src[0],out,[0,1],boxes,[0,0])
        self.assertEqual(test("5",160),[0])
        self.assertEqual(test("6",160),[])
        self.assertEqual(test("5",180),[])
        self.assertEqual(test("5",160,False),[])
        report=dict(issues=[],dual=True,links=dict(shared_captions=[[0,0]]))
        audit.apply_log_warnings(report, [
            dict(event="split_navigation_unresolved",reason="anchor_unmapped",source_index=0,link_index=0,side=side)
            for side in ("en","zh")])
        self.assertEqual([(i["code"],i["severity"]) for i in report["issues"]],
                         [("shared_caption_link","note"),("anchor_unresolved","review")])

    def test_dual_audit_checks_the_language_side_and_identifies_page_top_clicks(self):
        with pdf.open() as before, pdf.open() as after:
            src = before.new_page(width=320, height=412)
            src.insert_text((40, 64), "See details in Table 2.")
            for j in range(2):
                src.insert_link(
                    {
                        "kind": pdf.LINK_GOTO,
                        "page": 0,
                        "from": pdf.Rect(40 + j * 20, 50, 55 + j * 20, 65),
                        "to": pdf.Point(40, 160),
                    }
                )
            before.save(self.src)
            regions = [
                {"k": "en", "r": [20, 120, 150, 372]},
                {"k": "zh", "r": [170, 120, 300, 372]},
                {"k": "span", "r": [20, 50, 300, 100]},
            ]
            for _ in "ab":
                sheet = after.new_page(width=320, height=412)
                sheet.insert_text((40, 64), "See details")
                paragraph(sheet, x=175)
            for x, tx, ty in [(40, 30, 160), (60, 185, 160), (180, 185, 0), (200, 205, 332)]:
                after[0].insert_link(
                    {
                        "kind": pdf.LINK_GOTO,
                        "page": 1,
                        "from": pdf.Rect(x, 50, x + 10, 65),
                        "to": pdf.Point(tx, ty),
                    }
                )
            after.set_metadata({"producer": "test"})
            info = int(after.xref_get_key(-1, "Info")[1].split()[0])
            pages = [dict(src=0, part=part, width=320, height=412, regions=regions) for part in "ab"]
            after.xref_set_key(
                info, "ZTFSplitLayout", pdf.get_pdf_str(json.dumps({"v": 1, "pages": pages}))
            )
            after.save(self.out)
        q = audit.inspect(self.src, self.out, dual=True)
        self.assertEqual(q["links"]["missing"], 0)
        self.assertEqual(q["links"]["routing"], dict(same=1, opposite=1, shared=1, top=1, unknown=0))
        warning = next(x for x in q["issues"] if x["code"] == "link_opposite")
        self.assertEqual((warning["page"], warning["rect"][0]), (1, 60))
        self.assertEqual(q["links"]["page_starts"], [{"source": 1, "target": 2, "side": "zh"}])
        self.assertEqual(q["links"]["start_rects"],
                         [dict(source=1,target=2,side="zh",rect=[180,347,190,362])])

    def test_image_of_same_size_cannot_replace_missing_figure(self):
        def image_on(p, gray):
            img = pdf.Pixmap(pdf.csGRAY, pdf.IRect(0, 0, 100, 100), False)
            img.clear_with(gray)
            p.insert_image((40, 120, 165, 245), pixmap=img)

        report = self.pair(lambda p, i: image_on(p, 100), source=lambda p: image_on(p, 120))
        self.assertIn("image_loss", self.codes(report))

    @staticmethod
    def table(p, *, remove_first=False, cover=False):
        for y in (54, 71, 95):
            p.draw_line((30, y), (242, y), width=0.6)
        for x, heading, value in [
            (40, "Method", "Sample A"),
            (113, "Params", "102"),
            (165, "Time", "710"),
        ]:
            if not (remove_first and x == 40):
                p.insert_text((x, 65), heading, fontsize=8)
            p.insert_text((x, 85), value, fontsize=8)
        if cover:
            p.draw_rect((36, 55, 80, 69), color=None, fill=(1, 1, 1))

    def test_adjacent_tables_of_equal_width_leave_the_caption_out_of_data(self):
        with pdf.open() as doc:
            p=doc.new_page(width=360,height=500)
            for dy in (0, 83):
                for y in (50,64,94):
                    p.draw_line((40,y+dy),(301,y+dy))
                p.insert_text((45,60+dy),"Method",fontsize=8)
                p.insert_text((183,60+dy),"Accuracy",fontsize=8)
                p.insert_text((45,76+dy),"Data 1",fontsize=8)
                p.insert_text((183,76+dy),str(94+dy),fontsize=8)
            p.insert_text((45,111),"Table 1. Results on the test set from 2018.",fontsize=9)
            groups=[row for *_,kind,row in audit._table_bands(p)if kind=="data"]
            self.assertEqual(len(groups),2)
            self.assertEqual([[w[4]for w in group]for group in groups],
                             [["Data","1","94"],["Data","1","177"]])

    def test_table_header_needs_both_visible_ink_and_correct_cells(self):
        for mode in ("intact", "missing", "covered", "duplicated"):

            def draw(p, _, mode=mode):
                self.table(p, remove_first=mode in ("missing", "duplicated"), cover=mode == "covered")
                if mode == "duplicated":
                    p.insert_text((154, 125), "Method", fontsize=8)

            report = self.pair(draw, source=self.table)
            losses = [i for i in report["issues"] if i["code"] == "table_header"]
            self.assertEqual(bool(losses), mode != "intact", mode)
            if losses:
                self.assertEqual(losses[0]["severity"], "block")
                self.assertEqual(losses[0]["page"], 1)
                self.assertLess(losses[0]["rect"][0], 60)

    def test_table_data_must_remain_visible_and_keep_each_value(self):
        for mode in ("ok", "covered", "changed"):

            def draw(page, _, mode=mode):
                self.table(page)
                if mode != "ok":
                    page.draw_rect((110, 73, 141, 93), color=None, fill=(1, 1, 1))
                if mode == "changed":
                    page.add_redact_annot((110, 73, 141, 93), fill=None)
                    page.apply_redactions()
                    page.insert_text((113, 85), "107", fontsize=8)

            report = self.pair(draw, source=self.table)
            self.assertEqual(report["pages"][0]["data_words"], 4)
            self.assertEqual("table_cell" in self.codes(report), mode == "covered")
            self.assertEqual("table_value" in self.codes(report), mode == "changed")

    def test_partially_off_page_clone_cannot_borrow_the_rule_of_a_spanning_table(self):
        with pdf.open() as original, pdf.open() as output:
            before = original.new_page(width=320,height=412)
            for p in (before,output.new_page(width=320,height=412)):
                for y in (40,57,85):
                    p.draw_line((15,y),(305,y),width=.7)
                for x,h,n in ((22,"First","1.25"),(223,"Last","4.30")):
                    p.insert_text((x,52),h,fontsize=9)
                    p.insert_text((x,72),n,fontsize=9)
            page = output[0]
            for y in (40,57,85):
                page.draw_line((161,y),(451,y),width=.7)
                ref = page.get_contents()[-1]
                output.update_stream(ref,b"q 0 0 3 3 re W n "+output.xref_stream(ref)+b" Q")
            original.save(self.src)
            output.save(self.out)
        data=audit.inspect(self.src,self.out,dual=True)
        self.assertEqual(data["pages"][0]["headers"],2)
        self.assertEqual(data["pages"][0]["data_words"],2)
        self.assertFalse(self.codes(data) & {"table_header","table_cell","table_value","header_text"})

    def test_clipped_paths_are_not_a_second_visible_table(self):
        with pdf.open() as original, pdf.open() as output:
            p = original.new_page(width=320, height=412)
            self.table(p)
            visible = output.new_page(width=320, height=412)
            visible.show_pdf_page(visible.rect, original, 0)
            # The PDF operator still exists, but its rendered stroke is clipped.
            visible.wrap_contents()
            visible.clean_contents()
            stream = visible.get_contents()[0]
            output.update_stream(stream, b"q 0 0 3 3 re W n " + output.xref_stream(stream) + b" Q")
            original.save(self.src)
            output.save(self.out)
        q = audit.inspect(self.src, self.out, dual=True)
        self.assertEqual(q["pages"][0]["data_words"], 0)
        self.assertNotIn("table_cell", self.codes(q))
        self.assertIn("table_missing", self.codes(q))

    def test_source_copy_problem_reported_on_affected_physical_page(self):
        issues = []
        audit.inspect_unknown([4, 5], [0, 0, 0, 0, 0, 4], 2, issues)
        self.assertEqual([(x["page"], x["code"]) for x in issues], [(6, "font_copy")])

    def test_pdf_open_failure_and_wrong_mode_unambiguously_block(self):
        self.pair(lambda p, _: paragraph(p))
        self.assertIn("mode", self.codes(audit.inspect(self.src, self.out, dual=True)))
        self.out.write_bytes(b"not a valid file")
        self.assertIn("unreadable", self.codes(audit.inspect(self.src, self.out)))

    def test_duplicate_anchor_does_not_replace_a_lost_destination(self):
        def link(p, x, uri):
            p.insert_link(
                dict(kind=pdf.LINK_URI, from_=None, uri=uri, **{"from": pdf.Rect(x, 57, x + 15, 66)})
            )

        def src(p):
            p.insert_text((40, 64), "Two links refer to different material.")
            link(p, 40, "https://example.invalid/one")
            link(p, 80, "https://example.invalid/two")

        def draw(p, _):
            paragraph(p)
            link(p, 40, "https://example.invalid/one")
            link(p, 80, "https://example.invalid/one")

        report = self.pair(draw, source=src)
        self.assertEqual(report["links"]["matched"], 1)
        self.assertEqual(report["links"]["missing"], 1)
        self.assertNotIn("example.invalid", json.dumps(report))

    def test_same_han_must_not_satisfy_multiple_paragraphs(self):
        self.pair(lambda p, _: paragraph(p))
        row = {
            "page": 1,
            "decision": "translated",
            "han_count": len(TEXT),
            "han_sha256": sha256(TEXT.encode()).hexdigest(),
        }
        report = audit.inspect(self.src, self.out, paragraphs=[row, dict(row)])
        self.assertEqual(report["coverage"]["matched"], 1)
        self.assertIn("missing_text", self.codes(report))

    def test_short_caption_does_not_consume_longer_evidence(self):
        def row(t):
            return dict(decision="translated", page=1, han_count=len(t),
                        han_sha256=sha256(t.encode()).hexdigest())
        fragment = "分布"
        body = "实验中的分布情况均同时记录"
        records = [row(fragment), row(body)]
        issues = []
        result = audit._match_paragraphs([body], [0], records, issues)
        self.assertEqual(result["matched"], 1)
        self.assertEqual([(t["code"],t["severity"]) for t in issues], [("missing_text","review")])
        issues.clear()
        result = audit._match_paragraphs([body+fragment], [0], records, issues)
        self.assertEqual(result, dict(expected=2, matched=2, reversed=1))
        self.assertEqual(issues[0]["code"], "text_order")

    def test_paragraph_hashes_do_not_hide_body_text_that_was_never_sent(self):
        prose = (
            "We compare each method with the previous system. Our results show that "
            "the model can use the same sources to find the relevant pages for each example."
        )

        def body(p):
            p.insert_textbox((28, 90, 276, 290), prose, fontsize=10)

        def delivery(p, _):
            paragraph(p)
            body(p)

        q = self.pair(delivery, source=body)
        self.assertIn("source_prose", self.codes(q))
        self.assertNotIn("previous system", json.dumps(q))
        # A reference or table entry is allowed to retain original terms.
        refs = "[16] Authors. A study of the system with and without data for the same example. In Proceedings of the Conference, 2024."

        def cite(p):
            p.insert_textbox((28, 90, 276, 290), refs, fontsize=10)

        self.assertNotIn("source_prose", self.codes(self.pair(lambda p, _: cite(p), source=cite)))

    def test_prose_inside_checked_table_is_preserved_but_next_paragraph_is_not_exempt(self):
        text = (
            "We compare each method with the previous system. Our results show that "
            "the model can use the same sources to find the relevant pages for each example."
        )

        def draw(p):
            for y in (45, 63, 151):
                p.draw_line((24, y), (300, y), width=0.6)
            p.insert_text((28, 58), "Detector", fontsize=9)
            p.insert_text((240, 58), "Category", fontsize=9)
            p.insert_textbox((30, 68, 220, 140), text, fontsize=9)
            p.insert_textbox((30, 170, 220, 260), text, fontsize=9)

        q = self.pair(lambda p, _: draw(p), source=draw)
        self.assertGreater(q["pages"][0]["data_words"], 22)
        found = [x for x in q["issues"] if x["code"] == "source_prose"]
        self.assertEqual(len(found), 1)
        self.assertGreater(found[0]["rect"][1], 150)

    def test_original_and_output_may_not_be_overwritten_by_cli(self):
        self.pair(lambda p, _: paragraph(p))
        for p in (self.src, self.out):
            before = p.read_bytes()
            with self.assertRaises(SystemExit):
                audit.main([str(self.src), str(self.out), str(p)])
            self.assertEqual(before, p.read_bytes())


if __name__ == "__main__":
    unittest.main()
