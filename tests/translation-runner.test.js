const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const runnerSource = fs.readFileSync(
  path.join(__dirname, "../addon/content/modules/runner.js"),
  "utf8"
);
const configSource = fs.readFileSync(
  path.join(__dirname, "../addon/content/modules/config.js"),
  "utf8"
);

function deferred() {
  let resolve;
  const promise = new Promise(resolvePromise => { resolve = resolvePromise; });
  return { promise, resolve };
}

function makeStream(text) {
  const bytes = Buffer.from(text, "utf8");
  const chunks = Array.from(bytes, byte => Uint8Array.of(byte));
  let byteIndex = 0;
  let stringIndex = 0;
  const legacyDecoder = new TextDecoder("utf-8");

  return {
    async read() {
      return byteIndex < chunks.length ? chunks[byteIndex++] : new Uint8Array(0);
    },
    // Model readString() returning an empty string for an incomplete UTF-8 character.
    async readString() {
      if (stringIndex >= chunks.length) return "";
      return legacyDecoder.decode(chunks[stringIndex++], { stream: true });
    },
  };
}

function makeHarness(options = {}) {
  const apiKey = options.apiKey || "RUNNER_SECRET_KEY_789";
  const inputPath = "C:\\Library\\paper.pdf";
  const pythonPath = "C:\\babeldoc\\python.exe";
  const files = new Map([
    [inputPath, { exists: true, isFile: true, fileSize: 500 }],
    [pythonPath, { exists: true, isFile: true, fileSize: 1000 }],
  ]);
  const calls = [];
  const timingMarkerPath = "C:\\Zotero\\babeldoc-for-zotero\\ztf_timing.enabled";
  if (options.staleTimingMarker) files.set(timingMarkerPath, { exists: true, isFile: true });
  const copiedFiles = [];
  const createdDirectories = [];
  const removedDirectories = [];
  const progress = [];
  const waitGate = deferred();
  let processStartedResolve;
  const processStarted = new Promise(resolve => { processStartedResolve = resolve; });
  let killCount = 0;

  const fileAPI = {
    pathToFile(filePath) {
      const entry = files.get(filePath);
      return {
        exists: () => !!(entry && entry.exists),
        isFile: () => !!(entry && entry.isFile),
        get fileSize() { return entry ? entry.fileSize : 0; },
      };
    },
    async getContentsFromURL(url) {
      copiedFiles.push(["read-resource", url]);
      if (url.endsWith("ztf_timing.enabled")) {
        if (!options.timingMarker) throw new Error("resource missing");
        return "";
      }
      return "# copied runner source";
    },
    async putContentsAsync(filePath, contents, charset) {
      copiedFiles.push(["write-runner", filePath, contents, charset]);
    },
    async createDirectoryIfMissingAsync(directory) {
      createdDirectories.push(directory);
    },
    async iterateDirectory(directory, callback) {
      if (typeof options.directoryEntries === "function") {
        options.directoryEntries(directory, callback, files);
      } else {
        for (const entry of options.directoryEntries || []) callback(entry);
      }
    },
  };

  const subprocess = {
    async call(callOptions) {
      calls.push(callOptions);
      processStartedResolve();
      const outputDirectory = callOptions.arguments[callOptions.arguments.indexOf("--output") + 1];
      const outputPath = outputDirectory + "\\paper.zh.mono.pdf";
      if (options.outputSize !== 0) files.set(outputPath, { exists: true, isFile: true, fileSize: 800 });
      const dualPath = outputDirectory + "\\paper.zh.dual.pdf";
      // 模拟 runner：ZTF_SPLIT_DUAL=1 时合成分栏双语 PDF（BabelDOC 本身只出单语）。
      const wantsDual = (callOptions.environment || {}).ZTF_SPLIT_DUAL === "1";
      if (wantsDual && !options.omitDualOutput) {
        files.set(dualPath, { exists: true, isFile: true, fileSize: 900 });
      }

      const progressLine = "ZTF_PROGRESS " + JSON.stringify(Object.assign({
        overall: 42.5,
        stage: "翻译段落",
        current: 3,
        total: 10,
      }, options.progressRequests || {})) + "\r\n";
      const resultLine = options.errorEvent
        ? "ZTF_ERROR " + JSON.stringify(options.errorEvent === true
          ? { error: "request failed with " + apiKey }
          : options.errorEvent) + "\r\n"
        : options.omitResult
          ? ""
          : "ZTF_RESULT " + JSON.stringify(Object.assign(
            { mono: outputPath },
            options.usage ? { codex_usage: options.usage } : {},
            wantsDual && !options.omitDualOutput ? { dual: dualPath } : {},
            options.requestCount == null ? {} : { requests: options.requestCount },
            options.repairRequestCount == null ? {} : { repair_request_count: options.repairRequestCount },
            options.fragmentItemCount == null ? {} : { fragment_item_count: options.fragmentItemCount },
            options.logPath == null ? {} : { log_path: options.logPath },
            options.links == null ? {} : { links: options.links },
            options.preservationWarnings == null ? {} : { preservation_warnings: options.preservationWarnings },
            options.linkWarning == null ? {} : { link_warning: options.linkWarning },
          )) + "\r\n";
      const warningLine = options.warning
        ? "ZTF_WARNING " + JSON.stringify(options.warning) + "\r\n"
        : "";
      const stdout = makeStream(progressLine + warningLine + resultLine);
      const stderr = makeStream(options.stderrText || (
        "diagnostic includes " + apiKey + "\r\n" +
        "scope_Bearer boundary-bearer-secret\r\n" +
        "prefix_sk-1234567890\r\n"
      ));

      return {
        stdin: { close() {} },
        stdout,
        stderr,
        kill() {
          killCount++;
          waitGate.resolve({ exitCode: -9 });
        },
        wait() {
          return options.waitForExit ? waitGate.promise : Promise.resolve({ exitCode: options.exitCode ?? 0 });
        },
      };
    },
  };

  const context = {
    ZoteroTranslateFilesInstaller: {
      async isReady() { return true; },
      async ensureReady() { return pythonPath; },
      async ensureDirectML() {
        assert.equal(options.useDirectML,true);
        return !options.noGPU;
      },
    },
    ChromeUtils: {
      importESModule(uri) {
        if (uri.endsWith("Subprocess.sys.mjs")) return { Subprocess: subprocess };
        throw new Error("Unexpected module: " + uri);
      },
    },
    IOUtils: {
      async makeDirectory(directory) { createdDirectories.push(directory); },
      async remove(directory) { removedDirectories.push(directory); },
      async copy(source, destination) { copiedFiles.push(["copy-input", source, destination]); },
    },
    PathUtils: {
      tempDir: "C:\\Temp",
      join: (...parts) => parts.join("\\"),
    },
    TextDecoder,
    Services: { uuid: { generateUUID: () => "{test-job-id}" } },
    Zotero: {
      Prefs: {
        get(name) {
          const prefix = "extensions.babeldoc-for-zotero.";
          const values = {
            baseURL: options.baseURL || "https://api.example.test/v1/chat/completions",
            apiKey,
            model: "test-model",
            useCodex: options.useCodex,
            useDirectML: options.useDirectML,
            codexParallel: options.codexParallel !== false,
            preserveDenseVectors: options.preserveDenseVectors,
          };
          return values[name.slice(prefix.length)];
        },
      },
      File: fileAPI,
      DataDirectory: { dir: "C:\\Zotero" },
    },
    ZoteroTranslateFiles: { rootURI: "jar:file:///plugin.xpi!/" },
  };
  vm.runInNewContext(configSource, context, { filename: "config.js" });
  vm.runInNewContext(runnerSource, context, { filename: "runner.js" });

  return {
    runner: context.ZoteroTranslateFilesRunner,
    inputPath,
    apiKey,
    calls,
    copiedFiles,
    createdDirectories,
    removedDirectories,
    progress,
    files,
    processStarted,
    waitGate,
    get killCount() { return killCount; },
    item: {
      key: "ABCD1234",
      getFilePathAsync: async () => inputPath,
      getField: () => "Paper title",
    },
  };
}

