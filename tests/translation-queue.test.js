const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(
  path.join(__dirname, "../addon/content/modules/queue.js"),
  "utf8"
);
const configSource = fs.readFileSync(
  path.join(__dirname, "../addon/content/modules/config.js"),
  "utf8"
);

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function makeHarness(options = {}) {
  const notices = [];
  const progressWindows = [];
  const imports = [];
  const failures = [];
  const logs = [];
  const alerts = [];
  const scheduledCallbacks = [];
  const timers = new Map();
  let timerID = 0;
  let now = 0;
  const mainWindow = { name: "most-recent-zotero-window" };
  const progressWindowSet = { add() {} };
  const formatValueCalls = [];
  const formatValueBase = options.formatValue || function (key, args) {
    if (key === "babeldoc-for-zotero-progress-summary") {
      return Promise.resolve("导出 " + args.elapsed + " · " + args.size);
    }
    if (key === "babeldoc-for-zotero-progress-elapsed") {
      return Promise.resolve("（已用时 " + ((args && args.elapsed) || "") + "）");
    }
    if (key === "babeldoc-for-zotero-table-warning-entry") {
      return Promise.resolve(
        String((args && args.table) || "")
        + "（第 " + String((args && args.page) || "") + " 页）"
      );
    }
    if (key === "babeldoc-for-zotero-table-unnumbered") {
      return Promise.resolve("未编号表");
    }
    if (key === "babeldoc-for-zotero-table-warning-separator") {
      return Promise.resolve("，");
    }
    if (key === "babeldoc-for-zotero-table-header-unreliable") {
      return Promise.resolve(
        "（" + String((args && args.tables) || "") + "：表头未能可靠识别，表体按内容规则处理）"
      );
    }
    return Promise.resolve("");
  };
  const formatValue = (key, args) => {
    formatValueCalls.push({ key, args });
    return formatValueBase(key, args);
  };
  mainWindow.document = { l10n: { formatValue } };
  mainWindow.MozXULElement = { insertFTLIfNeeded() {} };
  const items = new Map();
  const settings = options.settings || {
    baseURL: "https://example.test/v1",
    apiKey: "key",
    model: "model",
  };
  const context = {
    ZoteroTranslateFiles: { log: message => logs.push(String(message)) },
    ZoteroTranslateFilesAttachments: {
      isTranslatablePDF: item => !!item && item.translatable !== false,
    },
    Services: {
      prompt: {
        alert(parent, title, message) { alerts.push({ parent, title, message }); },
      },
    },
    setTimeout(callback, delay) {
      const id = ++timerID;
      if (delay === 0) scheduledCallbacks.push({ callback, delay });
      else timers.set(id, { callback, at: now + delay });
      return id;
    },
    clearTimeout: id => timers.delete(id),
    Date: class extends Date { static now() { return now; } },
    Zotero: {
      locale: options.locale || "zh-CN",
      Prefs: {
        get(name) {
          const prefix = "extensions.babeldoc-for-zotero.";
          return settings[name.slice(prefix.length)];
        },
      },
      Items: { get: id => items.get(id) },
      getMainWindow: () => mainWindow,
      ProgressWindowSet: progressWindowSet,
      ProgressWindow: function (settings = {}) {
        const notice = { descriptions: [], texts: [], shown: false };
        const unloadListeners = new Set();
        const loadListeners = new Set();
        notice.domWindow = {
          closed: false,
          earlyUnloads: 0,
          addEventListener(type, listener) {
            if (type === "load") loadListeners.add(listener);
            else if (type === "unload") unloadListeners.add(listener);
            else assert.fail("unexpected DOM event type: " + type);
          },
          removeEventListener(type, listener) {
            if (type === "load") loadListeners.delete(listener);
            else if (type === "unload") unloadListeners.delete(listener);
            else assert.fail("unexpected DOM event type: " + type);
          },
          dispatch(type) {
            const active = type === "load" ? [...loadListeners] : [...unloadListeners];
            for (const listener of active) listener({ type, target: this });
          },
          close() {
            this.closed = true;
            notice.closed = true;
            this.dispatch("unload");
          },
          get unloadListenerCount() { return unloadListeners.size; },
          get loadListenerCount() { return loadListeners.size; },
        };
        if (settings.closeOnClick === false) progressWindows.push(notice);
        else notices.push(notice);
        this.changeHeadline = () => {};
        this.addDescription = value => notice.descriptions.push(value);
        this.show = () => {
          notice.shown = true;
          progressWindowSet.add(notice.domWindow, this);
          // Zotero 异步打开进度窗口（先 about:blank，再加载 chrome 文档）：
          // 初次文档的 unload 先于 "load" 触发，队列必须忽略这次早期 unload。
          notice.domWindow.earlyUnloads++;
          notice.domWindow.dispatch("unload");
          notice.domWindow.dispatch("load");
          if (options.failProgressShow && settings.closeOnClick === false) throw new Error("show failed");
        };
        this.close = () => {
          notice.publicCloseCalls = (notice.publicCloseCalls || 0) + 1;
          notice.domWindow.close();
        };
        notice.close = () => this.close();
        this.startCloseTimer = (...args) => { notice.closeTimerArgs = args; };
        this.ItemProgress = function (...args) {
          notice.itemProgressArgs = args;
          this.setProgress = value => { notice.progress = value; };
          this.setText = value => { notice.text = value; notice.texts.push(value); };
          this.setError = () => { notice.error = true; };
        };
      },
      debug: message => logs.push(String(message)),
    },
    ZoteroTranslateFilesRunner: options.runner || { translate: async () => "output.pdf" },
  };
  vm.runInNewContext(configSource, context, { filename: "config.js" });
  if (options.useAbortController !== false) context.AbortController = AbortController;
  vm.runInNewContext(source, context, { filename: "queue.js" });

  const queue = context.ZoteroTranslateFilesQueue;
  queue.setImporter(options.importer || {
    importResult: async (item, outputPath) => {
      imports.push([item.id, outputPath]);
      const title = typeof item.getField === "function" ? item.getField("title") : "PDF";
      return { getField: () => String(title || "PDF") + "（中文译本）" };
    },
  });
  const originalFailureHandler = queue.onJobFailed;
  queue.onJobFailed = (job, error) => {
    failures.push({ id: job.attachmentID, message: String(error.message || error) });
    originalFailureHandler(job, error);
  };
  queue.init();

  return {
    queue,
    items,
    failures,
    logs,
    notices,
    progressWindows,
    imports,
    settings,
    alerts,
    mainWindow,
    progressWindowSet,
    formatValueCalls,
    get activeTimers() { return timers.size; },
    async advanceTime(milliseconds) {
      const target = now + milliseconds;
      while (true) {
        const next = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
        if (!next || next[1].at > target) break;
        now = next[1].at;
        timers.delete(next[0]);
        next[1].callback();
        await settleLocalization();
      }
      now = target;
      await settleLocalization();
    },
    flushAlerts() {
      while (scheduledCallbacks.length) {
        const scheduled = scheduledCallbacks.shift();
        assert.equal(scheduled.delay, 0, "failure alerts should be deferred without a delay");
        scheduled.callback();
      }
    },
  };
}

async function settleLocalization() {
  // 多层异步 Fluent 格式化（表名/分隔符/警告）需要更多微任务轮次才能落盘。
  for (let i = 0; i < 30; i++) await Promise.resolve();
}

async function nativePopupUnloadStopsTimersAndInvalidatesLateLocalization() {
  const finish = deferred();
  const lateLabels = [];
  let reportProgress;
  const harness = makeHarness({
    formatValue() {
      const label = deferred();
      lateLabels.push(label);
      return label.promise;
    },
    runner: { translate(_item, { onProgress }) { reportProgress = onProgress; return finish.promise; } },
  });
  const originalAdd = harness.progressWindowSet.add;
  harness.items.set(1, { id: 1 });
  harness.queue.enqueue([1]);
  assert.equal(harness.progressWindowSet.add, originalAdd, "restore registration after show");
  await harness.advanceTime(1000);
  assert.equal(harness.activeTimers, 1);
  const window = harness.progressWindows[0];
  const textsBeforeClose = window.texts.length;
  // Close the native DOM popup directly: never forward through ProgressWindow.close().
  window.domWindow.close();
  assert.equal(window.publicCloseCalls || 0, 0);
  assert.equal(harness.activeTimers, 0, "native popup unload must immediately release its timer");
  assert.equal(window.domWindow.unloadListenerCount, 0, "remove the owned unload listener");
  lateLabels.forEach(label => label.resolve("LATE AFTER NATIVE CLOSE"));
  await settleLocalization();
  reportProgress({ stage: "Generate PDF", overall: 80 });
  await harness.advanceTime(3000);
  assert.equal(harness.activeTimers, 0, "native close must not allow the timer to reschedule");
  assert.equal(window.texts.length, textsBeforeClose, "late labels and progress must not touch a destroyed popup");
  finish.resolve("translated.pdf");
  await harness.queue.onIdle();
  assert.equal(harness.activeTimers, 0);
  assert.equal(harness.imports.length, 1, "closing UI must not cancel translation or import");
}

