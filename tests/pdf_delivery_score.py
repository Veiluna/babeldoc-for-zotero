"""Score a delivery audit, a matching run record and three visible Zotero trials.

python tests/pdf_delivery_score.py audit.json --run run.json --reader reader.json --startup early.json
Missing measurements stay unknown. This is a PDF usability score, not a semantic
translation grade or a claim of stability across independent translations.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
from statistics import median


WEIGHTS = {
    "layout": 40,
    "science": 15,
    "coverage": 13,
    "navigation": 5,
    "reader": 12,
    "selection": 2,
    "startup": 2,
    "size": 4,
    "elapsed": 7,
}
THRESHOLD = 90

# Usability profile. The original 100-point contract remains available for
# longitudinal comparisons. Do not compare its points to this profile directly.
EXPERIENCE = {
    "layout": 48, "coverage": 32, "science": 26, "navigation": 12, "selection": 5,
    "size": 12, "elapsed": 28, "reader": 25, "startup": 7, "index": 5,
}
EXPERIENCE_THRESHOLD = 180


def _positive(x):
    return type(x) in (float, int) and math.isfinite(x) and x > 0


def _utility(x, good, bad):
    """Full credit through good, none at bad, linear interpolation between."""
    return max(0.0, min(1.0, (bad - x) / (bad - good)))


def _quality(report, weights):
    """One bad page matters. Other pages add a smaller penalty for recurrence."""
    by_page = defaultdict(float)
    for flag in report["issues"]:
        severity = flag["severity"]
        value = weights.get(flag["code"], 0)
        if not value:
            continue
        loss = 1.0 if severity == "block" else value * min(2, 1 + 0.18 * (flag["count"] - 1))
        n = flag.get("page")
        by_page[n] = min(1.0, by_page[n] + loss)
    if not by_page:
        return 1.0
    worst = max(by_page.values())
    average = min(1.0, sum(by_page.values()) / max(1, len(report["pages"])))
    return 1 - 0.7 * worst - 0.3 * average


def _trial(r, pages, has_links):
    if (
        r.get("status") != "complete"
        or not all(r.get(k) is True for k in ("active", "selected", "closed", "focus"))
        or r.get("pages") != pages
        or r.get("zoom") != 1.2
        or not _positive(r.get("first"))
    ):
        return None
    timings = r.get("pageMs")
    if not isinstance(timings, list) or len(timings) != pages - 1:
        return None
    times = []
    for n, sample in enumerate(timings, 2):
        if not (
            isinstance(sample, list) and len(sample) >= 2 and sample[0] == n and _positive(sample[1])
        ):
            return None
        times.append(sample[1])
    scroll = r.get("scroll") or []
    if not scroll or any(
        not _positive(s.get("range"))
        or len(s.get("moves") or []) < 45
        or len(s.get("frames") or []) < 45
        for s in scroll
    ):
        return None
    frames = [ms for s in scroll for ms in s["frames"]]
    if not all(_positive(ms) for ms in frames):
        return None
    select = r.get("selection")
    search = r.get("search")
    selected = bool(select and select.get("match") is True and _positive(select.get("chars")))
    if selected and (not search or not _positive(search.get("ms"))):
        return None
    hits = (r.get("clicks") or []) if has_links else []
    if has_links and not hits:
        return None
    if any(
        h.get("ok") is True
        and (
            not h.get("destinationVisible")
            or h.get("clicked") is not True
            or h.get("visible") is not True
            or not _positive(h.get("target"))
            or h["target"] > pages
            or h.get("target") != h.get("actual")
        )
        for h in hits
    ):
        return None

    def p95(values):
        return sorted(values)[math.ceil(0.95 * len(values)) - 1]

    return dict(
        first=r["first"],
        times=times,
        selected=selected,
        found=bool(search and search.get("found")),
        find=search.get("ms") if search else None,
        clicks=sum(h.get("clicked") is True for h in hits),
        untested=sum(h.get("clicked") is not True for h in hits),
        destinations=sum(h.get("ok") is True for h in hits),
        median=median(times) if times else None,
        p95=p95(times) if times else None,
        maximum=max(times, default=None),
        slow_page=times.index(max(times)) + 2 if times else None,
        long_turns=sum(v >= 1000 for v in times),
        frames=len(frames),
        frame95=p95(frames),
        slow_frames=sum(v >= 50 for v in frames),
        worst_frame=max(frames),
    )


def _matching(report, raw, base=None):
    if not (
        raw
        and raw.get("sha") == report.get("pdf")
        and raw.get("fileIntact") is True
        and raw.get("status") == "complete"
        and raw.get("app")
        and raw.get("readerVersion")
    ):
        return False
    if base is not None and any(base.get(k) != raw[k] for k in ("app", "readerVersion")):
        return False
    ids = [r.get("trial") for r in raw.get("rounds", ())]
    return all(type(v) is int and v > 0 for v in ids) and len(set(ids)) == len(ids)


def _page_starts(report, reader, blockers):
    """A centered target can be visible but still leave the wrong page selected."""
    expected = {(x["source"], x["target"], x["side"]) for x in report["links"].get("page_starts", [])}
    if not expected:
        return None
    rects = defaultdict(list)
    for item in report["links"].get("start_rects", ()):
        rects[item["source"],item["target"],item["side"]].append(item["rect"])

    def on_link(key,hit):
        if "start_rects" not in report["links"]:
            return True
        center=hit.get("pdfCenter")
        if not (isinstance(center,list) and len(center)==2
                and all(type(n) in (float,int) and math.isfinite(n) for n in center)):
            return False
        x,y=center
        return any(left<=x<=right and bottom<=y<=top for left,bottom,right,top in rects[key])

    raw = (reader or {}).get("link_checks", reader)
    tested = confirmed = rounds = 0
    if _matching(report, raw, reader):
        for r in raw.get("rounds", ()):
            if (
                r.get("status") != "complete"
                or r.get("pages") != len(report["pages"])
                or not all(r.get(k) is True for k in ("active", "selected", "closed", "focus"))
            ):
                continue
            passed = set()
            for h in r.get("clicks", []):
                key = h.get("source"), h.get("needed", h.get("target")), h.get("half")
                if (key not in expected or h.get("clicked") is not True
                        or h.get("visible") is not True or not on_link(key,h)):
                    continue
                tested += 1
                if (
                    h.get("ok") is True
                    and h.get("destinationVisible") is True
                    and h.get("target") == h.get("actual") == key[1]
                ):
                    confirmed += 1
                    passed.add(key)
                else:
                    blockers.add("link_failed")
            rounds += passed == expected
    return dict(targets=len(expected), tested=tested, confirmed=confirmed, rounds=rounds)


def _selection(report, reader, blockers):
    """An ordinary text range does not exercise Zotero's cross-column drag hooks."""
    needed = {(n, lang) for n in report.get("selection_pages", []) for lang in ("en", "zh")}
    if not needed:
        return None
    raw = (reader or {}).get("selection_checks")
    passed, failed = set(), set()
    if _matching(report, raw, reader):
        for r in raw.get("rounds", []):
            if (
                r.get("status") != "complete"
                or r.get("pages") != len(report["pages"])
                or not all(r.get(k) is True for k in ("active", "selected", "closed", "focus"))
            ):
                continue
            for hit in r.get("drag", []):
                key = hit.get("page"), hit.get("lang")
                if key not in needed or hit.get("active") is not True or hit.get("tool") != "pointer":
                    continue
                if (
                    hit.get("action") == "selectText"
                    and _positive(hit.get("chars"))
                    and hit.get("selectionMatches") is True
                    and hit.get("onlyExpected") is True
                    and _positive(hit.get("opposite"))
                    and hit.get("masked") == hit["opposite"]
                ):
                    passed.add(key)
                else:
                    failed.add(key)
    if failed:
        blockers.add("selection_failed")
    return dict(
        required=len(needed),
        passed=len(passed - failed),
        failed=len(failed),
        missing=len(needed - passed - failed),
    )


