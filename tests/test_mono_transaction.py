"""真实 PyMuPDF 写盘、回滚和进度转换。"""
import contextlib
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import pymupdf


def _runner():
    path = Path(__file__).resolve().parents[1] / "addon/content/python/ztf_babeldoc_runner.py"
    spec = importlib.util.spec_from_file_location("postprocess_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = _runner()


class MonoTransactionTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.mono = self.dir/"mono.pdf"
        self.source = self.dir/"original.pdf"
        with pymupdf.open() as doc:
            doc.new_page().insert_text((30, 20), "Original")
            doc.save(self.source)
            doc.save(self.mono)
        self.original = self.mono.read_bytes()
        self.state = {"result": str(self.mono)}
        self.events, self.request = [], {}
        self.restore = NS(restore_figure_text_document=lambda *_: {})
        self.clean = NS(clean_duplicate_punctuation_document=lambda *_: {})
        stack.enter_context(patch.object(sys, "argv", ["runner", "--files", str(self.source)]))
        stack.enter_context(patch.object(runner, "_figure_text_helper", return_value=self.restore))
        stack.enter_context(patch.object(runner, "_punctuation_helper", return_value=self.clean))
        stack.enter_context(patch.object(runner, "_write_job_log",
                                        side_effect=lambda state, item, key: self.events.append(item)))

    def run_pipeline(self):
        runner._postprocess_mono(self.state, self.request, "protected")
        with pymupdf.open(self.mono) as doc:
            self.assertFalse(doc.is_repaired)
            self.assertEqual(len(doc), 1)
            return doc[0].get_text()

    @staticmethod
    def add_text(source, target):
        target[0].insert_text((30,40), "Caption")
        return {"restored_labels": 1}

    def test_single_write_closes_once_and_does_not_report_false_error(self):
        self.restore.restore_figure_text_document = self.add_text
        self.assertIn("Caption", self.run_pipeline())
        self.assertEqual(self.request["mono_postprocess_save_count"], 1)
        self.assertEqual([e["event"] for e in self.events], [
            "figure_text_restore", "punctuation_cleanup", "mono_postprocess_summary"])

    def test_unchanged_file_is_not_serialized(self):
        with patch.object(pymupdf.Document, "tobytes", side_effect=AssertionError("redundant copy")):
            self.assertIn("Original", self.run_pipeline())
        self.assertEqual(self.request["mono_postprocess_save_count"], 0)
        self.assertEqual(self.mono.read_bytes(), self.original)
        self.assertFalse([x for x in self.events if x["event"].endswith("_error")])

    def test_optional_step_restores_only_its_own_changes(self):
        self.restore.restore_figure_text_document = self.add_text
        def broken(target, source):
            target[0].insert_text((30,60), "PARTIAL")
            raise ValueError("protected")
        self.clean.clean_duplicate_punctuation_document = broken
        text = self.run_pipeline()
        self.assertIn("Caption", text)
        self.assertNotIn("PARTIAL", text)
        self.assertEqual(self.request["mono_postprocess_save_count"], 1)
        self.assertIn("punctuation_cleanup_error", [e["event"] for e in self.events])
        self.assertTrue(self.request.get("postprocess_warnings"))
        self.assertNotIn("protected", str(self.events))

    def test_failed_atomic_replace_leaves_previous_pdf_and_no_temp(self):
        self.restore.restore_figure_text_document = self.add_text
        with patch.object(runner.os, "replace", side_effect=PermissionError("busy")):
            self.assertNotIn("Caption", self.run_pipeline())
        self.assertEqual(self.request["mono_postprocess_save_count"], 0)
        self.assertTrue(self.request.get("postprocess_warnings"))
        self.assertEqual(self.mono.read_bytes(), self.original)
        self.assertEqual(set(self.dir.iterdir()), {self.mono, self.source})

    def test_required_figure_injection_cannot_degrade_to_missing_artwork(self):
        self.request["figure_background_plans"] = {0: object()}
        helper = NS(was_injected=lambda _: False, inject_backgrounds_document=lambda *a, **kw: 1)
        with patch.object(runner, "_figure_background_helper", return_value=helper), \
             patch.object(runner, "_figure_background_source_pages", return_value=[0]), \
             patch.object(runner.os, "replace", side_effect=PermissionError("busy")):
            self.run_pipeline()
        self.assertFalse(self.state["result"])
        self.assertEqual(self.state["error_kind"], "figure_background")
        self.assertEqual(self.mono.read_bytes(), self.original)

    def test_upstream_finished_reserves_progress_for_postprocessing(self):
        current = 0
        values = []
        for upstream in [0, 23, 55, 48, 99.1, 100, float("nan"), None]:
            current = runner._babeldoc_progress(current, upstream)
            values.append(current)
        self.assertEqual(sorted(values), values)
        self.assertEqual(current, 65)
        self.assertEqual(values[0], 0)
        self.assertGreater(values[2], values[1])


if __name__ == "__main__":
    unittest.main()