async function earlyAboutBlankUnloadDoesNotStopProgressTicking() {
  const finish = deferred();
  const harness = makeHarness({ runner: { translate: () => finish.promise } });
  harness.items.set(1, { id: 1 });
  harness.queue.enqueue([1]);
  const window = harness.progressWindows[0];
  assert.equal(
    window.domWindow.earlyUnloads,
    1,
    "the harness must simulate the about:blank unload that precedes the popup load"
  );
  assert.match(window.text, /正在准备 BabelDOC/, "the initial stage text must be shown");
  const textsAfterOpen = window.texts.length;
  // 窗口打开后 Fluent 计时文案会异步预取，先等微任务完成再断言秒数。
  await settleLocalization();

  await harness.advanceTime(1000);
  assert.equal(
    harness.activeTimers,
    1,
    "an unload fired before the popup document loads must not stop the progress timer"
  );
  assert.match(window.text, /（已用时 0:01）/, "the timer must start counting after the popup opens");
  await harness.advanceTime(1000);
  assert.match(window.text, /（已用时 0:02）/, "the timer must keep ticking every second");
  assert.equal(window.progress, 0, "opening the window must not invent progress");
  assert.ok(window.texts.length >= textsAfterOpen + 2, "each tick must refresh the DOM text");

  // 弹窗文档 load 之后的真实 unload 仍必须释放计时器。
  window.domWindow.close();
  assert.equal(harness.activeTimers, 0, "a post-load unload must stop the progress timer");
  assert.equal(window.domWindow.unloadListenerCount, 0, "the owned unload listener must be removed");
  assert.equal(window.domWindow.loadListenerCount, 0, "the owned load listener must be removed");
  const textsAfterClose = window.texts.length;
  await harness.advanceTime(3000);
  assert.equal(window.texts.length, textsAfterClose, "a destroyed popup must not receive ticks");

  finish.resolve("translated.pdf");
  await harness.queue.onIdle();
  assert.equal(harness.imports.length, 1, "closing the progress window must not cancel translation");
  assert.equal(harness.activeTimers, 0);
}

async function failedShowRestoresRegistrationAndRemovesUnloadListener() {
  const harness = makeHarness({ failProgressShow: true });
  const originalAdd = harness.progressWindowSet.add;
  harness.items.set(1, { id: 1 });
  harness.queue.enqueue([1]);
  await harness.queue.onIdle();
  assert.equal(harness.progressWindowSet.add, originalAdd, "restore registration even when show throws");
  assert.equal(harness.progressWindows[0].domWindow.unloadListenerCount, 0);
  assert.equal(harness.activeTimers, 0);
  assert.equal(harness.imports.length, 1, "a progress UI failure must not stop translation");
}

async function silentStagesKeepShowingRealElapsedTime() {
  const finish = deferred();
  let reportProgress;
  const harness = makeHarness({ runner: {
    translate(_item, { onProgress }) {
      reportProgress = onProgress;
      onProgress({ overall: 39, stage: "Translate Paragraphs", requests: 1, planned: 1 });
      return finish.promise;
    },
  } });
  const originalHook = harness.queue.onProgress;
  let progressEvents = 0;
  harness.queue.onProgress = (job, progress) => {
    progressEvents++;
    originalHook(job, progress);
  };
  harness.items.set(1, { id: 1 });
  harness.queue.enqueue([1]);
  const window = harness.progressWindows[0];
  const before = window.texts.length;
  await harness.advanceTime(3000);
  assert.ok(window.texts.length >= before + 3, "silent requests must refresh text every second");
  for (const elapsed of ["0:01", "0:02", "0:03"]) {
    assert.ok(window.texts.some(text => text.includes(elapsed)), "show real elapsed time " + elapsed);
  }
  assert.equal(window.progress, 39, "the timer must not advance real percentage");
  assert.match(window.text, /Translate Paragraphs（已用时 0:0[1-3]） · 39% · 请求 1\/1/);
  assert.equal(progressEvents, 1, "UI ticks must not fabricate public progress events");

  reportProgress({ overall: 40, stage: "Translate Paragraphs", requests: 2, planned: 3 });
  harness.queue.enqueue([1]);
  await harness.advanceTime(1000);
  assert.match(window.text, /0:04/, "same-stage progress and queue updates must retain elapsed time");
  assert.match(window.text, /40% · 请求 2\/3/);
  await harness.advanceTime(60000);
  assert.match(window.text, /1:04/);
  assert.equal(window.progress, 40, "a long wait must not invent progress or a timeout failure");
  assert.equal(harness.failures.length, 0);
  reportProgress({ overall: 80, stage: "Generate PDF", requests: 2, planned: 3 });
  await settleLocalization();
  assert.match(window.text, /0:00/, "a new stage resets elapsed time");
  await harness.advanceTime(1000);
  assert.match(window.text, /Generate PDF（已用时 0:0[01]） · 80%/);
  assert.match(window.text, /0:01/);
  finish.resolve("translated.pdf");
  await harness.queue.onIdle();
  assert.equal(harness.activeTimers, 0);
}

async function stageTimersStayWithTheirJobAndStopOnTerminalPaths() {
  for (const outcome of ["success", "failure", "cancelAll", "shutdown", "close"]) {
    const first = deferred();
    const second = deferred();
    const secondStarted = deferred();
    const harness = makeHarness({ runner: {
      translate(item, { onProgress }) {
        onProgress({ overall: 39, stage: "Translate Paragraphs", requests: 1, planned: 1 });
        if (item.id === 1) return first.promise;
        secondStarted.resolve();
        return second.promise;
      },
    } });
    harness.items.set(1, { id: 1 });
    harness.items.set(2, { id: 2 });
    const failureTimerCounts = [];
    const onJobFailed = harness.queue.onJobFailed;
    harness.queue.onJobFailed = (job, error) => {
      failureTimerCounts.push(harness.activeTimers);
      onJobFailed(job, error);
    };
    harness.queue.enqueue([1, 2]);
    await harness.advanceTime(2000);
    const firstWindow = harness.progressWindows[0];
    if (outcome === "cancelAll" || outcome === "shutdown") {
      harness.queue[outcome]();
      assert.equal(harness.activeTimers, 0, outcome + " clears immediately even before runner settles");
    } else if (outcome === "close") {
      firstWindow.close();
      assert.equal(harness.activeTimers, 0, "destroying the progress window clears its timer");
    }
    if (outcome === "failure") first.reject(new Error("provider failed"));
    else first.resolve("first.pdf");
    if (outcome === "cancelAll" || outcome === "shutdown") {
      await harness.queue.onIdle();
      assert.equal(harness.progressWindows.length, 1);
    } else {
      await secondStarted.promise;
      await settleLocalization();
      assert.equal(harness.activeTimers, 1, "only the next job owns a timer after " + outcome);
      assert.match(harness.progressWindows[1].text, /0:00/, "same stage in the next job starts fresh");
      const firstTexts = firstWindow.texts.length;
      await harness.advanceTime(1000);
      assert.equal(firstWindow.texts.length, firstTexts, "old timer must not touch its completed window");
      assert.match(harness.progressWindows[1].text, /0:01/);
      second.resolve("second.pdf");
      await harness.queue.onIdle();
    }
    assert.equal(harness.activeTimers, 0, outcome + " must release timers");
    assert.ok(harness.progressWindows.every(window => window.domWindow.unloadListenerCount === 0),
      outcome + " must remove popup unload listeners");
    assert.deepEqual(failureTimerCounts, outcome === "failure" ? [0] : [],
      "stop before notifying the failure hook");
    const counts = harness.progressWindows.map(window => window.texts.length);
    await harness.advanceTime(5000);
    assert.deepEqual(harness.progressWindows.map(window => window.texts.length), counts);
  }
}

