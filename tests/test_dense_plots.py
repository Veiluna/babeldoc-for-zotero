"""密集曲线加速必须只替换独立的数据点层。"""
from pathlib import Path
import tempfile
import os
import sys
import unittest
from unittest.mock import patch

import pymupdf as pdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon/content/python"))
import ztf_dense_plots as plots
import ztf_split_variants as variants


def fixture(paths=20001, opacity="1", extra=b""):
    doc = pdf.open()
    page = doc.new_page(width=240, height=200)
    obj = doc.get_new_xref()
    doc.update_object(obj, "<</Type/XObject/Subtype/Form/BBox[0 0 240 200]"
                      f"/Resources<</ExtGState<</a0<</CA {opacity}/ca 1>>>>"
                      "/Font<</F<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>>>>>>>")
    drawing = (b"q 1 0 0 -1 0 200 cm .2 .6 .4 RG/a0 gs 1 J 1 j .7 w[]0 d "
               + extra + b"10 30 m 70 45 l S " * paths
               + b"0 0 0 rg BT/F 1 Tf 11 0 0 -11 20 18 Tm (Detector)Tj ET Q")
    doc.update_stream(obj, drawing)
    content = doc.get_new_xref()
    doc.update_object(content, "<<>>")
    doc.update_stream(content, b"q /Plot Do Q")
    doc.xref_set_key(page.xref, "Resources", f"<</XObject<</Plot {obj} 0 R>>>>")
    page.set_contents(content)
    return doc, obj


