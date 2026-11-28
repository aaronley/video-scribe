# Video-Scribe

> **High-Fidelity Structured Document Extraction from Arbitrary-Duration Screen Recordings**

**Video-Scribe** 从任意时长（几分钟到数小时）的本地文档录屏视频（MP4 / MKV / MOV / WebM）中，自动适配**翻页式**（PPT、PDF）与**滚动式**（Word、网页、长文档）录屏，完成 O(1) 内存流式关键帧提取、异步微批次 VLM 识别、三级重叠去重无缝拼接，最终导出高保真 **Markdown** 与 **Word (`.docx`)** 文档。

---

## 核心特性

- **任意时长、恒定内存**：两阶段 FFmpeg 流式管道扫描（O(1) 内存）+ 按需精准全分辨率抓帧 + SQLite 原子断点续传，中断续跑不重复消耗 API 额度。
- **双模式统一识别**：自动定位文档内容视口 ROI、剔除静态边栏/滚动条/鼠标光标噪点，通过 FFT 相位相关精确追踪平滑滚动位移（保留 ~30% 安全重叠带）并结合 SSIM 稳定窗捕获翻页帧。
- **高保真排版还原**：基于 Pydantic v2 结构化 Document Block IR，精准还原多级标题、GFM 表格、带语言标注代码块、LaTeX 公式，并对复杂示意图提供 `hybrid`（Mermaid 重绘 + 高清裁剪图备份）/ `crop` / `mermaid` 三种模式。
- **三级重叠去重拼接**：跨屏断裂块缝合（段落/表格/代码块）→ 确定性块级后缀-前缀序列对齐 → 灰区模糊边界轻量 LLM 仲裁 → 全局标题层级归一化。
- **多格式专业导出**：输出洁净 Markdown + `assets/` + `provenance.json` 时间戳溯源表；Word (`.docx`) 优先通过 **Pandoc** 将 LaTeX 原生转为 Word OMML 可编辑公式，内置 `python-docx` 兜底。

---

## 快速开始

### 1. 安装依赖（`uv`）

```powershell
uv sync --extra dev
copy .env.example .env
# 编辑 .env 填入 VIDEO_SCRIBE_VLM_BASE_URL / API_KEY / MODEL
```

### 2. 常用命令

```powershell
# 预检视频（探测元数据、自动 ROI 与关键帧/Token 预估，不消耗 VLM 额度）
uv run video-scribe inspect demo.mp4 --roi-preview roi.png

# 提取文档为 Markdown + Word（自动识别翻页/滚动模式）
uv run video-scribe extract demo.mp4 -o output/demo

# 显式指定滚动模式与配置文件
uv run video-scribe extract scroll_doc.mp4 --mode scroll -c config/default.yaml

# 断点续跑，或离线重新导出已有合并文档（零 API 消耗）
uv run video-scribe resume --work-dir work/<job_id>
uv run video-scribe export --work-dir work/<job_id> -o output/demo_v2 -f md -f docx --diagram-mode hybrid

# 生成 100% 离线可交互 HTML 抽检报告（零 VLM 调用、无需源视频）
uv run video-scribe report --work-dir work/<job_id> -o output/demo_report
uv run video-scribe report --work-dir work/<job_id> --lang en
uv run video-scribe report --work-dir work/<job_id> --embed-keyframes --json
```

`video-scribe report` 直接读取工作目录中的 `merged_document.json`、关键帧与 `stitch_decisions.json`，输出 `inspection_report.html`（默认附带 `report_thumbs/` JPEG 缩略图与 `assets/` 图片副本）。报告支持左右联动抽检、跨批次接缝定位、风险标签过滤、键盘快捷键（`J`/`K` 跳转、`V` 校验、`F` 标记、`R` ROI 叠加）以及基于 `localStorage` 的验收进度导出；`--lang zh|en`（默认 `zh`）指定报告界面初始语言，页面右上角的 `中 / EN` 按钮可即时切换（选择会记忆在浏览器本地）；`--embed-keyframes` 会把关键帧与图表内联为 base64，生成单个完全自包含的 HTML 文件，`--json` 仅向 stdout 输出纯 JSON 摘要。

每个文档块还可就地添加**修订批注**（`批注` 按钮或 `N` 快捷键，标问题时会自动展开并聚焦输入框）：批注随验收状态自动保存到浏览器本地，支持搜索与 `中 / EN` 切换不丢失，导出 `video-scribe-review-<job_id>.json` 时升级为 `video-scribe-review/1.1`，除完整 `items` 外还提供 `actionable_items`（含 `block_id / status / note / frame_ids / timestamp_label` 等），可直接交给 AI Agent 按批注自动修订文档。

