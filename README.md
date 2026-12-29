# BabelDOC for Zotero

<p align="center">
  <a href="https://github.com/Veiluna/babeldoc-for-zotero/releases/latest"><img alt="最新版本" src="https://img.shields.io/github/v/release/Veiluna/babeldoc-for-zotero?label=%E7%89%88%E6%9C%AC"></a>
  <a href="https://github.com/Veiluna/babeldoc-for-zotero/releases"><img alt="下载量" src="https://img.shields.io/github/downloads/Veiluna/babeldoc-for-zotero/total?label=%E4%B8%8B%E8%BD%BD"></a>
  <img alt="Zotero 7–10" src="https://img.shields.io/badge/Zotero-7%E2%80%9310-CC2936">
  <img alt="Windows" src="https://img.shields.io/badge/%E5%B9%B3%E5%8F%B0-Windows-0078D6">
  <a href="LICENSE"><img alt="AGPL-3.0" src="https://img.shields.io/github/license/Veiluna/babeldoc-for-zotero?label=%E8%AE%B8%E5%8F%AF%E8%AF%81"></a>
</p>

在 Zotero 里一键把外文 PDF 翻译成**保持原版式的简体中文 PDF**，也可以生成**分栏中英对照 PDF**。翻译引擎是开源的 [BabelDOC](https://github.com/funstory-ai/BabelDOC)，模型用你自己的 OpenAI 兼容接口（填写接口地址、API key 和模型名即可）。

当前版本：**1.0.0**　|　[下载最新版](https://github.com/Veiluna/babeldoc-for-zotero/releases/latest)　|　[更新日志](CHANGELOG.md)　|　[问题反馈](https://github.com/Veiluna/babeldoc-for-zotero/issues)　|　[English](#english)

> 从旧版 Translate Files for Zotero 升级：Zotero 会把本插件识别为新插件，设置会自动迁移；旧版 Translate Files for Zotero 需手动卸载。

## 功能

- **右键即译**：在 PDF 附件上右键 → **BabelDOC for Zotero** → **翻译成中文 PDF** 或 **生成双语对照 PDF**。只在你点击时运行，不会自动翻译。
- **保持版式**。正文优先沿用原字号，标题和图表题注随文翻译。图表内部保留原图、坐标轴和图例。插件会根据译后位置恢复文献、图表和外部链接。
- **分栏双语对照**：双栏论文的每一页拆成“左栏英文 | 左栏中文”和“右栏英文 | 右栏中文”两页；单栏文档输出“原文整页 + 中文整页”。中文放不下时页面加高，字号不变。在 Zotero 阅读器里拖选时，英文侧和中文侧互不混入。
- **自动导入**：译本作为新附件放到原条目下，标题为“原标题（中文译本）”或“原标题（中英对照）”，原 PDF 不变。
- **省请求**：整篇文档按阅读顺序合并成尽量少的请求发送，适合有次数限制的接口。
- **失败也有结果**：个别段落翻译失败时保留原文并照常导入译本，完成提示会标明有多少段没译好，诊断日志里有页码。
- **一键安装环境**：首次启动时自动下载所需的 Python 和 BabelDOC，无需手动安装 Python 或 Miniconda。

## 系统要求

- Windows（含 Windows PowerShell 5.1）。
- Zotero 7–10，主要在 Zotero 10（64 位）上测试。
- 一个 OpenAI 兼容的 Chat Completions 接口、API key 和模型名。模型需要支持单次输出 50000 token。
- 首次使用需联网下载数百 MB 的运行环境、字体和模型。

## 安装

1. 在 [Releases](https://github.com/Veiluna/babeldoc-for-zotero/releases/latest) 下载 `babeldoc-for-zotero-<版本>.xpi`。
2. 打开 Zotero **工具 → 插件**，选择 **从文件安装**，选中下载的 `.xpi` 文件。
3. 插件装好后启动 Zotero 时，插件会自动在 `%LOCALAPPDATA%\babeldoc-for-zotero` 创建独立的 Python 3.12 环境，并在后台安装 BabelDOC；不会修改系统 PATH。通常需要几分钟，没装完时第一次翻译会从中断处继续。

之后插件会通过 Zotero 自动更新。

也可以从源码打包：在仓库根目录运行 `powershell -ExecutionPolicy Bypass -File .\scripts\build-xpi.ps1`，产物在 `build\babeldoc-for-zotero-<版本>.xpi`。

## 设置

打开 Zotero **设置 → BabelDOC for Zotero**：

| 设置项 | 说明 |
| --- | --- |
| 接口地址 | 例如 `https://api.example.com/v1`。也可以直接填完整的 `.../chat/completions` 地址。地址里不要带 `?` 查询参数。 |
| API key | 接口服务商提供的密钥。 |
| 模型名 | 服务商支持的模型名称。 |
| 翻译参考文献 | 默认关闭，参考文献保留原文。 |
| 密集散点图保留全部矢量 | 默认仅对符合条件的超密集数据点使用高分辨率透明图层，文字与坐标轴仍可放大。需要编辑图形或高倍率查看细节时勾选，重新生成 PDF 后生效。 |
| 下载源 | 默认国内镜像，也可切换为官方源。 |

填好后点 **测试连接**，插件会发送一条很短的测试请求。环境损坏时可以点 **修复环境**，它会删除整个运行环境后重新安装。

## 使用

1. 右键 PDF 附件（或带 PDF 附件的条目），选择 **BabelDOC for Zotero → 翻译成中文 PDF** 或 **生成双语对照 PDF**。
2. 进度窗口会显示当前阶段和用时。多个任务按顺序排队，一次处理一篇。
3. 完成后，译本出现在原条目下方。完成提示会显示用了多少次请求，以及是否有段落保留了原文。

## 翻译范围

- 默认翻译正文、标题、摘要和独立的图表题注。
- 保留原文：页眉、页脚、页码、版权和下载水印、DOI；人名、作者、单位、邮箱、网址；公式、数字、缩写和专有名词；参考文献（默认）。
- 表格内的文字、表注、图框内的坐标轴和图例保留原文。图片文字不做 OCR。日志里的图形归属提示表示插件保留了该区域，单独列出的正文回退才表示正文未译。

## 已知限制

- 只支持单栏和左右对称的双栏版式，暂不支持三栏及以上或左右不对称的版式。
- 在 Zotero 中打开带分栏信息的双语 PDF 时，插件会提前启用原生搜索。首个命中显示后，全文匹配数可能继续增加。连续翻页时，引用和链接分析等到滚动停止约 2.5 秒再开始，最长推迟 35 秒。
- 为了让后台分析期间的翻页保持流畅，插件对不超过 24 MiB、100 页的分栏文档尝试使用独立的本地 PDF.js 工作线程。它读取已打开文档的内存副本，完成后释放，期间会额外占用内存和 CPU。超出限制或不支持独立线程时沿用原生处理。已有译本重新打开即可，无需重新翻译。
- 双语对照中的划词隔离和阅读加速依赖 Zotero 阅读器内部结构，升级后可能失效。已有分栏译件可直接重新打开，无需重复翻译。其他 PDF 阅读器不保证同侧划词。
- 跨页划词在 Zotero 10.0.7 上未生效（[#57](https://github.com/Veiluna/babeldoc-for-zotero/issues/57)）。
- 中英文行的基线只是近似对齐（[#63](https://github.com/Veiluna/babeldoc-for-zotero/issues/63)）。
- 目前只支持 Windows。
- 分栏 PDF 会在两页共享跨栏图表。仅在能定位到可见内容时恢复链接。原文件中没有点击面积的链接、共享区域中已被中文替换的英文入口不保证可单独点击。

## 隐私与 API key

- 除首次下载运行环境外，插件只把需要翻译的文字发送到你填写的接口。
- API key **以明文**保存在 Zotero 的 `prefs.js` 中（设置页只是遮挡显示），请保护好你的 Windows 账户和 Zotero 数据目录。
- API key 通过环境变量交给本机翻译进程，不会出现在进程命令行或日志中。
- 每次翻译会在 Zotero 数据目录的 `babeldoc-for-zotero/logs/` 写一份诊断日志（保留最近 20 份），只含摘要和最多 80 字的预览，不含 API key 或完整正文。

## 常见问题

**第一次翻译为什么很慢？**
首次使用要下载运行环境、字体和版面模型。之后的耗时主要取决于文档长度和模型速度。

**提示 401 / 403 / 404 / 429？**
401/403：检查 API key 和调用权限。404：检查接口地址和模型名。429：频率限制会自动重试两次；余额不足会直接停止，请检查账户额度。

**服务商不支持 50000 token 输出？**
插件会明确报错，不会自动降低数值。请换一个支持长输出的模型。

**如何卸载？**
在 Zotero **工具 → 插件** 中移除。如需彻底清理，再手动删除 `%LOCALAPPDATA%\babeldoc-for-zotero` 和 `%USERPROFILE%\.cache\babeldoc`。

## 参与开发

欢迎通过 [Issues](https://github.com/Veiluna/babeldoc-for-zotero/issues) 反馈问题。测试在 `tests/` 下：Node 测试用 `node tests/<文件>.test.js` 逐个运行，Python 测试用 `python tests/<文件>.py` 运行。

## 许可证与致谢

本项目采用 [GNU Affero General Public License v3.0 only](LICENSE)（AGPL-3.0-only）。感谢 [BabelDOC](https://github.com/funstory-ai/BabelDOC) 提供 PDF 版面解析与翻译引擎。

## English

**BabelDOC for Zotero** is a Zotero 7–10 plugin for Windows that translates PDF attachments into Simplified Chinese while keeping the original layout, using [BabelDOC](https://github.com/funstory-ai/BabelDOC) and any OpenAI-compatible Chat Completions API you configure (base URL, API key, model).

- Right-click a PDF attachment → **BabelDOC for Zotero** → *Translate to Chinese PDF* or *Generate bilingual PDF*.
- The bilingual output places each column's English and Chinese side by side. Captions are translated, while axes, legends and table cells retain the original text. Links and bookmarks are remapped where their targets can be identified.
- The plugin can render exceptionally dense point layers as high-resolution transparent images. Select **Keep dense scatter plots fully vector** before translating if you need to edit the vector graphics or zoom in closely.
- The result is imported as a new attachment; the original PDF is never modified.
- The Python runtime and BabelDOC are installed automatically on first start.
- The whole document is packed into as few API requests as possible.

Download the `.xpi` from [Releases](https://github.com/Veiluna/babeldoc-for-zotero/releases/latest) and install it via **Tools → Plugins → Install Plugin From File**. The user interface is in Chinese and English. Licensed under AGPL-3.0-only.