async function modelTranslatingStageShowsLocalElapsed() {
  const finish = deferred();
  const harness = makeHarness({ runner: { translate(_item, { onProgress }) {
    onProgress({ overall: 25, stage: "模型正在翻译", requests: 1, planned: 1 });
    return finish.promise;
  } } });
  harness.items.set(1, { id: 1 });
  harness.queue.enqueue([1]);
  await harness.advanceTime(2000);
  assert.match(
    harness.progressWindows[0].text,
    /模型正在翻译（已用时 0:02） · 25% · 请求 1\/1/,
    "long model requests must show the requested local stage text",
  );
  finish.resolve("translated.pdf");
  await harness.queue.onIdle();
}

async function elapsedTextStaysCurrentAndStopsOnCompletion() {
  const finish = deferred();
  const nextFinish = deferred();
  const nextStarted = deferred();
  let reportProgress;
  const harness = makeHarness({ runner: { translate(item, { onProgress }) {
    if (item.id === 2) { nextStarted.resolve(); return nextFinish.promise; }
    reportProgress = onProgress;
    return finish.promise;
  } } });
  harness.items.set(1, { id: 1 });
  harness.items.set(2, { id: 2 });
  harness.queue.enqueue([1, 2]);
  await harness.advanceTime(2000);
  const window = harness.progressWindows[0];
  assert.match(window.text, /（已用时 0:02）/, "silent request must keep the local timer moving");
  reportProgress({ stage: "Generate PDF", overall: 80 });
  await settleLocalization();
  assert.match(window.text, /Generate PDF（已用时 0:00） · 80%/,
    "a new stage restarts the local timer");
  finish.resolve("translated.pdf");
  await nextStarted.promise;
  await settleLocalization();
  const completedText = window.text;
  assert.equal(window.text, completedText, "completion text must stay stable");
  nextFinish.resolve("next.pdf");
  await harness.queue.onIdle();
  assert.equal(harness.activeTimers, 0);
}

async function timersStopBeforeAsyncResultCleanupCompletes() {
  const cleanupStarted = deferred();
  const cleanupFinished = deferred();
  const harness = makeHarness({ runner: { translate: async () => ({
    outputPath: "translated.pdf",
    cleanup() { cleanupStarted.resolve(); return cleanupFinished.promise; },
  }) } });
  harness.items.set(1, { id: 1 });
  harness.queue.enqueue([1]);
  await cleanupStarted.promise;
  assert.equal(harness.activeTimers, 0, "completed translation must stop ticking before cleanup finishes");
  const count = harness.progressWindows[0].texts.length;
  await harness.advanceTime(3000);
  assert.equal(harness.progressWindows[0].texts.length, count);
  cleanupFinished.resolve();
  await harness.queue.onIdle();
}

async function localizationErrorsFallBackWithoutStoppingTheQueue() {
  for (const formatValue of [() => { throw new Error("private diagnostic"); },
    () => Promise.reject(new Error("private diagnostic")), () => ""]) {
    const finish = deferred();
    const harness = makeHarness({ formatValue, runner: { translate: () => finish.promise } });
    harness.items.set(1, { id: 1 });
    harness.queue.enqueue([1]);
    await harness.advanceTime(1000);
    await settleLocalization();
    assert.match(
      harness.progressWindows[0].text,
      /0:01/,
      "the local timer must keep running when localization fails"
    );
    assert.ok(!harness.logs.join("\n").includes("private diagnostic"));
    finish.resolve("translated.pdf");
    await harness.queue.onIdle();
    assert.equal(harness.activeTimers, 0);
  }
}

async function fifoDedupeAndContinueAfterFailure() {
  const firstJob = deferred();
  const started = [];
  const failures = [];
  let active = 0;
  let maxActive = 0;
  const harness = makeHarness({
    runner: {
      translate(item) {
        started.push(item.id);
        active++;
        maxActive = Math.max(maxActive, active);
        const result = item.id === 1
          ? firstJob.promise
          : item.id === 2
            ? Promise.reject(new Error("translation failed"))
            : Promise.resolve("output.pdf");
        return result.finally(() => { active--; });
      },
    },
  });
  harness.queue.onJobFailed = (job, error) => failures.push([job.attachmentID, error.message]);
  for (const id of [1, 2, 3]) harness.items.set(id, { id });

  const initial = harness.queue.enqueue([1, 2, 1]);
  assert.deepEqual(
    { addedCount: initial.addedCount, duplicateCount: initial.duplicateCount, aheadCount: initial.aheadCount },
    { addedCount: 2, duplicateCount: 1, aheadCount: 0 }
  );
  assert.deepEqual(started, [1], "only the first FIFO job may start initially");

  const additional = harness.queue.enqueue([2, 3]);
  assert.deepEqual(
    { addedCount: additional.addedCount, duplicateCount: additional.duplicateCount, aheadCount: additional.aheadCount },
    { addedCount: 1, duplicateCount: 1, aheadCount: 2 }
  );
  assert.ok(harness.notices[1].descriptions.some(text => text.includes("已忽略 1 篇重复任务")));

  const idle = harness.queue.onIdle();
  firstJob.resolve("first.pdf");
  await idle;

  assert.deepEqual(started, [1, 2, 3], "jobs must remain FIFO and duplicates must not run");
  assert.deepEqual(failures, [[2, "translation failed"]]);
  assert.equal(maxActive, 1, "the queue must never run two jobs concurrently");
}

async function validatesSettingsBeforeStarting() {
  const subscription = { useCodex: true };
  const once = [];
  const jobs = makeHarness({
    settings: subscription,
    runner: { translate: async item => {
      once.push(item.id);
      Object.assign(subscription, {useCodex:false, apiKey:"key", baseURL:"https://example.test/v1", model:"paid"});
      return { outputPath: "sample.pdf", codexUsage: { input: 12, output: 5 },
        outputBytes: 4559003, exportMs: 495695, logPath: "export.jsonl" };
    } },
  });
  jobs.items.set(1, {id:1});
  jobs.items.set(2, {id:2});
  jobs.queue.enqueue([1, 2]);
  await jobs.queue.onIdle();
  assert.deepEqual(once, [1], "订阅任务排队期间切换配置不能调用 API");
  assert.ok(jobs.progressWindows[0].texts.some(t => t.includes("Codex 输入 12 / 输出 5 token")));
  await settleLocalization();
  assert.match(jobs.progressWindows[0].text, /导出 8:15 · 4.56 MB/);
  assert.match(jobs.progressWindows[0].text, /Codex 输入 12/);
  const failures = [];
  let runnerCalls = 0;
  const harness = makeHarness({
    settings: { baseURL: "", apiKey: "", model: "" },
    runner: { translate: async () => { runnerCalls++; return "output.pdf"; } },
  });
  harness.queue.onJobFailed = (job, error) => failures.push(error.message);
  harness.items.set(10, { id: 10 });

  harness.queue.enqueue([10]);
  await harness.queue.onIdle();

  assert.equal(runnerCalls, 0);
  assert.equal(failures.length, 1);
  assert.match(failures[0], /Zotero 设置/);
  assert.match(failures[0], /API Base URL/);
  assert.doesNotMatch(failures[0], /BabelDOC 路径/);
}

async function rechecksTranslatablePDFBeforeRunnerStarts() {
  const firstTranslation = deferred();
  const started = [];
  const harness = makeHarness({
    runner: {
      translate(item) {
        started.push(item.id);
        return item.id === 44 ? firstTranslation.promise : Promise.resolve("unexpected.pdf");
      },
    },
  });
  const firstItem = { id: 44 };
  const queuedItem = { id: 45, translatable: true };
  harness.items.set(firstItem.id, firstItem);
  harness.items.set(queuedItem.id, queuedItem);

  harness.queue.enqueue([firstItem.id, queuedItem.id]);
  assert.deepEqual(started, [44], "the second item waits behind the active translation");
  queuedItem.translatable = false;

  const idle = harness.queue.onIdle();
  firstTranslation.resolve("first.pdf");
  await idle;

  assert.deepEqual(started, [44], "a queued attachment that is no longer translatable must be skipped");
  assert.equal(harness.progressWindows.length, 1, "skipped items must not open a translation progress window");
  assert.deepEqual(harness.failures, [], "a stale queue entry is not a translation failure");
}