async function copiesResourcesLaunchesSafelyAndParsesProgress() {
  const harness = makeHarness();
  const result = await harness.runner.translate(harness.item, {
    onProgress: value => harness.progress.push(value),
  });

  assert.match(harness.copiedFiles[0][1], /content\/python\/ztf_babeldoc_runner\.py$/);
  assert.ok(harness.copiedFiles.some(entry => entry[0] === "write-runner"));
  assert.equal(harness.copiedFiles.find(entry => entry[0] === "write-runner")[3], "utf-8");
  assert.ok(harness.copiedFiles.some(entry => entry[0] === "copy-input" && entry[2].endsWith("\\input.pdf")));
  const runnerDirectory = path.win32.dirname(harness.calls[0].arguments[0]);
  const helpers = fs.readdirSync(path.join(__dirname, "../addon/content/python"))
    .filter(name => name.endsWith(".py") && name !== "ztf_babeldoc_runner.py");
  for (const helperName of helpers) {
    assert.ok(harness.copiedFiles.some(entry => entry[0] === "read-resource" &&
      entry[1].endsWith("content/python/" + helperName)), "读取 Python 辅助模块 " + helperName);
    assert.ok(harness.copiedFiles.some(entry => entry[0] === "write-runner" &&
      entry[1] === path.win32.join(runnerDirectory, helperName) &&
      entry[2] && entry[3] === "utf-8"), "辅助模块与实际执行的 runner 放在同一目录 " + helperName);
  }
  assert.ok(harness.createdDirectories.includes("C:\\Zotero\\babeldoc-for-zotero"));
  assert.ok(harness.createdDirectories.includes("C:\\Zotero\\babeldoc-for-zotero\\logs"));
  assert.equal(harness.createdDirectories.length, 4, "data, logs, job, and BabelDOC working directories should be created");

  const call = harness.calls[0];
  const args = call.arguments;
  assert.equal(call.command, "C:\\babeldoc\\python.exe");
  assert.ok(args.includes("--no-dual"));
  assert.ok(args.includes("--no-auto-extract-glossary"));
  assert.ok(args.includes("--disable-same-text-fallback"));
  // The prompt is owned by the Python runner (ensure_runner_options); passing
  // a copy from JS previously replaced the runner's fragment rules.
  assert.equal(args.indexOf("--custom-system-prompt"), -1);
  assert.equal(call.environment.ZTF_MAX_OUTPUT_TOKENS, undefined);
  assert.equal(call.environment.ZTF_MAX_REQUESTS, undefined);
  assert.equal(call.environment.ZTF_REPAIR_FAILED, undefined);
  assert.equal(call.environment.ZTF_TRANSLATE_REFERENCES, "0");
  assert.equal(call.environment.ZTF_PRESERVE_DENSE_VECTORS, "0");
  assert.equal(call.environment.ZTF_TOKEN_PARAM, "max_tokens");
  assert.match(call.environment.ZTF_JOB_LOG_PATH, /\\logs\\.*-ABCD1234\.jsonl$/);
  const workingDir = args[args.indexOf("--working-dir") + 1];
  assert.equal(workingDir, "C:\\Temp\\zotero-translate-files-test-job-id\\babeldoc-work");
  assert.ok(workingDir.startsWith("C:\\Temp\\zotero-translate-files-test-job-id\\"));
  assert.ok(args.includes("no_watermark"));
  assert.ok(args.includes("https://api.example.test/v1"));
  assert.ok(!args.includes(harness.apiKey), "the API key must never appear in process arguments");
  assert.equal(call.environment.ZTF_OPENAI_API_KEY, harness.apiKey);
  assert.equal(call.environmentAppend, true);
  assert.equal(call.stderr, "pipe");
  assert.equal(result.outputPath, "C:\\Temp\\zotero-translate-files-test-job-id\\paper.zh.mono.pdf");
  assert.equal(result.outputBytes, 800);
  assert.ok(Number.isSafeInteger(result.exportMs) && result.exportMs >= 0);
  assert.equal(harness.progress.length, 1);
  assert.deepEqual(
    JSON.parse(JSON.stringify(harness.progress[0])),
    { overall: 42.5, stage: "翻译段落", current: 3, total: 10 },
  );

  await result.cleanup();
  assert.deepEqual(harness.removedDirectories, ["C:\\Temp\\zotero-translate-files-test-job-id"]);
}

