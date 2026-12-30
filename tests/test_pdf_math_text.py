"""Copy/search for the large delimiters of common TeX Type 1 formulas."""

import sys
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace as Obj
import unittest

import pymupdf as fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon/content/python"))
import ztf_pdf_text as repair


FONT = b"""%!PS-AdobeFont-1.0: ExampleMath 1.0
/Encoding 256 array
0 1 255 {1 index exch /.notdef put} for
dup 18 /parenleftbigg put
dup 19 /parenrightbigg put
dup 20 /summationdisplay.1 put
readonly def
currentfile eexec
dup 21 /braceleftbig put
"""
CMAP = b"""begincmap
1 begincodespacerange
<00> <FF>
endcodespacerange
1 beginbfchar
<14> <2211FE01>
endbfchar
endcmap
"""


class WriterWorkers(unittest.TestCase):
    def test_pdf_only_jobs_keep_the_existing_process_controller_and_error_signal(self):
        from multiprocessing import get_context
        from hashlib import sha256

        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "源稿.pdf"
            subset = Path(tmp) / "中间文件.pdf"
            final = Path(tmp) / "交付.pdf"
            with fitz.open() as doc:
                page = doc.new_page()
                page.insert_text((35,65), "Hello Paper 42")
                page.insert_text((35,89), "研究方法", fontname="china-s")
                page.insert_link({"kind":fitz.LINK_URI, "uri":"https://example.org/item",
                                  "from":page.search_for("Paper")[0]})
                doc.save(source)
            digest = sha256(source.read_bytes()).digest()
            for job, args, expect in (
                    (repair.subset_pdf_worker, (str(source),str(subset)), 0),
                    (repair.save_pdf_worker, (str(subset),str(final),1,True,True,True,False), 0),
                    (repair.subset_pdf_worker, (str(source)+".missing",str(subset)), 1)):
                proc = get_context("spawn").Process(target=job, args=args)
                proc.start()
                proc.join(30)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(5)
                    self.fail("PDF worker timeout")
                self.assertEqual(proc.exitcode, expect)
            self.assertEqual(sha256(source.read_bytes()).digest(), digest)
            with fitz.open(source) as before, fitz.open(final) as after:
                self.assertEqual(after[0].get_text(),before[0].get_text())
                self.assertEqual(after[0].get_pixmap().digest,before[0].get_pixmap().digest)
                self.assertEqual(after[0].get_links()[0]["uri"], "https://example.org/item")


class SubsetTables(unittest.TestCase):
    def test_only_unused_mapping_ranges_are_removed(self):
        cmap=(b"begincmap\n3 beginbfrange\n<0321> <0331> <6d4b>\n"
              b"<0500> <0503> <5b57>\n<0610> <0612> [<0061> <0062> <0063>]\nendbfrange\n"
              b"2 beginbfchar\n<0710><6587>\n<0711><d834dd1e>\nendbfchar\nendcmap")
        result=repair._subset_unicode(cmap,[0x0325,0x0611,0x0711])
        self.assertIn(b"2 beginbfrange",result)
        self.assertIn(b"<0321> <0331> <6d4b>",result)
        self.assertIn(b"<0610> <0612> [<0061> <0062> <0063>]",result)
        self.assertNotIn(b"<0500>",result)
        self.assertIn(b"1 beginbfchar\n<0711><d834dd1e>",result)
        self.assertNotIn(b"<0710>",result)
        malformed=cmap.replace(b"3 beginbfrange",b"5 beginbfrange")
        self.assertEqual(repair._subset_unicode(malformed,[]),malformed)
        self.assertEqual(repair._subset_unicode(CMAP,[42]),CMAP)

    def test_width_arrays_keep_original_boundaries_and_decimal_widths(self):
        data="[0[600 0]12 30 655.5 50[200 403 530]71[0 1 2]100 48195 1000]"
        self.assertEqual(repair._subset_widths(data,[1,23,51,107]),
                         "[0[600 0] 12 30 655.5 50[200 403 530] 100 48195 1000]")
        for bad in ("[3 0 R]","[2[1 3]4 1 20]","[[2 3]]","[1[70 nope]]","[]"):
            self.assertEqual(repair._subset_widths(bad,[1]),bad)
        self.assertIsNone(repair._retained_gids(b"invalid"))

    def test_real_font_subset_keeps_copy_search_pixels_and_unused_source_maps(self):
        path=Path.home()/".cache/babeldoc/fonts/LXGWWenKaiGB-Regular.1.520.ttf"
        if not path.is_file():
            self.skipTest("BabelDOC CJK font missing")
        with fitz.open()as doc:
            p=doc.new_page(width=300,height=220)
            p.insert_text((15,40),"断行与字符 7.80 中文。",fontsize=12,fontname=path.name,fontfile=str(path))
            p.insert_text((15,65),"字符",fontname=path.name,fontfile=str(path),render_mode=3)
            p.insert_text((15,95),"source English",fontname="helv")
            doc.subset_fonts()
            base=doc.tobytes(garbage=3,deflate=True,use_objstms=1)
        with fitz.open(stream=base,filetype="pdf")as before:
            root=next(f[0]for f in before[0].get_fonts()if f[4]==path.name)
            self.assertEqual(repair.compact_font_tables(before,set()),0)
            self.assertEqual(repair.compact_font_tables(before,{root}),1)
            data=before.tobytes(garbage=3,deflate=True,use_objstms=1)
            self.assertLess(len(data),len(base)-40000)
        with fitz.open(stream=base,filetype="pdf")as a,fitz.open(stream=data,filetype="pdf")as b:
            self.assertFalse(b.is_repaired)
            self.assertEqual(a[0].get_text("words"),b[0].get_text("words"))
            self.assertEqual(a[0].search_for("字符"),b[0].search_for("字符"))
            self.assertTrue(b[0].search_for("7.80"))
            for scale in (1,2.5):
                self.assertEqual(a[0].get_pixmap(matrix=fitz.Matrix(scale,scale)).digest,
                                 b[0].get_pixmap(matrix=fitz.Matrix(scale,scale)).digest)