def _reader(report, raw, blockers):
    if not _matching(report, raw):
        return None
    rounds = raw.get("rounds") or []
    if len(rounds) < 3:
        return None
    links = report["links"]
    trials = [
        _trial(r, len(report["pages"]), links.get("internal", links["expected"]) > 0) for r in rounds
    ]
    if not all(trials):
        return None

    def mid(key):
        return median(t[key] for t in trials)

    if not all(t["selected"] for t in trials):
        blockers.add("selection_failed")
    if not all(t["found"] for t in trials):
        blockers.add("search_failed")
    if any(t["destinations"] < t["clicks"] for t in trials):
        blockers.add("link_failed")
    worst = max((t["find"] for t in trials if t["find"] is not None), default=None)
    finds = [t["find"] for t in trials if t["found"] and t["find"] is not None]
    find = median(finds) if finds else None
    if (worst is not None and worst >= 5000) or (find is not None and find >= 2000):
        blockers.add("search_stall")
    if max(t["first"] for t in trials) >= 8000:
        blockers.add("open_stall")
    turns = []
    for t in trials:
        if t["p95"] is None:
            # A one-page sample can be opened and scrolled, but never turned.
            continue
        if t["maximum"] >= 5000 or t["p95"] >= 3000:
            blockers.add("page_stall")
        turns.append(
            2 * _utility(t["median"], 200, 1500)
            + 2 * _utility(t["p95"], 500, 3000)
            + _utility(t["maximum"], 1000, 5000)
        )
    slow = sum(t["slow_frames"] for t in trials)
    frames = sum(t["frames"] for t in trials)
    if slow / frames >= 0.05 or any(t["worst_frame"] >= 500 for t in trials):
        blockers.add("scroll_stall")
    find_score = 0
    if find is not None:
        find_score = 1.5 * _utility(find, 250, 2000) + 0.5 * _utility(worst, 500, 5000)
    total = (
        find_score
        + 2 * _utility(mid("first"), 750, 3500)
        + (median(turns) if turns else 0)
        + 2 * _utility(mid("frame95"), 21, 55)
        + _utility(slow / frames, 0.003, 0.05)
    )
    return dict(
        trials=trials,
        first=mid("first"),
        p50=mid("median") if turns else None,
        p95=mid("p95") if turns else None,
        worst_find=worst,
        find=find,
        long_turns=sum(t["long_turns"] for t in trials),
        slow_frames=slow,
        frames=frames,
        points=total,
        version=raw.get("app"),
    )


