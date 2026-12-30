"""Regression cases for the scoring contract, separate from PDF extraction."""

from __future__ import annotations

import json
import unittest

if __package__:
    from . import pdf_delivery_score as score
else:
    import pdf_delivery_score as score


def ideal(pages=26):
    return dict(
        pdf="a" * 64,
        source="b" * 64,
        bytes=800_000,
        source_bytes=650_000,
        dual=True,
        source_pages=pages // 2,
        issues=[],
        pages=[dict(page=i + 1, layout=100) for i in range(pages)],
        coverage=dict(expected=60, matched=60, reversed=0),
        links=dict(expected=0, final=0, matched=0, missing=0),
    )


def trial(pages=26):
    return dict(
        status="complete",
        closed=True,
        selected=True,
        active=True,
        focus=True,
        pages=pages,
        first=420,
        zoom=1.2,
        pageMs=[[i, 180, 0] for i in range(2, pages + 1)],
        scroll=[dict(frames=[16] * 60, page=n, moves=[16] * 60, range=400) for n in (1, 5)],
        search={"found": True, "ms": 135, "page": 1},
        selection={"match": True, "chars": 4},
        clicks=[],
    )


def reader():
    return dict(
        status="complete",
        sha="a" * 64,
        fileIntact=True,
        app="10.0",
        readerVersion="1.1",
        rounds=[dict(trial(), trial=i) for i in range(1, 4)],
        startup=startup(),
    )


def startup():
    return dict(
        status="complete",
        sha="a" * 64,
        fileIntact=True,
        app="10.0",
        readerVersion="1.1",
        rounds=[
            dict(
                active=True,
                closed=True,
                focus=True,
                selected=True,
                pages=26,
                trial=i,
                status="complete",
                first=450,
                findAt=1350,
                selection={"match": True},
                search={"found": True, "ms": 170},
                firstVisible=184,
            )
            for i in range(1, 4)
        ],
    )


def run():
    return dict(
        sha="a" * 64,
        source="b" * 64,
        kind="dual",
        status="exported",
        begin=1_000,
        end=41_000,
        count=1,
        warning=None,
    )


def measured_run():
    return dict(run(), importBegin=41200, importDone=41400, bytes=800_000, repair=0,
                app="10.0", version="1.1", originalIntact=True)


def measured_reader():
    raw = reader()
    for r in raw["rounds"]:
        for sample in r["pageMs"]:
            sample[1] = 160
    for r in raw["startup"]["rounds"]:
        r["firstVisible"] = 170
        r["states"] = [dict(ms=800, pages=26, overlayPages=0, ownSetter=True),
                       dict(ms=3700, pages=26, overlayPages=26, ownSetter=False)]
    return raw


class Experience(unittest.TestCase):
    def test_complete_experience_requires_import_and_all_index_measurements(self):
        result = score.experience(ideal(), run=measured_run(), reader=measured_reader())
        self.assertEqual(sum(score.EXPERIENCE.values()), 200)
        self.assertEqual(result["points"], 200)
        self.assertEqual(result["status"], "pass")
        self.assertAlmostEqual(result["elapsed"], 40.4)
        self.assertAlmostEqual(result["translation"], 40)
        self.assertAlmostEqual(result["import_time"], .2)
        missing = score.experience(ideal(), run=run(), reader=reader())
        self.assertIsNone(missing["points"])
        self.assertIn("elapsed", missing["gaps"])
        self.assertIn("index", missing["gaps"])
        self.assertLess(missing["earned"], 180)

    def test_degradation_and_stalls_cannot_be_diluted_by_perfect_pages(self):
        for code in ("degraded", "page_stall", "startup_stall", "link_loss", "unmatched"):
            with self.subTest(code=code):
                info, ui, stamp = ideal(), measured_reader(), measured_run()
                if code == "degraded":
                    stamp.update(warning=dict(degraded=True, failed=1))
                elif code == "page_stall":
                    ui["rounds"][2]["pageMs"][0][1] = 2600
                elif code == "startup_stall":
                    ui["startup"]["rounds"][0]["firstVisible"] = 3100
                elif code == "link_loss":
                    info["links"].update(expected=100, matched=93, final=93, missing=7, internal=0)
                else:
                    info["coverage"]["matched"] -= 1
                result = score.experience(info, run=stamp, reader=ui)
                self.assertIn(code, result["blockers"])
                self.assertLess(result["points"], 180)
                self.assertEqual(result["status"], "fail")

    def test_file_growth_and_import_time_affect_real_score(self):
        doc, stamp = ideal(), measured_run()
        doc["bytes"] = stamp["bytes"] = doc["source_bytes"] + 4 * 1024**2
        stamp["importDone"] += 360000
        outcome = score.experience(doc, run=stamp, reader=measured_reader())
        self.assertLess(outcome["parts"]["size"], 7)
        self.assertLess(outcome["parts"]["elapsed"], 8)
        self.assertEqual(outcome["status"], "fail")

    def test_unresolved_translated_numbers_and_one_collision_require_review(self):
        for problem in ["translated_numeric_loss", "collision", "tight_lines"]:
            doc = ideal()
            doc["issues"].append(dict(code=problem, count=1, page=5, severity="review"))
            outcome = score.experience(doc, run=measured_run(), reader=measured_reader())
            self.assertIn(problem, outcome["review"])
            self.assertNotEqual(outcome["status"], "pass")
            self.assertLess(outcome["points"], 200)

    def test_incomplete_or_wrong_evidence_cannot_earn_import_or_ui_points(self):
        for update in [{"replay":True}, {"originalIntact":False}, {"bytes":1}, {"importBegin":0},
                       {"importDone":-4}, {"kind":"mono"}, {"source":"c"*64}]:
            result = score.experience(ideal(), run=dict(measured_run(), **update), reader=measured_reader())
            self.assertIsNone(result["points"])
            self.assertIn("elapsed", result["gaps"])
        wrong = measured_reader()
        wrong["sha"] = "f"*64
        result = score.experience(ideal(), run=measured_run(), reader=wrong)
        self.assertIsNone(result["points"])
        self.assertIn("reader", result["gaps"])


