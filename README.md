# BabelDOC for Zotero

<p align="center">
  <a href="https://github.com/Veiluna/babeldoc-for-zotero/releases/latest"><img alt="最新版本" src="https://img.shields.io/github/v/release/Veiluna/babeldoc-for-zotero?label=%E7%89%88%E6%9C%AC"></a>
  <a href="https://github.com/Veiluna/babeldoc-for-zotero/releases"><img alt="下载量" src="https://img.shields.io/github/downloads/Veiluna/babeldoc-for-zotero/total?label=%E4%B8%8B%E8%BD%BD"></a>
  <img alt="Zotero 7–10" src="https://img.shields.io/badge/Zotero-7%E2%80%9310-CC2936">
  <img alt="Windows" src="https://img.shields.io/badge/%E5%B9%B3%E5%8F%B0-Windows-0078D6">
  <a href="LICENSE"><img alt="AGPL-3.0" src="https://img.shields.io/github/license/Veiluna/babeldoc-for-zotero?label=%E8%AE%B8%E5%8F%AF%E8%AF%81"></a>
</p>

在 Zotero 里一键把外文 PDF 翻译成**保持原版式的简体中文 PDF**，也可以生成**分栏中英对照 PDF**。[BabelDOC](https://github.com/funstory-ai/BabelDOC) 在本机识别版面和排版。翻译可选本机 Codex 的 ChatGPT 订阅或自己的 OpenAI 兼容接口。

当前版本：**1.1.1**　|　[下载 1.1.1 安装包](https://github.com/Veiluna/babeldoc-for-zotero/releases/download/v1.1.1/babeldoc-for-zotero-1.1.1.xpi)　|　[更新日志](CHANGELOG.md)　|　[问题反馈](https://github.com/Veiluna/babeldoc-for-zotero/issues)　|　[English](#english)

**1.1.1 主要改进**　Codex 订阅模式可并行翻译，可选用显卡加速本机版面识别。修正部分图表、页码和竖排出版信息覆盖双栏正文的问题。阅读器改进在重新打开已有译本时生效，PDF 文件中的排版修正只对新生成的译本生效。

**使用 ChatGPT 订阅**　按[配置步骤](#codex)登录本机 Codex 并勾选订阅选项，无需填写 API key。升级不会切换现有翻译服务。[查看两种模式的区别](#engines)

> 从旧版 Translate Files for Zotero 升级：Zotero 会把本插件识别为新插件，设置会自动迁移；旧版 Translate Files for Zotero 需手动卸载。

## 功能

- **右键即译**：在 PDF 附件上右键 → **BabelDOC for Zotero** → **翻译成中文 PDF** 或 **生成双语对照 PDF**。只在你点击时运行，不会自动翻译。
- **保持版式**。正文优先沿用原字号，标题和图表题注随文翻译。图表内部保留原图、坐标轴和图例。插件会根据译后位置恢复文献、图表和外部链接。
- **分栏双语对照**　双栏论文按原文左右栏分别生成两张中英对照页，单栏文档按原文整页和译文整页交替排列。排版时先调整行距，必要时局部调整字号或延长页面。Zotero 阅读器支持单侧拖选。
- **自动导入**：译本作为新附件放到原条目下，标题为“原标题（中文译本）”或“原标题（中英对照）”，原 PDF 不变。
- **合并请求**　按阅读顺序组批。订阅模式默认允许并行，最多同时处理四批。额度有限时，可关闭并行来减少每批重复携带的上下文。
- **失败也有结果**：个别段落翻译失败时保留原文并照常导入译本，完成提示会标明有多少段没译好，诊断日志里有页码。
- **一键安装环境**：首次启动时自动下载所需的 Python 和 BabelDOC，无需手动安装 Python 或 Miniconda。

## 系统要求

- Windows（含 Windows PowerShell 5.1）。
- Zotero 7–10，主要在 Zotero 10（64 位）上测试。
- 订阅模式需要本机 Codex 客户端、可执行的 `codex.exe` 和有权使用 `gpt-6-luna` 的 ChatGPT 登录。本机验证使用 Codex CLI 0.163.0。
- API 模式需要 OpenAI 兼容的 Chat Completions 接口、API key 和模型名。模型需要支持单次输出 50000 token。
- 首次使用需联网下载数百 MB 的运行环境、字体和模型。

## 安装

1. 在 [Releases](https://github.com/Veiluna/babeldoc-for-zotero/releases/latest) 下载 `babeldoc-for-zotero-<版本>.xpi`。
2. 打开 Zotero **工具 → 插件**，选择 **从文件安装**，选中下载的 `.xpi` 文件。
3. 插件装好后启动 Zotero 时，插件会自动在 `%LOCALAPPDATA%\babeldoc-for-zotero` 创建独立的 Python 3.12 环境，并在后台安装 BabelDOC；不会修改系统 PATH。通常需要几分钟，没装完时第一次翻译会从中断处继续。

之后插件会通过 Zotero 自动更新。

也可以从源码打包：在仓库根目录运行 `powershell -ExecutionPolicy Bypass -File .\scripts\build-xpi.ps1`，产物在 `build\babeldoc-for-zotero-<版本>.xpi`。

<a id="codex"></a>
## 使用 Codex 客户端订阅翻译

1. 在这台 Windows 电脑安装 [Codex](https://developers.openai.com/codex/)，选择 **Sign in with ChatGPT** 登录。账号需要能使用 Codex 和 `gpt-6-luna`。插件会调用本机的 `codex.exe`。
2. 在 PowerShell 运行 `codex login status` 检查登录方式。看到 `Logged in using ChatGPT` 即可继续。如果显示 API key，请先在 Codex 中切换为 [ChatGPT 登录](https://learn.chatgpt.com/docs/auth)。不要把登录令牌粘贴到 Zotero。
3. 打开 **Zotero → 设置 → BabelDOC for Zotero → 翻译服务**，勾选 **使用本机 Codex 的 ChatGPT 订阅翻译**。确认状态显示“正在使用 Codex 订阅”。下方接口地址、密钥、模型名和测试按钮会变灰，已保存的值仍然保留。
4. 右键一份 PDF 附件，在 **BabelDOC for Zotero** 下选择 **翻译成中文 PDF** 或 **生成双语对照 PDF**。大批次会显示“等待整批返回”和经过时间，返回后继续校验、排版和保存。完成后在同一条目下打开新附件。

如果找不到命令，请确认客户端已安装，或把包含 `codex.exe` 的目录加入 Windows 的 PATH 后重启 Zotero。插件优先查找 `%LOCALAPPDATA%\Programs\OpenAI\Codex\bin\codex.exe`，再查找 PATH 中的可执行文件。仅安装了命令包装脚本可能无法识别。客户端版本过旧时请先更新。

<a id="engines"></a>
## Codex 订阅和 API 翻译的区别

| 比较项 | Codex 订阅 | API |
| --- | --- | --- |
| 使用条件 | 本机 Codex 已用 ChatGPT 登录，账号有相应模型权限 | 填写兼容 Chat Completions 的地址、密钥和模型名 |
| 额度来源 | 使用当前账号的 Codex 用量，受套餐和工作区策略限制 | 使用所填服务商的额度，按该服务商规则计费 |
| 模型 | 使用 `gpt-6-luna`，低推理强度 | 使用设置里的模型，由服务商决定可用范围 |
| 文本去向 | 本机客户端将提示词和待译段落发给 Codex 服务 | 插件将提示词和待译段落发给指定接口 |
| 连接与故障 | 每批启动临时会话，翻译前核对登录。登录、额度或调用出错时停止，不自动切到 API | 可以测试连接。部分临时故障会重试，鉴权失败或余额不足时需检查服务商账户 |
| 耗时 | 包含客户端启动、上下文和整批生成时间，长文可能更慢 | 主要取决于接口速度、批次和补译次数 |

两种模式都需要联网。本机使用相同的 BabelDOC 版面识别、排版和导入流程。换模型时译文长短可能不同，换行和文件体积也会变化。**切回 API** 时取消勾选订阅选项，确认原配置后再提交任务。切换期间尚未开始的旧模式任务需要重新入队。

订阅完成提示中的输入和输出 token 来自客户端，输入包含上下文和缓存。补译也会占用额度。账号用量与其他会话共享，不能按 token 数直接推算剩余篇数。详见 [Codex 套餐与用量](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan)及 [ChatGPT 与 API 分开计费的说明](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform)。

### 从开始翻译到导入 Zotero 的实测时间

下表来自 Windows 和 Zotero 10.0.11 上的订阅翻译，采用同一原稿、同一输出方式，比较 1.1.1 开发期间的不同构建。每个数字对应一次实际生成。首次环境安装不计入耗时。

| 样本 | 输出 | 较早构建 | 后续构建 | 后续文件大小 |
| --- | --- | ---: | ---: | ---: |
| BLEU | 16 页双语 | 125.9 秒 | 101.0 秒 | 0.61 MB |
| NumPy | 19 页中文 | 175.0 秒 | 113.6 秒 | 1.73 MB |
| UniversalRAG | 58 页双语 | 241.0 秒 | 208.2 秒 | 5.33 MB |
| NetPrompt | 12 页双语 | 123.3 秒 | 131.0 秒 | 2.50 MB |

网络等待、补译段数和原稿复杂度都会影响总耗时。NetPrompt 后一次保留了前次遗漏的实验数值，但总时间有所增加。分栏论文仍建议抽查图注、表格、公式及引用落点。

### 1.1.0 的订阅与历史 API 导出记录

| 样本 | Codex 订阅耗时 | 历史 API 耗时 | 订阅译本 | 历史 API 译本 |
| --- | ---: | ---: | ---: | ---: |
| 9 页论文，输出 9 页中文 | 3 分 07 秒 | 1 分 13 秒 | 1.054 MB | 1.038 MB |
| 13 页论文，输出 26 页双语 | 8 分 12 秒 | 3 分 53 秒 | 6.126 MB | 6.124 MB |

以上为 Windows 上的单次导出记录，含版面识别、翻译、补译与保存，不含首次环境安装和附件导入。订阅样本分别来自 1.1.0 和 1.1.0pre1，使用 Zotero 10.0.11。API 数据来自同一原稿的旧版记录，插件和 Zotero 版本不同。实际耗时会随文章、设备和服务状态变化。

## API 与通用设置

打开 Zotero **设置 → BabelDOC for Zotero**：

| 设置项 | 说明 |
| --- | --- |
| 使用本机 Codex 的 ChatGPT 订阅翻译 | 勾选后停用下方 API 输入和连接测试，保留已保存的配置。取消勾选可恢复 API 模式。已有用户升级时默认沿用原模式。 |
| 用 Codex 并行翻译 | 默认开启。插件按实际待译文字量选择单批或同时翻译两至四批，并尽量将跨页、跨栏续句放在同一批。短篇论文也可能分批。每批都要带上必要的上下文。剩余额度紧张时可取消勾选，按顺序处理。此开关不影响 API 模式。 |
| 接口地址 | 例如 `https://api.example.com/v1`。也可以直接填完整的 `.../chat/completions` 地址。地址里不要带 `?` 查询参数。 |
| API key | 接口服务商提供的密钥。 |
| 模型名 | 服务商支持的模型名称。 |
| 翻译参考文献 | 默认关闭，参考文献保留原文。 |
| 密集散点图保留全部矢量 | 默认仅对符合条件的超密集数据点使用高分辨率透明图层，文字与坐标轴仍可放大。需要编辑图形或高倍率查看细节时勾选，重新生成 PDF 后生效。 |
| 使用本机显卡加速版面识别（DirectML） | Windows x64 可选，默认关闭。首次启用后翻译时从 PyPI 下载约 25 MB 的独立组件。显卡不支持或组件加载失败时用 CPU 继续识别。 |
| 下载源 | 默认国内镜像，也可切换为官方源。 |

**API 模式**　填好后点 **测试连接**，插件会发送一条很短的测试请求。环境损坏时可以点 **修复环境**，它会删除整个运行环境后重新安装。

### 本地版面识别加速

在设置的环境选项中勾选 **使用本机显卡加速版面识别（DirectML）**，对下一次任务生效。插件校验并安装独立的 [ONNX Runtime DirectML 1.24.4](https://pypi.org/project/onnxruntime-directml/1.24.4/)，保留原 CPU 运行环境。取消勾选即可恢复 CPU。下载源设置仍用于基础环境，显卡组件使用固定的 PyPI 官方发行包。

两种方式都在本机逐页识别标题、栏、图表和正文，使用相同的版面模型。显卡只负责版面检测。Codex 订阅与 API 模式都可配合使用，原有服务地址、密钥和模型设置不受影响。

在 Radeon 780M 和 Ryzen 7 8745H 上，对 28 份原稿的 394 页独立检测。CPU 和显卡都得到 5,288 个区域，类别和顺序一致。仅推理耗时分别为 186.2 秒和 80.6 秒。此对照不含下载、网络翻译、补译、生成 PDF 与导入时间，实际收益因设备、文档和驱动而异。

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
- 图表密集的页面仍可能翻页较慢。复杂文献的同年引用、换行网址和跨页脚注可能有跳转或复制问题。请对照原稿核验关键数值与公式。
- 连续打开并关闭许多 PDF 后，部分 Zotero 环境的内存占用会增加。启用和停用本插件的阅读增强时均有观察到。

## 隐私与 API key

- 订阅模式通过标准输入将提示词与待译段落交给本机 Codex，再由客户端发送给模型服务。插件不读取登录令牌，不传入原 API 设置。Codex 使用临时会话，客户端和服务端的数据处理仍受各自策略约束。
- API 模式把需要翻译的文字发送到你填写的接口。
- API key **以明文**保存在 Zotero 的 `prefs.js` 中（设置页只是遮挡显示），请保护好你的 Windows 账户和 Zotero 数据目录。
- API key 通过环境变量交给本机翻译进程，不会出现在进程命令行或日志中。
- 每次翻译会在 Zotero 数据目录的 `babeldoc-for-zotero/logs/` 写一份诊断日志（保留最近 20 份），只含摘要和最多 80 字的预览，不含 API key 或完整正文。

## 常见问题

**第一次翻译为什么很慢？**
首次使用要下载运行环境、字体和版面模型。之后的耗时主要取决于文档长度和模型速度。

**Codex 订阅任务停止了怎么办？**
先检查 `codex login status`、账号模型权限和剩余额度。排除问题后重新提交。请勿为排错取消订阅选项，除非你确实要使用已配置的 API。

**API 模式提示 401 / 403 / 404 / 429？**
401/403：检查 API key 和调用权限。404：检查接口地址和模型名。429：频率限制会自动重试两次；余额不足会直接停止，请检查账户额度。

**服务商不支持 50000 token 输出？**
插件会明确报错，不会自动降低数值。请换一个支持长输出的模型。

**如何卸载？**
在 Zotero **工具 → 插件** 中移除。如需彻底清理，再手动删除 `%LOCALAPPDATA%\babeldoc-for-zotero` 和 `%USERPROFILE%\.cache\babeldoc`。

## 参与开发

按每份译本单独验收，满分 200 分。版面与字形占 48 分，正文完整性占 32 分，数字、公式和图表占 26 分，生成至导入的耗时占 28 分，文件大小占 12 分。其余 54 分用于衡量首屏、查找、索引、翻页、滚动、链接跳转和选文。总分达到 180、实测数据齐全、没有严重问题和待核项目才算通过。

用 [PDF 检查脚本](tests/pdf_delivery_audit.py) 对照原稿、成品和本次日志，再用 [评分脚本](tests/pdf_delivery_score.py) 合并同一份 PDF 的 Zotero 测量结果。保留首次导出结果。运行以下命令不会发起翻译，检查单语版时去掉 `--dual` 和 `--selection-checks drag.json`。

```powershell
python tests/pdf_delivery_audit.py original.pdf translated.pdf audit.json --dual --log run.jsonl
python tests/pdf_delivery_score.py audit.json --run run.json --reader reader.json --startup startup.json --selection-checks drag.json
```

没有对应的实机记录时，评分报告只显示已经检查的项目和缺测项。PDF 引擎的离线绘制时间不能直接代替 Zotero 内的翻页耗时。段落匹配可以发现内容缺失，译文语义还需要人工核对。

欢迎通过 [Issues](https://github.com/Veiluna/babeldoc-for-zotero/issues) 反馈问题。测试在 `tests/` 下：Node 测试用 `node tests/<文件>.test.js` 逐个运行，Python 测试用 `python tests/<文件>.py` 运行。

## 许可证与致谢

本项目采用 [GNU Affero General Public License v3.0 only](LICENSE)（AGPL-3.0-only）。感谢 [BabelDOC](https://github.com/funstory-ai/BabelDOC) 提供 PDF 版面解析与翻译引擎。

## English

**BabelDOC for Zotero** is a Zotero 7–10 plugin for Windows that translates PDF attachments into Simplified Chinese using [BabelDOC](https://github.com/funstory-ai/BabelDOC). Choose a local Codex CLI signed in with ChatGPT or an OpenAI-compatible Chat Completions API. Subscription mode uses gpt-6-luna, preserves API settings and stops on failure without switching to the API. Text is sent to the selected service. Layout processing runs locally.

- For subscription mode, install Codex on Windows and choose **Sign in with ChatGPT**. Run `codex login status` and check for `Logged in using ChatGPT`. Under **Zotero → Settings → BabelDOC for Zotero**, select **Translate with your ChatGPT subscription via local Codex**. The API fields and test button are disabled while this option is selected.
- For API mode, clear that checkbox and enter your service URL, API key and model. Your API provider bills these requests separately. Subscription mode starts a temporary Codex session for each batch and can take longer. Both modes use the same local PDF layout engine.
- Version 1.1.1 can split a document into two to four concurrent Codex batches based on the amount of text. Each batch adds context and may increase subscription usage. Clear **Translate in parallel with Codex** to run sequentially. The plugin keeps your API settings when you change modes.
- On Windows x64, you can enable **Accelerate page layout detection with the local GPU (DirectML)**. This option is off by default. The first translation after enabling it downloads a separate, verified 25 MB runtime from PyPI. Both translation modes use the same local layout model. Disable the option to return to the CPU runtime.
- Right-click a PDF attachment → **BabelDOC for Zotero** → *Translate to Chinese PDF* or *Generate bilingual PDF*.
- The bilingual output places each column's English and Chinese side by side. Captions are translated, while axes, legends and table cells retain the original text. Links and bookmarks are remapped where their targets can be identified.
- The plugin can render exceptionally dense point layers as high-resolution transparent images. Select **Keep dense scatter plots fully vector** before translating if you need to edit the vector graphics or zoom in closely.
- The result is imported as a new attachment; the original PDF is never modified.
- The Python runtime and BabelDOC are installed automatically on first start.
- The whole document is packed into as few API requests as possible.

Download the `.xpi` from [Releases](https://github.com/Veiluna/babeldoc-for-zotero/releases/latest) and install it via **Tools → Plugins → Install Plugin From File**. The user interface is in Chinese and English. Licensed under AGPL-3.0-only.