class VariantGlyphs(unittest.TestCase):
    def test_declared_opaque_graphics_state_can_be_reused_but_transparency_cannot(self):
        for gs in ("<</Type/ExtGState/SA false/SM .02>>", "<</Type/ExtGState/OPM 1>>",
                   "<</Type/ExtGState/ca .5>>", "<</Type/ExtGState/SMask/None>>"):
            with fitz.open() as doc:
                p=doc.new_page(width=210,height=130)
                p.insert_font(fontname="helv")
                resource=int(doc.xref_get_key(p.xref,"Resources")[1].split()[0])
                ref=doc.get_new_xref()
                doc.update_object(ref,gs)
                doc.xref_set_key(resource,"ExtGState",f"<</Light {ref} 0 R>>")
                doc.xref_set_key(resource,"ColorSpace","<</Cs6/DeviceRGB>>")
                stream=b"".join(
                    f"q /Light gs 1 i /Cs6 cs .13725 .12157 .12549 scn \nBT /helv 12.000000 Tf "
                    f"1 0 0 1 {20+i*9:.6f} 81.000000 Tm <{c:02X}> Tj ET Q \n".encode()
                    for i,c in enumerate(b"Test"))
                packed=repair.compact_variant_glyphs(stream,p)
                self.assertEqual(packed.count(b"BT"),1 if "/SA " in gs or "/OPM " in gs else 4)
                self.assertEqual(repair.compact_variant_glyphs(stream),stream)
                self.assertEqual(repair.compact_variant_glyphs(stream.replace(b"1 i",b"1 w"),p),
                                 stream.replace(b"1 i",b"1 w"))
                ix=doc.get_new_xref()
                doc.update_object(ix,"<<>>")
                def appearance(data):
                    doc.update_stream(ix,data)
                    p.set_contents(ix)
                    return p.get_text("words"),[p.get_pixmap(matrix=fitz.Matrix(z,z)).digest for z in (1,2)]
                self.assertEqual(appearance(stream),appearance(packed))

    def test_generated_page_only_shares_graphics_state_before_clean_save(self):
        def packets(chars):
            return b"".join(f"q BT /helv 10.000000 Tf 1 0 0 1 {16+i*8:.6f} 75.000000 Tm "
                             f"<{c:02X}> Tj ET Q \n".encode() for i,c in enumerate(chars))

        class Creator:
            def update_page_content_stream(self, check_font_exists, page, pdf, translation_config,
                                           skip_char=False):
                if not skip_char:
                    ref = pdf.get_new_xref()
                    pdf.update_object(ref,"<<>>")
                    pdf.update_stream(ref, packets(b"Another example"))
                    pdf[page.page_number].set_contents(ref)
                return 14

        with fitz.open() as pdf:
            page = pdf.new_page(width=200,height=160)
            page.insert_font(fontname="helv")
            ref = pdf.get_new_xref()
            pdf.update_object(ref,"<<>>")
            before = packets(b"Untouched")
            pdf.update_stream(ref,before)
            page.set_contents(ref)
            writer = Creator()
            target = Obj(page_number=0)
            repair.install_text_compaction(Creator)
            first = Creator.update_page_content_stream
            repair.install_text_compaction(Creator)
            self.assertIs(first, Creator.update_page_content_stream)
            self.assertEqual(writer.update_page_content_stream(False,target,pdf,None,True),14)
            self.assertEqual(pdf.xref_stream(ref),before)
            self.assertEqual(writer.update_page_content_stream(False,target,pdf,None),14)
            self.assertEqual(pdf.xref_stream(ref),before)
            self.assertEqual(page.read_contents().count(b"BT"),1)
            with fitz.open(stream=pdf.tobytes(clean=True),filetype="pdf") as after:
                self.assertEqual(after[0].get_text().replace(" ", "").strip(),"Anotherexample")

    def test_reuse_only_identical_state_without_moving_or_merging_glyphs(self):
        prefix = b"q 0 g 0 G \nBT /FontA 10.000000 Tf "
        first = b"1 0 0 1 60.250000 440.000000 Tm <00A1> Tj "
        next_ = b"1 0 0 1 70.250000 440.000000 Tm <056C> Tj "
        end = b"ET Q \n"
        packet = prefix + first + end
        pair = packet + prefix + next_ + end
        merged = prefix + first + next_ + end
        self.assertEqual(repair.compact_variant_glyphs(pair), merged)
        self.assertEqual(repair.compact_variant_glyphs(merged), merged)
        for change in [
            b"q 1 g 1 G \nBT /FontA 10.000000 Tf ",
            prefix.replace(b"10.", b"12."),
            prefix.replace(b"FontA", b"FontB"),
            b"q 0.5 w \nBT /FontA 10.000000 Tf ",
        ]:
            data = packet + change + next_ + end
            self.assertEqual(repair.compact_variant_glyphs(data), data)
        draw = b"q 2 4 12 16 re f Q\n"
        self.assertEqual(repair.compact_variant_glyphs(pair + draw + pair), merged + draw + merged)
        for head, tail in [
            (b"BI /W 1 /H 1 ID\n", b"EI\n"),
            (b"(\n", b")\n"),
            (b"4 Tr\n", b""),
            (b"% unknown\n", b""),
        ]:
            self.assertEqual(repair.compact_variant_glyphs(head + pair + tail), head + pair + tail)

    def test_text_selection_coordinates_and_raster_are_preserved(self):
        with fitz.open() as pdf:
            page = pdf.new_page(width=184, height=144)
            page.insert_font(fontname="helv")
            stream = b"".join(
                f"q BT /helv 12.000000 Tf 1 0 0 1 {14 + 9 * i:.6f} {y:.6f} Tm <{v:02X}> Tj ET Q \n".encode()
                for y in (60, 46)
                for i, v in enumerate(b"Read 123")
            )
            shorter = repair.compact_variant_glyphs(stream)
            self.assertLess(shorter.count(b"BT"), stream.count(b"BT"))
            xref = pdf.get_new_xref()
            pdf.update_object(xref, "<<>>")

            def snapshot(content):
                pdf.update_stream(xref, content)
                page.set_contents(xref)
                return page.get_text("words"), [
                    page.get_pixmap(matrix=fitz.Matrix(s, s)).digest for s in (1, 2)
                ]

            full = snapshot(stream)
            self.assertTrue(full[0])
            self.assertEqual(snapshot(shorter), full)