def _startup(report, reader, blockers):
    """Time to first visible match before scrolling. A normal search can hide a long initialization."""
    raw = (reader or {}).get("startup")
    if not _matching(report, raw, reader) or len(raw.get("rounds", ())) < 3:
        return None
    values = []
    indexed, annotations = [], []
    for r in raw["rounds"]:
        if (
            r.get("pages") != len(report["pages"])
            or r.get("status") != "complete"
            or not all(r.get(k) is True for k in ("active", "focus", "selected", "closed"))
            or not all(_positive(r.get(k)) for k in ("first", "findAt"))
            or r.get("pageMs")
            or not 0 <= r["findAt"] - r["first"] <= 3000
        ):
            return None
        if not (r.get("selection") or {}).get("match") or not (r.get("search") or {}).get("found"):
            blockers.add("search_failed")
            return dict(visible=None, indexed=None, annotations=None, values=[], points=0)
        t = r.get("firstVisible")
        if not _positive(t):
            return None
        values.append(t)
        # Polling reports the first observation, which can be later than the
        # actual event. Neither time is the latency of the first visible hit.
        states = [s for s in r.get("states", []) if _positive(s.get("ms"))]
        indexed.append(next((s["ms"] for s in states if s.get("pages") == r["pages"]), None))
        annotations.append(
            next(
                (
                    s["ms"]
                    for s in states
                    if s.get("ownSetter") is False and _positive(s.get("overlayPages"))
                ),
                None,
            )
        )
    typical, worst = median(values), max(values)
    if typical >= 2000 or worst >= 5000:
        blockers.add("startup_stall")
    return dict(
        visible=typical,
        values=values,
        indexed=median(indexed) if all(indexed) else None,
        annotations=median(annotations) if all(annotations) else None,
        points=1.5 * _utility(typical, 250, 2000) + 0.5 * _utility(worst, 500, 5000),
    )