async function timingMarkerFollowsInstalledResources() {
  const enabled = makeHarness({ timingMarker: true });
  await enabled.runner.translate(enabled.item);
  assert.ok(enabled.copiedFiles.some(entry => entry[0] === "write-runner" &&
    entry[1].endsWith("\\ztf_timing.enabled") && entry[2] === ""));
  const disabled = makeHarness({ staleTimingMarker: true });
  await disabled.runner.translate(disabled.item);
  assert.ok(disabled.removedDirectories.includes("C:\\Zotero\\babeldoc-for-zotero\\ztf_timing.enabled"));
  assert.ok(!disabled.copiedFiles.some(entry => entry[0] === "write-runner" &&
    entry[1].endsWith("\\ztf_timing.enabled")));
}

async function reportsRequestCountsInProgressAndResult() {
  const harness = makeHarness({
    progressRequests: { requests: 2, planned: 3 },
    requestCount: 3,
    repairRequestCount: 1,
    fragmentItemCount: 2,
    logPath: "C:\\Zotero\\babeldoc-for-zotero\\logs\\job.jsonl",
  });
  const result = await harness.runner.translate(harness.item, {
    onProgress: value => harness.progress.push(value),
  });
  assert.deepEqual(
    JSON.parse(JSON.stringify(harness.progress[0])),
    {
      overall: 42.5,
      stage: "翻译段落",
      current: 3,
      total: 10,
      requests: 2,
      planned: 3,
    },
  );
  assert.equal(result.requestCount, 3);
  assert.equal(result.repairRequestCount, 1);
  assert.equal(result.fragmentItemCount, 2);
  assert.equal(result.logPath, "C:\\Zotero\\babeldoc-for-zotero\\logs\\job.jsonl");
  await result.cleanup();
}