class Delimiters(unittest.TestCase):
    def test_only_unambiguous_marks_in_clear_encoding(self):
        result = repair.complete_delimiters(CMAP, FONT)
        self.assertIn(b"<12> <0028>", result)
        self.assertIn(b"<13> <0029>", result)
        self.assertIn(b"<14> <2211FE01>", result)
        self.assertNotIn(b"<15>", result)
        self.assertEqual(result.count(b"endcmap"), 1)
        self.assertEqual(repair.complete_delimiters(result, FONT), result)

    def test_existing_mapping_and_unknown_cmaps_untouched(self):
        for initial in (
            b"1 beginbfchar\n<12> <0040>\nendbfchar",
            b"1 beginbfrange\n<10> <14> <0020>\nendbfrange",
            b"1 beginbfrange\n<12> <13> [<005B> <005D>]\nendbfrange",
        ):
            before = CMAP.replace(b"endcmap", initial + b"\nendcmap")
            after = repair.complete_delimiters(before, FONT)
            self.assertNotIn(b"<12> <0028>", after)
            self.assertIn(initial, after)
        for before in (
            b"",
            CMAP.replace(b"<00>", b"<0000>"),
            b"/A usecmap\n" + CMAP,
            CMAP.replace(b"<FF>", b"<10>"),
        ):
            self.assertEqual(repair.complete_delimiters(before, FONT), before)

    def test_pairs_derived_from_encoding_not_from_pdf_or_sample_id(self):
        for name, code in [(b"bracket", b"005B"), (b"brace", b"007B")]:
            other = FONT.replace(b"paren", name).replace(b"bigg", b"Big").replace(b"18 ", b"42 ")
            self.assertIn(b"<2A> <" + code + b">", repair.complete_delimiters(CMAP, other))
        for other in (
            b"",
            FONT.replace(b"parenleft", b"arrowleft").replace(b"parenright", b"arrowright"),
            FONT.replace(b"dup 18", b"% dup 18").replace(b"dup 19", b"% dup 19"),
        ):
            self.assertEqual(repair.complete_delimiters(CMAP, other), CMAP)

    def test_shared_cmap_stays_unchanged_for_other_fonts(self):
        with fitz.open() as doc:
            p = doc.new_page()
            p.insert_text((20, 40), "Abc")
            first = p.get_fonts()[0][0]

            def stream(data):
                index = doc.get_new_xref()
                doc.update_object(index, "<<>>")
                doc.update_stream(index, data)
                return index

            program, cmap = stream(FONT), stream(CMAP)
            doc.xref_set_key(first, "FontDescriptor", f"<</FontFile {program} 0 R>>")
            doc.xref_set_key(first, "ToUnicode", f"{cmap} 0 R")
            self.assertEqual(repair.complete_font(doc, first), 0, "PDF overrides the font encoding")
            doc.xref_set_key(first, "Encoding", "null")
            new = repair.complete_font(doc, first)
            self.assertEqual(new, 2)
            self.assertEqual(doc.xref_stream(cmap), CMAP)
            self.assertEqual(doc.xref_stream(program), FONT)
            self.assertEqual(repair.complete_font(doc, first), 0)
            self.assertEqual(doc.xref_get_key(first, "ToUnicode")[0], "xref")