class DensePlots(unittest.TestCase):
    @staticmethod
    def scatter_form(file, outside=False, leading=b"", trailing=b"", mixed=False):
        with pdf.open() as d:
            page=d.new_page(width=150,height=170)
            page.insert_text((14,13),"Section 1")
            ref=d.get_new_xref()
            d.update_object(ref,"<</Type/XObject/Subtype/Form/BBox[0 0 144 150]"
                          "/Resources<</ColorSpace<</Ink/DeviceRGB>>/XObject<<>>>>>>")
            base=270 if outside else 22
            dots=b"".join(f"q 1 0 0 1 {15+i%30*2} {base+2*(i//30)} cm ".encode()+
                  b"0 0 m 0 .55 -.45 1 -1 1 c -1.55 1 -2 .55 -2 0 c "
                  b"-2 -.55 -1.55 -1 -1 -1 c -.45 -1 0 -.55 0 0 c h f* Q\n"
                  for i in range(900))
            commands=(leading+f"q 11 {base-4} 75 68 re W n ".encode()+b"/Ink cs .2 .3 .9 scn\n"
                      +dots+(b"BT (legend) Tj ET " if mixed else b"")+b"Q\n"+trailing+
                      b"0.6 w 12 10 m 132 10 l S\n")
            d.update_stream(ref,commands)
            resources=int(d.xref_get_key(page.xref,"Resources")[1].split()[0])
            d.xref_set_key(resources,"XObject",f"<</Chart {ref} 0 R>>")
            obj=d.get_new_xref()
            d.update_object(obj,"<<>>")
            d.update_stream(obj,b"q /Chart Do Q")
            d.xref_set_key(page.xref,"Contents",f"[{page.get_contents()[0]} 0 R {obj} 0 R]")
            d.save(file)

    def test_inline_scatter_removes_only_verified_clipped_or_dense_point_runs(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as root:
            for i,(args,expected) in enumerate([
                    ({},1),({"outside":True},1),({"leading":b"q 0.5 0 0 .5 0 0 cm Q\n"},1),
                    ({"leading":b"q 1 0 0 1 0 -250 cm\n","trailing":b"\nQ\n","outside":True},0),
                    ({"mixed":True},0),({"leading":b"% comment "},0),
                    ({"leading":b"q /Alpha gs\n","trailing":b"\nQ\n"},0)]):
                with self.subTest(case=i):
                    src=Path(root)/f"source-{i}.pdf"
                    out=Path(root)/f"candidate-{i}.pdf"
                    self.scatter_form(src,**args)
                    self.assertEqual(plots._prepare_markers(src,out),expected)
                    if expected:
                        with pdf.open(src)as before,pdf.open(out)as after:
                            self.assertEqual(before[0].get_text("words"),after[0].get_text("words"))
                            self.assertEqual(len(after[0].get_images()),int(not args.get("outside")))
                            self.assertEqual(len(after[0].get_drawings()),1)
                            pixels=[np.frombuffer(p.get_pixmap(matrix=pdf.Matrix(2,2)).samples,
                                                  np.uint8).astype(float) for p in (before[0],after[0])]
                            self.assertLess(np.abs(pixels[0]-pixels[1]).mean(),1.5)

    def test_fully_transparent_chart_calls_are_skipped_only_for_text_free_groups(self):
        import numpy as np
        for opacity, group, text, eligible in [("0",True,False,True),(".15",True,False,False),
                                                ("0",False,False,False),("0",True,True,False)]:
            with self.subTest(opacity=opacity,group=group,text=text),pdf.open()as d:
                p=d.new_page(width=140,height=160)
                state=d.get_new_xref()
                d.update_object(state,f"<</Type/ExtGState/BM/Normal/CA {opacity}/ca {opacity}>>")
                item=d.get_new_xref()
                outside="/Group<</S/Transparency/K false/I false>>"if group else ""
                d.update_object(item,"<</Subtype/Form/BBox[0 0 130 130]"+outside+">>")
                d.update_stream(item,b".2 .1 .5 rg 15 19 45 52 re f\n" + (b"BT (data) Tj ET" if text else b""))
                ref=d.get_new_xref()
                d.update_object(ref, "<</Subtype/Form/BBox[0 0 130 130]/Resources<<"
                                f"/ExtGState<</GS1 {state} 0 R>>/XObject<</Fm2 {item} 0 R>>>>>>")
                command=b"q\n/GS1 gs\n/Fm2 Do\nQ\n"
                raw=b"0 G 1 w 4 10 m 121 10 l S\n"+command*140
                d.update_stream(ref,raw)
                p_ref=d.get_new_xref()
                d.update_object(p_ref,"<<>>")
                d.update_stream(p_ref,b"/PagePlot Do")
                d.xref_set_key(p.xref,"Resources",f"<</XObject<</PagePlot {ref} 0 R>>>>")
                p.set_contents(p_ref)
                original=np.frombuffer(p.get_pixmap().samples,np.uint8).copy() if eligible else None
                count = plots._prune_transparent_marks(d,ref,raw)
                self.assertEqual(count,140 if eligible else 0)
                self.assertEqual(d.xref_stream(ref).count(b"/Fm2 Do"),0 if eligible else 140)
                if eligible:
                    with pdf.open(stream=d.tobytes(garbage=3),filetype="pdf")as saved:
                        self.assertTrue(np.array_equal(np.frombuffer(saved[0].get_pixmap().samples,np.uint8),original))
                        self.assertEqual(len(saved[0].get_xobjects()),1)

    def marker_chart(self, path, unsafe=False, points=900, prefix=b""):
        with pdf.open() as d:
            p=d.new_page(width=155,height=160)
            p.insert_text((8,18),"Plot title 5")
            mark=d.get_new_xref()
            d.update_object(mark,"<</Type/XObject/Subtype/Form/BBox[-2 -2 2 2]>>")
            d.update_stream(mark,b"0 0 1 1 re f\n"+(b"BT /F 1 Tf (text) Tj ET" if unsafe else b""))
            chart=d.get_new_xref()
            d.update_object(chart,"<</Type/XObject/Subtype/Form/BBox[0 0 144 150]"
                            f"/Resources<</ExtGState<</t<</CA .46/ca .46>>>>/XObject<</M0 {mark} 0 R>>>>>>")
            steps=b"1 0 0 1 1 0 cm /M0 Do\n"*29 + b"1 0 0 1 -29 1 cm /M0 Do\n"
            commands=(b"q 0 0 144 130 re W n /t gs 1 0 0 rg 1 0 0 RG 1 w q\n"
                      b"1 0 0 1 20 30 cm /M0 Do\n"+steps*(points//30)+b"Q\nQ\n"
                      b"0 G 1 w 10 25 m 140 25 l S\n")
            d.update_stream(chart,prefix+commands)
            obj=d.get_new_xref()
            d.update_object(obj,"<<>>")
            d.update_stream(obj,b"q /Chart Do Q")
            resource = int(d.xref_get_key(p.xref,"Resources")[1].split()[0])
            d.xref_set_key(resource,"XObject",f"<</Chart {chart} 0 R>>")
            d.xref_set_key(p.xref,"Contents",f"[{p.get_contents()[0]} 0 R {obj} 0 R]")
            d.save(path)

    def test_repeat_markers_are_isolated_before_parsing_and_original_is_never_modified(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/"plot.pdf"
            self.marker_chart(src)
            payload=src.read_bytes()
            argv=["runner","--files",str(src),"--working-dir",tmp]
            with patch.dict(os.environ,ZTF_PRESERVE_DENSE_VECTORS="0"):
                with plots.prepared_input(argv) as count:
                    self.assertEqual(count,1)
                    target=Path(argv[2])
                    self.assertNotEqual(src,target)
                    self.assertEqual(src.name,target.name)
                    with pdf.open(src)as ori,pdf.open(target) as opt:
                        self.assertEqual(ori[0].get_text("words"),opt[0].get_text("words"))
                        self.assertEqual(len(opt[0].get_images()),1)
                        self.assertTrue(any(g["type"]=="s"and g["rect"].width==130 for g in opt[0].get_drawings()))
                        pixels=[np.frombuffer(p.get_pixmap(matrix=pdf.Matrix(2,2)).samples,np.uint8).astype(float)
                                for p in (ori[0],opt[0])]
                        self.assertLess(np.abs(pixels[0]-pixels[1]).mean(),.15)
                    self.assertEqual(src.read_bytes(),payload)
            self.assertEqual(argv[2],str(src))
            self.assertFalse(target.exists())

    def test_closed_translucent_hulls_remain_vectors_around_point_clouds(self):
        import numpy as np
        hull=(b"q 0 0 144 130 re W n /t gs 0.4 0.8 0.3 rg 0 0.4 0.2 RG 1 w\n"
              b"11 23 m 66 23 l 72 67 l 12 73 l h B\nQ ")
        with tempfile.TemporaryDirectory() as root:
            for i, (prefix, expected) in enumerate([
                    (hull*2, 1),(hull.replace(b"h B",b"h B BT (text) Tj ET"),0),
                    (hull[:-2],0),(hull+b"/t gs\n",0),(hull+b"1 0 0 1 5 10 cm ",0)]):
                with self.subTest(i=i):
                    src=Path(root)/f"source-{i}.pdf"
                    out=Path(root)/f"result-{i}.pdf"
                    self.marker_chart(src,prefix=prefix)
                    self.assertEqual(plots._prepare_markers(src,out),expected)
                    if not expected:
                        self.assertFalse(out.exists())
                        continue
                    with pdf.open(src)as orig,pdf.open(out)as opt:
                        self.assertEqual(orig[0].get_text("words"),opt[0].get_text("words"))
                        self.assertEqual(len(opt[0].get_images()),1)
                        self.assertTrue(any(opt.xref_stream(x[0]).startswith(prefix) for x in opt[0].get_xobjects()))
                        # In MuPDF the first SMask may switch the whole page to
                        # an intermediate blend buffer. Composite both premultiplied
                        # layers on the same white ourselves, and also check the
                        # worst displayed error with the viewer's default blend.
                        def sample(p,alpha):
                            pix=p.get_pixmap(matrix=pdf.Matrix(3,3),alpha=alpha)
                            a=np.frombuffer(pix.samples,np.uint8).reshape(-1,pix.n).astype(float)
                            return a[:,:3]+255-a[:,3:4] if alpha else a
                        self.assertLess(np.abs(sample(orig[0],True)-sample(opt[0],True)).mean(),.2)
                        self.assertLess(np.abs(sample(orig[0],False)-sample(opt[0],False)).max(),16)

    def test_text_mixed_forms_small_point_clouds_and_vector_preference_are_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            for keep,unsafe,count in [("1",False,900),("0",True,900),("0",False,30)]:
                src=Path(tmp)/f"sample-{keep}-{unsafe}-{count}.pdf"
                self.marker_chart(src,unsafe=unsafe,points=count)
                argv=["runner","--files",str(src),"--working-dir",tmp]
                with patch.dict(os.environ,ZTF_PRESERVE_DENSE_VECTORS=keep):
                    with plots.prepared_input(argv) as n:
                        self.assertEqual(n,0)
                        self.assertEqual(argv[2],str(src))

    def test_same_style_strokes_are_grouped_without_flattening_or_repainting(self):
        d, x = fixture(paths=1)
        black = b"q 1 J 1 j .708661 w[]0 d 13 15 m 20 24 l S Q"
        blue = b"q 0 0 1 RG 1 J 1 j .708661 w[]0 d 20 20 14 9 re S Q"
        fence = b"q 1 0 0 rg 60 60 10 10 re f Q"
        with d:
            raw = b" ".join([black]*1600+[fence]+[blue]*1600)
            d.update_stream(x, raw)
            pixels = d[0].get_pixmap(matrix=pdf.Matrix(2,2)).samples
            self.assertEqual(plots.optimize_page(d[0]), 1)
            updated = d.xref_stream(x)
            self.assertEqual(updated.count(b" S"), 3200)
            self.assertEqual(updated.count(b"q "), 3)
            self.assertIn(fence, updated)
            self.assertFalse(d[0].get_images())
            self.assertEqual(d[0].get_pixmap(matrix=pdf.Matrix(2,2)).samples, pixels)

    def test_never_fold_strings_inline_images_or_distinct_states(self):
        command = b"q 0 J 0 j 1 w[]0 d 0 0 m 10 10 l S Q "
        strokes = command * 3001
        for raw in (b"BT/F 1 Tf (label " + strokes + b")Tj ET",
                    b"BI /H 9 /W 9 ID " + strokes + b" EI",
                    (command + command.replace(b"1 w", b"2 w")) * 1600,
                    (command + b"0 g ") * 3001):
            self.assertEqual(plots._fold_strokes(raw), raw)

    def test_unreadable_resources_do_not_cancel_original_vector_export(self):
        d, _ = fixture(paths=10)
        with d:
            with patch.object(pdf.Page, "get_xobjects", side_effect=RuntimeError("unavailable")):
                self.assertEqual(plots.optimize_page(d[0]), 0)
            with patch.object(pdf.Page, "read_contents", side_effect=RuntimeError("unavailable")):
                self.assertFalse(variants._drop_unused_forms(d[0]))

    def test_text_remains_live_and_ink_is_present(self):
        d, x = fixture()
        with d:
            words = d[0].get_text("words")
            self.assertEqual(words[0][4], "Detector")
            self.assertEqual(plots.optimize_page(d[0]), 1)
            self.assertEqual(plots.optimize_page(d[0]), 0)
            with pdf.open(stream=d.tobytes(garbage=4, deflate=True), filetype="pdf") as result:
                self.assertEqual(result[0].get_text("words"), words)
                self.assertEqual(len(result[0].get_image_info()), 1)
                image = result[0].get_pixmap(matrix=pdf.Matrix(3, 3))
                self.assertLess(min(image.pixel(120, 112)), 160)

    def test_ordinary_translucent_and_mixed_layers_are_never_converted(self):
        for kwargs in ({"paths": 30}, {"opacity": ".3"},
                       {"extra": b"0 0 1 1 re W n "}, {"extra": b"BT (ABC) Tj ET "}):
            d, x = fixture(**kwargs)
            with self.subTest(kwargs=kwargs), d:
                before = d.xref_stream(x)
                self.assertEqual(plots.optimize_page(d[0]), 0)
                self.assertEqual(before, d.xref_stream(x))

    def test_user_can_keep_all_vectors_and_render_failure_is_safe(self):
        d, x = fixture()
        with d:
            before = d.xref_stream(x)
            with patch.dict(os.environ, {"ZTF_PRESERVE_DENSE_VECTORS": "1"}):
                self.assertEqual(plots.optimize_page(d[0]), 0)
            with patch.object(plots, "_raster", side_effect=RuntimeError("test")) as rendering:
                self.assertEqual(plots.optimize_page(d[0]), 0)
                rendering.assert_called_once()
            self.assertEqual(d.xref_stream(x), before)

    def test_unused_resource_cleanup_skips_called_forms(self):
        d, x = fixture(paths=10)
        with d:
            self.assertFalse(variants._drop_unused_forms(d[0]))
            d.update_stream(d[0].get_contents()[0], b"q Q")
            self.assertTrue(variants._drop_unused_forms(d[0]))
            self.assertEqual(d.xref_get_key(d[0].xref, "Resources/XObject")[0], "null")


if __name__ == "__main__":
    unittest.main()
