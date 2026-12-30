/* global Zotero, ZoteroTranslateFiles, ZoteroTranslateFilesConfig, ZoteroTranslateFilesInstaller, ChromeUtils, IOUtils, PathUtils */

var ZoteroTranslateFilesRunner = (function () {
  var RUNNER_FILENAME = "ztf_babeldoc_runner.py";

  // 兼容旧报告；每层只接收固定原因、状态和经过验证的数字定位。
  // 链接报告只接受固定枚举和有限数字；每条代表一个链接，最多 20 条。
  function sanitizeLinkWarning(value) {
    if (!value || typeof value !== "object") return null;
    var linkReasons = new Set([
      "empty_uri", "external_file_link", "launch_link", "unsupported",
      "named_destination_unresolved", "target_page_unavailable", "missing_destination",
      "invalid_destination", "output_page_missing", "anchor_not_found",
      "anchor_not_found_region", "anchor_ambiguous", "page_geometry_changed",
      "graphics_outside_page", "graphics_not_preserved", "target_page_missing",
      "target_anchor_ambiguous", "target_anchor_not_found", "target_missing", "restore_error",
    ]);
    var count = function (number) {
      return Number.isSafeInteger(number) && number >= 0 && number <= 1000000000 ? number : 0;
    };
    var safe = { source: count(value.source), unresolved: count(value.unresolved),
      unsupported: count(value.unsupported), records: [] };
    if (["restore_error", "mapping_error"].includes(value.error)) safe.error = value.error;
    if (!safe.unresolved && !safe.unsupported && !safe.error) return null;
    var used = { unresolved: 0, unsupported: 0 };
    for (var item of (Array.isArray(value.records) ? value.records.slice(0, 20) : [])) {
      if (!item || !["unresolved", "unsupported"].includes(item.kind) || used[item.kind] >= safe[item.kind]) continue;
      var record = { kind: item.kind, reason: linkReasons.has(item.reason) ? item.reason : "unclassified", count: 1 };
      if (Number.isSafeInteger(item.page) && item.page > 0) record.page = item.page;
      if (Array.isArray(item.region) && item.region.length === 4
          && item.region.every(function (number) { return Number.isFinite(number) && Math.abs(number) <= 1000000; })
          && item.region[0] < item.region[2] && item.region[1] < item.region[3]) {
        record.region = item.region.map(function (number) { return Math.round(number * 1000) / 1000; });
      }
      safe.records.push(record);
      used[item.kind]++;
    }
    safe.omitted = safe.unresolved + safe.unsupported - safe.records.length;
    return safe;
  }

  function sanitizePreservationWarnings(values) {
    var reasons = new Set([
      "ambiguous_prose_ownership", "page_background_boundary", "overlapping_graphic_boundaries",
      "unconfirmed_text_band", "unsupported_label_glyphs", "label_insertion_failed",
      "unsupported_row_glyphs", "ambiguous_row_correspondence", "row_measurement_failed",
      "row_target_outside_figure", "redaction_failed", "row_insertion_failed",
      "unconfirmed_graphic_ownership", "overlapping_row_targets", "redaction_intersects_non_target",
      "row_target_occupied", "redaction_intersects_annotation", "label_target_occupied",
      "label_target_outside_figure", "region_snapshot_failed", "region_rollback_failed",
      "region_write_failed_rolled_back", "mixed_prose_composition", "explicit_formula_ownership",
      "unsupported_prose_character", "unsupported_prose_style", "insufficient_prose_anchors",
      "missing_page_geometry", "insufficient_column_space",
    ]);
    var events = new Set(["figure_text_preserved", "formula_source_preserved", "formula_source_pending",
      "body_layout_overflow"]);
    var seenOverflows = new Set();
    return (Array.isArray(values) ? values : []).filter(function (item) {
      if (!item || !events.has(item.event) || !Number.isSafeInteger(item.page) || item.page <= 0) return false;
      if (item.event === "body_layout_overflow") {
        if (item.reason !== "insufficient_column_space"
            || !Number.isSafeInteger(item.paragraph) || item.paragraph <= 0
            || !Array.isArray(item.region) || item.region.length !== 4 || !item.region.every(Number.isFinite)
            || item.region[0] >= item.region[2] || item.region[1] >= item.region[3]
            || !Number.isFinite(item.overflow_pt) || item.overflow_pt <= 0
            || !["horizontal", "vertical"].includes(item.axis)) return false;
        var key = item.page + ":" + item.paragraph;
        if (seenOverflows.has(key)) return false;
        seenOverflows.add(key);
      }
      return true;
    }).map(function (item) {
      var reason = reasons.has(item.reason) ? item.reason : "unclassified";
      var status = "pending_confirmation";
      if (item.event === "figure_text_preserved" && ![
        "unclassified", "region_rollback_failed", "label_insertion_failed", "redaction_failed", "row_insertion_failed",
      ].includes(reason)) status = "layout_preserved";
      if (item.event === "formula_source_preserved" && [
        "unsupported_prose_character", "unsupported_prose_style",
      ].includes(reason)) status = "source_preserved";
      var safe = { event: item.event, page: item.page, count: 1, reason: reason, status: status };
      if (Number.isSafeInteger(item.paragraph) && item.paragraph > 0) safe.paragraph = item.paragraph;
      if (Array.isArray(item.region) && item.region.length === 4 && item.region.every(Number.isFinite)
          && item.region[0] < item.region[2] && item.region[1] < item.region[3]) safe.region = item.region.slice();
      if (item.event === "body_layout_overflow") {
        safe.overflow_pt = item.overflow_pt;
        safe.axis = item.axis;
      }
      return safe;
    });
  }

  function redact(value, apiKey) {
    return ZoteroTranslateFilesConfig.redact(value, apiKey);
  }

  function pathToFile(path) {
    return Zotero.File.pathToFile(path);
  }

  function isExistingFile(path) {
    if (!path) return false;
    try {
      var file = pathToFile(path);
      return file.exists() && file.isFile();
    } catch (error) {
      return false;
    }
  }

  function createUniqueSuffix() {
    if (typeof Services !== "undefined" && Services.uuid) {
      return Services.uuid.generateUUID().toString().replace(/[{}]/g, "");
    }
    return Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
  }

  function readStream(stream, onChunk) {
    return (async function () {
      if (!stream || typeof stream.read !== "function") {
        throw new Error("BabelDOC 输出流不可读取。");
      }

      var decoder = new TextDecoder("utf-8");
      while (true) {
        var chunk = await stream.read();
        var byteLength = chunk && Number(chunk.byteLength);
        if (!byteLength) break;

        // Read raw bytes so a chunk ending mid-character is not mistaken for EOF.
        var decoded = decoder.decode(chunk, { stream: true });
        if (decoded) onChunk(decoded);
      }

      var remaining = decoder.decode();
      if (remaining) onChunk(remaining);
    })();
  }

  function appendTail(lines, line) {
    lines.push(line);
    if (lines.length > 50) lines.splice(0, lines.length - 50);
  }

  function isValidOutput(path) {
    if (!isExistingFile(path)) return false;
    try {
      var file = pathToFile(path);
      return Number(file.fileSize) > 0;
    } catch (error) {
      return false;
    }
  }

  async function findMonolingualOutput(workDir) {
    var candidate = null;
    await Zotero.File.iterateDirectory(workDir, function (entry) {
      if (!entry.isDir && entry.path && /\.zh\.mono\.pdf$/i.test(entry.name || "")) {
        candidate = entry.path;
      }
    });
    return candidate;
  }

  async function findDualOutput(workDir) {
    var candidate = null;
    await Zotero.File.iterateDirectory(workDir, function (entry) {
      if (!entry.isDir && entry.path && /\.zh\.dual\.pdf$/i.test(entry.name || "")) {
        candidate = entry.path;
      }
    });
    return candidate;
  }

  function formatFailure(exitCode, errorText, stderrLines, streamError, apiKey, reason) {
    var detail = errorText || firstDiagnosticLine(stderrLines) || streamError || "没有收到 BabelDOC 结果文件。";
    if (ZoteroTranslateFilesConfig && typeof ZoteroTranslateFilesConfig.formatHTMLDiagnostic === "function") {
      detail = ZoteroTranslateFilesConfig.formatHTMLDiagnostic(detail);
    }
    detail = redact(detail, apiKey).trim();
    if (detail.length > 5000) detail = detail.slice(-5000);
    var codeText = exitCode === 0 ? "" : "（退出码 " + exitCode + "）";
    var reasonText = reason ? reason + (detail ? "\n" + detail : "") : detail;
    return "BabelDOC 翻译失败" + codeText + (reasonText ? "：\n" + reasonText : "。");
  }

  function firstDiagnosticLine(lines) {
    var candidates = (lines || []).map(function (line) {
      return String(line || "").trim();
    }).filter(Boolean);
    var errorLine = candidates.find(function (line) {
      return /\b(?:ERROR|HTTP\s+\d{3}|Error code:\s*\d{3})\b|API(?:Status|Connection|Error)|rate.?limit|too many requests|quota|额度|次数|限流|ContentFilterError/i.test(line);
    });
    if (errorLine) return errorLine;
    for (var index = candidates.length - 1; index >= 0; index--) {
      if (/^Traceback \(most recent call last\):$/.test(candidates[index])) {
        var tracebackTail = candidates.slice(index + 1).filter(Boolean);
        return tracebackTail[tracebackTail.length - 1] || candidates[index];
      }
    }
    var nonInfoLine = candidates.find(function (line) {
      return !/\bINFO\b|Translation completed\./i.test(line);
    });
    return nonInfoLine || candidates[0] || "";
  }

  async function translate(attachmentItem, options) {
    var startedAt = Date.now();
    options = options || {};
    var signal = options.signal;
    var onProgress = typeof options.onProgress === "function" ? options.onProgress : function () {};
    var outputMode = options.outputMode === "dual" ? "dual" : "mono";
    var settings = ZoteroTranslateFilesConfig.getSettings();
    var useCodex = settings.useCodex === true;
    var apiKey = useCodex ? "" : settings.apiKey;
    var workDir = null;
    var logPath = null;
    var repairRequestCount = null;
    var fragmentItemCount = null;
    var codexUsage = null;
    var abortListener = null;
    var proc = null;

    async function cleanup() {
      if (!workDir) return;
      var path = workDir;
      workDir = null;
      await IOUtils.remove(path, { recursive: true, ignoreAbsent: true });
    }

    try {
      if (signal && signal.aborted) throw new Error("翻译任务已取消。");
      if (!useCodex && !apiKey) throw new Error("请先在 Zotero 设置中填写 API key。");
      if (!useCodex && (!settings.baseURL || !settings.model)) {
        throw new Error("请先填写 API Base URL 和模型名。");
      }

      var normalizedEndpoint = useCodex ? "" : ZoteroTranslateFilesConfig.chatCompletionsURL(settings.baseURL);
      if (normalizedEndpoint.indexOf("?") !== -1) {
        throw new Error(
          "BabelDOC 不支持包含查询参数的 API 地址。请移除 URL 查询参数后再翻译。"
        );
      }
      var babeldocBaseURL = useCodex ? "https://subscription.invalid/v1" : ZoteroTranslateFilesConfig.openAIBaseURLForBabelDOC(
        normalizedEndpoint
      );

      var inputPath;
      try {
        inputPath = await attachmentItem.getFilePathAsync();
      } catch (error) {
        inputPath = null;
      }
      if (!isExistingFile(inputPath)) {
        throw new Error("PDF 文件不可用：附件可能尚未下载，或链接文件已移动。");
      }

      var pythonPath = await ZoteroTranslateFilesInstaller.ensureReady({
        signal: signal,
        source: settings.downloadSource,
        onProgress: function (progress) {
          try { onProgress(progress); } catch (error) { /* Progress UI must not block setup. */ }
        },
      });
      if (!isExistingFile(pythonPath)) {
        throw new Error("无法找到自动安装的 BabelDOC Python 环境，请在设置中点击“修复环境”。");
      }
      var directML = false;
      if (settings.useDirectML) {
        directML = typeof ZoteroTranslateFilesInstaller.ensureDirectML === "function" &&
          await ZoteroTranslateFilesInstaller.ensureDirectML({
          signal: signal,
          onProgress: function (progress) {
            try { onProgress(progress); } catch (_) { /* Progress UI is optional. */ }
          },
        });
        if (!directML) {
          try { onProgress({ stage: "DirectML 不可用，改用本机 CPU 识别版面", overall: 0 }); }
          catch (_) { /* Continue on the installed CPU backend. */ }
        }
      }

      var { Subprocess } = ChromeUtils.importESModule("resource://gre/modules/Subprocess.sys.mjs");

      var dataDir = PathUtils.join(
        Zotero.DataDirectory.dir,
        "babeldoc-for-zotero"
      );
      await Zotero.File.createDirectoryIfMissingAsync(dataDir);
      var logDir = PathUtils.join(dataDir, "logs");
      await Zotero.File.createDirectoryIfMissingAsync(logDir);
      var attachmentKey = String(attachmentItem.key || attachmentItem.id || "attachment")
        .replace(/[^A-Za-z0-9_.-]/g, "-");
      var timestamp = new Date().toISOString().replace(/[:.]/g, "-");
      logPath = PathUtils.join(logDir, timestamp + "-" + attachmentKey + ".jsonl");

      var runnerURI = ZoteroTranslateFiles.rootURI + "content/python/" + RUNNER_FILENAME;
      var runnerContents = await Zotero.File.getContentsFromURL(runnerURI);
      if (!runnerContents) throw new Error("无法从插件包中读取 BabelDOC runner 脚本。");
      var runnerPath = PathUtils.join(dataDir, RUNNER_FILENAME);
      // Refresh the copied runner every job so the script from the installed XPI is used.
      await Zotero.File.putContentsAsync(runnerPath, runnerContents, "utf-8");
      // Every Python helper must be copied next to the runner: the runner loads
      // them by path and never executes from inside the addon directory.
      var pythonHelpers = [
        ["ztf_inline_formulas.py", "公式辅助模块"],
        ["ztf_layout_runtime.py", "本地版面检测运行时"],
        ["ztf_body_layout.py", "中文正文排版模块"],
        ["ztf_dense_plots.py", "密集图形显示优化模块"],
        ["ztf_codex_subscription.py", "Codex 订阅翻译模块"],
        ["ztf_pdf_text.py", "数学符号复制与搜索模块"],
        ["ztf_style_guards.py", "样式保护辅助模块"],
        ["ztf_links.py", "链接恢复辅助模块"],
        ["ztf_timing.py", "保存计时辅助模块"],
        // 0.6.0 后处理模块：runner 按路径加载，必须与 runner 一起复制到数据目录。
        ["ztf_figure_text.py", "图内文字恢复辅助模块"],
        ["ztf_figure_background.py", "图表矢量底图辅助模块"],
        ["ztf_punctuation_cleanup.py", "重复标点清理辅助模块"],
        // 0.7.0 分栏双语：规划与合成模块，runner 在双语模式下按路径加载。
        ["ztf_split_precompute.py", "Split source precompute"],
        ["ztf_split_compose.py", "分栏合成辅助模块"],
        // 0.8.0 分栏双语：底层数据认栏与中文排版变体（ADR 0009）。
        ["ztf_split_types.py", "分栏共享数据结构"],
        ["ztf_split_lines.py", "分栏切行辅助模块"],
        ["ztf_split_columns.py", "分栏认栏辅助模块"],
        ["ztf_split_margins.py", "页眉页脚判定辅助模块"],
        ["ztf_split_variants.py", "中文排版变体辅助模块"],
        // 表格 helper 已于 0.8.0 删除，见 git 历史。
      ];
      for (var helperIndex = 0; helperIndex < pythonHelpers.length; helperIndex++) {
        var helperName = pythonHelpers[helperIndex][0];
        var helperLabel = pythonHelpers[helperIndex][1];
        var helperURI = ZoteroTranslateFiles.rootURI + "content/python/" + helperName;
        var helperContents = await Zotero.File.getContentsFromURL(helperURI);
        if (!helperContents) throw new Error("无法从插件包中读取" + helperLabel + "。");
        await Zotero.File.putContentsAsync(
          PathUtils.join(dataDir, helperName), helperContents, "utf-8"
        );
      }

      // 测试包可带空 marker；正式包不带，刷新 runner 时清除历史测试开关。
      var timingMarkerPath = PathUtils.join(dataDir, "ztf_timing.enabled");
      var timingMarkerPresent = false;
      try {
        await Zotero.File.getContentsFromURL(
          ZoteroTranslateFiles.rootURI + "content/python/ztf_timing.enabled"
        );
        timingMarkerPresent = true;
      } catch (_error) {
        // 可选资源缺失是正式包的正常状态。
      }
      if (timingMarkerPresent) {
        await Zotero.File.putContentsAsync(timingMarkerPath, "", "utf-8");
      } else if (Zotero.File.pathToFile(timingMarkerPath).exists()) {
        await IOUtils.remove(timingMarkerPath, { ignoreAbsent: true });
      }

      var baseTempDir = PathUtils.tempDir;
      workDir = PathUtils.join(baseTempDir, "zotero-translate-files-" + createUniqueSuffix());
      await IOUtils.makeDirectory(workDir);
      var workingDir = PathUtils.join(workDir, "babeldoc-work");
      await IOUtils.makeDirectory(workingDir);

      var inputCopyPath = PathUtils.join(workDir, "input.pdf");
      await IOUtils.copy(inputPath, inputCopyPath);

      var args = [
        runnerPath,
        "--files", inputCopyPath,
        "--output", workDir,
        "--working-dir", workingDir,
        "--openai",
        "--openai-model", useCodex ? "codex-subscription" : settings.model,
        "--openai-base-url", babeldocBaseURL,
        "--lang-in", "en",
        "--lang-out", "zh",
        "--no-auto-extract-glossary",
        "--disable-same-text-fallback",
        // The translation prompt (terminology consistency, fragment rules) is
        // owned by ztf_babeldoc_runner.py so it cannot drift out of sync here.
        "--watermark-output-mode", "no_watermark",
        "--report-interval", "0.5",
      ];

      // BabelDOC 只生成单语中文 PDF；双语模式下由 runner 用原文与单语译文
      // 合成分栏双语 PDF（ZTF_SPLIT_DUAL=1）。
      args.push("--no-dual");

      // The API key is supplied only through the child environment, never the OS command line.
      if (apiKey && args.some(function (argument) { return argument === apiKey; })) {
        throw new Error("安全检查失败：API key 不得出现在进程参数中。");
      }

      proc = await Subprocess.call({
        command: pythonPath,
        arguments: args,
        environment: {
          ZTF_TRANSLATION_ENGINE: useCodex ? "codex" : "api",
          ZTF_CODEX_PARALLEL: useCodex && settings.codexParallel === true ? "1" : "0",
          ZTF_DIRECTML: directML ? "1" : "0",
          ZTF_OPENAI_API_KEY: apiKey,
          ZTF_TRANSLATE_REFERENCES: settings.translateReferences ? "1" : "0",
          ZTF_PRESERVE_DENSE_VECTORS: settings.preserveDenseVectors ? "1" : "0",
          ZTF_SPLIT_DUAL: outputMode === "dual" ? "1" : "0",
          ZTF_TOKEN_PARAM: useCodex ? "max_tokens" : settings.tokenParam || "max_tokens",
          ZTF_JOB_LOG_PATH: logPath,
          PYTHONUTF8: "1",
          PYTHONIOENCODING: "utf-8",
          NO_COLOR: "1",
        },
        environmentAppend: true,
        stdout: "pipe",
        stderr: "pipe",
      });

      if (proc.stdin && typeof proc.stdin.close === "function") proc.stdin.close();
      abortListener = function () {
        try {
          proc.kill();
        } catch (error) {
          // The process may have exited between the abort event and kill().
        }
      };
      if (signal) {
        signal.addEventListener("abort", abortListener, { once: true });
        if (signal.aborted) abortListener();
      }

      var stdoutBuffer = "";
      var stderrBuffer = "";
      var stderrLines = [];
      var stderrStreamError = "";
      var resultPath = null;
      var resultDualPath = null;
      var requestCount = null;
      var eventError = "";
      var eventErrorKind = "";
      var warning = null;
      var linkStats = null;
      var preservationWarnings = [];
      var linkWarning = null;

      function handleProtocolLine(rawLine) {
        var line = rawLine.replace(/\r$/, "");
        var marker;
        if (line.indexOf("ZTF_PROGRESS ") === 0) marker = "ZTF_PROGRESS ";
        else if (line.indexOf("ZTF_RESULT ") === 0) marker = "ZTF_RESULT ";
        else if (line.indexOf("ZTF_ERROR ") === 0) marker = "ZTF_ERROR ";
        else if (line.indexOf("ZTF_WARNING ") === 0) marker = "ZTF_WARNING ";
        else return;

        var event;
        try {
          event = JSON.parse(line.slice(marker.length));
        } catch (error) {
          return;
        }

        if (marker === "ZTF_PROGRESS ") {
          var overall = Number(event.overall);
          if (!Number.isFinite(overall)) overall = 0;
          var progress = {
            overall: Math.max(0, Math.min(100, overall)),
            stage: String(event.stage || "正在翻译"),
            current: event.current == null ? null : Number(event.current),
            total: event.total == null ? null : Number(event.total),
          };
          if (event.requests != null) {
            var requests = Number(event.requests);
            if (Number.isFinite(requests)) progress.requests = Math.max(0, Math.floor(requests));
          }
          if (event.planned != null) {
            var planned = Number(event.planned);
            if (Number.isFinite(planned)) progress.planned = Math.max(0, Math.floor(planned));
          }
          try {
            onProgress(progress);
          } catch (error) {
            // UI updates must not prevent the child process from being drained.
          }
        } else if (marker === "ZTF_RESULT ") {
          if (event.link_warning) linkWarning = sanitizeLinkWarning(event.link_warning);
          if (Array.isArray(event.preservation_warnings)) {
            preservationWarnings = sanitizePreservationWarnings(event.preservation_warnings);
          }
          if (event.mono) resultPath = String(event.mono);
          if (event.dual) resultDualPath = String(event.dual);
          var resultRequests = event.requests == null ? NaN : Number(event.requests);
          if (Number.isFinite(resultRequests)) requestCount = Math.max(0, Math.floor(resultRequests));
          if (useCodex && event.codex_usage) {
            var usage = event.codex_usage;
            var valid = function (n) { return Number.isSafeInteger(n) && n >= 0; };
            if (valid(usage.input) && valid(usage.output)) {
              codexUsage = { input: usage.input, output: usage.output,
                cached: valid(usage.cached) && usage.cached <= usage.input ? usage.cached : null };
            }
          }
          var repairRequests = event.repair_request_count == null ? NaN : Number(event.repair_request_count);
          if (Number.isFinite(repairRequests)) repairRequestCount = Math.max(0, Math.floor(repairRequests));
          var fragmentItems = event.fragment_item_count == null ? NaN : Number(event.fragment_item_count);
          if (Number.isFinite(fragmentItems)) fragmentItemCount = Math.max(0, Math.floor(fragmentItems));
          if (event.log_path) logPath = String(event.log_path);
          if (event.links && typeof event.links === "object") {
            linkStats = {
              source: Number(event.links.source) || 0,
              restored: Number(event.links.restored) || 0,
              unresolved: Number(event.links.unresolved) || 0,
              unsupported: Number(event.links.unsupported) || 0,
              mappingPath: event.links.mapping_path ? String(event.links.mapping_path) : null,
            };
          }
          // The runner adapts if the provider rejects the token-limit parameter;
          // remember what worked so the next job uses it from the first request.
          if (!useCodex && event.token_param && event.token_param !== settings.tokenParam &&
              ZoteroTranslateFilesConfig && typeof ZoteroTranslateFilesConfig.setTokenParam === "function") {
            try {
              ZoteroTranslateFilesConfig.setTokenParam(String(event.token_param));
            } catch (error) {
              // Remembering the dialect is an optimisation; never fail the job for it.
            }
          }
        } else if (marker === "ZTF_ERROR ") {
          var errorDetail = event.message || event.error || "BabelDOC 报告了错误。";
          if (ZoteroTranslateFilesConfig && typeof ZoteroTranslateFilesConfig.formatHTMLDiagnostic === "function") {
            errorDetail = ZoteroTranslateFilesConfig.formatHTMLDiagnostic(errorDetail);
          }
          eventError = redact(errorDetail, apiKey);
          eventErrorKind = String(event.kind || "");
        } else if (marker === "ZTF_WARNING ") {
          if (event.link_warning) linkWarning = sanitizeLinkWarning(event.link_warning);
          var failedParagraphs = Number(event.failed_paragraphs);
          var warningTables = [];
          if (Array.isArray(event.tables)) {
            event.tables.forEach(function (table) {
              if (!table || typeof table !== "object") return;
              var page = Number(table.page);
              warningTables.push({
                table: String(table.table || "未编号表"),
                page: Number.isFinite(page) ? Math.max(1, Math.floor(page)) : null,
                reason: String(table.reason || ""),
              });
            });
          }
          var translatedParagraphs = Number(event.translated_paragraphs);
          warning = {
            failed_paragraphs: Number.isFinite(failedParagraphs)
              ? Math.max(0, Math.floor(failedParagraphs))
              : 0,
            translated_paragraphs: Number.isFinite(translatedParagraphs)
              ? Math.max(0, Math.floor(translatedParagraphs))
              : 0,
            degraded: event.degraded === true,
            message: redact(event.message || "部分段落翻译失败。", apiKey),
            tables: warningTables,
          };
        }
      }

      var stdoutTask = readStream(proc.stdout, function (chunk) {
        stdoutBuffer += chunk;
        var newline;
        while ((newline = stdoutBuffer.indexOf("\n")) !== -1) {
          handleProtocolLine(stdoutBuffer.slice(0, newline));
          stdoutBuffer = stdoutBuffer.slice(newline + 1);
        }
      }).catch(function (error) {
        stderrStreamError = stderrStreamError || redact(error && error.message, apiKey);
      });

      var stderrTask = readStream(proc.stderr, function (chunk) {
        stderrBuffer += chunk;
        var newline;
        while ((newline = stderrBuffer.indexOf("\n")) !== -1) {
          appendTail(stderrLines, redact(stderrBuffer.slice(0, newline).replace(/\r$/, ""), apiKey));
          stderrBuffer = stderrBuffer.slice(newline + 1);
        }
      }).catch(function (error) {
        stderrStreamError = stderrStreamError || redact(error && error.message, apiKey);
      });

      var exitResult = null;
      var waitTask = proc.wait().then(function (result) {
        exitResult = result;
      }).catch(function (error) {
        stderrStreamError = stderrStreamError || redact(error && error.message, apiKey);
      });

      await Promise.all([stdoutTask, stderrTask, waitTask]);
      if (stdoutBuffer) handleProtocolLine(stdoutBuffer);
      if (stderrBuffer) appendTail(stderrLines, redact(stderrBuffer.replace(/\r$/, ""), apiKey));

      if (signal && signal.aborted) throw new Error("翻译任务已取消。");

      var exitCode = exitResult && exitResult.exitCode;
      if (eventError) {
        var eventFailure = new Error(eventError);
        if (eventErrorKind) eventFailure.kind = eventErrorKind;
        throw eventFailure;
      }
      if (exitCode !== 0) {
        throw new Error(formatFailure(exitCode, eventError, stderrLines, stderrStreamError, apiKey));
      }

      // 请求的输出模式缺失时，只要 BabelDOC 产出了另一种有效 PDF，
      // 就降级导入已有产物并警告，而不是丢掉整篇结果。
      function withDegradedWarning(currentWarning, message) {
        var base = currentWarning || { failed_paragraphs: 0, message: "", tables: [] };
        var mergedMessage = base.message && message ? base.message + "；" + message : base.message || message;
        return {
          failed_paragraphs: base.failed_paragraphs,
          translated_paragraphs: base.translated_paragraphs || 0,
          degraded: true,
          message: redact(mergedMessage, apiKey),
          tables: base.tables || [],
        };
      }

      var artifacts = [];
      if (outputMode === "dual") {
        if (!resultDualPath) resultDualPath = await findDualOutput(workDir);
        if (!resultPath) resultPath = await findMonolingualOutput(workDir);
        if (isValidOutput(resultDualPath)) {
          artifacts = [{ kind: "dual", path: resultDualPath }];
        } else if (isValidOutput(resultPath)) {
          artifacts = [{ kind: "mono", path: resultPath }];
          warning = withDegradedWarning(
            warning,
            "",
          );
          warning.messageID = "babeldoc-for-zotero-split-dual-fallback";
        } else {
          throw new Error(formatFailure(
            exitCode,
            eventError,
            stderrLines,
            stderrStreamError,
            apiKey,
            "未生成有效的双语对照 PDF。",
          ));
        }
      } else {
        if (!resultPath) resultPath = await findMonolingualOutput(workDir);
        if (isValidOutput(resultPath)) {
          artifacts = [{ kind: "mono", path: resultPath }];
        } else if (isValidOutput(resultDualPath)) {
          // mono 模式传了 --no-dual，正常不会出现双语产物；这是防御
          // BabelDOC 异常写盘顺序的兜底，避免丢弃已生成的有效 PDF。
          artifacts = [{ kind: "dual", path: resultDualPath }];
          warning = withDegradedWarning(
            warning,
            "未生成有效的中文 PDF，已自动降级导出双语对照译本。",
          );
        } else {
          throw new Error(formatFailure(
            exitCode,
            eventError,
            stderrLines,
            stderrStreamError,
            apiKey,
            "未生成有效的中文 PDF。",
          ));
        }
      }

      var bytes = null;
      try {
        var measured = Number(pathToFile(artifacts[0].path).fileSize);
        if (Number.isSafeInteger(measured) && measured > 0) bytes = measured;
      } catch (_) {
        // A missing metric must not discard a validated export.
      }
      return {
        outputPath: artifacts[0].path,
        outputBytes: bytes,
        exportMs: Math.max(0, Date.now() - startedAt),
        outputPaths: artifacts,
        warning: warning,
        preservationWarnings: preservationWarnings,
        linkWarning: linkWarning,
        requestCount: requestCount,
        codexUsage: codexUsage,
        repairRequestCount: repairRequestCount,
        fragmentItemCount: fragmentItemCount,
        logPath: logPath,
        linkStats: linkStats,
        linkMappingPath: linkStats && linkStats.mappingPath ? linkStats.mappingPath : null,
        cleanup: cleanup,
      };
    } catch (error) {
      try {
        await cleanup();
      } catch (cleanupError) {
        // Preserve the original failure; the queue reports cleanup failures after successful imports.
      }
      var wrappedError = new Error(redact(error && error.message ? error.message : error, apiKey));
      if (error && error.kind) wrappedError.kind = error.kind;
      if (error && error.logPath) wrappedError.logPath = error.logPath;
      else if (logPath) wrappedError.logPath = logPath;
      throw wrappedError;
    } finally {
      if (signal && abortListener) signal.removeEventListener("abort", abortListener);
    }
  }

  return { translate: translate };
})();