class Score(unittest.TestCase):
    def test_shared_link_requires_its_actual_hotspot_even_if_another_link_reaches_the_same_page(self):
        a = ideal()
        entry = dict(source=1,target=25,side="shared")
        a["links"].update(expected=1,final=1,matched=1,internal=1,page_starts=[entry],
                          start_rects=[dict(entry,rect=[70,350,98,363])])
        data = reader()
        for r in data["rounds"]:
            r["clicks"]=[dict(source=1,needed=25,half="shared",visible=True,clicked=True,ok=True,
                              target=25,actual=25,destinationVisible=True,pdfCenter=[82,356])]
        self.assertEqual(score.grade(a,reader=data,run=run())["status"],"pass")
        last=data["rounds"][-1]["clicks"][0]
        for v in ([92,256],None,[82,float("nan")]):
            last["pdfCenter"]=v
            result=score.grade(a,reader=data,run=run())
            self.assertIn("navigation",result["gaps"])
            self.assertEqual(result["page_starts"]["confirmed"],2)
        last.update(clicked=False,ok=False,visible=False)
        result=score.grade(a,reader=data,run=run())
        self.assertEqual(result["reader"]["trials"][-1]["clicks"],0)
        self.assertIn("navigation",result["gaps"])
        self.assertNotIn("link_failed",result["blockers"])
        last.update(clicked=True,visible=True,pdfCenter=[82,356],actual=24)
        self.assertIn("link_failed",score.grade(a,reader=data,run=run())["blockers"])

    def test_hundred_with_complete_matching_evidence(self):
        item = score.grade(ideal(), run=run(), reader=reader())
        self.assertEqual(sum(score.WEIGHTS.values()), 100)
        self.assertEqual(item["points"], 100)
        self.assertEqual(item["status"], "pass")
        self.assertFalse(item["gaps"])

    def test_omitted_evidence_has_no_free_points(self):
        a = ideal()
        a["coverage"] = None
        item = score.grade(a)
        self.assertEqual(item["status"], "incomplete")
        self.assertIsNone(item["points"])
        self.assertEqual(item["maximum"], 100)
        self.assertLess(item["earned"], 85)

    def test_wrong_document_replay_or_incomplete_trials_cannot_count(self):
        for change in ({"fileIntact": False}, {"sha": "c" * 64}, {"rounds": [trial()]}):
            item = score.grade(ideal(), reader={**reader(), **change}, run=run())
            self.assertEqual(item["status"], "incomplete")
            self.assertIsNone(item["points"])
        for change in (
            {"sha": "c" * 64},
            {"source": "c" * 64},
            {"count": 0},
            {"end": 900},
            {"kind": "mono"},
            {"replay": True},
            {"status": "failure"},
        ):
            item = score.grade(ideal(), reader=reader(), run={**run(), **change})
            self.assertNotEqual(item["status"], "pass")

    def test_layout_risk_does_not_vanish_in_longer_files(self):
        a = ideal()
        a["issues"] = [dict(code="collision", severity="block", page=2, count=4)]
        defect = score.grade(a, reader=reader(), run=run())
        self.assertEqual(defect["status"], "fail")
        self.assertLess(defect["points"], 90)
        a["issues"] = [dict(code="line_start", severity="review", page=2, count=1)]
        punctuation = score.grade(a, reader=reader(), run=run())
        self.assertLess(punctuation["points"], 99.5)
        self.assertGreaterEqual(punctuation["points"], 90)

    def test_slow_success_still_fails_and_outlier_is_visible(self):
        data = reader()
        data["rounds"][0]["search"]["ms"] = 16955
        item = score.grade(ideal(), reader=data, run=run())
        self.assertEqual(item["status"], "fail")
        self.assertLess(item["points"], 90)
        self.assertIn("search_stall", item["blockers"])
        self.assertEqual(item["reader"]["worst_find"], 16955)

    def test_cold_search_is_required_and_never_averaged_with_warm(self):
        data = reader()
        for row in data["startup"]["rounds"]:
            row.update(firstVisible=18000)
        item = score.grade(ideal(), reader=data, run=run())
        self.assertEqual(item["status"], "fail")
        self.assertEqual(item["startup"]["visible"], 18000)
        self.assertIn("startup_stall", item["blockers"])
        for evidence in (
            None,
            dict(startup(), sha="wrong"),
            dict(startup(), app="older"),
            dict(startup(), rounds=startup()["rounds"][:2]),
        ):
            q = score.grade(ideal(), reader=dict(reader(), startup=evidence), run=run())
            self.assertIn("startup", q["gaps"])
            self.assertEqual(q["status"], "incomplete")

    def test_warm_run_cannot_claim_startup_latency(self):
        for patch in ({"findAt": 22000}, {"pageMs": [[2, 180, 0]]}, {"active": False}):
            data = reader()
            data["startup"]["rounds"][0].update(patch)
            self.assertIn("startup", score.grade(ideal(), reader=data, run=run())["gaps"])

    def test_first_visible_result_does_not_imply_an_index_or_reference_layer(self):
        x = reader()
        q = score.grade(ideal(), reader=x, run=run())["startup"]
        self.assertIsNone(q["indexed"])
        self.assertIsNone(q["annotations"])
        for r in x["startup"]["rounds"]:
            r["states"] = [
                dict(ms=184, pages=1, overlayPages=0, ownSetter=True),
                dict(ms=7450, pages=26, overlayPages=0, ownSetter=True),
                dict(ms=42100, pages=26, overlayPages=21, ownSetter=False),
            ]
        q = score.grade(ideal(), reader=x, run=run())["startup"]
        self.assertEqual((q["visible"], q["indexed"], q["annotations"]), (184, 7450, 42100))
        x["startup"]["rounds"][2]["states"].pop()
        self.assertIsNone(score.grade(ideal(), reader=x, run=run())["startup"]["annotations"])

    def test_ui_rates_are_measured_from_real_arrays(self):
        for target in ("scroll", "turn", "selection", "miss"):
            x = reader()
            for t in x["rounds"]:
                if target == "scroll":
                    t["scroll"][0]["frames"] = ([16, 16, 200]) * 20
                elif target == "turn":
                    t["pageMs"][10][1] = 9000
                    t["p95"] = 1
                elif target == "selection":
                    t["selection"]["match"] = False
                else:
                    t["search"]["found"] = False
            item = score.grade(ideal(), reader=x, run=run())
            self.assertEqual(item["status"], "fail", target)

    def test_out_of_focus_or_invalid_telemetry_not_interpreted_as_success(self):
        for change in (
            {"active": False},
            {"focus": False},
            {"pages": 27},
            {"first": float("nan")},
            {"pageMs": []},
            {"scroll": []},
            {"zoom": 0.5},
        ):
            x = reader()
            x["rounds"][2].update(change)
            item = score.grade(ideal(), reader=x, run=run())
            self.assertEqual(item["status"], "incomplete", change)
            json.dumps(item, allow_nan=False)

    def test_oversize_and_slow_jobs_cost_points_without_affecting_layout(self):
        x = ideal()
        x["bytes"] = 300_000_000
        item = score.grade(x, run={**run(), "end": 3_000_000}, reader=reader())
        self.assertLess(item["points"], 90)
        self.assertEqual(item["parts"]["layout"], score.WEIGHTS["layout"])

    def test_navigation_requires_proof_when_links_are_expected(self):
        a = ideal()
        a["links"].update(expected=1, final=1, matched=1)
        x = reader()
        self.assertEqual(score.grade(a, run=run(), reader=x)["status"], "incomplete")
        for t in x["rounds"]:
            t["clicks"] = [
                dict(source=1, target=3, actual=2, clicked=True, ok=False, destinationVisible=True)
            ]
        failed = score.grade(a, run=run(), reader=x)
        self.assertEqual(failed["status"], "fail")
        self.assertLess(failed["parts"]["navigation"], score.WEIGHTS["navigation"])

    def test_no_network_click_needed_for_external_only_documents(self):
        a = ideal()
        a["links"].update(expected=2, final=2, matched=2, internal=0)
        self.assertEqual(score.grade(a, run=run(), reader=reader())["status"], "pass")

    def test_missing_version_and_duplicate_trials_do_not_prove_repetition(self):
        for kind in ("reader", "startup"):
            for field in ("readerVersion", "trial"):
                data = reader()
                at = data if kind == "reader" else data["startup"]
                if field == "trial":
                    at["rounds"][-1]["trial"] = 1
                else:
                    at.pop(field)
                self.assertIn(kind, score.grade(ideal(), reader=data, run=run())["gaps"])

    def test_page_top_targets_on_both_sides_require_visible_correct_landings(self):
        a = ideal()
        a["links"].update(
            expected=2,
            final=2,
            matched=2,
            internal=2,
            page_starts=[dict(source=1, target=25, side=k) for k in ("en", "zh")],
        )
        sample = reader()
        for r in sample["rounds"]:
            r["clicks"] = [
                dict(
                    source=1,
                    target=25,
                    actual=25,
                    clicked=True,
                    visible=True,
                    ok=True,
                    destinationVisible=True,
                    half="en",
                )
            ]
        self.assertIn("navigation", score.grade(a, reader=sample, run=run())["gaps"])
        for r in sample["rounds"]:
            r["clicks"].append(dict(r["clicks"][0], half="zh"))
        self.assertEqual(score.grade(a, reader=sample, run=run())["status"], "pass")
        sample["rounds"][-1]["clicks"][1].update(actual=24, ok=False)
        bad = score.grade(a, reader=sample, run=run())
        self.assertIn("link_failed", bad["blockers"])
        self.assertEqual(bad["status"], "fail")

    def test_cross_language_destination_can_never_pass_just_on_counts(self):
        a = ideal()
        a["issues"] = [dict(code="link_opposite", page=1, severity="review", count=1)]
        self.assertEqual(score.grade(a, reader=reader(), run=run())["status"], "review")

    def test_bilingual_selection_requires_both_real_pointer_drags_on_each_paired_page(self):
        a, x = ideal(), reader()
        a["selection_pages"] = [2, 6]
        self.assertIn("selection", score.grade(a, reader=x, run=run())["gaps"])
        drag = [
            dict(
                page=i,
                lang=side,
                active=True,
                tool="pointer",
                action="selectText",
                chars=6,
                selectionMatches=True,
                onlyExpected=True,
                opposite=52,
                masked=52,
            )
            for i in (2, 6)
            for side in ("en", "zh")
        ]
        trial_record = dict(
            trial=1,
            active=True,
            focus=True,
            selected=True,
            closed=True,
            pages=26,
            status="complete",
            drag=drag,
        )
        x["selection_checks"] = dict(reader(), rounds=[trial_record])
        result = score.grade(a, reader=x, run=run())
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["parts"]["selection"], 2)
        x["selection_checks"]["readerVersion"] = "wrong"
        self.assertIn("selection", score.grade(a, reader=x, run=run())["gaps"])
        x["selection_checks"]["readerVersion"] = x["readerVersion"]
        drag[0]["onlyExpected"] = False
        q = score.grade(a, reader=x, run=run())
        self.assertEqual(q["status"], "fail")
        self.assertIn("selection_failed", q["blockers"])
        drag[0] = dict(drag[1])
        self.assertIn("selection", score.grade(a, reader=x, run=run())["gaps"])

    def test_degraded_or_unverified_text_cannot_pass(self):
        x = ideal()
        x["coverage"]["matched"] -= 1
        self.assertNotEqual(score.grade(x, run=run(), reader=reader())["status"], "pass")
        x = run()
        x["warning"] = {"degraded": True}
        self.assertEqual(score.grade(ideal(), run=x, reader=reader())["status"], "fail")

    def test_real_formula_warning_requires_inspection_even_when_points_high(self):
        a = ideal()
        a["issues"] = [dict(code="numeric_loss", severity="review", page=10, count=1)]
        item = score.grade(a, reader=reader(), run=run())
        self.assertEqual(item["status"], "review")

    def test_anchor_fallback_penalized_even_when_link_totals_match(self):
        a = ideal()
        a["issues"] = [dict(code="target_fallback", severity="review", page=1, count=2)]
        item = score.grade(a, reader=reader(), run=run())
        self.assertLess(item["parts"]["navigation"], score.WEIGHTS["navigation"])


if __name__ == "__main__":
    unittest.main()