async function cancelAbortsRunningJobAndDropsPendingJobs() {
  const started = [];
  const failures = [];
  let observedSignal;
  let abortEvents = 0;
  const harness = makeHarness({
    useAbortController: false,
    runner: {
      translate(item, { signal }) {
        started.push(item.id);
        observedSignal = signal;
        return new Promise((resolve, reject) => {
          signal.addEventListener("abort", () => {
            abortEvents++;
            reject(new Error("aborted"));
          }, { once: true });
        });
      },
    },
  });
  harness.queue.onJobFailed = (_job, error) => failures.push(error.message);
  harness.items.set(20, { id: 20 });
  harness.items.set(21, { id: 21 });

  harness.queue.enqueue([20, 21]);
  const idle = harness.queue.onIdle();
  harness.queue.shutdown();
  await idle;

  assert.equal(observedSignal.aborted, true, "shutdown cancellation must reach the runner signal");
  assert.equal(abortEvents, 1, "the fallback signal must dispatch abort listeners");
  assert.deepEqual(started, [20], "pending jobs must be discarded on cancellation");
  assert.deepEqual(failures, [], "shutdown cancellation must not be reported as a translation failure");
  harness.flushAlerts();
  assert.deepEqual(harness.alerts, [], "shutdown cancellation must not show a failure alert");
}

async function failureAlertsAreDeferredRedactedAndQueueContinues() {
  const secret = "DEMO_SECRET_KEY_987";
  const started = [];
  const harness = makeHarness({
    settings: {
      baseURL: "https://example.test/v1",
      apiKey: secret,
      model: "model",
    },
    runner: {
      async translate(item) {
        started.push(item.id);
        if (item.id === 32) {
          throw new Error(
            "HTTP 401 Unauthorized\nAuthorization: Bearer bearer-secret-value\n" +
            "scope_Bearer boundary-bearer-secret prefix_sk-1234567890 " + secret
          );
        }
        return "next-output.pdf";
      },
    },
  });
  harness.items.set(32, { id: 32, getField: () => "First paper" });
  harness.items.set(33, { id: 33, getField: () => "Second paper" });

  harness.queue.enqueue([32, 33]);
  await harness.queue.onIdle();

  assert.deepEqual(started, [32, 33], "the next job must start without waiting for the alert");
  assert.deepEqual(harness.alerts, [], "the alert should be scheduled after the queue advances");
  harness.flushAlerts();

  assert.equal(harness.alerts.length, 1, "a failed job should produce exactly one alert");
  assert.equal(harness.alerts[0].parent, harness.mainWindow, "the prompt should use Zotero's latest main window");
  assert.equal(harness.alerts[0].title, "翻译失败");
  assert.match(harness.alerts[0].message, /First paper/);
  assert.match(harness.alerts[0].message, /API key 无效或无权限/);
  assert.match(harness.alerts[0].message, /技术详情：.*HTTP 401/);
  for (const sensitive of [secret, "bearer-secret-value", "boundary-bearer-secret", "sk-1234567890"]) {
    assert.ok(!harness.alerts[0].message.includes(sensitive), "alerts must redact API credentials");
    assert.ok(!harness.logs.join("\n").includes(sensitive), "logs must redact API credentials");
  }
}

async function failureAlertsMapCommonCausesAndShutdownSuppressesPendingAlerts() {
  const cases = [
    ["HTTP 403 Forbidden", "API key 无效或无权限"],
    ["invalid_api_key", "API key 无效或无权限"],
    ["HTTP 404 Client Error: Not Found", "接口地址或模型名不正确"],
    ["model_not_found", "接口地址或模型名不正确"],
    ["HTTP 429 Too Many Requests", "请求过于频繁或额度不足（接口可能已达到请求次数上限）"],
    ["insufficient_quota", "请求过于频繁或额度不足（接口可能已达到请求次数上限）"],
    ["BabelDOC 不支持包含查询参数的 API 地址", "BabelDOC 不支持包含查询参数的接口地址"],
    ["ConnectError: ECONNREFUSED", "无法连接到接口地址"],
    ["spawn C:\\babeldoc\\python.exe ENOENT", "找不到 BabelDOC，请重新翻译或在设置中点击“修复环境”"],
    ["python.exe not found", "找不到 BabelDOC，请重新翻译或在设置中点击“修复环境”"],
    ["找不到 BabelDOC 环境中的 python.exe", "找不到 BabelDOC，请重新翻译或在设置中点击“修复环境”"],
    ["No module named 'babeldoc'", "找不到 BabelDOC，请重新翻译或在设置中点击“修复环境”"],
    ["PDF 文件不可用：附件可能尚未下载", "PDF 文件不存在（可能尚未下载）"],
    ["BabelDOC 没有返回可导入的译本文件。", "BabelDOC 未生成可导入的中文 PDF"],
    ["Zotero 未能创建译本附件。", "无法导入中文译本"],
  ];
  const harness = makeHarness();

  for (let index = 0; index < cases.length; index++) {
    harness.queue.onJobFailed(
      { attachmentID: index + 60, attachmentTitle: "Failure case " + index },
      new Error(cases[index][0])
    );
  }
  harness.flushAlerts();

  assert.equal(harness.alerts.length, cases.length, "each failure should retain its own alert");
  for (let index = 0; index < cases.length; index++) {
    assert.match(harness.alerts[index].message, new RegExp(cases[index][1]));
    assert.match(harness.alerts[index].message, /技术详情：/);
  }

  const validationHarness = makeHarness();
  validationHarness.queue.onJobFailed(
    { attachmentID: 98, attachmentTitle: "Invalid request limit" },
    new Error("单篇最多请求次数必须是大于或等于 1 的整数。"),
  );
  validationHarness.flushAlerts();
  assert.match(validationHarness.alerts[0].message, /翻译设置无效/);
  assert.doesNotMatch(validationHarness.alerts[0].message, /请求过于频繁或额度不足/);

  const versionHarness = makeHarness();
  const versionError = new Error("version mismatch");
  versionError.kind = "babeldoc_version";
  versionHarness.queue.onJobFailed(
    { attachmentID: 100, attachmentTitle: "Unsupported BabelDOC version" },
    versionError,
  );
  versionHarness.flushAlerts();
  assert.match(
    versionHarness.alerts[0].message,
    /自动安装的 BabelDOC 环境版本不正确，请在设置中点击“修复环境”/,
  );

  const requestCapHarness = makeHarness();
  const requestCapError = new Error("upstream quota response");
  requestCapError.kind = "request_cap";
  requestCapHarness.queue.onJobFailed(
    { attachmentID: 99, attachmentTitle: "Local request cap" },
    requestCapError,
  );
  requestCapHarness.flushAlerts();
  assert.match(requestCapHarness.alerts[0].message, /已达到单篇请求次数上限/);
  assert.doesNotMatch(requestCapHarness.alerts[0].message, /请求过于频繁或额度不足/);

  const htmlHarness = makeHarness();
  const htmlError = [
    "HTTP 429: <!DOCTYPE html><html><head><title>Request Limit Exceeded</title></head>",
    '<body><div id="requestId">rq-1792116551</div><script>document.getElementById("requestId").textContent=t</script></body></html>',
    "2026-10-16 10:09:06,525 INFO babeldoc: Translation completed. Total: 484, Successful: 70, Fallback: 414",
  ].join("\n");
  htmlHarness.queue.onJobFailed(
    { attachmentID: 95, attachmentTitle: "HTML provider failure" },
    new Error(htmlError),
  );
  htmlHarness.flushAlerts();
  assert.match(htmlHarness.alerts[0].message, /请求过于频繁或额度不足（接口可能已达到请求次数上限）/);
  assert.match(htmlHarness.alerts[0].message, /HTTP 429：Request Limit Exceeded/);
  assert.match(htmlHarness.alerts[0].message, /requestId: rq-1792116551/);
  assert.match(htmlHarness.alerts[0].message, /484 段中 70 段成功（414 段保留原文）/);
  assert.ok(!htmlHarness.alerts[0].message.includes("<script"), "HTML diagnostics must not expose raw markup");
  assert.ok(!htmlHarness.alerts[0].message.includes("Translation completed."), "technical details must omit trailing BabelDOC INFO lines");

  const htmlBodyHarness = makeHarness();
  const bodyOnlyError = new Error("upstream request failed");
  bodyOnlyError.response = {
    status: 429,
    body: '<html><title>Request Limit Exceeded</title><div id="requestId">rq-body-429</div></html>',
  };
  htmlBodyHarness.queue.onJobFailed(
    { attachmentID: 97, attachmentTitle: "HTML response body" },
    bodyOnlyError,
  );
  htmlBodyHarness.flushAlerts();
  assert.match(htmlBodyHarness.alerts[0].message, /请求过于频繁或额度不足（接口可能已达到请求次数上限）/);
  assert.match(htmlBodyHarness.alerts[0].message, /HTTP 429：Request Limit Exceeded/);
  assert.match(htmlBodyHarness.alerts[0].message, /requestId: rq-body-429/);
  assert.ok(!htmlBodyHarness.alerts[0].message.includes("<html"));

  const genericHTMLHarness = makeHarness();
  genericHTMLHarness.queue.onJobFailed(
    { attachmentID: 96, attachmentTitle: "HTML response" },
    new Error("<!doctype html><html><head><title>Access Denied</title></head></html>"),
  );
  genericHTMLHarness.flushAlerts();
  assert.match(genericHTMLHarness.alerts[0].message, /接口返回了网页而不是 API 响应/);
  assert.ok(!genericHTMLHarness.alerts[0].message.includes("<html"));

  const shutdownHarness = makeHarness();
  shutdownHarness.queue.onJobFailed(
    { attachmentID: 70, attachmentTitle: "Pending alert" },
    new Error("process spawn failed")
  );
  shutdownHarness.queue.shutdown();
  shutdownHarness.flushAlerts();
  assert.deepEqual(shutdownHarness.alerts, [], "shutdown must suppress an alert that has not been shown");
}