报告顶栏还提供 **`导入审阅`**：把离线导出的 review JSON（`1.0` / `1.1`）合并回当前页面，校验 `schema` 与 `job_id`、拒绝 `__proto__` 等原型污染键与未知 `block_id`，单文件上限 16 MB；导入会清空未落盘的批注定时器并立即刷新状态、进度与筛选计数。导入结果可通过 `window.__VIDEO_SCRIBE_IMPORT_REVIEW__(payloadOrJson)` 以编程方式触发（永不抛异常，返回 `{ok, error?, verified, flagged, noted, ignored}`）。

若工作目录存在 `revision_history.json`，报告会为每个最近被修订的块显示青色 **`刚修订` / `Revised`** 徽标、内联修订横幅（原因 + 变更字段）以及仅在确有修订时出现的 `刚修订` 筛选胶囊；块搜索也会命中修订原因与审阅批注。修订记录现在同时保存**改动前/后字段快照**（仅变更字段、结构化坐标与枚举自动转为 JSON 安全值、单个字符串超 8000 字符截断），横幅据此提供 **`查看改动` / `View Diff`** 折叠面板：多行 `text` / `mermaid_code` 使用带 250 行上限的纯 JS 行级 LCS 差异高亮，`figure_bbox` 等结构化字段以 `修订前 → 修订后` 色块对照；同一块多次修订时显示 `×N` 计数，展开状态在 `中 / EN` 切换后保持。左侧栏在确有修订时新增**修订历史**折叠抽屉（按最新优先列出 `revision_id`、时间、补丁/VLM 来源与逐条 entry，删除项标注 `已删除` 并提供快照预览，更新项点击可跳转到对应块并自动展开差异），无修订的报告保持原有布局不变。所有修订文本仅通过 `textContent` 写入，不引入任何 XSS 或外部网络请求；旧版无快照的 `revision_history.json` 仍可正常加载，而 `job_id` 与文档不一致的历史会在任何资产/文档写入前直接报错。


图表块支持 **100% 离线 Mermaid 渲染 + 原图裁剪旁路对照**：内置 MIT `mermaid@11.17.2` 运行时随报告复制到 `report_vendor/mermaid.min.js`（不内联进 HTML，`--embed-keyframes` 下同样保持外置），图表卡片提供 `并排对照 / 原图 / Mermaid / 源码` 四档视图（缺裁剪图时自动降级为 `Mermaid / 源码` 两档），渲染出的 SVG 经 `DOMParser` 白名单净化后挂载（严格禁用 `innerHTML`，剔除脚本类节点与 `on*`/`javascript:` 属性），点击可放大；切换明暗主题会自动重绘全部图表，运行库缺失时页面优雅降级为琥珀色提示并保留原图与源码。

#### 2.1 Word 原生嵌入 Mermaid 图表（Phase 5）

Word 无法渲染 Mermaid 源码围栏块，因此导出 `.docx` 时默认复用内置 `mermaid.min.js` + 本机 headless Edge/Chrome，将每个有效图表在单次浏览器会话中批量栅格化为 240 DPI PNG，写入 `assets/<stem>_mermaid.png` 并原生嵌入（Pandoc 与 `python-docx` 兜底两条路径行为一致）。全流程零 Node.js、零 Playwright、零 CDN/外网依赖。

```powershell
# 关闭 Word Mermaid 渲染，保留旧行为（源码 + 原图裁剪）
uv run video-scribe export --work-dir work/<job_id> -f docx --no-render-mermaid

# Markdown 额外导出净化后的独立 SVG（assets/<stem>_mermaid.svg）
uv run video-scribe export --work-dir work/<job_id> -f md --mermaid-svg

# 指定浏览器：严格只使用该路径，缺失时报明确诊断并降级，绝不猜测其他浏览器
$env:VIDEO_SCRIBE_BROWSER = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
```

渲染失败（无浏览器、超时、图表类型不支持）不会中断导出：`hybrid` 模式优先回退原图裁剪，无裁剪时保留源码块；`crop` 模式完全不启动浏览器。YAML 可用 `export.render_mermaid_for_docx` / `export.export_mermaid_svg` 设定默认值，CLI 的三态参数仅在显式传入时覆盖配置。

#### 2.2 Word Markdown 风格代码块、行内代码与提示框（Phase 5.1）

Word 导出现在把 Markdown 的视觉语言原样带进 `.docx`，Pandoc 与 `python-docx` 兜底两条路径完全一致：

