"""离线测量交付 PDF 的首屏、逐页绘制和可重复性。

python tests/pdf_delivery_benchmark.py input.pdf report.json --scale 2
仅依赖 PyMuPDF。先单独计绘制，再重新打开测文本和导航。报告不写正文、网址或路径。
"""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import time

import pymupdf as pdf


HAN = re.compile(r"[\u3400-\u9fff]")
TAGS = re.compile(r"</?(?:style|formula|fml|placeholder)(?:\s|/?>)|\{[vf]\d+\}", re.I)


def digest(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return sha256(data.encode("utf-8")).hexdigest()


def layout_entry(doc):
    """Read the v1 selection map from a literal or an indirect PDF string."""
    kind, value = doc.xref_get_key(-1, "Info/ZTFSplitLayout")
    if kind != "xref":
        return kind, value
    # The general-purpose xref getter intentionally returns the reference.
    # Let MuPDF resolve it and decode PDF strings (including escaped text).
    mu = pdf.mupdf
    document = mu.pdf_document_from_fz_document(doc.this)
    info = mu.pdf_dict_gets(mu.pdf_trailer(document), "Info")
    obj = mu.pdf_dict_gets(info, "ZTFSplitLayout")
    return ("string", mu.pdf_to_text_string(obj)) if mu.pdf_is_string(obj) else ("invalid", "")


def checksum(path):
    with path.open("rb") as file:
        h = sha256()
        for buf in iter(lambda: file.read(1 << 20), b""):
            h.update(buf)
        return h.hexdigest()


def coords(box):
    return [round(x, 3) for x in box] if box is not None else None


def target(document, item):
    kind = item.get("kind", 0)
    if kind == pdf.LINK_URI:
        return ["uri", digest(item["uri"])] if item.get("uri") else ["invalid"]
    if kind in (pdf.LINK_NAMED, pdf.LINK_GOTO):
        n, pos = item.get("page", -1), item.get("to")
        named = item.get("nameddest")
        if named:
            n, x, y = document.resolve_link("#nameddest=" + named)
            # A horizontal-fit destination specifies a vertical position
            # only. Independently compare page/height with the name tree.
            if type(n) is int and 0 <= n < len(document) and not math.isfinite(x) and math.isfinite(y):
                names = getattr(document, "_qa_names", None)
                if names is None:
                    names = document._qa_names = document.resolve_names()
                target = names.get(named) or {}
                point = target.get("to")
                if target.get("page") == n and point and len(point) == 2 and not document[n].rotation:
                    verified = pdf.Point(point) * document[n].transformation_matrix
                    if abs(verified.y-y) < .1 and 0 <= y <= document[n].rect.height:
                        x = 0.0
            pos = (x, y)
        if (type(n) is int and 0 <= n < len(document)
                and not isinstance(pos, str) and pos is not None
                and all(math.isfinite(v) for v in pos)):
            return ["goto", n + 1, coords(pos)]
        return ["invalid"]
    return ["other", kind]


def percentile(values, fraction):
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)]


def benchmark(path, scale=2):
    if not 0 < scale <= 4:
        raise ValueError("倍率必须在 (0, 4] 内")
    path = Path(path)
    matrix = pdf.Matrix(scale, scale)
    pages = []
    start = time.perf_counter()
    with pdf.open(path) as doc:
        opened = time.perf_counter()
        if not doc.is_pdf or doc.needs_pass or not len(doc):
            raise ValueError("缺少可读 PDF 页面")
        repaired = doc.is_repaired
        for i in range(len(doc)):
            before = time.perf_counter()
            pix = doc[i].get_pixmap(matrix=matrix, alpha=False, annots=True)
            end = time.perf_counter()
            if not i:
                first = (end - start) * 1000
            pages.append(dict(page=i+1, renderMs=(end-before)*1000, size=[pix.width, pix.height],
                              pixel=sha256(pix.samples_mv).hexdigest()))
            del pix
        repaired |= doc.is_repaired
    with pdf.open(path) as doc:
        repaired |= doc.is_repaired
        split = layout_entry(doc)[0] == "string"
        toc = [[level, digest(title), page, target(doc, action)]
               for level, title, page, action in doc.get_toc(simple=False)]
        labels = doc.get_page_labels()
        for i, page in enumerate(doc):
            blocks = page.get_text("dict", flags=0).get("blocks", [])
            runs = [[s["text"], coords(s["bbox"]), round(s["size"], 3)]
                    for b in blocks for line in b.get("lines", []) for s in line["spans"]]
            text = "".join(x[0] for x in runs)
            links = []
            bad = 0
            for item in page.get_links():
                dest = target(doc, item)
                rect = item["from"]
                if rect.is_empty or not rect.intersects(page.rect) or dest[0] in ("invalid", "other"):
                    bad += 1
                if dest[0] == "goto":
                    x, y = dest[2]
                    bounds = doc[dest[1]-1].rect
                    if not (-1 <= x <= bounds.width+1 and -1 <= y <= bounds.height+1):
                        bad += 1
                links.append([coords(rect), dest])
            navigation = sorted(links, key=digest)
            duplicate = sum(n-1 for n in Counter(map(digest, links)).values())
            pages[i].update(text=digest(runs), chars=len(text), han=len(HAN.findall(text)),
                            rawTags=len(TAGS.findall(text)), replacementChars=text.count("\ufffd"),
                            label=digest(page.get_label()), links=len(links),
                            duplicateLinks=duplicate, badLinks=bad, navigation=digest(navigation))
        repaired |= doc.is_repaired
    times = [x["renderMs"] for x in pages]
    return dict(pdf=checksum(path), library="PyMuPDF", version=pdf.VersionBind, bytes=path.stat().st_size,
                scale=scale, pages=pages, split=split, repaired=bool(repaired), toc=len(toc),
                labels=len(labels), openMs=1000*(opened-start), firstPaintMs=first,
                p95Ms=percentile(times, .95), maxMs=max(times), slowest=times.index(max(times))+1,
                text=digest([p["text"] for p in pages]), pixel=digest([p["pixel"] for p in pages]),
                navigation=digest([toc, labels, [[p["label"], p["navigation"]] for p in pages]]),
                **{k:sum(p[k] for p in pages)
                   for k in ("rawTags", "replacementChars", "links", "badLinks", "duplicateLinks", "han")})


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("report", type=Path)
    cli.add_argument("--scale", default=2.0, type=float)
    args = cli.parse_args()
    if args.report.resolve() == args.source.resolve() or args.report.suffix.lower() != ".json":
        cli.error("报告必须为单独的 .json 文件")
    result = benchmark(args.source, args.scale)
    args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k:v for k,v in result.items() if k not in ("pages", "text", "pixel", "navigation")}))


if __name__ == "__main__":
    main()