def grade(report, *, run=None, reader=None):
    """Never infer missing real-time measurements from a render microbenchmark."""
    blockers = {i["code"] for i in report["issues"] if i["severity"] == "block"}
    open_ok = bool(report.get("pages")) and "unreadable" not in blockers
    parts = dict.fromkeys(WEIGHTS)
    if open_ok:
        parts["layout"] = (
            18
            * _quality(
                report, dict(collision=0.40, folio_overlap=1, cross_layer_ink=1, vertical_intrusion=1,
                             invisible=0.40, clipped=0.40, blank=1, placeholder=1)
            )
            + 9 * _quality(report, dict(small_body=0.45, tight_lines=0.35))
            + 7
            * _quality(
                report, dict(line_start=0.22, punctuation=0.22, orphan_suffix=0.45,
                             orphan_result=0.25, title_duplicate=1)
            )
            + 6
            * _quality(
                report,
                dict(
                    paragraph_gap=0.055,
                    split_fallback=0.5,
                    page_geometry=0.5,
                    split_order=1,
                    text_layer=1,
                    text_order=0.10,
                ),
            )
        )
        parts["science"] = 9 * _quality(
            report,
            dict(
                numeric_loss=0.24,
                numeric_copy=0.09,
                repeated_relation=0.50,
                new_unknown=0.28,
                font_copy=0.025,
                formula_shift=0.50,
            ),
        ) + 6 * _quality(
            report,
            dict(
                image_loss=0.85,
                table_header=1,
                header_text=0.28,
                table_cell=1,
                table_value=0.35,
                table_missing=0.8,
            ),
        )
        links = report["links"]
        rate = links["matched"] / links["expected"] if links["expected"] else float(not links["final"])
        parts["navigation"] = 3 * rate + 2 * _quality(
            report,
            dict(
                link_invalid=0.50,
                link_duplicate=0.35,
                link_text=0.5,
                link_extra=0.05,
                link_opposite=0.55,
                anchor_unresolved=0.20,
                target_fallback=0.12,
                outline=0.75,
                labels=0.3,
            ),
        )
        if links["expected"] and rate < 0.90:
            blockers.add("link_loss")
        budget = (
            report["source_bytes"] * (2 if report["dual"] else 1)
            + (2 if report["dual"] else 1.5) * 2**20
        )
        parts["size"] = 4 * _utility(report["bytes"] / budget, 1, 2.5)
        evidence = report.get("coverage")
        if evidence and evidence.get("expected"):
            n = evidence["expected"]
            parts["coverage"] = 11 * evidence["matched"] / n + 2 * (1 - evidence["reversed"] / n)
            if evidence["matched"] != n:
                blockers.add("unmatched")
    ui = _reader(report, reader, blockers) if open_ok else None
    isolation = _selection(report, reader, blockers) if open_ok else None
    if ui and ui["p95"] is not None:
        parts["reader"] = ui["points"]
        selected = sum(t["selected"] for t in ui["trials"]) / len(ui["trials"])
        if not isolation or not isolation["missing"]:
            rate = isolation["passed"] / isolation["required"] if isolation else 1
            parts["selection"] = 2 * min(selected, rate)
        tested = sum(t["clicks"] for t in ui["trials"])
        if tested:
            reached = sum(t["destinations"] for t in ui["trials"])
            parts["navigation"] *= reached / tested
    starts = _page_starts(report, reader, blockers) if open_ok else None
    if ui and not starts and any(t["untested"] for t in ui["trials"]):
        parts["navigation"] = None
    if starts and starts["rounds"] < 3:
        if starts["confirmed"] < starts["tested"]:
            parts["navigation"] *= starts["confirmed"] / starts["tested"]
        else:
            parts["navigation"] = None
    early = _startup(report, reader, blockers) if open_ok else None
    if early:
        parts["startup"] = early["points"]
    elapsed = None
    if (
        open_ok
        and run
        and run.get("sha") == report["pdf"]
        and run.get("source") == report["source"]
        and run.get("kind") == ("dual" if report["dual"] else "mono")
        and run.get("status") == "exported"
        and not run.get("replay")
        and _positive(run.get("count"))
        and _positive(run.get("begin"))
        and _positive(run.get("end"))
        and run["end"] > run["begin"]
    ):
        elapsed = (run["end"] - run["begin"]) / 1000
        n = report["source_pages"]
        parts["elapsed"] = 7 * _utility(elapsed, 30 + 10 * n, 120 + 60 * n)
        if (run.get("warning") or {}).get("degraded"):
            blockers.add("degraded")
    points = sum(v for v in parts.values() if v is not None)
    gaps = [k for k, v in parts.items() if v is None]
    best = sum(WEIGHTS[k] for k in gaps) + points
    cap = 0 if not open_ok else 89 if blockers else 100
    needs_review = {
        "image_loss",
        "numeric_loss",
        "repeated_relation",
        "new_unknown",
        "header_text",
        "table_value",
        "table_missing",
        "split_fallback",
        "link_invalid",
        "link_missing",
        "link_opposite",
        "source_prose",
    }
    flagged = sorted({i["code"] for i in report["issues"]} & needs_review)
    status = (
        "fail"
        if blockers or best < THRESHOLD
        else "incomplete"
        if gaps
        else "review"
        if flagged
        else "pass"
    )
    return dict(
        parts={k: round(v, 3) if v is not None else None for k, v in parts.items()},
        raw=round(points, 3),
        points=None if gaps else round(min(points, cap), 3),
        earned=round(min(points, cap), 3),
        maximum=round(min(best, cap), 3),
        gaps=gaps,
        blockers=sorted(blockers),
        review=flagged,
        status=status,
        elapsed=elapsed,
        reader=ui,
        startup=early,
        page_starts=starts,
        isolation=isolation,
    )