async function exposesLinkRestorationStatsAndMappingPath() {
  const harness = makeHarness({
    links: {
      source: 7,
      restored: 6,
      unresolved: 1,
      unsupported: 0,
      mapping_path: "C:\\Zotero\\babeldoc-for-zotero\\paper.links.json",
    },
  });
  const result = await harness.runner.translate(harness.item, {});
  assert.deepEqual(
    JSON.parse(JSON.stringify(result.linkStats)),
    {
      source: 7,
      restored: 6,
      unresolved: 1,
      unsupported: 0,
      mappingPath: "C:\\Zotero\\babeldoc-for-zotero\\paper.links.json",
    },
  );
  assert.equal(
    result.linkMappingPath,
    "C:\\Zotero\\babeldoc-for-zotero\\paper.links.json",
  );
  await result.cleanup();
}

async function rejectsQueryURLsBeforeStartingBabelDOC() {
  const harness = makeHarness({
    baseURL: "https://api.example.test/v1/chat/completions?tenant=demo",
  });
  await assert.rejects(
    harness.runner.translate(harness.item, {}),
    /BabelDOC 不支持包含查询参数的 API 地址/,
  );
  assert.equal(harness.calls.length, 0, "query URLs must fail before starting BabelDOC");
  assert.equal(harness.createdDirectories.length, 0, "query URLs must fail before creating a job directory");
}

async function errorsAreUsefulAndKeyFree() {
  const harness = makeHarness({
    errorEvent: {
      message: "request failed with RUNNER_SECRET_KEY_789",
      kind: "request_cap",
      failed_paragraphs: 2,
    },
  });
  await assert.rejects(
    harness.runner.translate(harness.item, {}),
    error => {
      assert.ok(error.message.includes("request failed"));
      assert.ok(!error.message.includes("BabelDOC 翻译失败"));
      assert.ok(!error.message.includes(harness.apiKey));
      assert.equal(error.kind, "request_cap", "the structured error kind must survive wrapping");
      return true;
    },
  );
  assert.equal(harness.removedDirectories.length, 1, "failed jobs should remove their work directory");
}

async function parsesAndRedactsPartialFailureWarning() {
  const harness = makeHarness({
    warning: {
      failed_paragraphs: 3,
      translated_paragraphs: 595,
      degraded: true,
      message: "Connection error with RUNNER_SECRET_KEY_789",
      tables: [{ table: "表 4", page: 4, reason: "no data rows" }],
    },
  });
  const result = await harness.runner.translate(harness.item, {});
  assert.equal(result.warning.failed_paragraphs, 3);
  assert.equal(result.warning.translated_paragraphs, 595);
  assert.equal(result.warning.degraded, true);
  assert.ok(result.warning.message.includes("Connection error"));
  assert.ok(!result.warning.message.includes(harness.apiKey));
  assert.equal(result.warning.tables.length, 1);
  assert.equal(result.warning.tables[0].table, "表 4");
  assert.equal(result.warning.tables[0].page, 4);
  assert.equal(result.warning.tables[0].reason, "no data rows");
  await result.cleanup();
}

