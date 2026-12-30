/**
 * 用本机 Zotero 阅读器中的 PDF.js 解析、绘制、检查分栏顺序。
 * node tests/pdf_reader_benchmark.mjs <reader/pdf 目录> <PDF> <报告.json> [倍率] [段落核对.json]
 * 依赖 @napi-rs/canvas。Node 的绘制时间不代表 Zotero 界面帧率。
 * 不下载依赖、字体或样本，报告只含统计值和摘要。
 */
import fs from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { createHash } from "node:crypto";
import { performance } from "node:perf_hooks";

const [engine, source, target, scaleArg, audit] = process.argv.slice(2);
const scale = Number(scaleArg ?? 2);
if (!engine || !source || !target || !Number.isFinite(scale) || scale <= 0 || scale > 4) {
  throw new Error("需要阅读器静态目录、源 PDF、报告路径，倍率应在 (0, 4] 内");
}
if (resolve(source) === resolve(target) || (audit && resolve(audit) === resolve(target)) || !/\.json$/i.test(target)) {
  throw new Error("报告必须为单独的 .json 文件");
}
const canvas = createRequire(import.meta.url)("@napi-rs/canvas");
const hash = bytes => createHash("sha256").update(bytes).digest("hex");
for (const key of ["DOMMatrix", "Path2D", "ImageData"]) globalThis[key] = canvas[key];
Uint8Array.prototype.toHex ??= function () { return Buffer.from(this).toString("hex"); };
const entry = resolve(engine, "build/pdf.mjs");
const worker = resolve(engine, "build/pdf.worker.mjs");
const pdfjs = await import(pathToFileURL(entry).href);
pdfjs.GlobalWorkerOptions.workerSrc = pathToFileURL(worker).href;
const asset = name => resolve(engine, "web", name).replaceAll("\\", "/") + "/";
const report = { library: "PDF.js", version: pdfjs.version, node: process.version, scale,
  engine: hash(fs.readFileSync(entry)), worker: hash(fs.readFileSync(worker)), pages: [] };
const reference = audit && JSON.parse(fs.readFileSync(audit, "utf8").replace(/^\ufeff/, ""));
const normalizeHan = text => text.normalize("NFKC").replace(/[^\u3400-\u4dbf\u4e00-\u9fff]/g, "");
const start = performance.now();
const raw = fs.readFileSync(source);
const task = pdfjs.getDocument({
  data: new Uint8Array(raw), useSystemFonts: false, disableFontFace: true,
  cMapUrl: asset("cmaps"), cMapPacked: true, standardFontDataUrl: asset("standard_fonts"),
  wasmUrl: asset("wasm"), iccUrl: asset("iccs"), useWorkerFetch: false,
  isEvalSupported: false, verbosity: 0,
});
try {
  const doc = await task.promise;
  report.openMs = performance.now() - start;
  for (let n = 1; n <= doc.numPages; n++) {
    const begin = performance.now();
    const page = await doc.getPage(n);
    const viewport = page.getViewport({ scale });
    const image = canvas.createCanvas(Math.ceil(viewport.width), Math.ceil(viewport.height));
    const ctx = image.getContext("2d");
    await page.render({ viewport, canvasContext: ctx, canvas: image }).promise;
    const painted = performance.now();
    const content = await page.getTextContent({ includeMarkedContent: true });
    const extracted = performance.now();
    const labels = [], roles = [], runs = [];
    let outOfOrder = 0, prev = -1;
    const rank = {hf: 0, span: 1, en: 2, zh: 3};
    for (const item of content.items) {
      if (item.type === "beginMarkedContent" || item.type === "beginMarkedContentProps") {
        labels.push(/^ZTFSplit_(hf|span|en|zh)$/.exec(item.tag)?.[1] ?? labels.at(-1) ?? "plain");
      } else if (item.type === "endMarkedContent") {
        labels.pop();
      } else if (item.str?.trim()) {
        const role = labels.at(-1) ?? "plain";
        if (roles.at(-1) !== role) roles.push(role);
        if ((rank[role] ?? -1) < prev) outOfOrder++;
        prev = rank[role] ?? -1;
        runs.push([role, item.str, item.transform.map(v => Math.round(100 * v))]);
      }
    }
    const annotations = await page.getAnnotations();
    const all = runs.map(r => r[1]).join("");
    const plainHan = normalizeHan(all);
    const probes = reference ? reference.details.filter(q => q.physical === n && q.fragment) : [];
    // Only emit counts and hashes. Verify the complete paragraph against
    // its pre-layout digest, not just a page-level keyword.
    const verified = [];
    let cursor = 0;
    for (const probe of probes) {
      let offset = plainHan.indexOf(probe.fragment, cursor);
      while (offset >= 0 && hash(plainHan.slice(offset, offset + probe.count)) !== probe.check) {
        offset = plainHan.indexOf(probe.fragment, offset + 1);
      }
      if (offset >= 0) {
        verified.push(probe.id);
        cursor = offset + probe.count;
      }
    }
    report.pages.push({ page: n, renderMs: painted - begin,
      firstPaintMs: n === 1 ? painted - start : undefined, textMs: extracted - painted,
      order: roles, outOfOrder, links: annotations.filter(a => a.subtype === "Link").length,
      hanDigest: hash(plainHan), probes: probes.length, verified: verified.length,
      missing: probes.filter(q => !verified.includes(q.id)).map(q => q.id),
      han: (all.match(/\p{Script=Han}/gu) ?? []).length, chars: all.length, items: runs.length,
      text: hash(JSON.stringify(runs)), pixel: hash(ctx.getImageData(0, 0, image.width, image.height).data) });
    page.cleanup();
    image.width = image.height = 1;
  }
  const meta = await doc.getMetadata();
  report.split = !!meta.info.Custom?.ZTFSplitLayout;
  if (report.split) {
    const serialized = meta.info.Custom.ZTFSplitLayout;
    report.splitDigest = hash(serialized);
    report.splitPages = JSON.parse(serialized).pages.length;
  }
  report.pdf = hash(raw);
  if (reference && reference.pdfHash !== report.pdf) throw new Error("核对清单与 PDF 不匹配");
} finally {
  await task.destroy();
}
const times = report.pages.map(p => p.renderMs).sort((a,b) => a-b);
report.p95Ms = times[Math.ceil(.95 * times.length) - 1];
report.maxMs = times.at(-1);
report.slowest = report.pages.find(p => p.renderMs === report.maxMs)?.page;
fs.writeFileSync(target, JSON.stringify(report, null, 2) + "\n");
console.log(JSON.stringify({version:report.version, pages:report.pages.length,
  open:report.openMs, first:report.pages[0].firstPaintMs, p95:report.p95Ms, slowest:report.slowest,
  max:report.maxMs, orderErrors:report.pages.reduce((acc,v) => acc + v.outOfOrder, 0)}));