- **代码块卡片**：`F6F8FA` 浅灰底色 + `D0D7DE` 0.5pt 细边框 + `4F6BED` 2.25pt 靛蓝左侧强调条，内边距 6pt/8pt；字体 `Consolas` + `Microsoft YaHei`（`eastAsia`）9.5pt，段落前后留白并左右缩进。Pandoc 的 `SourceCode` 会移除 `w:wordWrap off`，长行与中文注释在卡片内自动换行而不是溢出页边距；且不会给代码设置 `w:color`，语法高亮 token 颜色（`KeywordTok` / `StringTok` / `CommentTok` 等）100% 保留。
- **行内代码胶囊**：`VerbatimChar` 统一为 `Consolas` + `Microsoft YaHei` 10pt；仅正文（非 `SourceCode`）段落中的行内代码 run 追加 `EFF2F5` 底色，代码块内部的 token 不会被二次着色。
- **提示框 / 引用块**：`F8FAFC` 底色 + `94A3B8` 2.25pt 左侧强调条，配合 `240/120` 缩进与 `100/120` 间距。

Pandoc 生成后由 `_apply_markdown_docx_styles` 做原子 ZIP 后处理：仅改写 `word/styles.xml` 与 `word/document.xml`，其余部件（`word/footnotes.xml`、`word/media/*`、`_rels/*`、`[Content_Types].xml`、原生 `<m:oMath>` 公式）逐字节复制；使用 `lxml` 保留 `w:` / `mc:` / `m:` / `w14:` 等命名空间前缀与 `mc:Ignorable`，所有新增元素严格遵循 OOXML schema 顺序，避免 Word 弹出“内容有问题需要修复”。若传入存在的 `--reference-doc`（或 `export.docx_reference_path`），则完全尊重你的自定义 Word 模板，跳过样式覆盖；后处理意外失败时只追加警告，保留 Pandoc 产出的有效 `.docx`。

### 3. 离线两段式（零 VLM 扫描 + 外部批次导入）

```powershell
# 只做探测 / 关键帧扫描 / 批次规划，不调用 VLM；产出 batches_plan.json
uv run video-scribe scan demo.mp4 --job-id demo_offline --mode auto

# 导入外部识别批次（目录读取全部 *.json，也接受单个批次或 {"batches": [...]}）
uv run video-scribe import-batches work/demo_offline/external_batches demo_offline -o output/demo

# 仅校验并落盘批次，暂不拼接导出
uv run video-scribe import-batches batches.json demo_offline --no-export

# 运行合成文档录屏基准（--scenario 可重复；任一场景失败则退出码为 1）
uv run video-scribe benchmark --work-dir work/benchmarks --json
```

`batches_plan.json` 包含 `job_id`、`source_video`、`detected_mode`、`total_keyframes` 及 `batches`（每批 `batch_id` / `batch_index` / `frame_ids` / `image_paths` / `timestamps_sec`）。`import-batches` 会校验批次索引连续、`batch_id` 唯一、所有 `frame_id` 均存在于已扫描关键帧，然后原子清空旧批次并重新拼接导出；重复导入会覆盖旧的 `merged_document.json` 与 `stitch_decisions.json`，且只要关键帧图片仍在工作目录中，无需原始视频即可完成。

### 4. 离线审阅 → 精准修订 → 级联重导出

```powershell
# 1) 零 VLM 生成修订计划：只读 merged_document.json + review JSON
uv run video-scribe revise --plan-only -r review.json --work-dir work/<job_id>
uv run video-scribe revise --plan-only -r review.json --work-dir work/<job_id> --plan-out plan.json --json

# 2) 应用人工/Agent 产出、已通过校验的 patch：两阶段原子写入 + 默认级联导出文档与报告
uv run video-scribe revise --apply-patch patch.json --work-dir work/<job_id>
uv run video-scribe revise --apply-patch patch.json work/<job_id> --no-export --no-report
uv run video-scribe revise --apply-patch patch.json --work-dir work/<job_id> -f md -f docx --lang en

# 3) 让 VLM 只修订 actionable 块（带审阅批注 + 源关键帧），逐块 dry-run 后原子提交
uv run video-scribe revise --vlm -r review.json --work-dir work/<job_id>
```

`--plan-only` 仅写出 `revision_plan.json`（`video-scribe-revision-plan/1.0`，含 `targets[]`、上下文前后块、可用关键帧与图表裁剪资产），空 actionable 时 `targets` 为空并以 0 退出；它不接受导出/报告相关参数。`--apply-patch` 读取 `video-scribe-revision-patch/1.0`（`edits[]` 的 `action: update|delete`，`fields` 仅允许 13 个可修订字段，禁止改写 `block_id` / `figure_asset_path` / `provenance`），在内存中完成全部校验、Mermaid 语法检查与图表重裁剪编码后才原子替换文件，并追加 `revision_history.json`（`rev_0001` 递增）；`--vlm` 先对未知 `block_id` 快速失败，逐块结果通过同一套 dry-run 才写入 `revision_cache.json`，中断后可命中缓存续跑而不重复调用 API。三种模式都只允许一个 `[JOB_ID]` 位置参数或 `--work-dir`，冲突参数组合统一以退出码 2 结束，`--json` 保证 stdout 为纯 JSON（进度输出到 stderr）。