async function nonZeroExitFailsAndRedactsStderr() {
  const harness = makeHarness({ exitCode: 2 });
  await assert.rejects(
    harness.runner.translate(harness.item, {}),
    error => {
      assert.ok(error.message.includes("退出码 2"));
      assert.ok(error.message.includes("[已隐藏]"));
      assert.ok(!error.message.includes(harness.apiKey));
      assert.ok(!error.message.includes("boundary-bearer-secret"));
      assert.ok(!error.message.includes("sk-1234567890"));
      return true;
    },
  );
}

async function tracebackDiagnosticsShowTheFinalException() {
  const harness = makeHarness({
    exitCode: 1,
    stderrText: [
      "Traceback (most recent call last):",
      "  File \"runner.py\", line 10, in <module>",
      "    raise RuntimeError('provider failed')",
      "RuntimeError: provider failed",
    ].join("\r\n"),
  });
  await assert.rejects(
    harness.runner.translate(harness.item, {}),
    error => {
      assert.ok(error.message.includes("RuntimeError: provider failed"));
      assert.ok(!error.message.includes("Traceback (most recent call last):"));
      return true;
    },
  );
}

async function findsOutputWhenNoResultLineWasEmitted() {
  const harness = makeHarness({
    omitResult: true,
    directoryEntries(directory, callback, files) {
      const fallbackPath = directory + "\\fallback.zh.mono.pdf";
      files.set(fallbackPath, { exists: true, isFile: true, fileSize: 20 });
      callback({ name: "fallback.zh.mono.pdf", path: fallbackPath, isDir: false });
    },
  });
  const result = await harness.runner.translate(harness.item, {});
  assert.equal(
    result.outputPath,
    "C:\\Temp\\zotero-translate-files-test-job-id\\fallback.zh.mono.pdf",
  );
  await result.cleanup();
}

async function missingOrEmptyOutputFailsEvenAfterExitZero() {
  const harness = makeHarness({ omitResult: true, outputSize: 0 });
  await assert.rejects(
    harness.runner.translate(harness.item, {}),
    /未生成有效的中文 PDF/,
  );
}

async function abortKillsTheChildAndCleansUp() {
  const harness = makeHarness({ waitForExit: true });
  const controller = new AbortController();
  const pending = harness.runner.translate(harness.item, { signal: controller.signal });
  await harness.processStarted;
  controller.abort();
  await assert.rejects(pending, /翻译任务已取消/);
  assert.equal(harness.killCount, 1);
  assert.equal(harness.removedDirectories.length, 1);
}

async function supportsBilingualOutputs() {
  for (const mode of ["mono", "dual"]) {
    const harness = makeHarness({ preserveDenseVectors: true });
    const result = await harness.runner.translate(harness.item, { outputMode: mode });
    const args = harness.calls[0].arguments;
    const environment = harness.calls[0].environment;
    assert.equal(environment.ZTF_PRESERVE_DENSE_VECTORS, "1");
    // BabelDOC 两种模式都只出单语；分栏双语由 runner 按 ZTF_SPLIT_DUAL 合成。
    assert.ok(args.includes("--no-dual"), "BabelDOC never writes its own dual PDF");
    if (mode === "mono") {
      assert.equal(environment.ZTF_SPLIT_DUAL, "0", "mono does not compose a split PDF");
      assert.equal(result.outputPaths.map(entry => entry.kind).join(","), "mono");
      assert.match(result.outputPath, /\.zh\.mono\.pdf$/);
    } else {
      assert.equal(environment.ZTF_SPLIT_DUAL, "1", "dual asks the runner for the split PDF");
      assert.equal(result.outputPaths.map(entry => entry.kind).join(","), "dual");
      assert.match(result.outputPath, /\.zh\.dual\.pdf$/);
    }
    assert.equal(result.outputPath, result.outputPaths[0].path);
    await result.cleanup();
  }
}

