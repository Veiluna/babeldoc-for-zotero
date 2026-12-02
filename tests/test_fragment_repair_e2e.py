"""Integration regression for linked-fragment repair through the real runner.

Run this after the ordinary tests in an environment that has BabelDOC 0.6.4 and
the read-only ``ztest/samples/liu2022/original.pdf`` fixture. Both linked
fragments are on its first physical page:

    python tests/test_fragment_repair_e2e.py

Set ``ZTF_FRAGMENT_REPAIR_PDF`` to the Liu PDF path and
``ZTF_BABELDOC_PYTHON`` to the installed BabelDOC environment's Python path
when either is not in one of the standard locations. Missing inputs fail this
explicitly invoked regression with the expected path in the diagnostic.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import unicodedata
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from mock_openai_server import MockOpenAIHandler, MockOpenAIServer
import mock_openai_server


def _compact(text: str) -> str:
    """Whitespace-free, NFKC-normalized text for comparing PDF output.

    BabelDOC's embedded CJK font maps some glyphs back to compatibility
    ideographs (e.g. 不 extracts as U+F967); NFKC folds them to the
    unified code points the model actually returned.
    """
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


REPO_ROOT = Path(__file__).parents[1]
RUNNER_PATH = REPO_ROOT / "addon" / "content" / "python" / "ztf_babeldoc_runner.py"
_DEFAULT_INPUTS = [
    REPO_ROOT / "ztest" / "samples" / "liu2022" / "original.pdf",
    Path(r"G:\ProgramData\zotero-translate-files\ztest\samples\liu2022\original.pdf"),
]
INPUT_PDF = Path(os.environ["ZTF_FRAGMENT_REPAIR_PDF"]) if os.environ.get(
    "ZTF_FRAGMENT_REPAIR_PDF"
) else next((path for path in _DEFAULT_INPUTS if path.is_file()), _DEFAULT_INPUTS[0])
_PYTHON_CANDIDATES = [
    Path(os.environ["ZTF_BABELDOC_PYTHON"])
    if os.environ.get("ZTF_BABELDOC_PYTHON")
    else Path(""),
    REPO_ROOT / "babeldoc-env" / "python.exe",
    REPO_ROOT.parents[2] / "zotero-translate-files" / "babeldoc-env" / "python.exe",
]
BABELDOC_PYTHON = next((path for path in _PYTHON_CANDIDATES if path.is_file()), None)


class LinkedFragmentRepairIntegrationTest(unittest.TestCase):
    def _run_job(
        self,
        *,
        repair_enabled: bool,
        bad_fragment_repairs: bool = False,
        echo_first_fragment: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, object] | None, list[dict[str, object]], int, str | None, list[str], list[str]]:
        if BABELDOC_PYTHON is None:
            self.fail(
                "BabelDOC Python not found; set ZTF_BABELDOC_PYTHON to the installed environment's python.exe"
            )
        if not INPUT_PDF.is_file():
            self.fail(
                f"Liu fragment-repair PDF not found at {INPUT_PDF}; set ZTF_FRAGMENT_REPAIR_PDF"
            )

        server = MockOpenAIServer(
            ("127.0.0.1", 0),
            MockOpenAIHandler,
            bad_fragments=True,
            bad_fragment_repairs=bad_fragment_repairs,
            echo_first_fragment=echo_first_fragment,
        )
        original_translation = mock_openai_server._synthetic_translation
        target_outputs: dict[str, str] = {}

        def record_translation(source: str, seed: int = 0) -> str:
            """记录原 mock 为目标片段生成的完整译文，供核对最终 PDF。"""
            translated = original_translation(source, seed)
            sources = server.bad_fragment_sources.get(server.bad_fragment_group, {})
            if source in sources.values():
                target_outputs[source] = translated
            return translated

        translation_patch = patch.object(
            mock_openai_server, "_synthetic_translation", record_translation
        )
        translation_patch.start()
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        endpoint = f"http://127.0.0.1:{server.server_address[1]}/v1"

        try:
            with tempfile.TemporaryDirectory(prefix="ztf-fragment-repair-") as temp_name:
                temp_dir = Path(temp_name)
                output_dir = temp_dir / "output"
                working_dir = temp_dir / "work"
                log_path = temp_dir / "job.jsonl"
                environment = os.environ.copy()
                environment.update(
                    {
                        "ZTF_OPENAI_API_KEY": "mock-test-key",
                        "ZTF_MAX_OUTPUT_TOKENS": "8192",
                        "ZTF_MAX_REQUESTS": "20",
                        "ZTF_REPAIR_FAILED": "1" if repair_enabled else "0",
                        "ZTF_TRANSLATE_REFERENCES": "0",
                        "ZTF_JOB_LOG_PATH": str(log_path),
                    }
                )
                command = [
                    str(BABELDOC_PYTHON),
                    str(RUNNER_PATH),
                    "--files",
                    str(INPUT_PDF),
                    "--pages",
                    "1",
                    "--output",
                    str(output_dir),
                    "--working-dir",
                    str(working_dir),
                    "--openai",
                    "--openai-model",
                    "mock-model",
                    "--openai-base-url",
                    endpoint,
                    "--lang-in",
                    "en",
                    "--lang-out",
                    "zh",
                    "--no-dual",
                    "--no-auto-extract-glossary",
                    "--disable-same-text-fallback",
                    "--watermark-output-mode",
                    "no_watermark",
                ]
                completed = subprocess.run(
                    command,
                    cwd=REPO_ROOT,
                    env=environment,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=600,
                    check=False,
                )
                result_match = re.search(
                    r"(?m)^ZTF_RESULT (\{.*\})\s*$", completed.stdout
                )
                result = json.loads(result_match.group(1)) if result_match else None
                records = (
                    [
                        json.loads(line)
                        for line in log_path.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    if log_path.is_file()
                    else []
                )
                text_blocks: list[str] = []
                if result and result.get("mono"):
                    output_pdf = Path(str(result["mono"]))
                    self.assertTrue(output_pdf.is_file(), output_pdf)
                    # ASCII JSON: the child's stdout uses the console code page
                    # (GBK on Chinese Windows), which cannot encode every glyph.
                    # `import fitz` prints a deprecation notice on stdout; use
                    # pymupdf and read only the final line as JSON.
                    extract_script = (
                        "import pymupdf,json,sys; d=pymupdf.open(sys.argv[1]); "
                        "print(json.dumps([b[4] for p in d for b in p.get_text('blocks')]))"
                    )
                    extracted = subprocess.run(
                        [str(BABELDOC_PYTHON), "-c", extract_script, str(output_pdf)],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=60,
                        check=True,
                    ).stdout
                    text_blocks = [
                        _compact(block)
                        for block in json.loads(extracted.strip().splitlines()[-1])
                    ]
                    sources = server.bad_fragment_sources.get(server.bad_fragment_group, {})
                    self.assertTrue(sources.get("first", "").startswith("Network Intrusion Detection systems"))
                    self.assertTrue(sources.get("second", "").startswith("issue ofinaccessibility"))
                return (
                    completed,
                    result,
                    records,
                    server.request_count,
                    server.bad_fragment_group,
                    text_blocks,
                    [target_outputs.get(source, "") for source in
                     server.bad_fragment_sources.get(server.bad_fragment_group, {}).values()],
                )
        finally:
            server.shutdown()
            server_thread.join(timeout=2)
            server.server_close()
            translation_patch.stop()

    def _assert_target_rendered(self, target_outputs, text_blocks) -> None:
        """核对完整译文及不同块的起点；MuPDF 可将一个段落分成多个块。"""
        self.assertEqual(len(target_outputs), 2, target_outputs)
        matching_blocks = []
        for output in target_outputs:
            self.assertTrue(output, "target fragment has no successful translation")
            normalized = _compact(output)
            self.assertIn(normalized, "".join(text_blocks), "complete target fragment missing from PDF")
            matches = [index for index, block in enumerate(text_blocks)
                       if normalized[:16] in block]
            self.assertTrue(matches, "target fragment start missing from PDF")
            matching_blocks.append(matches[0])
        self.assertNotEqual(*matching_blocks, "target fragments must use distinct text boxes")

    def _assert_clean_ledger(self, records) -> None:
        """完整成功使用 success，保留原文并降级交付使用 warning。"""
        finished = [item for item in records if item.get("event") == "job_finished"]
        self.assertEqual(len(finished), 1, finished)
        self.assertEqual(finished[0].get("outcome"), "success", finished)
        summaries = [item for item in records if item.get("event") == "repair_summary"]
        self.assertEqual(len(summaries), 1, summaries)
        self.assertEqual(summaries[0].get("failed_items"), 0, summaries)

    def test_bad_fragment_response_repairs_both_boxes_in_one_bounded_pass(self) -> None:
        completed, result, records, request_count, selected_group, text_blocks, target_outputs = self._run_job(
            repair_enabled=True
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"runner failed\nstdout:\n{completed.stdout[-5000:]}\nstderr:\n{completed.stderr[-5000:]}",
        )
        self.assertIsNotNone(result, completed.stdout[-5000:])
        self.assertTrue(selected_group)
        self.assertTrue(result.get("mono"))
        main_items = [
            record
            for record in records
            if record.get("event") == "item_outcome"
            and record.get("phase") == "main"
            and record.get("fragment_id") == selected_group
            and record.get("outcome") == "needs_repair"
        ]
        repaired_items = [
            record
            for record in records
            if record.get("event") == "item_outcome"
            and record.get("phase") == "repair"
            and record.get("fragment_id") == selected_group
        ]
        self.assertEqual(len(main_items), 2, main_items)
        self.assertEqual(
            len(repaired_items),
            2,
            {
                "repair_records": [record for record in records if record.get("phase") == "repair"],
                "result": result,
                "main_group": [
                    record
                    for record in records
                    if record.get("phase") == "main"
                    and record.get("fragment_id") == selected_group
                ],
                "stdout": completed.stdout[-1500:],
            },
        )
        self.assertTrue(all(item["outcome"] == "repaired" for item in repaired_items))
        self.assertEqual(result["repair_request_count"], 1)
        self.assertLessEqual(result["requests"], result["main_minimum_requests"] + 1)
        self.assertEqual(request_count, result["requests"])
        self._assert_target_rendered(target_outputs, text_blocks)
        self._assert_clean_ledger(records)

        repair_outputs = [item.get("output_preview", "") for item in repaired_items]
        self.assertTrue(all(repair_outputs), repaired_items)
        self.assertEqual(len(set(repair_outputs)), 2, repair_outputs)
        matching_blocks = []
        for repaired_output in repair_outputs:
            snippet = _compact(repaired_output[:16])
            matches = [
                index for index, block in enumerate(text_blocks) if snippet in block
            ]
            self.assertTrue(matches, f"repaired output missing from PDF: {snippet}")
            matching_blocks.append(matches[0])
        self.assertNotEqual(
            matching_blocks[0],
            matching_blocks[1],
            "each fragment repair must be rendered in its own text box",
        )
        compact_pdf_text = "".join(text_blocks)
        for main_item in main_items:
            source = _compact(main_item.get("preview", ""))
            if source:
                self.assertNotIn(source, compact_pdf_text)

    def _assert_split_retry_rescued(self, completed, result, records, request_count,
                                    selected_group, text_blocks, target_outputs) -> None:
        """0.8.0：补译后仍失败的断句组拆成独立片段再译 1 次（#56）。"""
        self.assertEqual(completed.returncode, 0, completed.stderr[-5000:])
        self.assertIsNotNone(result, completed.stdout[-5000:])
        self.assertTrue(text_blocks)
        repair_items = [record for record in records if record.get("event") == "item_outcome"
                        and record.get("phase") == "repair" and record.get("fragment_id") == selected_group]
        self.assertEqual(len(repair_items), 2, repair_items)
        self.assertTrue(all(item.get("outcome") == "repaired" for item in repair_items), repair_items)
        split_events = [record for record in records
                        if record.get("event") == "fragment_group_split_retry"]
        self.assertEqual(len(split_events), 1, split_events)
        self.assertEqual(split_events[0]["item_count"], 2)
        self.assertEqual(split_events[0]["request_count"], 1)
        summary = next(record for record in records if record.get("event") == "repair_summary")
        # 合并补译 1 次 + 拆片段再译 1 次。
        self.assertEqual(summary["repair_request_count"], 2)
        self.assertEqual(summary["failed_items"], 0, summary)
        self.assertEqual(request_count, result["requests"])
        self._assert_target_rendered(target_outputs, text_blocks)
        self._assert_clean_ledger(records)
        for line in completed.stdout.splitlines():
            if line.startswith("ZTF_WARNING "):
                warning = json.loads(line[len("ZTF_WARNING "):])
                self.assertEqual(warning.get("failed_paragraphs"), 0, warning)
        self.assertTrue(
            any(re.search(r"[一-鿿]", block) for block in text_blocks),
            "PDF must contain translated text",
        )

    def test_malformed_repair_response_is_rescued_by_split_retry(self) -> None:
        run = self._run_job(repair_enabled=True, bad_fragment_repairs=True)
        # 合并补译仍返回合并译文 + 空译文；拆成独立片段后再译成功，不再降级。
        self._assert_split_retry_rescued(*run)

    def test_legacy_repair_disabled_still_repairs_the_group(self) -> None:
        completed, result, records, request_count, selected_group, text_blocks, target_outputs = self._run_job(
            repair_enabled=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-5000:])
        self.assertIsNotNone(result, completed.stdout[-5000:])
        self.assertEqual(result["repair_request_count"], 1)
        self.assertEqual(request_count, result["requests"])
        repaired = [record for record in records if record.get("event") == "item_outcome"
                    and record.get("phase") == "repair" and record.get("fragment_id") == selected_group]
        self.assertEqual(len(repaired), 2, repaired)
        self.assertTrue(all(item.get("outcome") == "repaired" for item in repaired))
        self.assertTrue(text_blocks)
        self._assert_target_rendered(target_outputs, text_blocks)
        self._assert_clean_ledger(records)
        # 0.7.0 表格翻译封存：不再产生表头/表体 warning；若仍有警告，只能是
        # 链接等非段落失败提示，failed_paragraphs 必须为 0。
        for line in completed.stdout.splitlines():
            if not line.startswith("ZTF_WARNING "):
                continue
            warning = json.loads(line[len("ZTF_WARNING "):])
            self.assertEqual(warning.get("failed_paragraphs"), 0, warning)
            self.assertNotIn("表头", warning.get("message", ""), warning)

    def test_untranslated_prose_fragment_is_not_a_protected_name(self) -> None:
        run = self._run_job(
            repair_enabled=True, bad_fragment_repairs=True, echo_first_fragment=True,
        )
        records, selected_group = run[2], run[4]
        # 未翻译的正文片段不得被当作受保护名称原样保留。
        main_items = [record for record in records if record.get("event") == "item_outcome"
                      and record.get("phase") == "main" and record.get("fragment_id") == selected_group]
        self.assertFalse(any(item.get("outcome") == "kept_verbatim" for item in main_items), main_items)
        # 主翻译与合并补译都失败后，由拆片段再译救回。
        self._assert_split_retry_rescued(*run)

if __name__ == "__main__":
    unittest.main()