class NumericReadingOrder(unittest.TestCase):
    @staticmethod
    def build(text, points):
        return [
            Obj(
                pdf_character=Obj(
                    char_unicode=ch,
                    xobj_id=1,
                    box=Obj(x=x, y=y, x2=x + (2 if ch == "," else 4), y2=y + 8),
                    pdf_style=Obj(font_size=8),
                )
            )
            for ch, (x, y) in zip(text, points, strict=True)
        ]

    @staticmethod
    def text(items):
        return "".join(p.pdf_character.char_unicode for p in items)

    def test_grouped_font_draw_order_in_a_fraction(self):
        # Two numbers in the same inline formula. Some fonts draw the commas
        # together after the digits of the numerator and part of the denominator.
        points = [
            (2, 9),
            (8, 9),
            (12, 9),
            (16, 9),
            (0, 1),
            (4, 1),
            (6, 9),
            (8, 1),
            (10, 1),
            (14, 1),
            (18, 1),
        ]
        parts = self.build("212018,,000", points)
        before = [(id(p), vars(p.pdf_character.box).copy()) for p in parts]
        # The second comma already has its final position.
        self.assertEqual(repair.order_separators(parts), 1)
        self.assertEqual(self.text(parts), "2,12018,000")
        self.assertCountEqual(before, [(id(p), vars(p.pdf_character.box)) for p in parts])
        self.assertEqual(repair.order_separators(parts), 0)

    def test_no_reorder_across_prose_exponents_or_unrelated_numbers(self):
        for text, points in (
            ("2120,", [(0, 0), (36, 0), (40, 0), (44, 0), (4, 0)]),
            ("2120,", [(0, 0), (6, 0), (10, 0), (14, 0), (4, 4)]),
            ("2和120,", [(0, 0), (22, 0), (6, 0), (10, 0), (14, 0), (4, 0)]),
            ("2,120", [(0, 0), (4, 0), (6, 0), (10, 0), (14, 0)]),
            ("21,", [(0, 0), (6, 0), (4, 0)]),
            ("21,20", [(0, 0), (6, 0), (4, 0), (10, 0), (14, 0)]),
        ):
            parts = self.build(text, points)
            if text == "21,20":
                parts[2].pdf_character.xobj_id = 9
            self.assertEqual(repair.order_separators(parts), 0)
            self.assertEqual(self.text(parts), text)


if __name__ == "__main__":
    unittest.main()