async function failureLogsOmitRunnerAndHandlerErrors() {
  const secret = "DEMO_SECRET_KEY_987";
  const defaultHook = makeHarness({
    settings: {
      baseURL: "https://example.test/v1",
      apiKey: secret,
      model: "model",
    },
    runner: {
      translate: async () => { throw new Error("request failed with key " + secret); },
    },
  });
  defaultHook.items.set(30, { id: 30 });
  defaultHook.queue.enqueue([30]);
  await defaultHook.queue.onIdle();
  assert.ok(defaultHook.logs.some(line => line.includes("attachment 30")));
  assert.ok(!defaultHook.logs.join("\n").includes(secret), "default failure logging must omit runner details");

  const throwingHook = makeHarness({
    settings: {
      baseURL: "https://example.test/v1",
      apiKey: secret,
      model: "model",
    },
    runner: {
      translate: async () => { throw new Error("runner error " + secret); },
    },
  });
  throwingHook.queue.onJobFailed = () => { throw new Error("handler error " + secret); };
  throwingHook.items.set(31, { id: 31 });
  throwingHook.queue.enqueue([31]);
  await throwingHook.queue.onIdle();
  assert.ok(throwingHook.logs.some(line => line.includes("onJobFailed failed for attachment 31")));
  assert.ok(!throwingHook.logs.join("\n").includes(secret), "failure-handler logging must omit error details");
}

async function cleanupFollowsImportAndProgressShowsQueuePosition() {
  const events = [];
  const harness = makeHarness({
    runner: {
      async translate(item, { onProgress }) {
        if (item.id === 40) {
          onProgress({ overall: 42.5, stage: "翻译段落", requests: 2, planned: 2 });
          return {
            outputPath: "first-translation.pdf",
            requestCount: 2,
            cleanup: async () => { events.push("cleanup"); },
          };
        }
        return "second-translation.pdf";
      },
    },
    importer: {
      async importResult(item, outputPath) {
        events.push("import:" + item.id + ":" + outputPath);
      },
    },
  });
  harness.items.set(40, {
    id: 40,
    getField: () => "First paper",
    getItemTypeIconName: () => "attachment-pdf",
  });
  harness.items.set(41, { id: 41 });

  harness.queue.enqueue([40, 41]);
  await harness.queue.onIdle();

  assert.deepEqual(events, [
    "import:40:first-translation.pdf",
    "cleanup",
    "import:41:second-translation.pdf",
  ], "the work directory must remain until import finishes");
  assert.equal(harness.progressWindows.length, 2, "each job should have one progress window");
  assert.equal(
    harness.progressWindows[0].itemProgressArgs[0],
    "attachment-pdf",
    "the ItemProgress icon argument should be the attachment item type",
  );
  assert.deepEqual(
    harness.progressWindows[0].closeTimerArgs,
    [5000],
    "the completion window close timer must not require mouse hover",
  );
  assert.ok(
    harness.progressWindows[0].texts.some(text => text.includes("43% · 请求 2/2（队列中还有 1 篇）")),
    "BabelDOC progress should show the rounded percentage and queued count",
  );
  assert.ok(
    harness.progressWindows[0].texts.some(text => text.includes("请求 2/2")),
    "translation progress should show actual and planned API request counts",
  );
  assert.ok(
    harness.progressWindows[0].texts.some(text => text.startsWith("已完成：First paper（中文译本）")),
    "the completion progress should name the imported translated attachment",
  );
  assert.ok(
    harness.progressWindows[0].texts.includes("已完成：First paper（中文译本）（共请求 2 次）"),
    "the completion progress should show the total request count",
  );
}

async function partialFailureWarningShowsInCompletionProgress() {
  const harness = makeHarness({
    runner: {
      async translate() {
        return {
          outputPath: "partial-translation.pdf",
          warning: { failed_paragraphs: 2, message: "Connection error." },
        };
      },
    },
  });
  harness.items.set(42, { id: 42 });
  harness.queue.enqueue([42]);
  await harness.queue.onIdle();

  assert.ok(
    harness.progressWindows[0].texts.some(text =>
      text.includes("已完成：PDF（中文译本）（有 2 段翻译失败，保留原文）")
    ),
    "partial translation failures should be shown when the job completes",
  );
}

async function degradedCompletionProgressIsMarked() {
  const harness = makeHarness({
    runner: {
      async translate() {
        return {
          outputPath: "degraded.pdf",
          warning: {
            failed_paragraphs: 7,
            translated_paragraphs: 595,
            degraded: true,
            message: "翻译完成（已翻译 595 段），但有 7 段未能安全翻译，已保留原文后导出 PDF。详见诊断日志。",
            tables: [],
          },
        };
      },
    },
  });
  harness.items.set(46, { id: 46 });
  harness.queue.enqueue([46]);
  await harness.queue.onIdle();

  assert.ok(
    harness.progressWindows[0].texts.some(text =>
      text.includes("已完成（降级导出）：PDF（中文译本）（有 7 段翻译失败，保留原文）")
    ),
    "degraded completion should be marked explicitly",
  );
}

async function splitDualFallbackIsLocalizedInCompletion() {
  const messageID = "babeldoc-for-zotero-split-dual-fallback";
  const label = deferred();
  const harness = makeHarness({
    formatValue(key) {
      if (key === "babeldoc-for-zotero-table-header-unreliable") {
        return Promise.resolve("MOCK table warning");
      }
      return key === messageID ? label.promise : Promise.resolve("");
    },
    runner: {
      async translate() {
        return {
          outputPaths: [{ kind: "mono", path: "fallback.zh.pdf" }],
          warning: {
            degraded: true, failed_paragraphs: 2, messageID,
            tables: [{ table: "Table 4", page: 3 }],
          },
          requestCount: 3,
          logPath: "C:\\logs\\split.jsonl",
        };
      },
    },
  });
  harness.items.set(47, { id: 47 });
  harness.queue.enqueue([47], "dual");
  await harness.queue.onIdle();
  assert.equal(harness.imports[0][1], "fallback.zh.pdf");
  assert.equal(harness.formatValueCalls.filter(call => call.key === messageID).length, 1,
    "完成提示通过 Fluent 解析分栏合成降级原因");
  const window = harness.progressWindows[0];
  label.resolve("MOCK split PDF fallback");
  await settleLocalization();
  assert.ok(window.text.includes("\nMOCK split PDF fallback\n"),
    "异步本地化提示与已有的完成信息共同显示");
  assert.ok(window.text.includes("2 段"));
  assert.ok(window.text.includes("3 次"));
  assert.ok(window.text.includes("C:\\logs\\split.jsonl"));
  assert.ok(window.text.includes("MOCK table warning"), "后到的降级提示不覆盖表格提示");
  assert.ok(!harness.logs.some(line => line.includes('"event":"localization_failed"')),
    "Fluent 成功时不记录本地化失败诊断");
  assert.equal(harness.failures.length, 0);
  assert.equal(harness.activeTimers, 0);
}