def experience(report, *, run=None, reader=None):
    """Grade one original/export pair, with separate delivery and reader evidence."""
    base = grade(report, run=run, reader=reader)
    parts = dict.fromkeys(EXPERIENCE)
    blockers = set(base["blockers"])
    review = set(base["review"])
    review.update(i["code"] for i in report["issues"] if i["severity"] == "review")
    ui, early = base["reader"], base["startup"]
    translation = base["elapsed"]
    elapsed = imported = None
    page_count = report.get("source_pages") or 0
    output_count = len(report.get("pages") or ())
    measurable = output_count and page_count and "unreadable" not in blockers
    if measurable:
        for key in ("layout", "navigation", "coverage", "selection"):
            if base["parts"][key] is not None:
                parts[key] = EXPERIENCE[key] * base["parts"][key] / WEIGHTS[key]
        if "page_untranslated" in blockers and parts["coverage"] is not None:
            parts["coverage"] *= _quality(report, dict(page_untranslated=1))
        parts["science"] = (
            11 * _quality(report, dict(numeric_loss=.32, translated_numeric_loss=.35, metric_mismatch=1,
                                      numeric_copy=.12, footnote_join=.28, split_measurement=.28, tech_identifier=.35,
                                      repeated_relation=.35, decimal_mark=1))
            + 5 * _quality(report, dict(new_unknown=.34, font_copy=.025, formula_shift=.65,
                                       stranded_rule=1, expanded_glyph=1))
            + 10 * _quality(report, dict(image_loss=.9, table_header=1, header_text=.4, table_cell=1,
                                         table_value=.5, table_missing=.9, callout_empty=1, caption_duplicate=1))
        )
        links = report["links"]
        if links["expected"] and links["matched"] / links["expected"] < .95:
            blockers.add("link_loss")
        # A small source must pay for an embedded Chinese font. Large images
        # already carried by the source should not excuse a redundant copy.
        if _positive(report.get("source_bytes")) and _positive(report.get("bytes")):
            size = report["source_bytes"]
            extra = max(0, report["bytes"] - size)
            mib = 2**20
            good = (.95 if report["dual"] else .55)*mib + .04*size
            poor = (3.6 if report["dual"] else 2.4)*mib + .30*size
            parts["size"] = 8 * _utility(extra, good, poor) + 4 * _utility(
                report["bytes"] / max(mib, size), 1.45 if report["dual"] else 1.15, 3.5)

    if (measurable and translation is not None and run.get("originalIntact") is True
            and run.get("bytes") == report["bytes"] and _positive(run.get("importBegin"))
            and _positive(run.get("importDone")) and run["end"] <= run["importBegin"] <= run["importDone"]):
        # Real wall time, including preflight, post-processing and importing.
        # Parallel calls overlap and cannot be added as consecutive durations.
        elapsed = (run["importDone"] - run["begin"]) / 1000
        imported = (run["importDone"] - run["importBegin"]) / 1000
        parts["elapsed"] = (22 * _utility(elapsed, 22 + 7*page_count, 75 + 27*page_count)
                            + 4 * _utility(elapsed / page_count, 9, 32)
                            + 2 * _utility(imported, .4, 6))
    if ui and ui["p95"] is not None:
        trials = ui["trials"]
        worst = max(t["maximum"] for t in trials)
        slow = ui["slow_frames"] / ui["frames"]
        if worst >= 2500 or max(t["p95"] for t in trials) >= 1600:
            blockers.add("page_stall")
        if max(t["first"] for t in trials) >= 6000:
            blockers.add("open_stall")
        if slow >= .03 or max(t["worst_frame"] for t in trials) >= 350:
            blockers.add("scroll_stall")
        if ui["worst_find"] is not None and ui["worst_find"] >= 3000:
            blockers.add("search_stall")
        parts["reader"] = (
            5 * _utility(ui["first"], 800, 3300)
            + 4 * _utility(ui["p50"], 170, 800)
            + 4 * _utility(ui["p95"], 380, 1600)
            + 3 * _utility(worst, 700, 2500)
            + 3 * _utility(median(t["frame95"] for t in trials), 20, 47)
            + 2 * _utility(slow, .002, .03)
            + (4 * _utility(ui["find"], 150, 1000) if ui["find"] is not None else 0)
        )
    if early and early["values"]:
        worst = max(early["values"])
        if worst >= 3000 or early["visible"] >= 1500:
            blockers.add("startup_stall")
        parts["startup"] = (5 * _utility(early["visible"], 180, 1500)
                            + 2 * _utility(worst, 350, 3000))
        if _positive(early["indexed"]) and _positive(early["annotations"]):
            parts["index"] = (3 * _utility(early["indexed"], 400+95*output_count, 1500+400*output_count)
                              + 2 * _utility(early["annotations"], 1200+320*output_count, 5000+1700*output_count))
    gaps = [k for k, value in parts.items() if value is None]
    raw = sum(v for v in parts.values() if v is not None)
    ceiling = 0 if not measurable else EXPERIENCE_THRESHOLD-1 if blockers else sum(EXPERIENCE.values())
    earned = min(ceiling, raw)
    possible = min(ceiling, raw + sum(EXPERIENCE[k] for k in gaps))
    status = ("fail" if blockers or possible < EXPERIENCE_THRESHOLD else
              "incomplete" if gaps else "review" if review else "pass")
    return dict(profile="experience-200", threshold=EXPERIENCE_THRESHOLD, total=sum(EXPERIENCE.values()),
                status=status, parts={k: round(v, 3) if v is not None else None for k, v in parts.items()},
                raw=round(raw, 3), earned=round(earned, 3), maximum=round(possible, 3),
                points=None if gaps else round(earned, 3), gaps=gaps, blockers=sorted(blockers),
                review=sorted(review), translation=translation, elapsed=elapsed, import_time=imported,
                reader=ui, startup=early, page_starts=base["page_starts"], isolation=base["isolation"])


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("audit", type=Path)
    cli.add_argument("--run", type=Path)
    cli.add_argument("--reader", type=Path)
    cli.add_argument("--legacy", action="store_true", help="Use the original 100-point rubric")
    cli.add_argument("--startup", type=Path)
    cli.add_argument(
        "--link-checks", type=Path, help="Additional clicks on page-top targets in the same reader"
    )
    cli.add_argument(
        "--selection-checks", type=Path, help="Visible pointer drags on both sides of split pages"
    )
    args = cli.parse_args()

    def read(path):
        return json.loads(path.read_text(encoding="utf-8-sig")) if path else None

    evidence = read(args.reader)
    if args.startup or args.link_checks or args.selection_checks:
        if not evidence:
            cli.error("Additional reader evidence requires --reader")
        if args.startup:
            evidence["startup"] = read(args.startup)
        if args.link_checks:
            evidence["link_checks"] = read(args.link_checks)
        if args.selection_checks:
            evidence["selection_checks"] = read(args.selection_checks)
    print(
        json.dumps(
            (grade if args.legacy else experience)(read(args.audit), run=read(args.run), reader=evidence),
            indent=2,
            allow_nan=False,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