async function fallsBackToAvailableOutputMode() {
  // 请求双语但只生成单语：降级导入单语并标注 degraded。
  const dualHarness = makeHarness({ omitDualOutput: true });
  const dualResult = await dualHarness.runner.translate(
    dualHarness.item, { outputMode: "dual" },
  );
  assert.equal(dualResult.outputPaths.map(entry => entry.kind).join(","), "mono");
  assert.match(dualResult.outputPath, /\.zh\.mono\.pdf$/);
  assert.equal(dualResult.warning.degraded, true);
  assert.equal(dualResult.warning.messageID, "babeldoc-for-zotero-split-dual-fallback");
  await dualResult.cleanup();

  // 合成降级文案改走 Fluent，已有段落失败信息与表格定位仍原样保留。
  const partialHarness = makeHarness({
    omitDualOutput: true,
    warning: {
      failed_paragraphs: 2,
      translated_paragraphs: 12,
      message: "MOCK preserved warning",
      tables: [{ table: "Table 4", page: 3, reason: "mock" }],
    },
  });
  const partialResult = await partialHarness.runner.translate(partialHarness.item, { outputMode: "dual" });
  assert.equal(partialResult.warning.messageID, "babeldoc-for-zotero-split-dual-fallback");
  assert.equal(partialResult.warning.message, "MOCK preserved warning");
  assert.equal(partialResult.warning.failed_paragraphs, 2);
  assert.equal(partialResult.warning.translated_paragraphs, 12);
  assert.equal(partialResult.warning.tables[0].table, "Table 4");
  assert.equal(partialResult.warning.tables[0].page, 3);
  await partialResult.cleanup();

  // 两种模式都没有有效 PDF 时仍然失败。
  const missingHarness = makeHarness({ omitDualOutput: true, outputSize: 0 });
  await assert.rejects(
    missingHarness.runner.translate(missingHarness.item, { outputMode: "dual" }),
    /未生成有效的双语对照 PDF/,
  );

  const monoHarness = makeHarness({ outputSize: 0 });
  await assert.rejects(
    monoHarness.runner.translate(monoHarness.item, { outputMode: "mono" }),
    /未生成有效的中文 PDF/,
  );
}