async function splitDualLocalizationFailureKeepsQueueRunning() {
  const messageID = "babeldoc-for-zotero-split-dual-fallback";
  for (const [locale, fallback] of [
    ["zh-CN", "未能生成分栏双语 PDF，已导入单语中文译本。"],
    ["en-US", "Could not generate the split-column bilingual PDF; the monolingual Chinese translation has been imported."],
  ]) {
    for (const value of [new Error("mock l10n failure"), "", null, undefined, "   ", messageID]) {
      const harness = makeHarness({
        locale,
        formatValue(key) {
          if (key !== messageID) return Promise.resolve("");
          if (value instanceof Error) return Promise.reject(value);
          return Promise.resolve(value);
        },
        runner: {
          async translate() {
            return { outputPath: "fallback.zh.pdf", warning: { degraded: true, messageID } };
          },
        },
      });
      harness.items.set(48, { id: 48 });
      harness.items.set(49, { id: 49 });
      harness.queue.enqueue([48, 49], "dual");
      await harness.queue.onIdle();
      await settleLocalization();
      assert.equal(harness.imports.length, 2, "本地化失败不阻断导入或后续任务");
      assert.equal(harness.failures.length, 0);
      for (const window of harness.progressWindows) {
        assert.ok(window.text.endsWith("\n" + fallback), `${locale} 兜底提示说明分栏双语生成失败且单语译本已导入`);
        assert.ok(!window.text.includes(messageID), "兜底提示不得显示内部键名");
      }
      const prefix = "BabelDOC for Zotero: ";
      const localizationLogs = harness.logs
        .filter(line => line.includes('"event":"localization_failed"'))
        .map(line => {
          assert.ok(line.startsWith(prefix), "诊断使用统一调试前缀");
          assert.doesNotMatch(line, /[\r\n]/, "诊断为单行 JSON");
          return JSON.parse(line.slice(prefix.length));
        });
      assert.equal(localizationLogs.length, 2, "每个任务的本地化失败都记录结构化日志");
      for (const event of localizationLogs) {
        assert.equal(event.event, "localization_failed");
        assert.equal(event.messageID, messageID);
        assert.equal(event.reason, "empty_or_unavailable");
        assert.equal(event.count, 1);
      }
      assert.ok(!harness.logs.join("\n").includes("mock l10n failure"), "不记录原始本地化异常文本");
      assert.equal(harness.activeTimers, 0);
    }
  }
}

function splitDualFallbackHasBothLocales() {
  for (const locale of ["zh-CN", "en-US"]) {
    const resource = fs.readFileSync(
      path.join(__dirname, `../addon/locale/${locale}/babeldoc-for-zotero.ftl`), "utf8",
    );
    assert.match(resource, /^babeldoc-for-zotero-split-dual-fallback = \S.+$/m,
      `${locale} 提供分栏合成降级提示`);
  }
}

async function uncertainTableWarningShowsInCompletionProgress() {
  const runner = {
    async translate() {
      return {
        outputPath: "tables.pdf",
        warning: {
          failed_paragraphs: 0,
          message: "表 5（物理第 2 页）表头未能可靠识别，表体按内容规则处理。",
          tables: [{ table: "表 5", page: 2, reason: "" }],
        },
      };
    },
  };
  const harness = makeHarness({ runner });
  harness.items.set(44, { id: 44 });
  harness.queue.enqueue([44]);
  await harness.queue.onIdle();
  await settleLocalization();

  assert.ok(
    harness.progressWindows[0].texts.some(text =>
      text.includes("（表 5（第 2 页）：表头未能可靠识别，表体按内容规则处理）")
    ),
    "uncertain tables should name the table and the accurate body handling status",
  );
  const entryCalls = harness.formatValueCalls.filter(
    call => call.key === "babeldoc-for-zotero-table-warning-entry"
  );
  assert.equal(entryCalls.length, 1, "the table label must be formatted through Fluent");
  assert.equal(entryCalls[0].args.table, "表 5");
  assert.equal(entryCalls[0].args.page, "2");
  const warningCalls = harness.formatValueCalls.filter(
    call => call.key === "babeldoc-for-zotero-table-header-unreliable"
  );
  assert.equal(warningCalls.length, 1, "the table warning must be formatted through Fluent");
  // args 由 vm 上下文创建，跨 realm 对象不能用 deepEqual，这里比较字段值。
  assert.equal(warningCalls[0].args.tables, "表 5（第 2 页）");

  // 页码缺失时只显示表名；不调用页码格式化键，也不中断完成提示。
  const noPageRunner = {
    async translate() {
      return {
        outputPath: "tables.pdf",
        warning: {
          failed_paragraphs: 0,
          tables: [{ table: "表 9", page: null, reason: "" }],
        },
      };
    },
  };
  const noPageHarness = makeHarness({ runner: noPageRunner });
  noPageHarness.items.set(46, { id: 46 });
  noPageHarness.queue.enqueue([46]);
  await noPageHarness.queue.onIdle();
  await settleLocalization();
  assert.ok(
    noPageHarness.progressWindows[0].texts.some(text =>
      text.includes("（表 9：表头未能可靠识别，表体按内容规则处理）")
    ),
    "a missing page number must fall back to the table name only",
  );
  assert.equal(
    noPageHarness.formatValueCalls.filter(
      call => call.key === "babeldoc-for-zotero-table-warning-entry"
    ).length,
    0,
    "the page label must not be formatted without a page number",
  );

  // en-US 本地化：表名/页码与警告文案都不能出现中文页码格式。
  const englishRunner = {
    async translate() {
      return {
        outputPath: "tables.pdf",
        warning: {
          failed_paragraphs: 0,
          tables: [
            { table: "Table 5", page: 2, reason: "" },
            { table: "Table 6", page: 3, reason: "" },
            { table: "", page: 4, reason: "" },
          ],
        },
      };
    },
  };
  const englishHarness = makeHarness({
    formatValue(key, args) {
      if (key === "babeldoc-for-zotero-table-warning-entry") {
        return Promise.resolve(String(args.table) + " (p. " + String(args.page) + ")");
      }
      if (key === "babeldoc-for-zotero-table-unnumbered") {
        return Promise.resolve("Unnumbered table");
      }
      if (key === "babeldoc-for-zotero-table-warning-separator") {
        return Promise.resolve(", ");
      }
      if (key === "babeldoc-for-zotero-table-header-unreliable") {
        return Promise.resolve(
          "(" + String(args.tables) + ": table headers could not be identified reliably; "
          + "the table body is handled by content rules)"
        );
      }
      return Promise.resolve("");
    },
    runner: englishRunner,
  });
  englishHarness.items.set(47, { id: 47 });
  englishHarness.queue.enqueue([47]);
  await englishHarness.queue.onIdle();
  await settleLocalization();
  const englishText = englishHarness.progressWindows[0].texts.find(text =>
    text.includes("table headers could not be identified reliably")
  );
  assert.ok(englishText, "the English table warning must appear in the completion text");
  assert.ok(
    englishText.includes(
      "(Table 5 (p. 2), Table 6 (p. 3), Unnumbered table (p. 4): "
      + "table headers could not be identified reliably; "
      + "the table body is handled by content rules)"
    ),
    "the English warning must use English page labels/separators and the unnumbered-table key",
  );
  assert.ok(!englishText.includes("第"), "English completion text must not contain Chinese page labels");
  assert.ok(!englishText.includes("页"), "English completion text must not contain Chinese page labels");
  assert.ok(!englishText.includes("未编号表"), "English warning must not hardcode the Chinese table label");

  // 本地化失败时不得中断完成提示，仍要能定位到表名。
  const fallbackHarness = makeHarness({
    formatValue(key) {
      if (
        key === "babeldoc-for-zotero-table-warning-entry"
        || key === "babeldoc-for-zotero-table-header-unreliable"
      ) {
        return Promise.reject(new Error("l10n unavailable"));
      }
      return Promise.resolve("");
    },
    runner,
  });
  fallbackHarness.items.set(45, { id: 45 });
  fallbackHarness.queue.enqueue([45]);
  await fallbackHarness.queue.onIdle();
  await settleLocalization();
  assert.ok(
    fallbackHarness.progressWindows[0].texts.some(text => text.includes("（表 5 (2)）")),
    "l10n failures must keep the table name and page number in the fallback",
  );
  assert.ok(
    !fallbackHarness.logs.join("\n").includes("l10n unavailable"),
    "localization errors must not leak into logs",
  );
}