### 6. 屏摄/翻拍图表增强（Phase 6）

`extract` / `import-batches` / `export` / `revise` 均支持三态 `--enhance auto|on|off`（大小写不敏感，非法值退出码 2；`revise --plan-only` 不接受该参数）：

- `auto`（默认）：仅当裁剪图被判定为手机/相机翻拍屏摄（灰雾、光照不均、彩虹摩尔纹、轻微倾斜）时才增强；干净数字录屏（亮色或暗色主题）零改动直通。
- `on`：对每个图表裁剪强制做白底去阴影、摩尔纹抑制、轻度纠偏与锐化，并保护深色标题胶囊与高饱和图表颜色不被漂白/去色。
- `off`：保持原始裁剪像素不变。

```powershell
uv run video-scribe extract demo.mp4 --enhance auto
uv run video-scribe import-batches batches.json demo_offline --enhance on
uv run video-scribe export --work-dir work/<job_id> --enhance on
uv run video-scribe revise --apply-patch patch.json --work-dir work/<job_id> --enhance off
```

省略 `--enhance` 时继承 YAML 的 `ingest.photo_enhance` / `export.photo_enhance`（默认 `auto`）。增强只作用于派生的 `assets/fig_*.png`；`keyframes/kf_*.png` 始终保持原始抓帧，`export --enhance` 会从原始关键帧重裁到本次导出目录，绝不覆盖工作目录中的关键帧或素材。

### 7. 本地 GPU VLM 后端（Phase 7）

除云端 OpenAI 兼容接口外，可直接使用 Ollama / LM Studio / vLLM / llama.cpp 的本地 OpenAI 兼容端点，无需 API Key：

```powershell
# 1) 启动本地服务并拉取模型（以 Ollama + 16 GB 显存为例）
ollama serve
ollama pull qwen2.5vl:7b

# 2) 先做健康检查（/models 探测，退出码 0 表示端点可达且模型存在）
uv run video-scribe check-vlm -c config/local_ollama.yaml
uv run video-scribe check-vlm --provider ollama --json

# 3) 用本地后端提取
uv run video-scribe extract demo.mp4 -c config/local_ollama.yaml
uv run video-scribe extract demo.mp4 --provider ollama --model qwen2.5vl:7b
uv run video-scribe revise --vlm -r review.json --work-dir work/<job_id> --provider ollama
```

`--provider` 可选 `openai_compatible`、`ollama`、`lmstudio`、`vllm`、`llama_cpp`，会自动套用各后端的默认 `base_url`、模型名、批大小、并发与超时；`--base-url` / `--model` 可继续覆盖。`config/local_ollama.yaml` 已针对单卡 RTX 5070 Ti（16 GB）设置为 `batch_size_scroll: 1`、`concurrency: 1`、`request_timeout_sec: 300`。仅回环地址（`localhost`、`127.0.0.1`、`::1`）允许省略 API Key；指向远程地址时仍必须配置 Key。`check-vlm --json` 在失败时同样输出完整 JSON（退出码 1），非法 `--provider` 退出码 2。

### 5. 运行检查与三层测试

```powershell
# 代码风格检查
.\.venv\Scripts\ruff.exe check src tests

# Windows 稳定运行方式（规避 .venv shim 偶发 0xc0000142）
$env:PYTHONPATH = "$PWD\.venv\Lib\site-packages;$PWD\src"
& "C:\Users\123\AppData\Local\Programs\Python\Python312\python.exe" -m pytest tests/unit tests/adversarial tests/integration -v
```

---

## 工程文档导航

- Agent 行为宪法：[AGENTS.md](AGENTS.md)
- 核心流水线与算法：[docs/architecture/01-pipeline-and-algorithms.md](docs/architecture/01-pipeline-and-algorithms.md)
- IR Schema 与模块契约：[docs/architecture/02-ir-schema-contract.md](docs/architecture/02-ir-schema-contract.md)
- 离线审阅修订闭环：[docs/architecture/03-revision-loop-contract.md](docs/architecture/03-revision-loop-contract.md)
- 3+1 多 Agent 协同手册：[docs/governance/01-multi-agent-collaboration.md](docs/governance/01-multi-agent-collaboration.md)
- 工程标准与验收清单：[docs/governance/02-engineering-standards.md](docs/governance/02-engineering-standards.md)
