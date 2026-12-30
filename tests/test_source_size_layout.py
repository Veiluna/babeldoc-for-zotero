"""通过真实 BabelDOC 排版类及 runner 补丁验证原字号与安全待排。

合成 IL 与固定字体映射隔离模型及网络；不代表整篇 PDF 或 Zotero 实机验收。
失败测试及完整 CLI 诊断实验分别留在 T03 独立证据目录。
"""
from __future__ import annotations

import atexit
import importlib
import importlib.util
import io
import itertools
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pymupdf

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "addon/content/python/ztf_babeldoc_runner.py"
SOURCE_SIZE = 7.9701


class LayoutRuntimeTest(unittest.TestCase):
    def test_local_directml_only_handles_the_actual_layout_model_and_stays_sequential(self):
        import ztf_babeldoc_runner as runner
        import numpy as np
        from unittest.mock import Mock
        out=np.array([[[0,0,10,20,.7,2]]])
        image=np.zeros((1,3,8,8),dtype=np.float32)
        session=Mock()
        session.get_providers.return_value=["DmlExecutionProvider","CPUExecutionProvider"]
        session.run.return_value=[out]
        opts=Mock()
        runtime=SimpleNamespace(SessionOptions=Mock(return_value=opts),InferenceSession=Mock(return_value=session),
                       ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL=7),
                       get_available_providers=lambda:["DmlExecutionProvider","CPUExecutionProvider"])
        model=Mock()
        onnx=SimpleNamespace(load_model_from_string=Mock(return_value=model))
        detector=SimpleNamespace(_FIXED_IMGSZ=8,_make_static_model=Mock(return_value=model))
        model.SerializeToString.return_value=b"static"
        module=SimpleNamespace(onnxruntime=runtime,onnx=onnx,OnnxModel=detector)
        with runner._layout_runtime(module,16,directml=True)as info:
            tuned=module.onnxruntime.InferenceSession(b"source",providers=["CPUExecutionProvider"])
            self.assertIs(tuned.run(None,{"images":image})[0],out)
            detector._make_static_model.assert_called_once_with(model,8)
            self.assertIs(opts.enable_mem_pattern,False)
            self.assertEqual(opts.execution_mode,7)
            self.assertEqual(runtime.InferenceSession.call_args.args,(b"static",))
            self.assertEqual(runtime.InferenceSession.call_args.kwargs["providers"],session.get_providers())
            self.assertEqual(info["accelerated_pages"],1)
            self.assertFalse(info.get("fallback"))
            module.onnxruntime.InferenceSession(b"custom",providers=["CPUExecutionProvider"],sess_options=None)
            runtime.InferenceSession.assert_called_with(b"custom",providers=["CPUExecutionProvider"],sess_options=None)
        self.assertIs(module.onnxruntime,runtime)

    def test_device_failure_keeps_original_model_and_retries_only_local_inference(self):
        import ztf_babeldoc_runner as runner
        import numpy as np
        from unittest.mock import Mock
        for why in ("unavailable","constructor","run","shape","nonfinite"):
            with self.subTest(why=why):
                gpu,cpu=Mock(),Mock()
                gpu.run.return_value=[np.ones((1,1,6))*np.nan]
                gpu.get_providers.return_value=["DmlExecutionProvider"]
                if why=="run":
                    gpu.run.side_effect=RuntimeError("device private error")
                cpu.run.return_value=["ok"]
                def init(model,**kw):
                    if "DmlExecutionProvider" in kw["providers"]:
                        if why=="constructor":
                            raise RuntimeError("device private error")
                        return gpu
                    self.assertEqual(model,b"raw")
                    return cpu
                runtime=SimpleNamespace(SessionOptions=Mock(), InferenceSession=Mock(side_effect=init),
                                      ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL=7),
                                      get_available_providers=lambda:[] if why=="unavailable" else ["DmlExecutionProvider"])
                module=SimpleNamespace(onnxruntime=runtime,onnx=Mock(),
                    OnnxModel=SimpleNamespace(_FIXED_IMGSZ=8,_make_static_model=Mock()))
                data={"images":np.ones((2 if why=="shape" else 1,3,8,8))}
                with runner._layout_runtime(module,16,directml=True)as info:
                    obj=module.onnxruntime.InferenceSession(b"raw",providers=["CPUExecutionProvider"])
                    for _ in range(2):
                        self.assertEqual(obj.run(None,data),["ok"])
                    self.assertLessEqual(gpu.run.call_count,1)
                    self.assertEqual(cpu.run.call_count,2)
                    self.assertTrue(info["fallback"])
                    self.assertNotIn("private",str(info))

    def test_custom_options_only_reach_the_local_cpu_detector(self):
        import ztf_babeldoc_runner as runner
        from unittest.mock import Mock
        opts = Mock()
        runtime = SimpleNamespace(SessionOptions=Mock(return_value=opts), InferenceSession=Mock(),
                                  get_available_providers=lambda:["CPUExecutionProvider"])
        module = SimpleNamespace(onnxruntime=runtime)
        with runner._layout_runtime(module, 16) as tuning:
            wrapped = module.onnxruntime
            self.assertEqual(wrapped.get_available_providers(), ["CPUExecutionProvider"])
            wrapped.InferenceSession("model", providers=["CPUExecutionProvider"])
            runtime.InferenceSession.assert_called_once_with("model",providers=["CPUExecutionProvider"],sess_options=opts)
            self.assertEqual(opts.intra_op_num_threads,14)
            opts.add_session_config_entry.assert_called_once_with("session.intra_op.allow_spinning","0")
            self.assertEqual(tuning["threads"],14)
            for opts0 in ({"providers":["CoreMLExecutionProvider","CPUExecutionProvider"]},
                          {"providers":["CPUExecutionProvider"],"sess_options":"user"}):
                wrapped.InferenceSession("other",**opts0)
                runtime.InferenceSession.assert_called_with("other",**opts0)
        self.assertIs(module.onnxruntime,runtime)
        self.assertEqual(runtime.SessionOptions.call_count,1)

    def test_bad_session_options_never_disable_the_installed_detector(self):
        import ztf_babeldoc_runner as runner
        from unittest.mock import Mock
        runtime = SimpleNamespace(SessionOptions=Mock(side_effect=ValueError("unsupported")),
                                  InferenceSession=Mock(return_value="actual"))
        module = SimpleNamespace(onnxruntime=runtime)
        with self.assertRaisesRegex(RuntimeError,"done"):
            with runner._layout_runtime(module,16):
                actual=module.onnxruntime.InferenceSession("model",providers=["CPUExecutionProvider"])
                self.assertEqual(actual,"actual")
                raise RuntimeError("done")
        self.assertIs(module.onnxruntime,runtime)
        runtime.InferenceSession.assert_called_once_with("model",providers=["CPUExecutionProvider"])