async function cleanupRunsWhenImportFails() {
  const events = [];
  const failures = [];
  const harness = makeHarness({
    runner: {
      async translate() {
        return {
          outputPath: "failed-import.pdf",
          cleanup: async () => { events.push("cleanup"); },
        };
      },
    },
    importer: {
      async importResult() {
        events.push("import");
        throw new Error("import failed");
      },
    },
  });
  harness.queue.onJobFailed = (job, error) => failures.push([job.attachmentID, error.message]);
  harness.items.set(43, { id: 43 });

  harness.queue.enqueue([43]);
  await harness.queue.onIdle();

  assert.deepEqual(events, ["import", "cleanup"]);
  assert.deepEqual(failures, [[43, "import failed"]]);
}

async function maintenanceLockRefusesActiveWorkAndPausesNewJobs() {
  const started = [];
  const firstStarted = deferred();
  const finishFirst = deferred();
  const harness = makeHarness({
    runner: {
      async translate(item) {
        started.push(item.id);
        if (item.id === 1) {
          firstStarted.resolve();
          await finishFirst.promise;
        }
        return "translation-" + item.id + ".pdf";
      },
    },
  });
  harness.items.set(1, { id: 1 });
  harness.items.set(2, { id: 2 });

  harness.queue.enqueue([1]);
  await firstStarted.promise;
  const busyLock = harness.queue.acquireMaintenanceLock();
  assert.equal(busyLock.acquired, false, "maintenance must be refused while a translation is running");
  assert.equal(busyLock.reason, "translation");
  finishFirst.resolve();
  await harness.queue.onIdle();

  const lock = harness.queue.acquireMaintenanceLock();
  assert.equal(lock.acquired, true);
  harness.queue.enqueue([2]);
  await Promise.resolve();
  assert.deepEqual(started, [1], "queued work must not start while environment maintenance holds the lock");
  const idle = harness.queue.onIdle();
  lock.release();
  await idle;
  assert.deepEqual(started, [1, 2], "queued work should resume when maintenance releases the lock");
}

async function outputModeIsPassedPerJobAndDefaultsToMono() {
  const calls = [];
  const harness = makeHarness({
    runner: {
      async translate(item, options) {
        calls.push({ id: item.id, outputMode: options.outputMode });
        return "output.pdf";
      },
    },
  });
  for (const id of [1, 2, 3]) harness.items.set(id, { id });

  const first = harness.queue.enqueue([1], "dual");
  assert.equal(first.addedCount, 1);
  const duplicate = harness.queue.enqueue([1], "mono");
  assert.equal(duplicate.addedCount, 0, "the same PDF cannot be queued twice with another output mode");
  assert.equal(duplicate.duplicateCount, 1);
  harness.queue.enqueue([2]);
  harness.queue.enqueue([3], "both");

  await harness.queue.onIdle();
  assert.deepEqual(calls, [
    { id: 1, outputMode: "dual" },
    { id: 2, outputMode: "mono" },
    { id: 3, outputMode: "mono" },
  ], "each job keeps its output mode; missing or unknown modes fall back to mono");
}

async function importsBilingualArtifactsInOrder() {
  const harness = makeHarness({ runner: { translate: async () => ({
    outputPath: "mono.pdf",
    outputPaths: [
      { kind: "mono", path: "mono.pdf" },
      { kind: "dual", path: "dual.pdf" },
    ],
    cleanup() {},
  }) } });
  harness.items.set(1, { id: 1 });
  harness.queue.enqueue([1]);
  await harness.queue.onIdle();
  assert.equal(harness.imports.length, 2, "both selected artifacts must be imported");
  assert.equal(
    harness.imports.map(entry => entry[1]).join(","),
    "mono.pdf,dual.pdf",
    "artifacts keep the requested order",
  );
}

async function elapsedFormatComesFromFluent() {
  const finish = deferred();
  const harness = makeHarness({
    formatValue(key, args) {
      if (key === "babeldoc-for-zotero-progress-elapsed") {
        return Promise.resolve("stage time: " + ((args && args.elapsed) || ""));
      }
      return Promise.resolve("");
    },
    runner: { translate: () => finish.promise },
  });
  harness.items.set(1, { id: 1 });
  harness.queue.enqueue([1]);
  await settleLocalization();
  await harness.advanceTime(1000);
  assert.match(
    harness.progressWindows[0].text,
    /stage time: 0:0[12]/,
    "the elapsed label must come from the Fluent template, not hardcoded text"
  );
  finish.resolve("translated.pdf");
  await harness.queue.onIdle();
}

async function formulaPendingWordingIsScopedAndLocalized() {
  const expectedByLocale = {
    "zh-CN": { formula: "排版待确认", generic: "结果待确认" },
    "en-US": { formula: "Layout requires confirmation", generic: "Result requires confirmation" },
  };
  for (const [locale, expected] of Object.entries(expectedByLocale)) {
    const resource = fs.readFileSync(path.join(__dirname,
      `../addon/locale/${locale}/babeldoc-for-zotero.ftl`), "utf8");
    for (const degraded of [false, true]) {
      const harness = makeHarness({
        locale,
        formatValue(key, args) {
          const match = resource.match(new RegExp("^" + key + " = (.+)$", "m"));
          const value = match ? match[1].replace(/\{ \$(\w+) \}/g,
            (_, name) => String(args[name])) : "";
          return Promise.resolve(value);
        },
        runner: { async translate() { return {
          outputPath: "mock.pdf",
          warning: degraded ? { degraded: true, failed_paragraphs: 1 } : null,
          preservationWarnings: [
            { event: "formula_source_pending", page: 5, reason: "mixed_prose_composition",
              region: [10, 20, 100, 60] },
            { event: "figure_text_preserved", page: 6, reason: "region_rollback_failed" },
            { event: "figure_text_preserved", page: 7, reason: "unknown_reason" },
            { event: "formula_source_preserved", page: 8, reason: "unknown_reason" },
          ],
        }; } },
      });
      harness.items.set(62, { id: 62 });
      harness.queue.enqueue([62]);
      await harness.queue.onIdle();
      await settleLocalization();
      const entries = harness.formatValueCalls.filter(call => call.key.endsWith("preservation-entry"));
      assert.equal(entries.length, 4);
      const formulaEntry = entries.find(entry => entry.args.page === "5");
      assert.equal(formulaEntry.args.status, expected.formula, `${locale}, degraded=${degraded}`);
      assert.match(formulaEntry.args.location, /10, 20, 100, 60/);
      for (const entry of entries.filter(entry => entry.args.page !== "5")) {
        assert.equal(entry.args.status, expected.generic);
      }
      const text = harness.progressWindows[0].text;
      assert.ok(text.includes(expected.formula), text);
      assert.ok(text.includes(expected.generic), text);
    }
  }
}