(async () => {
  for (const path of ["result", "warning", "degraded"]) {
    const raw = { source: 50, unresolved: 49, unsupported: 1,
      error: "SECRET error", omitted: 500, body: "SECRET BODY",
      records: [{ kind: "unresolved", page: 5, reason: "anchor_ambiguous",
        region: [10, 20, 100, 60], count: 1, uri: "https://SECRET.example" },
      { kind: "unsupported", page: 9, reason: "external_file_link", count: 1 },
      ...Array.from({ length: 50 }, () => ({ kind: "unresolved", page: true,
        region: [1, 2, 3, null], reason: "SECRET", count: 1 }))] };
    const harness = makeHarness(path === "result" ? { linkWarning: raw } : {
      warning: { link_warning: raw, degraded: path === "degraded", failed_paragraphs: 0,
        message: "SECRET arbitrary diagnostic" },
    });
    const result = await harness.runner.translate(harness.item);
    const report = JSON.parse(JSON.stringify(result.linkWarning));
    assert.equal(report.records.length, 20);
    assert.equal(report.omitted, 30);
    assert.equal(report.error, undefined);
    assert.deepEqual(report.records[0], { kind: "unresolved", page: 5,
      region: [10, 20, 100, 60], reason: "anchor_ambiguous", count: 1 });
    assert.deepEqual(report.records[2], { kind: "unresolved", reason: "unclassified", count: 1 });
    assert.ok(!JSON.stringify(report).includes("SECRET"));
    if (result.warning) assert.equal(result.warning.failed_paragraphs, 0);
  }
  for (const degraded of [false, true]) {
    const overflow = { event: "body_layout_overflow", reason: "insufficient_column_space",
      page: 5, paragraph: 12, region: [10, 20, 100, 60], overflow_pt: 12.375, axis: "vertical" };
    const horizontal = { ...overflow, paragraph: 13, overflow_pt: 2.25, axis: "horizontal" };
    const invalid = Object.entries({ page: [0, true], paragraph: [0, true, null],
      region: [[3, 2, 1, 4], [1, 2, 3, null], null],
      overflow_pt: [0, -1, null, true, "12"], axis: ["diagonal", null], reason: ["SECRET reason"],
    }).flatMap(([key, values]) => values.map(value => ({ ...overflow, [key]: value })));
    const harness = makeHarness({ preservationWarnings: [overflow,
      { ...overflow, overflow_pt: 14 }, horizontal, ...invalid].map(item => ({ ...item,
      body: "SECRET BODY", path: "SECRET PATH", status: "source_preserved" })),
      warning: degraded ? { degraded: true, failed_paragraphs: 1 } : null });
    const result = await harness.runner.translate(harness.item, {});
    assert.deepEqual(JSON.parse(JSON.stringify(result.preservationWarnings)),
      [overflow, horizontal].map(item => ({ ...item, count: 1, status: "pending_confirmation" })));
    assert.ok(!JSON.stringify(result.preservationWarnings).includes("SECRET"));
    await result.cleanup();
  }
  for (const degraded of [false, true]) {
    const warnings = [{ event: "formula_source_preserved", page: 5, status: "source_preserved",
      reason: "unsupported_prose_style", paragraph: 3, region: [1, 2, 3, 4], count: 1 },
    { event: "formula_source_pending", page: 5, reason: "mixed_prose_composition",
      status: "pending_confirmation", count: 1 }];
    const harness = makeHarness({ preservationWarnings: [...warnings,
      { event: "figure_text_preserved", page: 5, reason: "SECRET custom reason",
        status: "source_preserved", paragraph_start: "SECRET password", body: "SECRET body" }],
      warning: degraded ? { degraded: true, failed_paragraphs: 1 } : null });
    const result = await harness.runner.translate(harness.item, {});
    assert.deepEqual(JSON.parse(JSON.stringify(result.preservationWarnings)), [...warnings,
      { event: "figure_text_preserved", page: 5, count: 1, reason: "unclassified",
        status: "pending_confirmation" }]);
    assert.ok(!JSON.stringify(result.preservationWarnings).includes("SECRET"));
    await result.cleanup();
  }
  const usage = { input: 150, output: 81, cached: 45 };
  const codex = makeHarness({ useCodex: true, baseURL: "not-an-api", usage });
  const dual = await codex.runner.translate(codex.item, { outputMode: "dual" });
  assert.equal(dual.outputBytes, 900);
  assert.deepEqual(JSON.parse(JSON.stringify(dual.codexUsage)), usage);
  const call = codex.calls[0];
  assert.equal(call.environment.ZTF_TRANSLATION_ENGINE, "codex");
  assert.equal(call.environment.ZTF_CODEX_PARALLEL, "1");
  assert.equal(call.environment.ZTF_DIRECTML,"0");
  for(const noGPU of [true,false]){
    const accel=makeHarness({useCodex:true,usage,useDirectML:true,noGPU});
    await accel.runner.translate(accel.item);
    assert.equal(accel.calls[0].environment.ZTF_DIRECTML,noGPU?"0":"1");
    assert.equal(accel.calls[0].environment.ZTF_TRANSLATION_ENGINE,"codex");
    assert.ok(!JSON.stringify(accel.calls[0]).includes(accel.apiKey));
  }
  const economy = makeHarness({ useCodex: true, codexParallel: false, usage });
  await economy.runner.translate(economy.item);
  assert.equal(economy.calls[0].environment.ZTF_CODEX_PARALLEL, "0");
  const http = makeHarness({});
  await http.runner.translate(http.item);
  assert.equal(http.calls[0].environment.ZTF_CODEX_PARALLEL, "0");
  assert.ok(!call.environment.ZTF_OPENAI_API_KEY);
  assert.ok(!JSON.stringify(call).includes(codex.apiKey));
  assert.ok(!call.arguments.includes("test-model"));
  assert.equal(call.environment.ZTF_SPLIT_DUAL, "1");
  await copiesResourcesLaunchesSafelyAndParsesProgress();
  await timingMarkerFollowsInstalledResources();
  await supportsBilingualOutputs();
  await fallsBackToAvailableOutputMode();
  await reportsRequestCountsInProgressAndResult();
  await exposesLinkRestorationStatsAndMappingPath();
  await rejectsQueryURLsBeforeStartingBabelDOC();
  await errorsAreUsefulAndKeyFree();
  await parsesAndRedactsPartialFailureWarning();
  await nonZeroExitFailsAndRedactsStderr();
  await tracebackDiagnosticsShowTheFinalException();
  await findsOutputWhenNoResultLineWasEmitted();
  await missingOrEmptyOutputFailsEvenAfterExitZero();
  await abortKillsTheChildAndCleansUp();
  process.stdout.write("translation runner regression cases passed\n");
})().catch(error => {
  process.stderr.write(error.stack + "\n");
  process.exitCode = 1;
});
