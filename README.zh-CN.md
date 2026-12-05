# Video-Scribe

> **从任意时长录屏与文档拍照中提取高保真结构化文档**

[![CI](https://github.com/aaronley/video-scribe/actions/workflows/ci.yml/badge.svg)](https://github.com/aaronley/video-scribe/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/video-scribe.svg)](https://pypi.org/project/video-scribe/)
[![GitHub Release](https://img.shields.io/github/v/release/aaronley/video-scribe)](https://github.com/aaronley/video-scribe/releases)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB.svg)](#安装与环境准备)

[English](README.md) | **简体中文**

**Video-Scribe** 面向任意时长的文档录屏（MP4 / MKV / MOV / WebM）、有序照片/截图合集（含 iPhone HEIC）以及混合课程目录，一键导出高保真 **Markdown**、**Word (`.docx`)**、**高保真 PDF**、**Obsidian 笔记包**、**Notion 导入包**、结构化 **JSON IR** 与交互式离线抽检报告。提供 **小白零教程 Web Studio v3**（支持 Windows 免安装便携包解压即用）、**主流 AI 客户端一键 MCP 接入** 以及全功能命令行自动化。

![Video-Scribe 端到端演示](docs/assets/demo_walkthrough.gif)

## 核心能力

- **小白零教程 Web Studio v3（`video-scribe-studio` / `video-scribe ui`）**：3 步可视化主流程，内置 **17 个主流云端服务商预设**（通义千问 / 智谱 GLM / 豆包火山方舟 / 硅基流动 / Kimi / 阶跃星辰 / 腾讯混元 / Google Gemini / OpenAI / OpenRouter / OpenCode Zen & Go / xAI / Groq / Together / DeepSeek / 自定义中转站）及本地 GPU（`Ollama` / `LM Studio` / `vLLM` / `llama.cpp`）与离线 OCR Sidecar（`MinerU` / `PaddleOCR-VL`），支持 15 秒连通与视觉探针、**多盘符 C 盘保护与自选保存位置**、以及顶栏显眼 **「关闭 Studio」** 防误关保护。
- **「先扫后认」可视化选帧与 ROI 框选（大幅省额度）**：零成本先扫描抽帧，在浏览器缩略图网格里直接勾选/剔除废帧、拖拽框选正文 ROI（一键裁掉上下任务栏）、实时预估节省比例与识别批次数，确认后再走 SQLite 断点续传识别，中断零重复扣费。
- **多格式知识库导出**：支持 **Markdown**、**Word (`.docx`)**（Pandoc 原生可编辑 OMML 公式 + 高清 Mermaid PNG）、**离线高保真 PDF**（复用本机 Chromium/Edge 无头打印，零额外体积依赖）、**Obsidian 笔记包 ZIP**（含 YAML frontmatter 与相对资产）、**Notion 导入包 ZIP** 与 **JSON IR**；成稿后随时零 VLM 成本补导新格式。
- **O(1) 恒定内存、跨页自愈与屏摄增强**：FFmpeg 流式扫描自动区分翻页（PPT/PDF）与滚动（长网页/文档），抑制粘性导航栏与光标噪点，无缝缝合跨页断裂段落与长表；照片模式支持自然/EXIF 排序、连拍去重、防误裁透视纠偏与屏摄增强。
- **离线抽检报告与局部回修闭环**：零 VLM 生成中英双语 `inspection_report.html`，支持原帧胶片条溯源、接缝/风险筛选、离线 Mermaid 对照、实时写回批注与按块定向 `revise` 级联重导出。
- **内置 MCP Server 与一键客户端接入**：`video-scribe mcp install` 一键安全配置 **Claude Desktop / Cursor / Windsurf / OpenCode**（支持自定义非 C 盘 `--data-root`、干跑预览、原子备份合并，**严禁嵌入任何 API Key**），暴露 8 个核心工具、MCP Resources 与实时进度推送。
- **Privacy Shield 本地隐私防护与企业治理**：全仓唯一 fail-closed 外发网关（`--privacy-mode standard|strict|offline`）、四种外发处理配置（`sanitized_media` / `structured_only` / `task_minimal` / `local_only`）、7 语种 PII/凭证/元数据/视觉匿名化、可选纯本地浅灰斜向平铺水印无损洗白（`--watermark-attenuation off|auto|on`）、AES-256-GCM 本地加密可逆假名化与密钥轮换/密钥安全检查、MIT/BSD 原生 PDF/DOCX/PPTX 安全输入适配（零 AGPL）、系统级只读组织锁定策略（`org_policy.yaml` + 可选 SHA-256 完整性钉扎）、供应商治理元数据、显式企业代理信任边界、Z0/Z1 留存清理、无密审计摘要导出以及完整中英双语 Web Studio Privacy Center。

## 小白零教程 Web Studio v3

![Video-Scribe Web Studio v3 界面](docs/assets/showcase_studio_v3_zh.png)

拖入录屏或截图 → 勾选需要的输出格式 → 在「⚙ 设置」里 30 秒选好服务商并测通连接（无需手改 `.env`，可一键把工作/输出目录改到空间充裕的 D:/E: 盘）→ 先免费预览选帧再识别。

![Video-Scribe 流水线前后对比](docs/assets/showcase_pipeline_comparison.png)

## 交互式离线抽检报告

![离线抽检报告](docs/assets/showcase_inspection_report.png)

单一自包含 HTML 文件——左侧关键帧胶片条、逐块来源追溯、接缝自愈与低置信度标记，并在原位展示已渲染的 Mermaid 图表。

## 快速开始

### 方式 1 · 小白零命令一键启动（推荐）

- **Windows 免安装便携包（无需安装 Python / FFmpeg / Pandoc）**：
  1. 前往 [GitHub Releases](https://github.com/aaronley/video-scribe/releases/latest) 下载 `Video-Scribe-Studio-win64.zip`。
  2. 解压到你喜欢的任意盘符（推荐 `D:\Video-Scribe-Studio` 或 `E:\Video-Scribe-Studio`，完全不占 C 盘）。
  3. 双击 `Video-Scribe-Studio.exe`（或 `launch-studio.bat`），在右上角 **⚙ 设置** 选好服务商粘贴 Key 点「测试连接」，拖入视频即可使用。
- **通过 PyPI / `uvx` 一键启动（Windows / macOS / Linux）**：

```bash
# 指定非 C 盘数据目录，直接拉起 Web Studio v3
uvx --from video-scribe video-scribe-studio --data-root E:\VideoScribeData

# 或安装到本机并一键创建桌面 / 开始菜单快捷方式
pip install video-scribe
video-scribe install-shortcut --start-menu --data-root E:\VideoScribeData
```

> **温馨提示**：用完 Web Studio 后，请先点击页面右上角红色 **「关闭 Studio」** 按钮安全停止本地服务，再关闭浏览器标签页。

### 方式 2 · 一键接入 AI 助手（MCP）

```bash
# 检测本机已安装的 AI 客户端（Claude Desktop / Cursor / Windsurf / OpenCode）
video-scribe mcp clients

# 先干跑预览会写入的配置片段（不改文件），确认后再一键备份合并写入
video-scribe mcp install --client cursor --data-root E:\VideoScribeData --dry-run
video-scribe mcp install --client cursor --data-root E:\VideoScribeData
```

### 方式 3 · Docker 全栈一键部署（内置 FFmpeg + Pandoc + Chromium + Privacy Shield）

```bash
docker compose up

# 纯离线无网容器冒烟验证（--network=none · PR-004 / PR-018）
docker build -t video-scribe:offline .
docker run --rm --network=none video-scribe:offline \
  video-scribe privacy policy --json
docker run --rm --network=none video-scribe:offline \
  video-scribe privacy scan /app/config/privacy_default.yaml --policy /app/config/privacy_default.yaml --mode offline --json
```

### 方式 4 · CLI 命令行工作流（进阶 / 自动化）

```bash
# 1. 录屏视频提取 → 同时导出 Markdown + Word + PDF + Obsidian + Notion
video-scribe extract demo.mp4 -o output/demo -f md -f docx -f pdf -f obsidian -f notion

# 2. 断点续跑（支持同时指定多格式），或离线零 VLM 成本补导其他格式
video-scribe resume --work-dir work/<job_id> -f md,docx,pdf
video-scribe export --work-dir work/<job_id> -o output/demo_v2 -f pdf -f obsidian -f notion

# 3. 有序照片 / 截图合集（连拍去重 + 安全透视纠偏 + 屏摄增强 + 多格式直出）
video-scribe extract-images photos/ -o output/photos --dedup-burst --dewarp auto --enhance auto -f md,docx,pdf

# 4. 混合课程目录按集自动合并（统一目录 + 字幕/ASR 讲师旁注）
video-scribe batch-extract course_dir/ -o output/course --subtitles auto --dedup-burst --dewarp auto

# 5. 生成离线抽检报告（实时写回审阅）并按批注定向局部回修
video-scribe report --work-dir work/<job_id> -o output/report --serve
video-scribe revise --vlm -r work/<job_id>/review.json --work-dir work/<job_id>

# 6. Privacy Shield：本地脱敏 + 浅灰平铺水印无损洗白 + 本地审批 + 网关放行识别与审计清理
video-scribe scan-images photos/ --job-id <job_id> --dedup-burst --dewarp auto
video-scribe privacy prepare work/<job_id> --policy privacy_policy.yaml --watermark-attenuation on --processing-profile structured_only
video-scribe privacy approve --job-id <job_id> --role owner --classification internal_authorized --destination <dest_id> --purpose recognize_batch
video-scribe resume <job_id> -c config/local_ollama.yaml --privacy-policy privacy_policy.yaml --watermark-attenuation on --processing-profile structured_only -o output/photos -f md,docx,pdf
video-scribe privacy audit-export --job-id <job_id> --work-root work --format md --output audit_summary.md
video-scribe privacy cleanup --work-root work --zone all --dry-run --json

# 7. Privacy Shield 密钥生命周期：无密检查权限并安全轮换
video-scribe privacy key-status --key-file E:\keys\video-scribe.key --json
video-scribe privacy rotate-key --key-file E:\keys\video-scribe.key --work-dir work --job-id <job_id> --json
```

> **精度与隐私兼顾建议**：本地 8B 视觉模型（`-c config/local_ollama.yaml`）100% 离线零费用且已内置 JSON 容错重试，适合全离线场景；若需对极密表格与代码达到接近 1:1 出版级还原，推荐先在本地运行 `privacy prepare --watermark-attenuation on`（清零 EXIF/GPS 并洗白浅灰斜向平铺水印），人工核验洁净的 Z1 脱敏图后，仅放行 Z1 产物到已批准的云端旗舰 VLM。

## Privacy Shield 安全边界与局限声明（PR-020）

Video-Scribe 内置 **Privacy Shield**（为保持旧工作流兼容，`config/default.yaml` 默认 `privacy.enabled: false`；一旦经 `--privacy-mode` / `--privacy-policy` / `--watermark-attenuation` / `video-scribe privacy` / Studio Privacy Center 或组织锁定策略启用，立即生效 fail-closed 的 `strict` / `LOCAL_ONLY` 策略）：

- **统一唯一外发网关**：全仓所有出站 HTTP 流量统一收口于 `video_scribe.privacy.gateway`（强制 `trust_env=False`、`follow_redirects=False`、DNS 防重绑定与 TLS 校验、SQLite 原子批准消费与显式企业代理信任边界）；Pandoc 启用 `--sandbox` 与远程资源 URL 剥离，Chromium 注入严格 CSP 与 `--host-resolver-rules`，FFmpeg 拒绝 URI 输入。
- **企业治理与生命周期闭环**：支持系统级只读组织锁定策略（POSIX `/etc/video-scribe/org_policy.yaml`、Windows `CSIDL_COMMON_APPDATA\VideoScribe\org_policy.yaml`），具备防符号链接/重解析点/全局可写校验、可选 `VIDEO_SCRIBE_ORG_POLICY_SHA256` 完整性钉扎、跨 CLI / Web Studio / MCP / 网关单调不可降级、Z0/Z1 留存窗口过期安全清理与无密无路径 JSON/Markdown 审计摘要导出。
- **明确的安全边界与局限声明（PR-020）**：
  - **不保证绝对匿名化**：Privacy Shield 通过本地确定性规则、元数据剥离、视觉遮盖与独立字节校验显著降低泄露风险，但**无法保证绝对匿名化**，亦不构成法律或合规认证。
  - **隐式 / 隐写水印边界**：`--watermark-attenuation`（`off|auto|on`）仅为面向浅灰斜向平铺水印的纯本地清晰度洗白增强，**绝不宣称能够消除全部隐式水印、取证/隐写标记、屏摄追踪纹理或未知视觉信号**；受保护版权与机密标记仍强制触发 `PROTECTED_MARK` → `BLOCK`。
  - **尽力而为的安全删除**：Z0/Z1 留存清理中的用户态零字节覆写删除在 SSD 磨损均衡介质、写时复制（CoW）文件系统、系统快照或外部备份上属尽力而为，不保证物理介质级销毁。对外分享脱敏 Z1 产物前请务必人工复核。

## Phase 15.5 Privacy Shield 与处理配置

Phase 15.5 新增显式 **ProcessingProfile** 契约、身份信任与供应商治理披露、密钥生命周期管理、崩溃残留清理与本地保障摘要，均为增量能力，既有隐私行为与严格默认保持向后兼容。

| 配置 | CLI 取值 | 外发载荷 | 典型场景 |
| :--- | :--- | :--- | :--- |
| **A — 脱敏画面** | `sanitized_media` | 审批后可外发脱敏画面 | 在已批准端点上追求最高排版保真 |
| **B — 仅结构文本（推荐）** | `structured_only` | 零媒体，仅结构化文本 | 敏感文档的默认加固 |
| **C — 最小任务文本** | `task_minimal` | 零媒体，仅最小任务文本 | 最低披露的识别任务 |
| **D — 仅本地（离线）** | `local_only` | 禁止任何外发 | 断网 / 本地 VLM 部署 |

```bash
# 单次运行选择配置（--privacy-mode offline 时强制为 local_only）
video-scribe extract demo.mp4 --processing-profile structured_only
video-scribe privacy prepare work/<job_id> --processing-profile task_minimal

# 无密密钥检查与认证轮换（AES-256-GCM + HKDF-SHA256）
video-scribe privacy key-status --key-file E:\keys\video-scribe.key --json
video-scribe privacy rotate-key --key-file E:\keys\video-scribe.key --work-dir work --job-id <job_id> --json
```

- **密钥生命周期**：`key-status` 仅报告来源、持久化、截断 key ID、权限约束与平台 ACL 说明，绝不输出密钥字节；`rotate-key` 对临时内存密钥 fail-closed，原子替换文件/keyring 密钥，并以单调版本号将现有 `privacy/mappings.enc` 重新加密到新密钥；旧密钥错误时原映射文件保持不变。
- **治理与供应商元数据**：组织策略锁定时报告 `identity_trust_tier=org_policy_locked`，否则角色仅为 `local_self_attested` 工作流确认，**不构成企业 IdP 认证**。已批准目标暴露 `vendor_governance`（运行位置、留存、训练退出、驻留区域、合同复核），任一字段未知即 `is_verified=false`，Studio 与 MCP 会显式提示 UNKNOWN 风险。
- **生命周期保障**：retention 导出诚实的 `STORAGE_ERASURE_DISCLAIMER`；`privacy cleanup` 仅清理安全的崩溃残留临时文件（`. *.tmp`、`.studio_patch_*.json`、`.patch*.tmp`），绝不触碰 `state.db`、`mappings.enc`、关键帧、manifest、合并产物或 Z0 原图。审计导出新增无路径披露预算摘要与身份信任层级。
- **可选扩展（零新增强制依赖）**：`pip install "video-scribe[privacy-qr]"`（QR 检测，`zxing-cpp`）、`pip install "video-scribe[privacy-provenance]"`（C2PA 溯源，`c2pa-python`）、`pip install "video-scribe[privacy-asr]"`（本地 ASR，`faster-whisper`）；核心安装不受影响。
- **高安全离线部署**：以 `--network=none`、非 root 用户与只读根文件系统运行容器（另挂可写 `--tmpfs` 或工作目录），例如 `docker run --rm --network=none --read-only --user 1000:1000 --tmpfs /tmp -v /data:/data video-scribe:offline`。
- **PR-020 诚实边界**：不保证绝对匿名化；不宣称可移除全部隐式/隐写/取证水印；H7 clean-room 重建保留原始块分类与溯源且绝不绕过隐私门禁；本地自证不等于企业 IdP；软件删除无法保证在 SSD、NVMe 闪存翻译层、CoW 文件系统、快照或备份上实现物理销毁。

## 安装与环境准备

- **使用 Windows 免安装便携包**：无需安装任何依赖——Python、FFmpeg、FFprobe 与 Pandoc 均已内嵌（PDF 与 Mermaid 渲染直接复用系统自带 Edge）。
- **使用 `pip` / `uv` / 源码运行**：
  - **必需**：Python 3.11–3.12（`pip` 或 [`uv`](https://docs.astral.sh/uv/)）
  - **按需可选**：
    - `ffmpeg` / `ffprobe` — 处理视频录屏与音频提取时必需
    - `pandoc` — 导出带原生可编辑 OMML 公式的 `.docx` 时推荐（缺失时回退 `python-docx`）
    - 本机 Chromium / Edge / Chrome — 离线生成高保真 PDF 并将 Mermaid 图表渲染进 `.docx`
    - `pip install "video-scribe[heic]"` — 可选 iPhone `.heic` / `.heif` 照片支持
    - `pip install "video-scribe[privacy]"` — 可选 AES-256-GCM 本地加密可逆假名化（`cryptography`，Apache-2.0/BSD）
    - `pip install "video-scribe[privacy-qr]"`、`pip install "video-scribe[privacy-provenance]"`、`pip install "video-scribe[privacy-asr]"` — 可选 QR（`zxing-cpp`）、C2PA 溯源（`c2pa-python`）与本地 ASR（`faster-whisper`），核心安装永不需要
    - `pip install "video-scribe[docs]"` — 可选 MIT/BSD 原生 PDF/DOCX/PPTX 安全输入适配（`pypdf` / `pdfplumber` / `python-pptx`，零 AGPL）
    - `pip install "video-scribe[ocr]"` — 可选纯本地轻量 OCR（`rapidocr-onnxruntime`）

```bash
# 从 PyPI 安装
pip install video-scribe
# 或: uv tool install video-scribe

# 或从源码安装（开发模式）
git clone https://github.com/aaronley/video-scribe.git && cd video-scribe
uv sync --extra dev
```

## 常用能力速查

完整参数：`video-scribe <command> --help`。

| 场景 | 关键命令 / 参数 | 说明 |
| :--- | :--- | :--- |
| 一键双击开启 Studio | `Video-Scribe-Studio-win64.zip` / `launch-studio.bat` / `install-shortcut --data-root E:\VideoScribeData` | Releases 免安装 Windows 便携包（内置 FFmpeg+Pandoc）、自选非 C 盘目录、双击脚本或桌面图标 |
| 小白零教程 Web Studio v3 | `video-scribe ui --data-root E:\VideoScribeData`（或 `docker compose up`） | 3 步极简引导：17 个云端预设与 15s 视觉诊断、多盘符 C 盘保护、先扫后认选帧与 ROI 框选省额度、审阅回修闭环 |
| 多格式知识库导出 | `-f md,docx,pdf,obsidian,notion`（`extract` / `extract-images` / `resume` / `export` 均支持） | 离线高保真 PDF 直出、Obsidian 笔记包（frontmatter + 相对资产 ZIP）与 Notion 导入包 ZIP |
| 内置 MCP 与一键接入 | `video-scribe mcp install --client cursor --data-root E:\VideoScribeData` | 一键安全接入 Claude Desktop / Cursor / Windsurf / OpenCode（零密钥嵌入），支持 8 工具、Resources 与进度推送 |
| 本地 GPU VLM / 离线 Sidecar | `check-vlm -c config/local_ollama.yaml` / `-c config/local_sidecar.yaml` | 支持 `ollama` / `lmstudio` / `vllm` / `llama_cpp` / `sidecar`（MinerU & PaddleOCR-VL），单页批处理 + JSON 容错重试，本机回环免填 Key |
| 离线两段式（视频） | `scan demo.mp4 --job-id id` → `import-batches <dir> id` | 将关键帧扫描与外部 VLM / Agent 识别解耦 |
| 屏摄优化与纠偏 | `--enhance auto\|on\|off`、`--dewarp auto\|on\|off`、`--dedup-burst` | 仅对派生图表与通过安全门禁的翻拍页生效 |
| 图表导出控制 | `--diagram-mode hybrid\|crop\|mermaid`、`--no-render-mermaid`、`--mermaid-svg` | Word / PDF 内嵌原生 Mermaid PNG，Markdown 附带净化 SVG |
| 字幕 / ASR 旁注 | `batch-extract --subtitles auto` / `--asr-model whisper-1` | 匹配同名字幕或转写音频，缓存并按时间戳对齐 |
| 合成基准回归 | `uv run video-scribe benchmark --json` | 8 场景（翻页、滚动、摩尔纹翻拍、复杂长表及 `privacy_pii_video` / `privacy_protected_photo`），零 API 消耗 |
| 隐私防护与企业治理 | `video-scribe privacy {scan,prepare,status,approve,revoke,restore,key-status,rotate-key,cleanup,audit-export,policy}` | Fail-closed 本地脱敏、`--processing-profile sanitized_media\|structured_only\|task_minimal\|local_only`、`--watermark-attenuation off\|auto\|on`、组织锁定策略、密钥轮换、Z0/Z1 留存清理与无密审计导出 |

## 开发与测试

```bash
# 代码风格与静态类型检查
uv run ruff check src tests packaging
uv run mypy

# 单元测试、对抗测试与集成测试
uv run pytest tests/unit tests/adversarial tests/integration
```

## 文档导航

- **系统全景导航（新会话首读）**：[docs/architecture/00-current-system-map.md](docs/architecture/00-current-system-map.md)
- **路线图**：[docs/roadmap.md](docs/roadmap.md)
- **核心架构与契约**：
  - 流水线与算法规范：[docs/architecture/01-pipeline-and-algorithms.md](docs/architecture/01-pipeline-and-algorithms.md)
  - IR Schema 与接口契约：[docs/architecture/02-ir-schema-contract.md](docs/architecture/02-ir-schema-contract.md)
  - 离线审阅与修订闭环：[docs/architecture/03-revision-loop-contract.md](docs/architecture/03-revision-loop-contract.md)
  - Mermaid 离线渲染与 Word 样式：[docs/architecture/04-mermaid-export-contract.md](docs/architecture/04-mermaid-export-contract.md)
  - 屏摄增强规范：[docs/architecture/05-photo-enhancement-contract.md](docs/architecture/05-photo-enhancement-contract.md)
  - 本地 VLM 接入规范：[docs/architecture/06-local-vlm-contract.md](docs/architecture/06-local-vlm-contract.md)
  - 图像序列直出规范：[docs/architecture/07-image-sequence-contract.md](docs/architecture/07-image-sequence-contract.md)
  - 抽检报告实时写回：[docs/architecture/08-live-review-sync-contract.md](docs/architecture/08-live-review-sync-contract.md)
  - 连拍去重与防误裁纠偏：[docs/architecture/09-photo-quality-contract.md](docs/architecture/09-photo-quality-contract.md)
  - 复杂长表与公式校验：[docs/architecture/10-complex-document-contract.md](docs/architecture/10-complex-document-contract.md)
  - 多源批处理与字幕对齐：[docs/architecture/11-batch-collection-contract.md](docs/architecture/11-batch-collection-contract.md)
  - 轻量 Web Studio、HEIC/4K 批量抓帧与离线 Sidecar：[docs/architecture/12-phase11-evolution-contract.md](docs/architecture/12-phase11-evolution-contract.md)
  - MCP Server、Docker 全栈镜像与 Web Studio v2 回修闭环：[docs/architecture/13-phase12-mcp-docker-studio-contract.md](docs/architecture/13-phase12-mcp-docker-studio-contract.md)
  - Web Studio v3 零教程交互、PDF/Obsidian/Notion 导出、C 盘保护与 MCP 一键接入：[docs/architecture/14-phase13-studio-v3-export-mcp-contract.md](docs/architecture/14-phase13-studio-v3-export-mcp-contract.md)
  - Privacy Shield 全阶段契约（P0–P4 / P3.1）：[docs/architecture/19-privacy-shield-p0-contract.md](docs/architecture/19-privacy-shield-p0-contract.md)、[26-privacy-shield-p3_1-contract.md](docs/architecture/26-privacy-shield-p3_1-contract.md)、[27-privacy-shield-p4-contract.md](docs/architecture/27-privacy-shield-p4-contract.md)
- **协作与工程规范**：
  - 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)
  - 安全策略：[SECURITY.md](SECURITY.md)
  - 变更日志：[CHANGELOG.md](CHANGELOG.md)
  - Agent 行为宪法：[AGENTS.md](AGENTS.md)
  - 3+1 多 Agent 协同手册：[docs/governance/01-multi-agent-collaboration.md](docs/governance/01-multi-agent-collaboration.md)
  - 工程标准与验收门禁：[docs/governance/02-engineering-standards.md](docs/governance/02-engineering-standards.md)

## 许可证与作者

基于 [Apache-2.0 许可证](LICENSE) 发布 —— 由 **Aaron**（[github.com/aaronley](https://github.com/aaronley)）创建并维护。