(async () => {
  for (const locale of ["zh-CN", "en-US"]) {
    const resource = fs.readFileSync(path.join(__dirname,
      `../addon/locale/${locale}/babeldoc-for-zotero.ftl`), "utf8");
    for (const mode of ["normal", "degraded", "link-only"]) {
      const harness = makeHarness({ locale, formatValue(key, args = {}) {
        const match = resource.match(new RegExp("^" + key + " = (.+)$", "m"));
        return Promise.resolve(match ? match[1].replace(/\{ \$(\w+) \}/g,
          (_, name) => String(args[name])) : "");
      }, runner: { async translate() { return { outputPath: "mock.pdf",
        warning: { degraded: mode === "degraded", failed_paragraphs: mode === "link-only" ? 0 : 1,
          message: "SECRET arbitrary warning https://SECRET.example" },
        linkWarning: { source: 50, unresolved: 49, unsupported: 1,
          error: "mapping_error",
          records: [{ kind: "unresolved", page: 5, reason: "target_anchor_not_found", count: 1,
            region: [10, 20, 100, 60], text: "SECRET BODY", uri: "https://SECRET.example" },
          { kind: "unsupported", page: 9, reason: "external_file_link", count: 1 },
          ...Array.from({ length: 50 }, () => ({ kind: "unresolved", page: true,
            region: [1, 2, 3, NaN], reason: "SECRET", count: 1 }))] },
        preservationWarnings: [{ event: "formula_source_pending", page: 5,
          reason: "mixed_prose_composition", region: [10, 20, 100, 60] }],
      }; } } });
      harness.items.set(65, { id: 65 });
      harness.queue.enqueue([65]);
      await harness.queue.onIdle();
      await settleLocalization();
      const text = harness.progressWindows[0].text;
      assert.match(text, locale === "zh-CN" ? /原文链接 50 个：49 个未恢复，1 个不支持/ : /Source links: 50; unrestored: 49; unsupported: 1/);
      assert.match(text, locale === "zh-CN" ? /第 5 页/ : /Page 5/);
      assert.match(text, /10, 20, 100, 60/);
      assert.match(text, locale === "zh-CN" ? /未找到目标文字/ : /Target text was not found/);
      assert.match(text, locale === "zh-CN" ? /指向外部文件/ : /Link to an external file/);
      assert.match(text, locale === "zh-CN" ? /链接映射文件写入失败/ : /Could not write the link mapping file/);
      assert.match(text, locale === "zh-CN" ? /另有 30 个链接未列出定位详情/ : /Location details omitted for 30 more links/);
      assert.match(text, locale === "zh-CN" ? /排版待确认/ : /Layout requires confirmation/);
      assert.equal(harness.formatValueCalls.filter(call => call.key.endsWith("link-warning-entry")).length, 20);
      assert.ok(!text.includes("SECRET") && !text.includes("https://"), text);
      assert.ok(text.length < 8000, text.length);
      if (mode === "link-only") assert.ok(!text.includes("段翻译失败"), text);
    }
  }
  for (const locale of ["zh-CN", "en-US"]) {
    const resource = fs.readFileSync(path.join(__dirname,
      `../addon/locale/${locale}/babeldoc-for-zotero.ftl`), "utf8");
    for (const degraded of [false, true]) {
      const overflow = { event: "body_layout_overflow", reason: "insufficient_column_space",
        page: 5, paragraph: 12, region: [10, 20, 100, 60], overflow_pt: 12.375, axis: "vertical" };
      const harness = makeHarness({ locale, formatValue(key, args) {
        const match = resource.match(new RegExp("^" + key + " = (.+)$", "m"));
        return Promise.resolve(match ? match[1].replace(/\{ \$(\w+) \}/g,
          (_, name) => String(args[name])) : "");
      }, runner: { async translate() { return { outputPath: "mock.pdf",
        warning: degraded ? { degraded: true, failed_paragraphs: 1 } : null,
        preservationWarnings: [overflow, { ...overflow, overflow_pt: 14 },
          { ...overflow, paragraph: 13, overflow_pt: 2.25, axis: "horizontal" },
          { ...overflow, paragraph: 14, overflow_pt: Infinity },
          { ...overflow, paragraph: 15, axis: "SECRET direction" },
          { ...overflow, paragraph: true },
          { ...overflow, paragraph: 16, region: [1, 2, 3, NaN] }].map(item => ({ ...item,
            status: "source_preserved", body: "SECRET BODY", path: "SECRET PATH" })),
      }; } } });
      harness.items.set(64, { id: 64 });
      harness.queue.enqueue([64]);
      await harness.queue.onIdle();
      await settleLocalization();
      const text = harness.progressWindows[0].text;
      const entries = harness.formatValueCalls.filter(call => call.key.endsWith("preservation-entry"));
      assert.equal(entries.length, 2, text);
      assert.match(text, /10, 20, 100, 60/);
      assert.match(text, locale === "zh-CN" ? /纵向溢出 12\.375 pt/ : /Vertical overflow: 12\.375 pt/);
      assert.match(text, locale === "zh-CN" ? /横向溢出 2\.25 pt/ : /Horizontal overflow: 2\.25 pt/);
      assert.match(text, locale === "zh-CN" ? /段落 12/ : /Paragraph 12/);
      assert.match(text, locale === "zh-CN" ? /第 5 页/ : /Page 5/);
      assert.ok(!text.includes("SECRET"), text);
    }
  }
  await formulaPendingWordingIsScopedAndLocalized();
  for (const degraded of [false, true]) {
    const harness = makeHarness({
      formatValue(key, args) {
        if (key.endsWith("preservation-entry")) return Promise.resolve(
          `MOCK p.${args.page} ${args.location} ${args.reason} ${args.status}`);
        if (key.endsWith("preservation-region")) return Promise.resolve("MOCK region " + args.coordinates);
        if (key.endsWith("preservation-paragraph")) return Promise.resolve("MOCK paragraph " + args.paragraph);
        return Promise.resolve("MOCK " + key.split("preservation-").pop());
      },
      runner: { async translate() { return { outputPath: "mock.pdf", warning: degraded ? {
        degraded: true, failed_paragraphs: 1 } : null,
        preservationWarnings: [
          { event: "formula_source_preserved", page: 5, reason: "ambiguous_prose_ownership",
            status: "source_preserved", paragraph: 3, paragraph_start: "SECRET credential", count: 1 },
          { event: "figure_text_preserved", page: 10, reason: "unconfirmed_text_band",
            status: "source_preserved", region: [10, 20, 100, 60], count: 1 },
          { event: "formula_source_pending", page: 11, reason: "mixed_prose_composition",
            status: "source_preserved", paragraph_start: "SECRET password", count: 1 },
          { event: "figure_text_preserved", page: 12, reason: "region_rollback_failed",
            status: "source_preserved", paragraph_start: "SECRET path", count: 1 },
          { event: "figure_text_preserved", page: 13, reason: "SECRET reason",
            status: "source_preserved", paragraph_start: "SECRET account", count: 1 },
        ] }; } },
    });
    harness.items.set(61, { id: 61 });
    harness.queue.enqueue([61]);
    await harness.queue.onIdle();
    await settleLocalization();
    const text = harness.progressWindows[0].text;
    assert.ok(text.includes("MOCK p.5") && text.includes("MOCK paragraph 3"), text);
    assert.ok(!text.includes("SECRET"), text);
    assert.ok(text.includes("MOCK p.10") && text.includes("10, 20, 100, 60"), text);
    assert.equal(harness.formatValueCalls.filter(call => call.key.endsWith("preservation-entry")).length, 5);
    assert.ok(text.includes("MOCK status-layout-preserved") && text.includes("ambiguous-prose-ownership"), text);
    assert.ok(text.includes("MOCK status-pending-confirmation") && text.includes("region-rollback-failed"), text);
  }
  for (const locale of ["zh-CN", "en-US"]) {
    const resource = fs.readFileSync(path.join(__dirname,
      `../addon/locale/${locale}/babeldoc-for-zotero.ftl`), "utf8");
    assert.match(resource, /^babeldoc-for-zotero-preservation-entry = .+\$page.+\$location.+\$reason.+\$status/m);
  }
  await earlyAboutBlankUnloadDoesNotStopProgressTicking();
  await nativePopupUnloadStopsTimersAndInvalidatesLateLocalization();
  await elapsedFormatComesFromFluent();
  await outputModeIsPassedPerJobAndDefaultsToMono();
  await importsBilingualArtifactsInOrder();
  await failedShowRestoresRegistrationAndRemovesUnloadListener();
  await silentStagesKeepShowingRealElapsedTime();
  await stageTimersStayWithTheirJobAndStopOnTerminalPaths();
  await modelTranslatingStageShowsLocalElapsed();
  await elapsedTextStaysCurrentAndStopsOnCompletion();
  await localizationErrorsFallBackWithoutStoppingTheQueue();
  await timersStopBeforeAsyncResultCleanupCompletes();
  await fifoDedupeAndContinueAfterFailure();
  await validatesSettingsBeforeStarting();
  await rechecksTranslatablePDFBeforeRunnerStarts();
  await cancelAbortsRunningJobAndDropsPendingJobs();
  await failureAlertsAreDeferredRedactedAndQueueContinues();
  await failureAlertsMapCommonCausesAndShutdownSuppressesPendingAlerts();
  await failureLogsOmitRunnerAndHandlerErrors();
  await cleanupFollowsImportAndProgressShowsQueuePosition();
  await partialFailureWarningShowsInCompletionProgress();
  await degradedCompletionProgressIsMarked();
  await splitDualFallbackIsLocalizedInCompletion();
  await splitDualLocalizationFailureKeepsQueueRunning();
  splitDualFallbackHasBothLocales();
  await uncertainTableWarningShowsInCompletionProgress();
  await cleanupRunsWhenImportFails();
  await maintenanceLockRefusesActiveWorkAndPausesNewJobs();
  process.stdout.write("translation queue regression cases passed\n");
})().catch(error => {
  process.stderr.write(error.stack + "\n");
  process.exitCode = 1;
});
