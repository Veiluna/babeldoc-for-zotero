const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const repositoryRoot = path.resolve(__dirname, "..");
const addonRoot = path.join(repositoryRoot, "addon");
const read = relativePath => fs.readFileSync(path.join(repositoryRoot, relativePath), "utf8");

const manifest = JSON.parse(read("addon/manifest.json"));
assert.equal(manifest.name, "BabelDOC for Zotero");
assert.equal(manifest.applications.zotero.id, "babeldoc-for-zotero@veiluna.github.io");
assert.equal(
  manifest.applications.zotero.update_url,
  "https://github.com/Veiluna/babeldoc-for-zotero/releases/download/release/updates.json",
);

for (const locale of ["zh-CN", "en-US"]) {
  const fileName = "babeldoc-for-zotero.ftl";
  const filePath = path.join(addonRoot, "locale", locale, fileName);
  assert.ok(fs.existsSync(filePath), `${locale} localization file must use the new plugin name`);
  const localization = fs.readFileSync(filePath, "utf8");
  assert.match(localization, /^babeldoc-for-zotero-name = BabelDOC for Zotero$/m);
  assert.match(localization, /^babeldoc-for-zotero-pref-pane-label = BabelDOC for Zotero$/m);
  assert.doesNotMatch(localization, /^zotero-translate-files-/m);
  assert.ok(
    !fs.existsSync(path.join(addonRoot, "locale", locale, "zotero-translate-files.ftl")),
    `${locale} must not package the old localization file`,
  );
}

for (const relativePath of [
  "addon/bootstrap.js",
  "addon/content/preferences.js",
  "addon/content/modules/queue.js",
  "addon/content/modules/importer.js",
]) {
  const source = read(relativePath);
  assert.match(source, /babeldoc-for-zotero\.ftl/);
  assert.doesNotMatch(source, /zotero-translate-files\.ftl/);
}

const preferenceMarkup = read("addon/content/preferences.xhtml");
assert.match(preferenceMarkup, /id="babeldoc-for-zotero-preferences"/);
assert.match(preferenceMarkup, /preference="extensions\.babeldoc-for-zotero\.baseURL"/);
assert.doesNotMatch(preferenceMarkup, /babeldoc-for-zotero-pref-request-help/);
assert.doesNotMatch(preferenceMarkup, /(?:id|class)="zotero-translate-files-/);
for (const removed of ["max-output-tokens", "max-requests", "repair-failed"]) {
  assert.equal(read("addon/content/preferences.xhtml").includes("preferences-" + removed), false);
  for (const locale of ["zh-CN", "en-US"]) {
    assert.equal(read("addon/locale/" + locale + "/babeldoc-for-zotero.ftl").includes("pref-" + removed), false);
  }
}
for (const locale of ["zh-CN", "en-US"]) {
  const localization = read(`addon/locale/${locale}/babeldoc-for-zotero.ftl`);
  assert.doesNotMatch(localization, /^babeldoc-for-zotero-pref-request-help\s*=/m);
  for (const messageID of [
    "babeldoc-for-zotero-startup-progress-item",
    "babeldoc-for-zotero-startup-progress-initial",
    "babeldoc-for-zotero-startup-progress-stage",
    "babeldoc-for-zotero-startup-ready",
    "babeldoc-for-zotero-startup-failed",
    "babeldoc-for-zotero-pref-environment-repair-busy",
    "babeldoc-for-zotero-pref-environment-maintenance-busy",
    "babeldoc-for-zotero-pref-environment-repair-delete-failed",
    "babeldoc-for-zotero-pref-environment-repair-queue-unavailable",
    "babeldoc-for-zotero-installer-step-download-uv",
    "babeldoc-for-zotero-installer-step-install-python",
    "babeldoc-for-zotero-installer-step-create-environment",
    "babeldoc-for-zotero-installer-step-install-babeldoc",
    "babeldoc-for-zotero-installer-step-warmup",
  ]) {
    assert.match(localization, new RegExp(`^${messageID}\\s*=`, "m"), `${locale} defines ${messageID}`);
  }
}
assert.match(read("addon/content/modules/menu.js"), /var MENU_ID = "babeldoc-for-zotero-menu"/);

const prefsSource = read("addon/prefs.js");
assert.match(prefsSource, /extensions\.babeldoc-for-zotero\.baseURL/);
assert.doesNotMatch(prefsSource, /extensions\.zotero-translate-files\./);

for (const relativePath of [
  "addon/bootstrap.js",
  "addon/content/main.js",
  "addon/content/modules/queue.js",
]) {
  for (const line of read(relativePath).split(/\r?\n/).filter(line => line.includes("Zotero.debug("))) {
    assert.match(line, /BabelDOC for Zotero: /, `${relativePath} must use the current debug prefix`);
  }
}

assert.match(read("addon/content/preferences.js"), /return "BabelDOC for Zotero"/);
assert.match(read("addon/content/modules/queue.js"), /progress\.changeHeadline\("BabelDOC for Zotero"\)/);
assert.match(manifest.version, /^\d+\.\d+\.\d+$/);
assert.match(read("addon/bootstrap.js"), /content\/modules\/installer\.js/);
assert.match(read("addon/content/preferences.xhtml"), /babeldoc-for-zotero\.downloadSource/);
assert.match(read("addon/content/preferences.xhtml"), /babeldoc-for-zotero-pref-section-environment/);

const readme = read("README.md");
const readmeVersion = /^当前版本：\*\*(\d+\.\d+\.\d+)\*\*/m.exec(readme);
assert.ok(readmeVersion, "README must declare the current version");
assert.equal(readmeVersion[1], manifest.version, "README must match the packaged version");
const release = JSON.parse(read("updates.json")).addons[manifest.applications.zotero.id].updates[0];
assert.equal(release.version, manifest.version, "updates.json must match the packaged version");
assert.equal(
  release.update_link,
  `https://github.com/Veiluna/babeldoc-for-zotero/releases/download/v${manifest.version}/babeldoc-for-zotero-${manifest.version}.xpi`,
);
assert.match(readme, /^# BabelDOC for Zotero$/m);
assert.match(readme, /设置会自动迁移；旧版 Translate Files for Zotero 需手动卸载/);
assert.match(readme, /build\\babeldoc-for-zotero-<版本>\.xpi/);
assert.match(read("addon/content/modules/installer.js"), /UV_VERSION = "0\.13\.1"/);
assert.match(readme, /插件装好后启动 Zotero 时，插件会自动在 `%LOCALAPPDATA%\\babeldoc-for-zotero` 创建独立的 Python 3\.12 环境/);

process.stdout.write("BabelDOC for Zotero branding regression cases passed\n");
