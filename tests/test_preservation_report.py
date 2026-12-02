"""T01/T02 保留原文诊断的白名单、定位及成功/降级报告回归。"""

import contextlib
import io
import json
import logging
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.test_runner_policy import runner


class PreservationReportTests(unittest.TestCase):
    def test_link_locations_survive_both_completion_paths_without_free_text(self):
        stats = {"source": 4, "restored": 1, "unresolved": 2, "unsupported": 1,
                 "unresolved_records": [
                     {"page": 5, "region": [10, 20, 100, 60], "reason": "anchor_ambiguous", "text": "SECRET BODY"},
                     {"page": 7, "reason": "https://SECRET.example/?key=SECRET-KEY"}],
                 "unsupported_records": [
                     {"page": 9, "reason": "external_file_link", "text": "SECRET BODY"}]}
        failures = [{"page": 5, "paragraph": 3, "reason": "排版空间不足，保留原文。"}]
        with patch.object(runner, "_restore_links_after_layout", return_value=stats), \
                patch.object(runner, "_dual_after_layout", return_value={}), \
                patch.object(runner, "_write_job_log"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            runner._finish_degraded_output({}, {"result": "output.pdf"},
                SimpleNamespace(requests=1, planned=1), failures, 2, "", "", "SECRET-KEY")
        degraded = next(json.loads(line.removeprefix("ZTF_WARNING "))
                        for line in output.getvalue().splitlines() if line.startswith("ZTF_WARNING "))

        # 只替换 BabelDOC 执行边界；真实 main 负责完成分支与 stdout 协议。
        import builtins
        import os
        original_import = builtins.__import__
        babeldoc_main = SimpleNamespace()

        def fake_import(name, *args, **kwargs):
            if name == "babeldoc.main":
                return SimpleNamespace(main=babeldoc_main)
            if name == "babeldoc.format.pdf.document_il.midend.il_translator":
                return SimpleNamespace(ILTranslator=type("FakeTranslator", (), {}))
            return original_import(name, *args, **kwargs)

        def cli():
            _, handler = babeldoc_main.create_progress_handler(None)
            handler({"type": "finish", "translate_result": {"mono_pdf_path": "output.pdf"}})

        babeldoc_main.cli = cli
        def complete_normal(decision):
            with patch.dict(os.environ, {"ZTF_OPENAI_API_KEY": "SECRET-KEY", "ZTF_JOB_LOG_PATH": ""}), \
                    patch.object(sys, "argv", ["runner.py", "--no-dual"]), \
                    patch("builtins.__import__", side_effect=fake_import), \
                    patch.object(runner, "babeldoc_version_error", return_value=None), \
                    patch.object(runner, "_timing_lifecycle", return_value=contextlib.nullcontext()), \
                    patch.object(runner, "_figure_background_lifecycle", return_value=contextlib.nullcontext()), \
                    patch.object(runner.TranslationPolicy, "instrument"), \
                    patch.object(runner.TranslationPolicy, "decision", return_value=decision), \
                    patch.object(runner, "_install_min_request_patches"), \
                    patch.object(runner, "_configure_logging"), \
                    patch.object(runner, "_install_synchronous_log_capture"), \
                    patch.object(runner.multiprocessing, "set_start_method"), \
                    patch.object(runner, "_postprocess_mono"), \
                    patch.object(runner, "_restore_links_after_layout", return_value=stats), \
                    patch.object(runner, "_dual_after_layout", return_value={}), \
                    patch.object(runner, "_write_job_log") as write, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(runner.main(), 0)
            event = next(json.loads(line.removeprefix("ZTF_WARNING "))
                         for line in output.getvalue().splitlines() if line.startswith("ZTF_WARNING "))
            self.assertEqual(next(call.args[1]["outcome"] for call in write.call_args_list
                                 if call.args[1].get("event") == "job_finished"), "warning")
            return event

        normal = complete_normal({"kind": "warning", "failed_paragraphs": 1,
                                  "message": "第 5 页段落 3 保留原文。"})
        link_only = complete_normal(None)
        self.assertEqual(link_only["links_unresolved"], 2)
        self.assertEqual(link_only["failed_paragraphs"], 0)
        for event in (degraded, normal, link_only):
            if event is not link_only:
                self.assertIn("保留原文", event["message"])
            self.assertIn("2 个未能在译文中定位", event["message"])
            self.assertIn("第 5 页：anchor_ambiguous", event["message"])
            self.assertIn("第 7 页：unclassified", event["message"])
            self.assertIn("第 9 页：external_file_link", event["message"])
            self.assertEqual(event["links_unresolved"], 2)
            self.assertEqual(event["links_unsupported"], 1)
            self.assertNotIn("SECRET", json.dumps(event))
            self.assertNotIn("https://", json.dumps(event))
            report = event["link_warning"]
            self.assertEqual((report["source"], report["unresolved"], report["unsupported"]), (4, 2, 1))
            self.assertEqual(report["records"], [
                {"kind": "unresolved", "page": 5, "region": [10, 20, 100, 60], "reason": "anchor_ambiguous", "count": 1},
                {"kind": "unresolved", "page": 7, "reason": "unclassified", "count": 1},
                {"kind": "unsupported", "page": 9, "reason": "external_file_link", "count": 1},
            ])
            self.assertEqual(report["omitted"], 0)
        result = runner._result_payload({}, {}, SimpleNamespace(requests=1, planned=1), "", stats, {})
        self.assertEqual(result["link_warning"], link_only["link_warning"])

    def test_link_report_bounds_details_and_rejects_invalid_values(self):
        stats = {"source": 50, "unresolved": 50, "unsupported": True,
                 "error": "https://SECRET.example/private", "mapping_error": "SECRET KEY",
                 "unresolved_records": [{"page": 5, "reason": "target_anchor_not_found",
                     "region": [10, 20, 100, 60], "text": "SECRET BODY"}] * 50}
        report = runner._safe_link_warning(stats)
        self.assertEqual(len(report["records"]), 20)
        self.assertEqual(report["omitted"], 30)
        self.assertEqual(report["unsupported"], 0)
        self.assertEqual(report["error"], "restore_error")
        self.assertLess(len(json.dumps(report)), 4000)
        report = runner._safe_link_warning({"unresolved": 3, "unresolved_records": [
            {"page": True, "reason": "SECRET", "region": [1, 2, 3, float("nan")]},
            {"page": "5", "reason": "anchor_not_found", "region": [3, 2, 1, 4]},
            {"page": -1, "reason": "anchor_not_found", "region": [1, 2, 3, "4"]}]})
        self.assertTrue(all(set(item) == {"kind", "reason", "count"} for item in report["records"]))
        self.assertNotIn("SECRET", json.dumps(report) + runner._link_warning_message(stats))
        self.assertIsNone(runner._safe_link_warning({"source": True, "unresolved": "50"}))

    def test_bounded_link_report_keeps_each_pages_known_region(self):
        stats = {"source": 102, "unresolved": 102, "unresolved_records": [
            *[{"page": 1, "reason": "anchor_ambiguous"}] * 100,
            {"page": 1, "reason": "anchor_ambiguous", "region": [1, 2, 30, 40]},
            {"page": 5, "reason": "anchor_not_found_region", "region": [40.584, 622.076, 78.128, 629.508]},
        ]}
        report = runner._safe_link_warning(stats)
        self.assertEqual(len(report["records"]), 20)
        self.assertEqual(report["omitted"], 82)
        self.assertEqual(report["records"][0]["region"], [1, 2, 30, 40])
        self.assertEqual(report["records"][1]["page"], 5)
        self.assertEqual(report["records"][1]["region"], [40.584, 622.076, 78.128, 629.508])

    def test_body_overflow_capture_export_deduplicates_and_rejects_unsafe_fields(self):
        first = {"event": "body_layout_overflow", "reason": "insufficient_column_space",
                 "page": 5, "paragraph": 12, "region": [10, 20, 100, 60],
                 "overflow_pt": 12.375, "axis": "vertical"}
        second = {**first, "paragraph": 13, "overflow_pt": 2.25, "axis": "horizontal"}
        invalid = [{**first, key: value} for key, values in {
            "page": [0, True], "paragraph": [0, True, None],
            "region": [[1, 2, 3, float("nan")], [3, 2, 1, 4], None],
            "overflow_pt": [0, -1, float("inf"), float("nan"), True, "12"],
            "axis": ["diagonal", None], "reason": ["SECRET reason"],
        }.items() for value in values]
        with tempfile.TemporaryDirectory() as directory:
            state = {"job_log_path": str(Path(directory) / "job.jsonl")}
            policy = runner.TranslationPolicy()
            root = logging.getLogger()
            old_handlers, old_level = root.handlers[:], root.level
            try:
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    runner._configure_logging("SECRET-KEY", policy, state)
                    for value in [first, {**first, "overflow_pt": 14}, second, *invalid]:
                        logging.getLogger("ztf_body_layout").warning(json.dumps({
                            **value, "body": "SECRET BODY", "path": "SECRET PATH",
                            "paragraph_start": "SECRET credential", "status": "source_preserved"}))
            finally:
                root.handlers[:], root.level = old_handlers, old_level
            expected = [{**item, "count": 1, "status": "pending_confirmation"}
                        for item in (first, second)]
            self.assertEqual(state["preservation_warnings"], expected)
            self.assertEqual(len(Path(state["job_log_path"]).read_text().splitlines()), 2)
            # 导出时也清理旁路写入的旧状态，正常与降级结果使用相同安全数据。
            state["preservation_warnings"] += [first, *invalid]
            budget = SimpleNamespace(requests=1, planned=1)
            result = runner._result_payload({}, state, budget, "", {}, {})
            self.assertEqual(result["preservation_warnings"], expected)
            with patch.object(runner, "_restore_links_after_layout", return_value={}), \
                    patch.object(runner, "_dual_after_layout", return_value={}), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                runner._finish_degraded_output(state, {"result": "output.pdf"}, budget, [], 1, "", "", "")
            payloads = [json.loads(line.split(" ", 1)[1]) for line in output.getvalue().splitlines()
                        if line.startswith(("ZTF_RESULT ", "ZTF_PROGRESS "))]
            self.assertEqual([p["preservation_warnings"] for p in payloads
                              if "preservation_warnings" in p], [expected])
            finished = next(json.loads(line) for line in Path(state["job_log_path"]).read_text().splitlines()
                            if json.loads(line).get("event") == "job_finished")
            self.assertEqual(finished["preservation_warnings"], expected)
            self.assertNotIn("SECRET", stderr.getvalue() + json.dumps(result)
                             + output.getvalue() + Path(state["job_log_path"]).read_text())
            self.assertIsNone(runner._preservation_warning(logging.makeLogRecord({
                "name": "ztf_inline_formulas", "msg": json.dumps(first)}), ""))

    def test_reason_allowlists_and_both_locales_agree(self):
        root = Path(__file__).resolve().parents[1]
        for module in ("runner", "queue"):
            source = (root / f"addon/content/modules/{module}.js").read_text(encoding="utf-8")
            literals = re.search(r"var reasons = new Set\((\[.*?\])\);", source, re.DOTALL)[1]
            reasons = re.findall(r'"([a-z_]+)"', literals)
            self.assertEqual(set(reasons), runner._PRESERVATION_REASONS)
            literals = re.search(r"var linkReasons = new Set\((\[.*?\])\);", source, re.DOTALL)[1]
            self.assertEqual(set(re.findall(r'"([a-z_]+)"', literals)), runner._LINK_WARNING_REASONS)
        for locale in ("zh-CN", "en-US"):
            resource = (root / f"addon/locale/{locale}/babeldoc-for-zotero.ftl").read_text(encoding="utf-8")
            for code in [*runner._PRESERVATION_REASONS, "unclassified", "status_layout_preserved",
                         "status_source_preserved", "status_pending_confirmation"]:
                self.assertIn("babeldoc-for-zotero-preservation-" + code.replace("_", "-") + " = ", resource)
            for code in [*runner._LINK_WARNING_REASONS, "unclassified", "mapping_error"]:
                self.assertIn("babeldoc-for-zotero-link-warning-" + code.replace("_", "-") + " = ", resource)

    def test_real_helper_logger_path_is_captured_once_and_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            state = {"job_log_path": str(Path(directory) / "job.jsonl")}
            policy = runner.TranslationPolicy()
            root = logging.getLogger()
            old_handlers, old_level = root.handlers[:], root.level
            try:
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    runner._configure_logging("SECRET-KEY", policy, state)
                    helper = runner._load_helper("ztf_figure_text")
                    import pymupdf
                    with pymupdf.open() as document:
                        for _ in range(5):
                            document.new_page()
                        helper._diagnostic(document[4], pymupdf.Rect(10, 20, 100, 60),
                                           "unconfirmed_text_band")
                    message = json.dumps({"event": "formula_source_preserved", "page": 5,
                        "reason": "ambiguous_prose_ownership", "count": 179,
                        "paragraph_start": "SECRET-KEY Bearer token-value " + "source " * 30,
                        "body": "FULL BODY MUST NOT APPEAR"})
                    record = logging.makeLogRecord({"name": "ztf_inline_formulas", "msg": message,
                                                    "levelno": logging.WARNING})
                    logging.getLogger("ztf_inline_formulas").handle(record)
                    policy.handle(record)
                    for name, event in [("untrusted", "formula_source_preserved"),
                                        ("ztf_inline_formulas", "formula_source_unresolved")]:
                        policy.handle(logging.makeLogRecord({"name": name,
                            "msg": json.dumps({"event": event, "page": 5}), "levelno": 30}))
            finally:
                root.handlers[:], root.level = old_handlers, old_level
            warnings = state["preservation_warnings"]
            self.assertEqual(len(warnings), 2)
            self.assertEqual(warnings[0]["page"], 5)
            self.assertEqual(warnings[0]["region"], [10, 20, 100, 60])
            self.assertEqual(warnings[1]["count"], 1)
            self.assertEqual(warnings[1]["status"], "pending_confirmation")
            self.assertNotIn("paragraph_start", warnings[1])
            log = Path(state["job_log_path"]).read_text(encoding="utf-8")
            for secret in ["SECRET-KEY", "token-value", "FULL BODY", '"body"']:
                self.assertNotIn(secret, log)
                self.assertNotIn(secret, stderr.getvalue())
            self.assertEqual(len(log.splitlines()), 2)

    def test_result_and_degraded_completion_keep_same_report(self):
        warnings = [{"event": "formula_source_preserved", "page": 5, "count": 1,
                     "status": "source_preserved", "reason": "unsupported_prose_style",
                     "paragraph": 3, "region": [10, 20, 100, 60]}]
        state = {"result": "output.pdf"}
        requests = {"preservation_warnings": warnings}
        budget = SimpleNamespace(requests=1, planned=1)
        self.assertEqual(runner._result_payload(state, requests, budget, "", {}, {})[
            "preservation_warnings"], warnings)
        with patch.object(runner, "_restore_links_after_layout", return_value={}), \
                patch.object(runner, "_dual_after_layout", return_value={}), \
                patch.object(runner, "_write_job_log") as write, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            runner._finish_degraded_output(requests, state, budget, [], 1, "", "", "")
        finished = next(call.args[1] for call in write.call_args_list
                        if call.args[1].get("event") == "job_finished")
        self.assertEqual(finished["preservation_warnings"], warnings)
        result = next(json.loads(line.removeprefix("ZTF_RESULT "))
                      for line in output.getvalue().splitlines() if line.startswith("ZTF_RESULT "))
        self.assertEqual(result["preservation_warnings"], warnings)

    def test_legacy_state_is_sanitized_on_normal_and_degraded_exports(self):
        values = [{"event": "formula_source_preserved", "page": 5,
                   "reason": "unsupported_prose_style", "paragraph_start": "SECRET credential",
                   "path": "SECRET path", "status": "source_preserved"}]
        requests = {"preservation_warnings": values}
        budget = SimpleNamespace(requests=1, planned=1)
        normal = runner._result_payload({}, requests, budget, "", {}, {})
        with patch.object(runner, "_restore_links_after_layout", return_value={}), \
                patch.object(runner, "_dual_after_layout", return_value={}), \
                patch.object(runner, "_write_job_log") as write, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            runner._finish_degraded_output(requests, {"result": "output.pdf"}, budget, [], 1, "", "", "")
        self.assertEqual(len(normal["preservation_warnings"]), 1)
        logged = [call.args[1] for call in write.call_args_list]
        self.assertNotIn("SECRET", json.dumps(normal) + output.getvalue() + json.dumps(logged))

    def test_distinct_region_reasons_are_not_merged(self):
        policy = runner.TranslationPolicy()
        state = {}
        policy.preservation_state = state
        for reason in ["row_target_occupied", "label_target_occupied", "future_reason_a", "future_reason_b"]:
            policy.handle(logging.makeLogRecord({"name": "ztf_figure_text", "levelno": 30,
                "msg": json.dumps({"event": "figure_text_preserved", "page": 5,
                                   "region": [1, 2, 3, 4], "reason": reason})}))
        self.assertEqual(len(state["preservation_warnings"]), 4)

    def test_known_reasons_statuses_and_numeric_locations(self):
        cases = [
            ("ztf_figure_text", "figure_text_preserved", "label_target_outside_figure", "layout_preserved"),
            ("ztf_figure_text", "figure_text_preserved", "region_write_failed_rolled_back", "layout_preserved"),
            ("ztf_figure_text", "figure_text_preserved", "region_rollback_failed", "pending_confirmation"),
            ("ztf_inline_formulas", "formula_source_pending", "explicit_formula_ownership", "pending_confirmation"),
            ("ztf_inline_formulas", "formula_source_preserved", "unsupported_prose_style", "source_preserved"),
        ]
        for name, event, reason, status in cases:
            with self.subTest(reason=reason):
                item = runner._preservation_warning(logging.makeLogRecord({"name": name,
                    "msg": json.dumps({"event": event, "page": 5, "paragraph": 2,
                        "region": [10, 20, 100, 60], "reason": reason,
                        "paragraph_start": "custom-long-password SECRET", "count": 99})}), "")
                self.assertIsNotNone(item)
                self.assertEqual(item["reason"], reason)
                self.assertEqual(item["status"], status)
                self.assertEqual(item["paragraph"], 2)
                self.assertEqual(item["region"], [10, 20, 100, 60])
                self.assertNotIn("paragraph_start", item)

    def test_pending_and_legacy_text_never_reach_logs_or_protocol(self):
        secret = "unlabelled-custom-credential-" + "private" * 20
        with tempfile.TemporaryDirectory() as directory:
            state = {"job_log_path": str(Path(directory) / "job.jsonl")}
            policy = runner.TranslationPolicy()
            root = logging.getLogger()
            old_handlers, old_level = root.handlers[:], root.level
            try:
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    runner._configure_logging(secret, policy, state)
                    for event, reason in [("formula_source_pending", "mixed_prose_composition"),
                                          ("formula_source_preserved", "unsupported_prose_character")]:
                        logging.getLogger("ztf_inline_formulas").warning(json.dumps({
                            "event": event, "page": 5, "paragraph": True,
                            "reason": reason, "paragraph_start": secret[:40],
                            "body": secret, "region": [1, 2, 3, float("nan")]}))
            finally:
                root.handlers[:], root.level = old_handlers, old_level
            warnings = state["preservation_warnings"]
            self.assertEqual(len(warnings), 2)
            self.assertEqual([item["status"] for item in warnings],
                             ["pending_confirmation", "source_preserved"])
            for item in warnings:
                self.assertNotIn("paragraph", item)
                self.assertNotIn("region", item)
            payload = runner._result_payload({}, state, SimpleNamespace(requests=1, planned=1), "", {}, {})
            text = json.dumps(payload) + stderr.getvalue() + Path(state["job_log_path"]).read_text()
            self.assertNotIn(secret[:40], text)
            self.assertNotIn("paragraph_start", text)


if __name__ == "__main__":
    unittest.main()