class SourceSizeTypesettingEntryTest(unittest.TestCase):
    """真实排版类及 runner 补丁；字体映射固定为本机内置中文字体。"""

    @classmethod
    def setUpClass(cls) -> None:
        import babeldoc.const as constants

        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cache_temporary = tempfile.TemporaryDirectory()
        cls.temporary = Path(cache_temporary.name)
        original_cache = constants.CACHE_FOLDER
        constants.CACHE_FOLDER = cls.temporary / "cache"
        try:
            cache = importlib.import_module("babeldoc.translator.cache")
        finally:
            constants.CACHE_FOLDER = original_cache
        # 新导入的缓存连接在模块级持有路径，临时目录须在关闭连接之后删除。
        # 已导入的缓存由其他模块持有；保留临时库到解释器退出，避免后续用例悬空。
        atexit.register(cache_temporary.cleanup)
        atexit.register(cache.db.close)
        from babeldoc.format.pdf.document_il import il_version_1 as il
        from babeldoc.format.pdf.document_il.midend.typesetting import Typesetting

        cls.il = il
        cls.typesetting_class = Typesetting
        spec = importlib.util.spec_from_file_location("source_size_runner", RUNNER)
        cls.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.runner)
        cls.state = {}
        cls.policy = cls.runner.TranslationPolicy()
        # 还原本票安装的进程级补丁，避免影响同进程后续测试。
        owners = [importlib.import_module(name) for name in (
            "openai", "babeldoc.format.pdf.document_il.midend.il_translator_llm_only",
            "babeldoc.translator.translator",
        )]
        owners.append(owners[1].ILTranslatorLLMOnly)
        for name in ("ILTranslator", "LayoutParser", "StylesAndFormulas", "Typesetting",
                     "OpenAITranslator"):
            modules = ("il_translator", "layout_parser", "styles_and_formulas", "typesetting")
            if name == "OpenAITranslator":
                owner = owners[2].OpenAITranslator
            else:
                owner = getattr(importlib.import_module(
                    "babeldoc.format.pdf.document_il.midend." + dict(zip(
                        ("ILTranslator", "LayoutParser", "StylesAndFormulas", "Typesetting"), modules,
                    ))[name]), name)
            owners.append(owner)
        def restore(owner, before):
            for name in set(vars(owner)) - set(before):
                delattr(owner, name)
            for name, value in before.items():
                if vars(owner).get(name) is not value:
                    setattr(owner, name, value)
        for owner in owners:
            cls.resources.callback(restore, owner, dict(vars(owner)))
        for name in ("_install_pdf_unicode_patch", "_install_figure_background_hook"):
            cls.resources.enter_context(patch.object(cls.runner, name, lambda *args: None))
        cls.runner._install_min_request_patches(
            cls.policy, cls.runner.RequestBudget(None),
            cls.state, 50000, True, False, "",
        )

    def setUp(self) -> None:
        self.state.clear()
        self.policy._attempted_paragraph_ids.clear()
        self.policy._failed_paragraph_ids.clear()
        self.policy.failure_reasons.clear()
        self.policy.paragraph_locations.clear()
        self.policy.paragraph_attempts = self.policy.failed_paragraphs = 0
        self.policy.translation_counts = None
        self.font = pymupdf.Font("china-s")
        self.font.font_id = "base"
        self.engine = self.typesetting_class.__new__(self.typesetting_class)
        self.engine.is_cjk = True
        self.engine.font_mapper = SimpleNamespace(
            base_font=self.font, fontid2font={"base": self.font},
            map=lambda font, char: self.font,
        )
        self.engine.translation_config = SimpleNamespace(
            progress_monitor=SimpleNamespace(stage_start=lambda *args: nullcontext(
                SimpleNamespace(advance=lambda *args: None))),
            raise_if_cancelled=lambda: None, watermark_output_mode=None,
        )

    def paragraph(self, text: str, width: float, height: float, y: float):
        il = self.il
        style = il.PdfStyle(font_id="base", font_size=SOURCE_SIZE)
        paragraph = il.PdfParagraph(
            box=il.Box(60, y, 60 + width, y + height), pdf_style=style,
            xobj_id=-1, unicode=text, debug_id=str(y), layout_label="text",
            pdf_paragraph_composition=[il.PdfParagraphComposition(
                pdf_same_style_unicode_characters=il.PdfSameStyleUnicodeCharacters(
                    pdf_style=style, unicode=text))],
        )
        return paragraph

    def document(self, paragraphs):
        page = self.il.Page(page_number=0, pdf_paragraph=paragraphs)
        self.state["translated_paragraph_ids"] = {id(p) for p in paragraphs}
        self.state["paragraph_positions"] = {id(p): (0, i) for i, p in enumerate(paragraphs)}
        self.policy.paragraph_locations = dict(self.state["paragraph_positions"])
        for paragraph in paragraphs:
            self.policy._record_attempt(paragraph)
        self.policy.translation_counts = (len(paragraphs), len(paragraphs), 0)
        return self.il.Document(page=[page])

    def source_snapshot(self, paragraph):
        chars = [self.il.PdfCharacter(
            char_unicode=char, box=self.il.Box(60 + i * 4, 500, 64 + i * 4, 508),
            pdf_style=self.il.PdfStyle(font_id="base", font_size=SOURCE_SIZE),
            advance=4, xobj_id=-1,
        ) for i, char in enumerate("Complete source paragraph.")]
        composition = [self.il.PdfParagraphComposition(pdf_line=self.il.PdfLine(pdf_character=chars))]
        self.state.setdefault("document_paragraph_snapshots", {})[id(paragraph)] = (
            paragraph, "Complete source paragraph.", composition,
        )
        return chars

    def column_document(self, text, floor=360, formula_y=440):
        """左栏正文夹着一组页级公式；右栏和新节固定。"""
        il = self.il
        first = self.paragraph(text, 120, 12, 488)
        second = self.paragraph("后续正文保持完整。", 120, 12, 408)
        heading = self.paragraph("3.3 新节", 120, 10, floor - 10)
        heading.layout_label = "title"
        other = self.paragraph("另一栏内容保持完整。", 120, 40, 460)
        other.box.x, other.box.x2 = 240, 360
        document = self.document([first, second, heading, other])
        page = document.page[0]
        page.cropbox = il.Cropbox(box=il.Box(0, 0, 400, 600))
        page.mediabox = il.Mediabox(box=il.Box(0, 0, 400, 600))
        for p in (first, second):
            for c in self.source_snapshot(p):
                c.box.y, c.box.y2 = p.box.y, p.box.y + 8
        heading.pdf_paragraph_composition = [il.PdfParagraphComposition(pdf_formula=il.PdfFormula(
            box=il.Box(60, floor - 10, 80, floor), pdf_character=[
                il.PdfCharacter(char_unicode="3.3", box=il.Box(60, floor - 10, 80, floor),
                    pdf_style=heading.pdf_style, advance=20, xobj_id=-1)],
            x_offset=0, y_offset=0, x_advance=20))]
        chars = []
        for math_text, x in (("x", 70), ("=", 80), ("y", 90), ("(5)", 155)):
            box = il.Box(x, formula_y, x + 10, formula_y + 8)
            chars.append(il.PdfCharacter(char_unicode=math_text, box=box,
                visual_bbox=il.VisualBbox(box=il.Box(x, formula_y, x + 10, formula_y + 8)),
                pdf_style=il.PdfStyle(font_id="math-original", font_size=SOURCE_SIZE),
                advance=10, xobj_id=-1))
        curve = il.PdfCurve(box=il.Box(70, formula_y + 4, 100, formula_y + 4),
            ctm=[1, 0, 0, 1, 0, formula_y],
            pdf_original_path=[il.PdfOriginalPath(il.PdfPath(x=x, y=4, op=op, has_xy=True))
                               for x, op in ((70, "m"), (100, "l"))],
            stroke_path=True, xobj_id=-1)
        curve.graphic_state = il.GraphicState(passthrough_per_char_instruction="")
        form = il.PdfForm(box=il.Box(86, formula_y + 2, 90, formula_y + 6),
            pdf_matrix=il.PdfMatrix(0, 2, -1, 0, 90, formula_y + 2),
            pdf_form_subtype=il.PdfFormSubtype(pdf_xobj_form=il.PdfXobjForm(do_args="Marker")),
            graphic_state=curve.graphic_state, xobj_id=-1)
        page.pdf_character.extend(chars)
        page.pdf_curve.append(curve)
        page.pdf_form.append(form)
        page.page_layout = [
            il.PageLayout(box=il.Box(65, formula_y - 1, 105, formula_y + 9),
                          id=1, conf=1, class_name="isolate_formula"),
            il.PageLayout(box=il.Box(150, formula_y - 1, 170, formula_y + 9),
                          id=2, conf=1, class_name="formula_caption"),
        ]
        return document, first, second, heading, other

    def test_column_reflow_uses_space_and_moves_owned_equation_only_when_needed(self):
        for repeat, should_move, second_repeat in ((3, False, 1), (12, True, 1), (3, True, 12)):
            with self.subTest(repeat=repeat, second_repeat=second_repeat):
                self.setUp()
                text = "同栏正文公式说明。" * repeat
                document, first, second, heading, other = self.column_document(text)
                second_text = "后续正文保持完整。" * second_repeat
                second.unicode = second_text
                second.pdf_paragraph_composition[0].pdf_same_style_unicode_characters.unicode = second_text
                page = document.page[0]
                before = [(c.box.y, c.pdf_style.font_size) for c in page.pdf_character]
                curve_before = page.pdf_curve[0].ctm[:]
                self.engine.typesetting_document(document)
                self.assertNotIn(id(first), self.state.get("body_layout_pending", {}))
                for p, expected in ((first, text), (second, second_text)):
                    chars = [c.pdf_character for c in p.pdf_paragraph_composition]
                    self.assertEqual("".join(c.char_unicode for c in chars), expected)
                    self.assertTrue(all(c.pdf_style.font_size == SOURCE_SIZE for c in chars))
                    self.assertTrue(all(c.box.x >= 60 and c.box.x2 <= 180.001 for c in chars))
                shifts = [c.box.y - b[0] for c, b in zip(page.pdf_character, before)]
                self.assertTrue(all(abs(s - shifts[0]) < 0.001 for s in shifts))
                self.assertEqual(abs(shifts[0]) > 0.01, should_move)
                if second_repeat > 1:
                    self.assertGreater(shifts[0], 0)
                self.assertEqual(page.pdf_curve[0].ctm, curve_before)
                self.assertAlmostEqual(page.pdf_curve[0].relocation_transform[5], shifts[0])
                self.assertEqual(sum(c.char_unicode == "(5)" for c in page.pdf_character), 1)
                self.assertEqual(heading.box.y, 350)
                self.assertEqual(other.box.x, 240)
                self.assertFalse(self.state.get("quality_failures"))

    def test_equation_owns_brace_whose_origin_is_outside_detector(self):
        document, *_ = self.column_document("同栏正文公式说明。" * 12)
        page = document.page[0]
        brace = page.pdf_character[0]
        brace.char_unicode = "{"
        brace.box.y += 5
        brace.box.y2 += 5
        original = [c.box.y for c in page.pdf_character]
        self.engine.typesetting_document(document)
        shifts = [c.box.y - y for c, y in zip(page.pdf_character, original)]
        self.assertTrue(all(abs(dy - shifts[-1]) < 0.001 for dy in shifts))
        self.assertFalse(self.state.get("body_layout_pending"))

    def test_intersecting_figure_blocks_actual_body_ink(self):
        document, first, *_ = self.column_document("正文说明。" * 3)
        figure = self.il.Box(60, 495, 180, 515)
        document.page[0].page_layout.append(self.il.PageLayout(box=figure, id=3, conf=1, class_name="figure"))
        self.engine.typesetting_document(document)
        self.assertFalse(self.state.get("body_layout_pending"))
        self.assertLess(max(c.pdf_character.box.y2 for c in first.pdf_paragraph_composition), figure.y)

    def test_body_ink_clears_stroked_page_lines_with_zero_area(self):
        il = self.il
        for end_points, text in (
            (((60, 496), (180, 496)), "正文说明。" * 3),
            (((63, 491), (63, 502)), "正文说明。" * 3),
            (((59.75, 300), (59.75, 520)), "同栏正文。" * 9),
        ):
            with self.subTest(end_points=end_points):
                self.setUp()
                document, first, second, *_ = self.column_document(text)
                (x0, y0), (x1, y1) = end_points
                line = il.PdfCurve(box=il.Box(x0, y0, x1, y1), stroke_path=True, xobj_id=-1,
                    graphic_state=il.GraphicState(passthrough_per_char_instruction="1 w"),
                    pdf_original_path=[il.PdfOriginalPath(il.PdfPath(x=x, y=y, op=op, has_xy=True))
                                       for (x, y), op in zip(end_points, ("m", "l"))])
                document.page[0].pdf_curve.append(line)
                self.engine.typesetting_document(document)
                chars = []
                for paragraph, expected in ((first, text), (second, "后续正文保持完整。")):
                    rendered = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
                    self.assertEqual("".join(c.char_unicode for c in rendered), expected)
                    self.assertTrue(all(c.pdf_style.font_size == SOURCE_SIZE for c in rendered))
                    chars.extend(rendered)
                # 分层栅格化，直接查文字与 1 pt 描边是否覆盖同一像素。
                with pymupdf.open() as pdf:
                    body = pdf.new_page(width=400, height=600)
                    writer = pymupdf.TextWriter(body.rect)
                    for c in chars:
                        writer.append((c.box.x, 600 - c.box.y), c.char_unicode,
                                      fontsize=SOURCE_SIZE, font=self.font)
                    writer.write_text(body)
                    line_page = pdf.new_page(width=400, height=600)
                    line_page.draw_line((x0, 600 - y0), (x1, 600 - y1), width=1)
                    masks = [page.get_pixmap(matrix=pymupdf.Matrix(8, 8), colorspace=pymupdf.csGRAY,
                                             clip=pymupdf.Rect(58, 79, 182, 301)).samples for page in pdf]
                self.assertTrue(all(min(mask) < 128 for mask in masks))
                crossings = sum(a < 128 and b < 128 for a, b in zip(*masks, strict=True))
                self.assertEqual(crossings, 0)

    def test_two_columns_share_fixed_equation_and_caption(self):
        document, _, _, _, other = self.column_document("正文")
        page = document.page[0]
        page.page_layout[0].box.x2 = 330
        page.page_layout[1].box.x, page.page_layout[1].box.x2 = 340, 360
        page.pdf_character[-1].box.x, page.pdf_character[-1].box.x2 = 345, 355
        page.pdf_character[-1].visual_bbox.box = page.pdf_character[-1].box
        other.unicode = "右栏正文。" * 16
        other.pdf_paragraph_composition[0].pdf_same_style_unicode_characters.unicode = other.unicode
        other.box.y = 488
        self.source_snapshot(other)
        original = [c.box.y for c in page.pdf_character]
        self.engine.typesetting_document(document)
        self.assertEqual([c.box.y for c in page.pdf_character], original)
        self.assertTrue(all(c.pdf_character.box.y >= 448 for c in other.pdf_paragraph_composition))

    def test_single_column_can_borrow_free_space_and_keep_every_glyph(self):
        text = "这个段落需要重新排版，不能因为原框太短就丢掉整段译文。" * 5
        first = self.paragraph(text, 360, 16, 502)
        second = self.paragraph("下一段保留在正文范围内。", 360, 30, 418)
        document = self.document([first, second])
        sheet = document.page[0]
        sheet.mediabox = self.il.Mediabox(box=self.il.Box(0, 0, 480, 600))
        sheet.cropbox = self.il.Cropbox(box=self.il.Box(0, 0, 480, 600))
        sheet.page_layout.append(self.il.PageLayout(id=2, class_name="figure",
                                                   box=self.il.Box(60, 300, 420, 405)))
        for p in (first, second):
            self.source_snapshot(p)
        self.engine.typesetting_document(document)
        self.assertFalse(self.state.get("body_layout_pending"))
        self.assertEqual(first.unicode, text)
        for p in (first, second):
            chars = [c.pdf_character for c in p.pdf_paragraph_composition]
            self.assertEqual("".join(c.char_unicode for c in chars), p.unicode)
            self.assertTrue(all(c.pdf_style.font_size == SOURCE_SIZE for c in chars))
            self.assertTrue(all(60 <= c.box.x < c.box.x2 <= 420.001 and c.box.y >= 405 for c in chars))
        self.assertGreater(min(c.pdf_character.box.y for c in first.pdf_paragraph_composition),
                           max(c.pdf_character.box.y2 for c in second.pdf_paragraph_composition))

    def test_shorter_translation_spreads_whitespace_in_a_continuous_prose_column(self):
        document, first, second, heading, other = self.column_document("中文正文有足够的行间距。" * 3)
        page = document.page[0]
        page.pdf_character.clear()
        page.pdf_curve.clear()
        page.pdf_form.clear()
        page.page_layout.clear()
        first.box.y, first.box.y2 = 410, 500
        second.box.y, second.box.y2 = 380, 408
        self.engine.typesetting_document(document)
        self.assertFalse(self.state.get("body_layout_pending"))
        self.assertGreater(second.box.y2, 412)
        self.assertGreaterEqual(second.box.y,380)
        self.assertEqual(first.box.x,60)
        self.assertEqual(other.box.x,240)
        self.assertEqual(heading.box.y,350)
        self.assertEqual("".join(c.pdf_character.char_unicode for c in second.pdf_paragraph_composition),
                         "后续正文保持完整。")
        gap = min(c.pdf_character.box.y for c in first.pdf_paragraph_composition) - max(
            c.pdf_character.box.y2 for c in second.pdf_paragraph_composition)
        self.assertGreaterEqual(gap,2)
        self.assertLess(gap,48)

    def test_measured_candidate_that_hits_a_footnote_does_not_end_the_trial(self):
        original = "末行需要避开脚注。" * 9
        first = self.paragraph(original,180,12,488)
        other = self.paragraph("注释", 180, 12, 417)
        other.layout_label = "title"
        doc = self.document([first,other])
        page=doc.page[0]
        page.cropbox=self.il.Cropbox(box=self.il.Box(0,0,480,600))
        page.mediabox=self.il.Mediabox(box=self.il.Box(0,0,480,600))
        self.source_snapshot(first)
        mod=self.runner._load_helper("ztf_body_layout")
        native=mod._first_overlap
        candidates=[]
        def overlap(ink, obstacles):
            candidates.append(len(ink))
            if len(candidates)==1:
                return ink[-1],other.box
            return native(ink,obstacles)
        with patch.object(mod,"_first_overlap",side_effect=overlap):
            self.engine.typesetting_document(doc)
        self.assertGreaterEqual(len(candidates),2)
        self.assertFalse(self.state.get("body_layout_pending"))
        self.assertEqual("".join(cp.pdf_character.char_unicode for cp in first.pdf_paragraph_composition),original)
        self.assertEqual(first.scale,1)

    def test_prose_inside_a_shaded_box_must_not_join_the_body_above_or_below_it(self):
        pieces = ["段落上方的文字保持原位。" * 7, "结论必须在浅色底框中显示。" * 4,
                  "框下的普通正文不占用框内的空间。" * 6]
        a, middle, b = [self.paragraph(text, 332, height, y)
                        for text, height, y in zip(pieces, (92, 23, 91), (366, 323, 201))]
        document = self.document([a, middle, b])
        page = document.page[0]
        page.cropbox = self.il.Cropbox(box=self.il.Box(0, 0, 450, 595))
        page.mediabox = self.il.Mediabox(box=self.il.Box(0, 0, 450, 595))
        for inset in (0, .35):
            page.pdf_curve.append(self.il.PdfCurve(
                box=self.il.Box(57+inset, 306+inset, 396-inset, 350-inset),
                fill_background=True, stroke_path=False, xobj_id=-1))
        for p in (a, middle, b):
            self.source_snapshot(p)
        self.engine.typesetting_document(document)
        self.assertFalse(self.state.get("body_layout_pending"))
        for p, original, floor, ceil in zip((a, middle, b), pieces, (350,307,0), (595,349,306)):
            chars = [c.pdf_character for c in p.pdf_paragraph_composition]
            self.assertEqual("".join(c.char_unicode for c in chars), original)
            self.assertGreaterEqual(min(c.box.y for c in chars), floor)
            self.assertLessEqual(max(c.box.y2 for c in chars), ceil)
        self.assertEqual(len(page.pdf_curve), 2)

    def test_full_width_nested_panel_contains_indented_list_and_short_rows(self):
        ps=[self.paragraph("条目中的条件和例子。"*(i%3+1),300 if i%2 else 105,32,620-i*43)
            for i in range(11)]
        for p in ps[1:]:
            p.box.x+=10
            p.box.x2+=10
        doc=self.document(ps)
        page=doc.page[0]
        page.cropbox=self.il.Cropbox(box=self.il.Box(0,0,450,800))
        page.mediabox=self.il.Mediabox(box=self.il.Box(0,0,450,800))
        for d in (0,1):
            page.pdf_curve.append(self.il.PdfCurve(box=self.il.Box(48+d,165+d,398-d,665-d),
                                                   fill_background=True,stroke_path=False))
        for p in ps:
            self.source_snapshot(p)
        self.engine.typesetting_document(doc)
        self.assertEqual(len(self.state.get("body_layout_pending",{})),0)
        for i,p in enumerate(ps):
            chars=[v.pdf_character for v in p.pdf_paragraph_composition]
            self.assertGreaterEqual(min(c.box.y for c in chars),167)
            self.assertLessEqual(max(c.box.y2 for c in chars),663)
            self.assertEqual("".join(c.char_unicode for c in chars),"条目中的条件和例子。"*(i%3+1))

    def test_only_constrained_prose_uses_a_bounded_whole_group_scale(self):
        text = "这是密集正文排版校验" * 20
        first = self.paragraph(text, 200, 109, 391)
        first.pdf_style.font_size = 10
        heading = self.paragraph("下一节", 200, 10, 381)
        heading.layout_label = "title"
        normal = self.paragraph("后面的段落仍按原字号显示。", 200, 55, 310)
        normal.pdf_style.font_size = 10
        doc = self.document([first, heading, normal])
        page = doc.page[0]
        page.cropbox = self.il.Cropbox(box=self.il.Box(0, 0, 500, 600))
        page.mediabox = self.il.Mediabox(box=self.il.Box(0, 0, 500, 600))
        for p in [first, normal]:
            for char in self.source_snapshot(p):
                char.pdf_style.font_size = 10
        self.engine.typesetting_document(doc)
        self.assertNotIn(id(first), self.state.get("body_layout_pending", {}))
        chars = [c.pdf_character for c in first.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars), text)
        self.assertGreaterEqual(first.scale, .90)
        self.assertLess(first.scale, 1)
        self.assertTrue(all(abs(c.pdf_style.font_size - 10*first.scale)<.001 for c in chars))
        self.assertEqual(normal.scale, 1)
        self.assertGreaterEqual(min(c.box.y for c in chars), 391)
        self.assertEqual(heading.box.y, 381)

    def test_dense_body_keeps_a_clear_folio_after_moving_to_the_opposite_side(self):
        # The centered page number does not intersect this *source* column.
        # The translated left column is later shifted to the right on sheet A.
        text = "有图表和公式的密集正文"[:10] * 21
        body = self.paragraph(text,232,105,66)
        body.pdf_style.font_size=11.25
        doc=self.document([body])
        page=doc.page[0]
        page.cropbox=self.il.Cropbox(box=self.il.Box(0,0,624,800))
        page.mediabox=self.il.Mediabox(box=self.il.Box(0,0,624,800))
        footer=self.paragraph("1286",24,10,48)
        footer.layout_label="abandon"
        footer.box.x,footer.box.x2=300,324
        page.pdf_paragraph.append(footer)
        for c in self.source_snapshot(body):
            c.pdf_style.font_size=11.25
        self.engine.typesetting_document(doc)
        self.assertFalse(self.state.get("body_layout_pending"))
        glyphs=[v.pdf_character for v in body.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in glyphs),text)
        self.assertGreaterEqual(min(c.box.y for c in glyphs),62)
        self.assertGreaterEqual(min(c.pdf_style.font_size for c in glyphs),8.5)
        self.assertLessEqual(max(c.box.y2 for c in glyphs),171.01)
        self.assertEqual(footer.unicode,"1286")

    def test_dense_prose_can_use_slightly_tighter_leading_without_shrinking(self):
        text = "重复的中文一共有十个字"[:10] * 20
        first = self.paragraph(text, 160, 95, 405)
        heading = self.paragraph("下一节", 160, 10, 395)
        heading.layout_label = "title"
        doc = self.document([first, heading])
        page = doc.page[0]
        page.cropbox = self.il.Cropbox(box=self.il.Box(0, 0, 400, 600))
        page.mediabox = self.il.Mediabox(box=self.il.Box(0, 0, 400, 600))
        self.source_snapshot(first)
        self.engine.typesetting_document(doc)
        self.assertFalse(self.state.get("body_layout_pending"))
        chars = [c.pdf_character for c in first.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars), text)
        self.assertTrue(all(c.pdf_style.font_size == SOURCE_SIZE for c in chars))
        self.assertGreaterEqual(min(c.box.y for c in chars), 405)
        self.assertLessEqual(max(c.box.y2 for c in chars), 500.01)
        self.assertGreaterEqual(self.state["body_line_spacing"][id(first)], 1.16)
        self.assertLess(self.state["body_line_spacing"][id(first)], 1.25)

    def test_a_small_multiline_example_uses_leading_before_font_reduction(self):
        text = "核对图中的示例输出与实验条件" * 10
        note = self.paragraph(text, 154, 60, 240)
        note.pdf_style.font_size = 7
        note.layout_label = "figure_caption"
        doc = self.document([note])
        doc.page[0].cropbox = self.il.Cropbox(box=self.il.Box(0,0,400,600))
        doc.page[0].mediabox = self.il.Mediabox(box=self.il.Box(0,0,400,600))
        self.engine.typesetting_document(doc)
        chars = [c.pdf_character for c in note.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars),text)
        self.assertTrue(all(c.pdf_style.font_size == 7 for c in chars))
        self.assertGreaterEqual(min(c.box.y for c in chars),239.99)
        self.assertLessEqual(max(c.box.y2 for c in chars),300.01)
        baselines = sorted({round(c.box.y,2) for c in chars})
        self.assertGreaterEqual(len(baselines), 5)
        self.assertGreaterEqual(min(b-a for a,b in itertools.pairwise(baselines)),8.3)

    def test_nonbody_example_does_not_force_full_size_when_even_tight_leading_overflows(self):
        text = "核对图中的示例输出与实验条件" * 10
        note = self.paragraph(text,154,57,243)
        note.pdf_style.font_size = 7
        note.layout_label = "figure_caption"
        doc = self.document([note])
        doc.page[0].cropbox = self.il.Cropbox(box=self.il.Box(0,0,400,600))
        doc.page[0].mediabox = self.il.Mediabox(box=self.il.Box(0,0,400,600))
        self.engine.typesetting_document(doc)
        chars = [c.pdf_character for c in note.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars),text)
        self.assertTrue(all(6.64 < c.pdf_style.font_size < 7 for c in chars))
        self.assertGreaterEqual(min(c.box.y for c in chars),242.99)
        self.assertLessEqual(max(c.box.y2 for c in chars),300.01)

    def test_single_long_prose_run_uses_empty_room_before_a_fixed_heading(self):
        text = "正文译文采用适当的行间距。" * 9
        first = self.paragraph(text, 128, 162, 338)
        heading = self.paragraph("第三节", 128, 10, 310)
        heading.layout_label = "title"
        doc = self.document([first, heading])
        page = doc.page[0]
        page.cropbox = self.il.Cropbox(box=self.il.Box(0,0,400,600))
        page.mediabox = self.il.Mediabox(box=self.il.Box(0,0,400,600))
        self.engine.typesetting_document(doc)
        self.assertFalse(self.state.get("body_layout_pending"))
        chars = [c.pdf_character for c in first.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars),text)
        self.assertEqual(heading.box.y,310)
        self.assertEqual((first.box.x,first.box.x2),(60,188))
        self.assertTrue(all(abs(c.pdf_style.font_size-SOURCE_SIZE)<.001 for c in chars))
        self.assertGreaterEqual(min(c.box.y for c in chars),338)
        spacing=self.state.get("body_line_spacing",{}).get(id(first),1.5)
        self.assertGreater(spacing,1.5)
        self.assertLessEqual(spacing,1.72)

    def test_no_spacing_expansion_for_short_or_nearly_full_paragraphs(self):
        for text,height in (("只有这一行。", 80), ("一二三四五六七八九十。"*8,76)):
            first = self.paragraph(text, 128, height, 360)
            doc = self.document([first])
            page = doc.page[0]
            page.cropbox = self.il.Cropbox(box=self.il.Box(0,0,400,600))
            page.mediabox = self.il.Mediabox(box=self.il.Box(0,0,400,600))
            self.engine.typesetting_document(doc)
            self.assertNotIn(id(first), self.state.get("body_line_spacing",{}))

    def test_reflow_preserves_room_for_original_paragraph_gap(self):
        document, first, second, *_ = self.column_document("同栏正文。" * 8)
        page = document.page[0]
        page.pdf_character.clear()
        page.pdf_curve.clear()
        page.pdf_form.clear()
        page.page_layout.clear()
        second.box.y2 = first.box.y - 20
        self.engine.typesetting_document(document)
        self.assertFalse(self.state.get("body_layout_pending"))
        gap = min(c.pdf_character.box.y for c in first.pdf_paragraph_composition) - max(
            c.pdf_character.box.y2 for c in second.pdf_paragraph_composition)
        self.assertGreaterEqual(gap, 19.999)

    def test_moving_equation_preserves_original_gap_before_compression(self):
        first_text = "同栏正文。" * 9
        document, first, second, *_ = self.column_document(first_text)
        second.box.y, second.box.y2 = 456, 468
        original_gap = first.box.y - second.box.y2
        self.engine.typesetting_document(document)
        for paragraph, expected in ((first, first_text), (second, "后续正文保持完整。")):
            self.assertEqual("".join(c.pdf_character.char_unicode
                                     for c in paragraph.pdf_paragraph_composition), expected)
        gap = min(c.pdf_character.box.y for c in first.pdf_paragraph_composition) - max(
            c.pdf_character.box.y2 for c in second.pdf_paragraph_composition)
        self.assertGreaterEqual(gap, original_gap - 0.001)

    def test_column_reflow_resolves_ink_collision_even_when_original_box_fits(self):
        document, first, second, _, _ = self.column_document("正文", formula_y=490)
        units = self.engine.create_typesetting_units(first, {"base": self.font})
        placed, fits = self.engine._layout_typesetting_units(units, first.box, 1.0, 1.5, first)
        self.assertTrue(fits)
        self.assertTrue(any(c.box.y < u.box.y2 and c.box.y2 > u.box.y
                            for c in document.page[0].pdf_character for u in placed))
        self.engine.typesetting_document(document)
        self.assertFalse(self.state.get("body_layout_pending"))
        lowest_body = min(c.pdf_character.box.y for c in first.pdf_paragraph_composition)
        self.assertGreater(lowest_body, max(c.box.y2 for c in document.page[0].pdf_character))
        self.assertEqual(second.unicode, "后续正文保持完整。")

    def test_moved_equation_is_complete_in_written_pdf_with_curve_and_rotated_form(self):
        from babeldoc.format.pdf.document_il.backend import pdf_creater as backend

        text = "同栏正文公式说明。" * 12
        document, first, second, _heading, other = self.column_document(text)
        page = document.page[0]
        # 真实 IL 的 debug_info 可持有深链；移动只复制坐标，不递归复制来源图。
        debug_chain = {}
        for _ in range(1200):
            debug_chain = {"previous": debug_chain}
        page.pdf_character[0].debug_info = debug_chain
        self.engine.typesetting_document(document)
        self.assertIs(page.pdf_character[0].debug_info, debug_chain)
        stream = backend.BitStream()
        backend.CurveRenderUnit(page.pdf_curve[0], 0).render(stream, None)
        backend.FormRenderUnit(page.pdf_form[0], 1).render(stream, None)
        with pymupdf.open() as pdf:
            output = pdf.new_page(width=400, height=600)
            writer = pymupdf.TextWriter(output.rect)
            chars = [c.pdf_character for p in (first, second, other)
                     for c in p.pdf_paragraph_composition] + page.pdf_character
            for char in chars:
                writer.append((char.box.x, 600 - char.box.y), char.char_unicode,
                    fontsize=char.pdf_style.font_size,
                    font=pymupdf.Font("helv") if char in page.pdf_character else self.font)
            writer.write_text(output)
            marker = pdf.get_new_xref()
            pdf.update_object(marker, "<< /Type /XObject /Subtype /Form /BBox [0 0 2 2] >>")
            pdf.update_stream(marker, b"0 0 m 2 0 l S")
            resources = int(pdf.xref_get_key(output.xref, "Resources")[1].split()[0])
            pdf.xref_set_key(resources, "XObject/Marker", f"{marker} 0 R")
            content, = output.get_contents()
            pdf.update_stream(content, output.read_contents() + stream.tobytes())
            data = pdf.tobytes()
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            extracted = pdf[0].get_text().replace("\n", "")
            self.assertIn(text, extracted)
            self.assertIn("后续正文保持完整。", extracted)
            self.assertEqual(extracted.count("(5)"), 1)
            self.assertEqual(len(pdf[0].get_xobjects()), 1)
            paths = [d["items"][0] for d in pdf[0].get_drawings()]
            y = page.pdf_character[0].box.y
            self.assertAlmostEqual(paths[0][1].y, 600 - y - 4, places=3)
            self.assertAlmostEqual(paths[1][1].y, 600 - y - 2, places=3)
            self.assertAlmostEqual(paths[1][2].y, 600 - y - 6, places=3)

    def test_column_overflow_is_measured_and_group_source_remains_safe(self):
        document, first, second, _heading, _other = self.column_document(
            "同栏正文公式说明。" * 24, floor=400)
        page = document.page[0]
        original_y = [c.box.y for c in page.pdf_character]
        logs = []
        with patch.object(self.runner.logging.getLogger("ztf_body_layout"), "warning",
                          side_effect=lambda message: logs.append(json.loads(message))):
            self.engine.typesetting_document(document)
            self.engine.typesetting_document(document)
        events = [item for item in logs if item.get("event") == "body_layout_overflow"]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual((event["page"], event["paragraph"]), (1, 1))
        self.assertEqual(event["reason"], "insufficient_column_space")
        self.assertEqual(event["axis"], "vertical")
        self.assertGreater(event["overflow_pt"], 0)
        self.assertEqual(len(event["region"]), 4)
        self.assertNotIn("unicode", event)
        self.assertEqual([c.box.y for c in page.pdf_character], original_y)
        self.assertEqual(first.unicode, "Complete source paragraph.")
        self.assertEqual(second.unicode, "Complete source paragraph.")
        self.assertEqual(len(document.page), 1)
        # 用同一真实排版入口平移下方标题，报告值两侧各留 0.05 pt。
        for extra in (-0.05, 0.05):
            with self.subTest(extra=extra):
                self.setUp()
                document, first, second, *_ = self.column_document(
                    "同栏正文公式说明。" * 24, floor=400 - event["overflow_pt"] - extra)
                self.engine.typesetting_document(document)
                self.assertEqual(id(first) in self.state.get("body_layout_pending", {}), extra < 0)
                self.assertEqual(id(second) in self.state.get("body_layout_pending", {}), extra < 0)

    def test_roomy_body_is_not_shrunk_by_another_paragraph(self) -> None:
        roomy = self.paragraph("普通中文正文" * 8, 220, 70, 600)
        constrained = self.paragraph("相同字号正文" * 8, 80, 34, 500)
        nearly_same_size = self.paragraph("浮点微差正文", 100, 50, 400)
        nearly_same_size.pdf_style.font_size += 0.00001
        document = self.document([roomy, constrained, nearly_same_size])
        self.source_snapshot(constrained)
        self.engine.typesetting_document(document)
        chars = [c.pdf_character for c in roomy.pdf_paragraph_composition]
        self.assertTrue(chars)
        self.assertTrue(all(abs(c.pdf_style.font_size - SOURCE_SIZE) <= 0.01 for c in chars))
        self.assertEqual(roomy.scale, 1.0)
        self.assertEqual(nearly_same_size.pdf_style.font_size, SOURCE_SIZE + 0.00001)
        self.assertEqual(len(self.state["body_font_scale_summary"]["classes"]), 1)

    def test_overflow_preserves_source_and_pending_translation_across_render(self) -> None:
        paragraph = self.paragraph("完整中文译文" * 12, 40, 12, 500)
        document = self.document([paragraph])
        source = self.source_snapshot(paragraph)
        translated = paragraph.pdf_paragraph_composition
        self.engine.typesetting_document(document)
        self.assertEqual(paragraph.unicode, "Complete source paragraph.")
        self.assertEqual("".join(c.pdf_character.char_unicode for c in paragraph.pdf_paragraph_composition),
                         "Complete source paragraph.")
        pending = self.state["body_layout_pending"][id(paragraph)]
        self.assertIs(pending["composition"], translated)
        self.assertNotIn(id(paragraph), self.state["translated_paragraph_ids"])
        self.assertEqual(self.state["quality_failures"][id(paragraph)]["page"], 1)
        self.assertIn("排版待确认", self.state["quality_failures"][id(paragraph)]["reason"])
        self.engine.typesetting_document(document)
        self.assertIs(self.state["body_layout_pending"][id(paragraph)], pending)
        self.assertEqual(len(self.state["quality_failures"]), 1)
        self.assertEqual(len(source), len(paragraph.pdf_paragraph_composition))
        self.assertEqual(self.state["body_font_scale_summary"]["pending_paragraphs"], 1)

    def test_missing_source_snapshot_fails_without_clearing_translation(self) -> None:
        paragraph = self.paragraph("完整中文译文" * 12, 40, 12, 500)
        document = self.document([paragraph])
        original = paragraph.pdf_paragraph_composition
        with self.assertRaisesRegex(RuntimeError, "缺少完整原文快照"):
            self.engine.typesetting_document(document)
        self.assertIs(paragraph.pdf_paragraph_composition, original)
        self.assertEqual(self.state["fatal_kind"], "layout_pending")

    def test_unmapped_text_falls_back_even_when_remaining_units_passthrough(self) -> None:
        for with_source_character in (False, True):
            with self.subTest(with_source_character=with_source_character):
                paragraph = self.paragraph("完整译文", 100, 100, 400)
                document = self.document([paragraph])
                source = self.source_snapshot(paragraph)
                if with_source_character:
                    paragraph.pdf_paragraph_composition.append(
                        self.il.PdfParagraphComposition(pdf_line=self.il.PdfLine(pdf_character=[source[0]])))
                self.engine.font_mapper.map = lambda font, char: None
                self.engine.typesetting_document(document)
                self.assertIn(id(paragraph), self.state.get("body_layout_pending", {}))
                self.assertNotIn(id(paragraph), self.state["translated_paragraph_ids"])
                self.assertEqual(paragraph.unicode, "Complete source paragraph.")

    def test_formula_source_fallback_reenters_without_rebuilding_or_duplicates(self) -> None:
        il = self.il
        paragraph = self.paragraph("完整中文译文" * 12, 40, 12, 400)
        document = self.document([paragraph])
        self.source_snapshot(paragraph)
        box = il.Box(160, 500, 165, 508)
        math_char = il.PdfCharacter(char_unicode="x", box=box,
            visual_bbox=il.VisualBbox(box=box), advance=5, xobj_id=-1,
            pdf_style=il.PdfStyle(font_id="math-original", font_size=SOURCE_SIZE))
        formula = il.PdfFormula(box=box, pdf_character=[math_char],
                                x_offset=0, y_offset=0, x_advance=5)
        self.state["document_paragraph_snapshots"][id(paragraph)][2].append(
            il.PdfParagraphComposition(pdf_formula=formula))
        self.engine.typesetting_document(document)
        compositions = paragraph.pdf_paragraph_composition
        units = self.engine.create_typesetting_units(paragraph, {"base": self.font})
        self.assertEqual(sum(unit.formular is not None for unit in units), 1)
        self.engine.typesetting_document(document)
        self.assertIs(paragraph.pdf_paragraph_composition, compositions)
        self.assertEqual(sum(c.pdf_formula is formula for c in compositions), 1)
        self.assertEqual(len(self.state["body_layout_pending"]), 1)
        self.assertEqual(self.policy.failed_paragraphs, 1)

    def test_final_summary_counts_layout_fallback_once(self) -> None:
        from babeldoc.format.pdf.document_il.midend import il_translator_llm_only

        paragraphs = [self.paragraph("足够正文", 100, 50, 600),
                      self.paragraph("放不下的正文" * 10, 30, 10, 500)]
        document = self.document(paragraphs)
        document.page[0].page_number = 4

        class SelectedPageTranslator:
            il_translator = SimpleNamespace(docs=document)
            translate_engine = None
            calc_token_count = staticmethod(len)

            def translate_paragraph(self, *_args):
                raise AssertionError("空批次不应发起翻译")

        # 走正式文档登记入口，然后提供已译段落给实际的排版和完成事件入口。
        with il_translator_llm_only.PriorityThreadPoolExecutor() as executor:
            executor.submit(SelectedPageTranslator().translate_paragraph, SimpleNamespace(paragraphs=[]))
        self.source_snapshot(paragraphs[1])
        for _ in range(2):
            self.engine.typesetting_document(document)
            summary = self.policy.count_summary()
            self.assertEqual(summary, "2 段中 1 段成功（1 段保留原文）")
            message = self.runner._degraded_output_message([
                {"page": 1, "paragraph": 2, "reason": "排版待确认"}],
                len(self.state["translated_paragraph_ids"]), summary)
            self.assertIn("已翻译 1 段", message)
            self.assertIn(summary, message)
        logs, protocol = [], []
        with ExitStack() as stack:
            for name in ("_restore_links_after_layout", "_dual_after_layout"):
                stack.enter_context(patch.object(self.runner, name, return_value={}))
            stack.enter_context(patch.object(self.runner, "_cleanup_link_mapping"))
            stack.enter_context(patch.object(self.runner, "_write_job_log",
                side_effect=lambda state, item, key: logs.append(item)))
            stack.enter_context(patch.object(self.runner, "_emit",
                side_effect=lambda kind, item, *args: protocol.append((kind, item))))
            failures = self.runner._degraded_output_failures(
                self.state, self.policy.decision(), {}, 0, "")
            self.assertEqual(len(failures), 1)
            self.runner._finish_degraded_output(self.state, {}, self.runner.RequestBudget(None), failures,
                len(self.state["translated_paragraph_ids"]), summary, "", "")
        finished = next(item for item in logs if item["event"] == "job_finished")
        warning = next(item for kind, item in protocol if kind == "ZTF_WARNING ")
        self.assertEqual(finished["translated_paragraphs"], warning["translated_paragraphs"])
        self.assertEqual(finished["failed_paragraphs"], warning["failed_paragraphs"])
        self.assertEqual(finished["count_summary"], summary)
        self.assertEqual([(f["page"], f["paragraph"]) for f in finished["failures"]], [(5, 2)])
        self.assertEqual(finished["failures"], warning["failures"])
        self.assertIn(summary, warning["message"])

    def test_closing_punctuation_moves_with_previous_character(self) -> None:
        for text, width in (("中文段。后文", 30),
                            ("中文正文测试样例。", 63.7618),
                            ("中文正文测试样例。", 63.7598)):
            with self.subTest(width=width):
                paragraph = self.paragraph(text, width, 100, 400)
                document = self.document([paragraph])
                self.source_snapshot(paragraph)
                self.engine.typesetting_document(document)
                self.assertNotIn(id(paragraph), self.state.get("body_layout_pending", {}))
                chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
                self.assertEqual("".join(c.char_unicode for c in chars), text)
                self.assertTrue(all(c.box.x2 <= paragraph.box.x2 + 0.001 for c in chars))
                dot = next(i for i, char in enumerate(chars) if char.char_unicode == "。")
                self.assertAlmostEqual(chars[dot].box.y, chars[dot - 1].box.y)

    def test_short_chinese_tail_takes_words_from_previous_line_at_source_size(self):
        text = "中文正文测试中文正文测试中文正文测试中文正文测试样。"
        paragraph = self.paragraph(text, 12 * SOURCE_SIZE + .1, 150, 400)
        document = self.document([paragraph])
        self.source_snapshot(paragraph)
        self.engine.typesetting_document(document)
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars), text)
        self.assertEqual(len({round(c.box.y, 2) for c in chars}), 3)
        self.assertGreaterEqual(sum(c.box.y == chars[-1].box.y for c in chars), 4)
        self.assertEqual({c.pdf_style.font_size for c in chars}, {paragraph.pdf_style.font_size})

    def test_citation_is_not_left_on_a_line_of_its_own(self):
        text = "研究表明真实数据集更可靠[7]。"
        paragraph = self.paragraph(text, 12.2 * SOURCE_SIZE, 100, 400)
        document = self.document([paragraph])
        self.source_snapshot(paragraph)
        self.engine.typesetting_document(document)
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars), text)
        self.assertEqual(len({round(c.box.y, 2) for c in chars}), 2)
        self.assertEqual(chars[-1].box.y, chars[text.index("可")].box.y)

    def test_short_section_heading_uses_only_the_space_above_its_own_column(self):
        title = self.paragraph("3.1 数据集的构建", 41, 12, 487)
        title.layout_label = "title"
        body = self.paragraph("对应栏正文。", 146, 65, 413)
        doc = self.document([title, body])
        doc.page[0].cropbox = self.il.Cropbox(box=self.il.Box(0, 0, 420, 600))
        for p in (body, title):
            self.source_snapshot(p)
        self.engine.typesetting_document(doc)
        chars = [c.pdf_character for c in title.pdf_paragraph_composition]
        self.assertEqual(len({round(c.box.y, 2) for c in chars}), 1)
        self.assertEqual({round(c.pdf_style.font_size, 3) for c in chars}, {round(SOURCE_SIZE, 3)})
        self.assertLessEqual(max(c.box.x2 for c in chars), 206)

    def test_parallel_citations_wrap_between_entries(self) -> None:
        text = "前文（Milletari et al., 2016；张三等，2020）后文"
        paragraph = self.paragraph(text, 90.706, 200, 400)
        document = self.document([paragraph])
        self.source_snapshot(paragraph)
        self.engine.typesetting_document(document)
        self.assertNotIn(id(paragraph), self.state.get("body_layout_pending", {}))
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars), text)
        for entry in ("（Milletari et al., 2016；", "张三等，2020）"):
            start = text.index(entry)
            self.assertEqual(len({round(c.box.y, 4) for c in chars[start:start + len(entry)]}), 1)

    def test_single_oversize_citation_uses_word_boundaries(self):
        text = "相关研究（Swagatika Prusty and Liberatore，2011）。"
        paragraph = self.paragraph(text, 116, 160, 400)
        document = self.document([paragraph])
        document.page[0].cropbox = self.il.Cropbox(box=self.il.Box(0, 0, 400, 600))
        document.page[0].mediabox = self.il.Mediabox(box=self.il.Box(0, 0, 400, 600))
        self.source_snapshot(paragraph)
        self.engine.typesetting_document(document)
        self.assertFalse(self.state.get("body_layout_pending"))
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars).replace(" ", ""),
                         text.replace(" ", ""))
        self.assertTrue(all(c.box.x2 <= 176.001 for c in chars))
        for left, right in itertools.pairwise(chars):
            if left.box.y != right.box.y:
                self.assertNotEqual(left.char_unicode, "（")
                self.assertNotIn(right.char_unicode, "，）。")
        for word in ("Swagatika", "Prusty", "Liberatore", "2011）。"):
            visible = "".join(c.char_unicode for c in chars)
            offset = visible.index(word)
            self.assertEqual(len({c.box.y for c in chars[offset:offset+len(word)]}), 1)

    def test_oversize_citation_can_share_first_line_with_a_short_chinese_phrase(self):
        text = "技术（Swagatika Prusty and Liberatore，2011）。"
        paragraph = self.paragraph(text, 116, 130, 400)
        document = self.document([paragraph])
        self.source_snapshot(paragraph)
        self.engine.typesetting_document(document)
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertEqual(chars[0].box.y, chars[text.index("S")].box.y)
        visible = "".join(c.char_unicode for c in chars)
        self.assertEqual(visible.replace(" ", ""), text.replace(" ", ""))
        self.assertEqual(chars[-1].box.y, chars[visible.index("Liberatore")].box.y)

    def test_unbroken_url_component_never_aborts_a_document(self):
        text = "下载 https://example.org/" + "abcdefgh123456" * 5 + "。"
        paragraph = self.paragraph(text, 94, 180, 400)
        doc = self.document([paragraph])
        doc.page[0].cropbox = self.il.Cropbox(box=self.il.Box(0, 0, 400, 600))
        doc.page[0].mediabox = self.il.Mediabox(box=self.il.Box(0, 0, 400, 600))
        self.source_snapshot(paragraph)
        self.engine.typesetting_document(doc)
        self.assertFalse(self.state.get("body_layout_pending"))
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars), text)
        self.assertTrue(all(c.box.x2 <= 154.001 for c in chars))
        self.assertEqual(chars[-1].box.y, chars[-2].box.y)

    def test_page_wrapper_forms_are_not_painted_barriers(self):
        il = self.il
        text = "外层容器里的译文。" * 5
        document, first, second, _, other = self.column_document(text)
        self.source_snapshot(other)
        page = document.page[0]
        for paragraph in page.pdf_paragraph:
            paragraph.xobj_id = 2
        for index in (1, 2):
            area = il.Box(-0.02, -0.04, 400.04, 600.06)
            page.pdf_xobject.append(il.PdfXobject(box=area, xobj_id=index, xref_id=80 + index,
                                                  pdf_font=[il.PdfFont(font_id="base")]))
            page.pdf_form.append(il.PdfForm(
                box=area, xobj_id=index - 1, form_type="form",
                pdf_form_subtype=il.PdfFormSubtype(
                    pdf_xobj_form=il.PdfXobjForm(xref_id=80 + index, do_args=f"Im{index}"))))
        self.engine.typesetting_document(document)
        self.assertFalse(self.state.get("body_layout_pending"))
        self.assertEqual(first.unicode, text)
        self.assertEqual(second.unicode, "后续正文保持完整。")
        self.assertEqual(len(page.pdf_form), 3)
        self.assertEqual([p.relocation_transform for p in page.pdf_form[1:]], [[], []])

    def test_long_parenthetical_prose_wraps_at_body_size(self) -> None:
        for note in ("（" + "这是普通说明文字" * 6 + "）",
                     "（该方法自2020年起用于" + "不同地区的变化检测" * 5 + "）"):
            with self.subTest(note=note):
                text = "前文" + note + "后文"
                paragraph = self.paragraph(text, 110, 80, 400)
                document = self.document([paragraph])
                self.source_snapshot(paragraph)
                self.engine.typesetting_document(document)
                chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
                self.assertEqual("".join(c.char_unicode for c in chars), text)
                self.assertGreater(len({c.box.y for c in chars}), 1)
                self.assertTrue(all(c.pdf_style.font_size == SOURCE_SIZE for c in chars))
                for left, right in itertools.pairwise(chars):
                    if left.char_unicode == "（" or right.char_unicode == "）":
                        self.assertEqual(left.box.y, right.box.y)

    def typeset_parenthetical(self, note, width):
        text = "请参见前文后续说明" + note + "谢谢"
        paragraph = self.paragraph(text, width, 120, 400)
        document = self.document([paragraph])
        self.source_snapshot(paragraph)
        self.engine.typesetting_document(document)
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars), text)
        self.assertTrue(all(c.pdf_style.font_size == SOURCE_SIZE for c in chars))
        self.assertTrue(all(c.box.x2 <= paragraph.box.x2 + 0.001 for c in chars))
        start = text.index(note)
        return chars[start:start + len(note)]

    def test_author_lists_and_year_lists_move_together(self) -> None:
        for note, width in (("（Lin et al., 2017a, 2017b）", 125),
                            ("（Smith et al., 2020, 2021）", 135),
                            ("（张三、李四，2020）", 100),
                            ("(García & Smith, 2021)", 118),
                            ("(Lin, Ng, & Wu, 2017a/2017b)", 140)):
            with self.subTest(note=note):
                chars = self.typeset_parenthetical(note, width)
                self.assertEqual(len({c.box.y for c in chars}), 1)

    def test_prose_ending_in_year_can_wrap_inside_parentheses(self) -> None:
        for note, width in (("（as reported by the national land cover survey in 2020）", 125),
                            ("（measurements were taken in the northern wetland during the dry season in 2020）", 180)):
            with self.subTest(note=note):
                chars = self.typeset_parenthetical(note, width)
                self.assertGreater(len({c.box.y for c in chars}), 1)

    def test_opening_parentheses_move_with_the_following_unit(self) -> None:
        for opening, closing in (("(", ")"), ("（", "）")):
            for first_unit in ("普", "DiceLoss"):
                for width in (80, 95):
                    with self.subTest(opening=opening, first_unit=first_unit, width=width):
                        note = opening + first_unit + "通中文说明普通中文说明" + closing
                        chars = self.typeset_parenthetical(note, width)
                        self.assertEqual(len({c.box.y for c in chars[:1 + len(first_unit)]}), 1)
                        self.assertEqual(chars[-1].box.y, chars[-2].box.y)

    def typeset_graphic_formula(self, width, x_offset):
        """公式前后均有正文，源坐标中曲线及旋转 Form 相对 y 字形的位置已知。"""
        il = self.il
        paragraph = self.paragraph("中文正文测试样。", width, 100, 400)
        chars = []
        for text, x, y, size in (("y", 10, 20, SOURCE_SIZE), ("t", 12, 18, 5.98),
                                 ("i", 13, 28, 5.98)):
            box = il.Box(x, y, x + 4, y + size)
            chars.append(il.PdfCharacter(
                char_unicode=text, box=box, visual_bbox=il.VisualBbox(box=box), advance=4,
                pdf_style=il.PdfStyle(font_id="math-original", font_size=size), xobj_id=-1))
        graphics = il.GraphicState(passthrough_per_char_instruction="0.5 w")
        curve = il.PdfCurve(
            box=il.Box(10, 22, 14, 22), ctm=[2, 0, 0, 2, 10, 20],
            pdf_original_path=[il.PdfOriginalPath(il.PdfPath(x=x, y=1, op=op, has_xy=True))
                               for x, op in [(0, "m"), (2, "l")]],
            stroke_path=True, graphic_state=graphics, xobj_id=-1)
        form = il.PdfForm(
            box=il.Box(17, 25, 17, 29), pdf_matrix=il.PdfMatrix(0, 2, -1, 0, 18, 25),
            pdf_form_subtype=il.PdfFormSubtype(pdf_xobj_form=il.PdfXobjForm(do_args="Marker")),
            graphic_state=graphics, xobj_id=-1)
        paragraph.pdf_paragraph_composition.extend([
            il.PdfParagraphComposition(pdf_formula=il.PdfFormula(
                box=il.Box(10, 18, 17, 33.98), pdf_character=chars, pdf_curve=[curve],
                pdf_form=[form], x_offset=x_offset, y_offset=-1, x_advance=7)),
            il.PdfParagraphComposition(pdf_same_style_unicode_characters=il.PdfSameStyleUnicodeCharacters(
                pdf_style=paragraph.pdf_style, unicode="后续正文")),
        ])
        document = self.document([paragraph])
        self.engine.typesetting_document(document)
        return paragraph, document.page[0]

    def test_inline_negative_offset_does_not_move_following_body_to_another_line(self):
        paragraph, _ = self.typeset_graphic_formula(200, -0.5)
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertAlmostEqual(chars[8].box.x, chars[7].box.x2 - 0.5)
        self.assertAlmostEqual(chars[-1].box.y, chars[0].box.y)

    def wrapped_formula_pdf(self):
        """使用 BabelDOC 的曲线与 Form 输出器写出可重开的 PDF。"""
        from babeldoc.format.pdf.document_il.backend import pdf_creater as backend

        paragraph, il_page = self.typeset_graphic_formula(65, 0)
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertLess(chars[8].box.y, chars[7].box.y)
        stream = backend.BitStream()
        (curve,), (form,) = il_page.pdf_curve, il_page.pdf_form
        backend.CurveRenderUnit(curve, 0).render(stream, None)
        backend.FormRenderUnit(form, 1).render(stream, None)
        with pymupdf.open() as pdf:
            page = pdf.new_page(width=220, height=600)
            writer = pymupdf.TextWriter(page.rect)
            for char in chars:
                writer.append((char.box.x, 600 - char.box.y), char.char_unicode,
                              fontsize=char.pdf_style.font_size,
                              font=pymupdf.Font("helv") if char in chars[8:11] else self.font)
            writer.write_text(page)
            marker = pdf.get_new_xref()
            pdf.update_object(marker, "<< /Type /XObject /Subtype /Form /BBox [-1 0 3 2] >>")
            pdf.update_stream(marker, b"0 1 m 2 1 l S")
            resources = int(pdf.xref_get_key(page.xref, "Resources")[1].split()[0])
            pdf.xref_set_key(resources, "XObject/Marker", f"{marker} 0 R")
            content, = page.get_contents()
            pdf.update_stream(content, page.read_contents() + stream.tobytes())
            return pdf.tobytes()

    def test_wrapped_formula_curve_and_form_follow_math_glyph_in_written_pdf(self):
        with pymupdf.open(stream=self.wrapped_formula_pdf(), filetype="pdf") as pdf:
            page = pdf[0]
            chars = [c for block in page.get_text("rawdict")["blocks"] for line in block["lines"]
                     for span in line["spans"] for c in span["chars"]]
            x, y = next(c["origin"] for c in chars if c["c"] == "y")
            self.assertEqual(len(page.get_xobjects()), 1)
            paths = [drawing["items"][0] for drawing in page.get_drawings()]
            self.assertEqual(len(paths), 2)
            for path, offsets in zip(paths, [(0, -2, 4, -2), (7, -5, 7, -9)], strict=True):
                with self.subTest(offsets=offsets):
                    self.assertEqual(path[0], "l")
                    actual = (*path[1], *path[2])
                    for value, target in zip(actual, (x+offsets[0], y+offsets[1],
                                                      x+offsets[2], y+offsets[3]), strict=True):
                        self.assertAlmostEqual(value, target, places=3)

    def test_second_line_superscript_has_no_ink_collision(self) -> None:
        il = self.il
        paragraph = self.paragraph("中文正文测试样例", 65, 100, 400)
        math_chars = []
        for text, x, y, size in (("y", 0, 0, SOURCE_SIZE), ("t", 2, -2, 5.98),
                                 ("i", 3, 8, 5.98)):
            box = il.Box(x, y, x + 4, y + size)
            math_chars.append(il.PdfCharacter(
                char_unicode=text, box=box, visual_bbox=il.VisualBbox(box=box),
                pdf_style=il.PdfStyle(font_id="math-original", font_size=size),
                advance=4, xobj_id=-1))
        paragraph.pdf_paragraph_composition.extend([
            il.PdfParagraphComposition(pdf_formula=il.PdfFormula(
                box=il.Box(0, -2, 7, 13.98), pdf_character=math_chars,
                x_offset=0, y_offset=0, x_advance=7)),
            il.PdfParagraphComposition(pdf_same_style_unicode_characters=il.PdfSameStyleUnicodeCharacters(
                pdf_style=paragraph.pdf_style, unicode="后续正文" * 3)),
        ])
        self.engine.typesetting_document(self.document([paragraph]))
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        upper = chars[:8]
        formula = chars[8:11]
        masks = []
        for group in (upper, formula):
            pdf = pymupdf.open()
            try:
                page = pdf.new_page(width=220, height=600)
                writer = pymupdf.TextWriter(page.rect)
                for char in group:
                    writer.append((char.box.x, 600 - char.box.y), char.char_unicode,
                                  fontsize=char.pdf_style.font_size,
                                  font=pymupdf.Font("helv") if char in formula else self.font)
                writer.write_text(page)
                masks.append(page.get_pixmap(matrix=pymupdf.Matrix(8, 8),
                    colorspace=pymupdf.csGRAY, clip=pymupdf.Rect(59, 89, 127, 145),
                    alpha=False).samples)
            finally:
                pdf.close()
        self.assertEqual(sum(a < 180 and b < 180 for a, b in zip(*masks, strict=True)), 0)
        for source, output in zip(math_chars, formula, strict=True):
            self.assertEqual(output.pdf_style.font_id, "math-original")
            self.assertAlmostEqual(output.box.y - formula[0].box.y,
                                   source.box.y - math_chars[0].box.y)

    def test_main_missing_snapshot_does_not_discover_or_touch_previous_output(self) -> None:
        fake_main = ModuleType("babeldoc.main")
        captured = {}
        def install(policy, budget, state, *args):
            captured["state"] = state
        def cli():
            captured["state"].update({
                "fatal_kind": "layout_pending", "fatal_error": "排版待确认：缺少完整原文快照。",
                "translated_paragraph_ids": {1}, "body_layout_pending": {1: {}},
            })
            raise RuntimeError("排版待确认")
        fake_main.cli = cli
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            previous = Path(temporary) / "previous.zh.pdf"
            previous.write_bytes(b"previous output must remain unchanged")
            output = io.StringIO()
            stack.enter_context(patch.dict(sys.modules, {"babeldoc.main": fake_main}))
            stack.enter_context(patch.dict(os.environ, {"ZTF_OPENAI_API_KEY": "mock-test-key"}))
            stack.enter_context(patch.object(sys, "argv", [str(RUNNER), "--output", temporary]))
            for name, value in (
                ("_install_min_request_patches", install),
                ("_configure_logging", lambda *args: None),
                ("_install_synchronous_log_capture", lambda *args: None),
                ("_timing_lifecycle", lambda *args: nullcontext(None)),
                ("_figure_background_lifecycle", lambda *args: nullcontext()),
            ):
                stack.enter_context(patch.object(self.runner, name, value))
            discover = stack.enter_context(patch.object(self.runner, "_discover_output_files", return_value={
                "mono": str(previous), "dual": "", "split": "",
            }))
            postprocess = stack.enter_context(patch.object(self.runner, "_postprocess_mono"))
            degraded = stack.enter_context(patch.object(self.runner, "_finish_degraded_output"))
            stack.enter_context(patch.object(self.runner.TranslationPolicy, "instrument"))
            with redirect_stdout(output), redirect_stderr(io.StringIO()):
                exit_code = self.runner.main()
            with self.subTest("exit"):
                self.assertNotEqual(exit_code, 0)
            with self.subTest("old_output_discovery"):
                discover.assert_not_called()
            with self.subTest("old_output_postprocess"):
                postprocess.assert_not_called()
            with self.subTest("false_success"):
                degraded.assert_not_called()
            self.assertEqual(previous.read_bytes(), b"previous output must remain unchanged")
            self.assertIn('"kind": "layout_pending"', output.getvalue())
            self.assertNotIn("ZTF_RESULT", output.getvalue())

    def test_source_size_ignores_spaces_formula_and_script_characters(self) -> None:
        il = self.il
        def char(text, size, formula_id=None):
            return il.PdfCharacter(char_unicode=text, pdf_style=il.PdfStyle(font_size=size),
                                   formula_layout_id=formula_id)
        paragraph = il.PdfParagraph(pdf_paragraph_composition=[
            il.PdfParagraphComposition(pdf_line=il.PdfLine(pdf_character=[
                *[char("a", SOURCE_SIZE) for _ in range(5)],
                *[char(" ", 9.96) for _ in range(40)],
                *[char("i", 5.98, 7) for _ in range(20)],
            ])),
            il.PdfParagraphComposition(pdf_formula=il.PdfFormula(
                pdf_character=[char("x", 5.98) for _ in range(30)])),
        ])
        self.assertEqual(self.runner._source_body_font_size(paragraph), SOURCE_SIZE)

    def test_version_number_after_letters_is_kept_together(self):
        from ztf_body_layout import _break_costs
        for text in ("V2.0", "v1.3.4", "Python3.12"):
            units = [SimpleNamespace(is_space=False, is_cannot_appear_in_line_end_punctuation=False)
                     for _ in text]
            costs = _break_costs(text, units)
            self.assertTrue(all(n > 0 for n in costs[1:-1]), (text, costs))

    def test_short_names_references_and_figure_markers_wrap_as_units(self) -> None:
        for atom in ("GOST-Mamba", "DiceLoss", "图 4", "式（12）", "（Milletari et al., 2016）"):
            with self.subTest(atom=atom):
                text = "前文说明前文说明" + atom + "后续正文"
                paragraph = self.paragraph(text, 100, 200, 400)
                document = self.document([paragraph])
                self.engine.typesetting_document(document)
                chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
                start = len("前文说明前文说明")
                atom_chars = chars[start:start + len(atom)]
                self.assertEqual(len({round(c.box.y, 4) for c in atom_chars}), 1)

    def test_wrapped_long_url_keeps_exact_copy_string(self) -> None:
        url = "https://example.org/research/semantic-change/results?model=GOST-Mamba"
        paragraph = self.paragraph(url, 95, 200, 400)
        document = self.document([paragraph])
        self.engine.typesetting_document(document)
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        self.assertEqual("".join(c.char_unicode for c in chars), url)
        self.assertGreater(len({round(c.box.y, 4) for c in chars}), 1)
        for previous, following in itertools.pairwise(chars):
            if abs(previous.box.y - following.box.y) > 0.01:
                self.assertIn(previous.char_unicode, "/?.&#=_-;；")

    def test_inline_math_keeps_glyphs_scripts_and_body_line_spacing(self) -> None:
        il = self.il
        paragraph = self.paragraph("说明正文" * 10, 95, 200, 400)
        formula_chars = []
        for text, x, y, size in (("y", 0, 0, SOURCE_SIZE), ("t", 4, -2, 5.98),
                                 ("i", 7, 8, 5.98)):
            box = il.Box(x, y, x + 4, y + size)
            formula_chars.append(il.PdfCharacter(
                char_unicode=text, pdf_character_id=ord(text), box=box,
                visual_bbox=il.VisualBbox(box=box), xobj_id=-1,
                pdf_style=il.PdfStyle(font_id="math-original", font_size=size),
            ))
        formula = il.PdfFormula(box=il.Box(0, -2, 11, 13.98), pdf_character=formula_chars,
                                x_offset=0, y_offset=0, x_advance=11)
        paragraph.pdf_paragraph_composition.insert(0, il.PdfParagraphComposition(pdf_formula=formula))
        document = self.document([paragraph])
        self.engine.typesetting_document(document)
        chars = [c.pdf_character for c in paragraph.pdf_paragraph_composition]
        for source, output in zip(formula_chars, chars[:3], strict=True):
            self.assertEqual(output.pdf_style.font_id, "math-original")
            self.assertEqual(output.pdf_character_id, source.pdf_character_id)
            self.assertAlmostEqual(output.pdf_style.font_size, source.pdf_style.font_size)
            self.assertAlmostEqual(output.box.y - chars[0].box.y, source.box.y)
        body_lines = sorted({round(c.box.y, 4) for c in chars[3:]}, reverse=True)
        gaps = [first - second for first, second in itertools.pairwise(body_lines)]
        self.assertTrue(all(gap >= SOURCE_SIZE * 1.5 - 0.001 for gap in gaps))
        self.assertTrue(any(abs(gap - SOURCE_SIZE * 1.5) < 0.001 for gap in gaps))


if __name__ == "__main__":
    unittest.main()
