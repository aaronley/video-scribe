# Video-Scribe 功能演进路线图与待办（Roadmap & Backlog）

> 维护人：Neon（主控架构师）
> 最近更新：`v0.4.3+`（Phase 14/14.5 架构收敛完成；**Phase 15 — Privacy Shield 全系列 Milestone P0 / P1 / P2 / P3 / P3.1 / P4 已全部正式完成**）。

---

## 模型与质量定位原则

- **主力基线（默认）**：云端顶级视觉大模型（Gemini / GPT / Claude 等 OpenAI-Compatible 端点），确保最高保真的标题层级、Callout 提示框、行内加粗/代码与复杂 Mermaid 图表还原（[default.yaml](../config/default.yaml) 保持云端默认）。
- **本地备选（按需）**：本地 16 GB 显卡 + Ollama（[local_ollama.yaml](../config/local_ollama.yaml)，推荐非思考版 `qwen3-vl:8b-instruct` + `OLLAMA_CONTEXT_LENGTH=16384`），用于离线、强隐私、或大批量初稿零 API 成本场景。

---

## 已完成里程碑

- **Phase 1**：核心流水线 MVP — FFmpeg O(1) 内存流式扫描、自动 ROI/光标去噪、FFT 相位相关滚动追踪、翻页稳定帧检测、异步微批次 VLM 识别、SQLite 原子断点续传、三级去重拼接、Markdown + Pandoc/python-docx 导出。
- **Phase 2**：离线两段式工作流（`scan` / `import-batches`）、合成录屏基准测试（`benchmark`）、防抖/去重/路径安全加固。
- **Phase 3 – 3.3**：100% 离线可交互 HTML 抽检报告（`report`）— 左右联动与接缝定位、原生中文 UI 与即时 `中/EN` 切换、离线 Mermaid 11 渲染与原图/Mermaid 四档并排对照、块级修订批注与 `video-scribe-review/1.1` 导出。
- **Phase 4 – 4.1（提案 A）**：审阅回修闭环 — `video-scribe revise`（`--plan-only` / `--apply-patch` / `--vlm` 断点缓存 + 一键级联重导出）、离线报告审阅 JSON 导入、“刚修订”高亮筛选、**块内修订前后 Diff 对比视图**与**左侧修订历史时间轴面板**。
- **Phase 5 – 5.1（待办 B）**：Word (`.docx`) 与 Markdown 原生嵌入离线 Mermaid 高清重绘图（240 DPI 白底 `.png` + 净化 `.svg`，Pandoc / `python-docx` 双路径）+ 类 Markdown 代码块卡片、行内代码胶囊与引用框样式增强。
- **Phase 6（待办 C）**：屏摄/翻拍画质增强管线（[enhance.py](../src/video_scribe/ingest/enhance.py)）— 纯本地 OpenCV/NumPy/Pillow（O(1) 内存，`--enhance auto|on|off` 默认 `auto`），自动区分干净数字录屏与手机屏摄（CIE Lab 色度摩尔纹抑制 + 2D FFT 偏轴周期峰衰减 + 白底去阴影 + ±4° 轻度纠偏 + 温和微锐化），支持 `export --enhance` 基于原始关键帧无损即时重裁。
- **Phase 7.1 & 7.1.1**：本地 OpenAI-Compatible 视觉后端备选与实战精修（[06-local-vlm-contract.md](architecture/06-local-vlm-contract.md)）— `ollama`/`lmstudio`/`vllm`/`llama_cpp` 预设与 `config/local_ollama.yaml`、严格回环免 Key 与云端 Key 隔离、上游错误密钥脱敏、`<think>` 剥离与 JSON 修复、Phase 6 内存增强直喂 VLM、`video-scribe check-vlm`（含 Ollama 思考版标签预警）、导出层标题编号去重、以及拼接前确定性运行页眉过滤。

- **Phase 8.1（已完成）**：原生照片集 / 文档图片序列复刻管线（[07-image-sequence-contract.md](architecture/07-image-sequence-contract.md)）— `video-scribe extract-images` / `scan-images`、O(1) 内存加载、EXIF 自动旋转矫正、RGBA 白底合成、零二次压缩落盘、`image_sources.json` 溯源与全套下游管线复用。
- **Phase 8.2（已完成）**：交互式质检报告实时同步与零导出修订闭环（[08-live-review-sync-contract.md](architecture/08-live-review-sync-contract.md)）— `video-scribe report <job_id> --serve [--port 0] [--no-open]` 零新增依赖 `127.0.0.1` 回环服务（内存注入 Token、100% 保留离线 `file://` 兼容、`Host` 防 DNS Rebinding 与严格静态目录白名单）、审阅标记/批注自动防抖原子落盘 `<work_dir>/review.json` 与跨轮自动水合、`video-scribe revise <job_id> --plan-only` / `--vlm` 省略 `--review` 自动读取 `<work_dir>/review.json`、修订重建报告后浏览器顶部弹出非侵入式更新横幅一键刷新、右侧可折叠瞬时大纲目录（含完整小节编号）、以及浏览器一键「结束审阅」优雅停服。
- **Phase 8.3（已完成）**：照片专项画质增强与连拍择优去重（[09-photo-quality-contract.md](architecture/09-photo-quality-contract.md)）— `src/video_scribe/ingest/dewarp.py` 安全 6 门禁四角透视拉直（`--dewarp auto|on|off`，防误裁正文表格/灰底卡片/深色代码块、质心顺时针无碰撞角点排序、入库前统一矫正坐标系）、O(1) 内存连拍择优去重（`--dedup-burst`，零均值 Hann 相位相关对齐 SSIM + 糊片均衡回退 + 完整 `dropped_duplicates` 溯源）、以及功能文档照片专用 VLM Prompt 精修（状态机优先 `stateDiagram-v2`、续表防重表头、表题独立段落）。
- **Phase 9（已完成）**：复杂文档跨页算法、静态校验与扩展基准（[10-complex-document-contract.md](architecture/10-complex-document-contract.md)）— 跨页长表列规范化与重复表头保守模糊去重（支持批内与跨批无缝合并且保留同表 `EXACT_DEDUP`、`输入/输出` 与 `Step 1/Step 2` 语义防误并）、确定性单遍静态 LaTeX 语法校验器（`stitching/validators.py`，精确控制符号分词与非消费参数前瞻，异常自动写告警并在抽检报告高亮 `latex_syntax` + `.math-err`）、双栏/章节编号倒序与断句插队阅读序检测（支持 H1 附录重置与 `reading_order` 风险标签）、以及新增 `photo_sequence_moire` 与 `complex_doc_multipage` 合成对抗基准场景。
- **Phase 10（已完成）**：多视频 / 多照片集合集批量处理与字幕/ASR 脚注对齐（[11-batch-collection-contract.md](architecture/11-batch-collection-contract.md)）— 新增 `video-scribe batch-extract <dir>` 混合目录自然排序发现（防递归自摄入、位置无关 `child_job_id` 抗插章重排）、`batch_manifest.json` 队列原子断点续传（零重复 VLM/FFmpeg/ASR 调用、`--continue-on-error` 单项容错）、无冲突跨来源合并（`s001_` 命名空间、图资产防覆写重映射、跨章脚注偏移、Markdown/Word 统一无重复目录、`collection_provenance.json` 全局溯源与统一离线抽检报告）、以及 `.srt`/`.vtt`/Whisper JSON 字幕解析与可选 OpenAI-Compatible 音轨 ASR 缓存对齐为讲师补充脚注。
- **Phase 11（已完成）**：零命令行轻量 Web Studio、HEIC 与 4K 批量抓帧、纯离线 Sidecar 适配器（[12-phase11-evolution-contract.md](architecture/12-phase11-evolution-contract.md)）— 新增零外部依赖回环 Web UI（`video-scribe ui`，支持拖拽流式上传/本地路径选择、实时进度日志、Markdown 预览、请求头令牌下载与直达离线抽检报告）、完善 `video-scribe[heic]` 可选懒加载与 O(1) 内存分块 FFmpeg `select` 批量抓帧加速（全异常安全逐帧回退）、以及独立进程离线 OCR/版面 Sidecar 适配器（`--provider sidecar`、`config/local_sidecar.yaml`，原生 IR / MinerU / PaddleOCR-VL 三格式归一化与 `check-vlm` 探针）。
- **Phase 12（已完成）**：MCP Server、Docker 全栈镜像、Web Studio v2 闭环与 CI 现代升级（[13-phase12-mcp-docker-studio-contract.md](architecture/13-phase12-mcp-docker-studio-contract.md)）— 新增零外部依赖内置 MCP Server（`video-scribe mcp`，JSON-RPC 2.0 双帧 stdio + 8 个核心工具 + `--allowed-root` 沙箱与 `stdout` 零污染）、开箱即用 `Dockerfile` / `docker-compose.yml`（预装 FFmpeg/Pandoc/Chromium/Noto CJK 字体与容器沙箱自动适配）、Web Studio v2（补齐 `batch_collection` 批量合集提交、`inspection_report.html` 内存注入实时写回 `review.json` 与一键 `plan_only`/`apply_patch`/`vlm` 回修闭环）、以及 GitHub Actions CI/Release 升级至原生 Node 24 精确版本标签。
- **Phase 13（已完成 · `v0.4.0`）**：零教程 Web Studio v3、C 盘保护与生态导出（[14-phase13-studio-v3-export-mcp-contract.md](architecture/14-phase13-studio-v3-export-mcp-contract.md)）— 5 阶段小白工作流（扫描先选帧 + ROI 拖框裁切 + 15 秒视觉诊断）、离线 Chromium PDF / Obsidian ZIP / Notion ZIP 导出、`video-scribe mcp install` 四大 AI 客户端一键接入与 MCP Resources/Progress。
- **Phase 14 & 14.5（已完成 · `v0.4.1`）**：长期可维护性收敛与 10x 规模稳定性加固（[15](architecture/15-phase14-m1-contracts-and-cancellation.md) / [16](architecture/16-phase14-m2-modularization-and-typing.md) / [17](architecture/17-phase14-m3-sqlite-migration-and-dual-lane.md) / [18](architecture/18-phase14-5-ci-hardening-and-cleanup.md)）— 22 预设单一真源与 `studio.env` 跨入口统一发现、声明式导出注册表、全链路协作取消与进程树即时回收、`web/server.py`·`pipeline.py`·`batch.py`·`cli.py` 模块化拆分与核心包四矩阵 `mypy` CI、SQLite `PRAGMA user_version` v2 原子迁移与路径级并发 WAL 加固、8 维确定性 VLM/合集缓存指纹、Web Studio 轻/重双车道队列与容器目录感知、以及离线报告 200 帧自动降级保护与大文档渐进渲染。
- **Phase 15 — Privacy Shield · Milestone P0 & P1（已关闭签收 `CLOSED / ACCEPTED`）**：[19-privacy-shield-p0-contract.md](architecture/19-privacy-shield-p0-contract.md) / [20-privacy-shield-p1-closure-report.md](architecture/20-privacy-shield-p1-closure-report.md) — 统一安全网关（`privacy/gateway.py` 唯一 `httpx` 客户端工厂 + 10 重原子 SQLite CAS + 流消费防 TOCTOU + DNS 防重绑定 + 凭证-端点绑定 + `UNKNOWN_REQUEST_OUTCOME` 禁盲重试）、`OrgLockedPolicy` 单调收紧与集合交集、全仓 `EG-01..EG-18` 外发与泄露边界接管（含 Pandoc `--sandbox` + 远程资源剥离、Chromium CSP + `--host-resolver-rules`、FFmpeg 禁 URI/UNC、MCP 全 8 工具/4 Resources/进度/stderr 过滤、CLI `privacy` 子命令与退出码 10/11/12/13、Web Studio `routes_privacy.py` + `privacy_views.py`）、EXIF/元数据白名单剥离与中英文简繁 PII/凭证/保护标记检测、Z1 预处理冻结与 `ManualRedactionBox` 复用不覆写、持久化隐私任务防静默降级、SQLite v3 7 表迁移与全链路 `v2` 缓存失效、以及 `config/default.yaml` 保持 `privacy.enabled: false` 零破坏兼容；全量 1,105 测试、强 AST 守卫、四矩阵 `mypy`（53 文件）与 6 基准全绿，并经独立冷上下文 Hydrogen 最终签收 `APPROVE`（0 P0 / 0 P1）。

- **Phase 15 — Privacy Shield · Milestone P2（已关闭签收 `CLOSED / ACCEPTED`）**：[21-privacy-shield-p2-contract.md](architecture/21-privacy-shield-p2-contract.md) / [22-privacy-shield-p2-closure-report.md](architecture/22-privacy-shield-p2-closure-report.md) — 多引擎语义检测增强（`privacy/semantic_engines.py`：7 语种保护标记与标签实体、全引擎与 `PrivacyValidator` 共享 `Cf`+`NFKC` 抗混淆、组织定制 AST ReDoS 校验规则与单调收紧、OCR 跨框行融合与低置信度保守降级）、高级图像视觉匿名化（`privacy/visual_detector.py`：`VIS_REPEAT`/`VIS_LOGO`/`VIS_DYNAMIC`/前景重叠损伤/Z1 图表裁剪再分类与不安全图 `unlink` 隔离、`verify_transform_chain_consistency` 3×3 & 2×3 变换链校验）、SQLite v4 迁移（持久化 `unreadable_regions_json` 与 `manual_boxes_sha256` 原子防 Stale-Z1 TOCTOU）、PR-009 `redaction_uncertain` 全链路闭环（中性 Prompt → IR 解析 → 对齐/缝合保留 → Markdown `[!WARNING]` 标注与离线报告徽章）、Web Studio 交互式 Privacy Center（Opus 单轮蓝图落地：Topbar 状态胶囊、Compose 隐私与组织锁横幅、3 栏并排/滑块 Z0/Z1 `X-VS-Token` Blob 预览画框审阅台与 `/boxes` 持久化防 TOCTOU）、以及零 `httpx` 导入的 `privacy_pii_video` & `privacy_protected_photo` 合成对抗基准；全量 1,184 passed（+79 P2 测试 0 跳过）、4 矩阵 `mypy`（58 文件）0 错、8/8 基准全绿，独立冷上下文 Hydrogen 终审 0 P0 / 0 P1。

- **Phase 15 — Privacy Shield · Milestone P3（已关闭签收 `CLOSED / ACCEPTED`）**：[23-privacy-shield-p3-contract.md](architecture/23-privacy-shield-p3-contract.md) / [24-privacy-shield-p3-closure-report.md](architecture/24-privacy-shield-p3-closure-report.md) — AES-256-GCM 加密可逆假名化（`privacy/pseudonymizer.py` + `LocalKeyProvider` HKDF-SHA256 + SQLite v5 `mapping_version` 单调防回滚 + 确定性双射占位符冲突转义 + 云端抗混淆校验与 `restore_locally` 内存恢复，正式闭环 PR-008）、结构化最小投影优先与授权 Z1 局部图补充（`privacy/projection.py` + `cfg.semantic` 完整接线 + 面积与批次硬限）、本地字幕/ASR 优先脱敏与合集跨源最严合并（`privacy/subtitle_privacy.py` + `privacy/batch_privacy.py` 每子项独立授权与复用校验）、MIT/BSD 原生 PDF/DOCX/PPTX/Text 安全输入适配器（`privacy/adapters/`，AST + `pyproject.toml` 强禁 AGPL `PyMuPDF`/`fitz`，抗 Zip Bomb / UTF-16 XXE / 加密 PDF / 宏 / 隐藏文本）、以及双视图导出分离与 MCP 安全资源闭环（`export/privacy_export.py` 全格式横幅与受众守卫、`cli_privacy.py` `restore` 命令、MCP 私有任务强制从 `state.db` 渲染脱敏文档与隐藏 `provenance`）；全量 1,348 passed（+164 P3 测试 0 跳过）、4 矩阵 `mypy`（69+12 文件）0 错、45 项静态守卫与 8/8 基准全绿，独立冷上下文 Hydrogen Code R2 终审 `APPROVE`（0 P0 / 0 P1）。

- **Phase 15 — Privacy Shield · Milestone P3.1（已关闭签收 `CLOSED / ACCEPTED`）**：[25-privacy-shield-p3-field-findings-and-remediation.md](architecture/25-privacy-shield-p3-field-findings-and-remediation.md) / [26-privacy-shield-p3_1-contract.md](architecture/26-privacy-shield-p3_1-contract.md) — 基于 12MP 真实手机屏摄照片集实战闭环 FF-01（多编码 ICC 二进制解析 + 全串锚定标准色彩 `cprt` 白名单，零安全降级消除误报 `BLOCK`）、FF-02（`visual_detector` 稀疏页安全自适应墨迹排除 + 水平文本行同侪剔除 + 1px 贴边护栏，消除中文标题/正文误涂）、FF-03（纯本地 CIE Lab 浅灰斜向平铺水印无损洗白 `privacy/watermark_cleaner.py` + `PrivacyConfig.watermark_attenuation` SSOT 绑定与可选离线 `rapidocr-onnxruntime` 适配器 `privacy/ocr_adapter.py`）。

- **Phase 15 — Privacy Shield · Milestone P4（收官与发版闭环）**：[27-privacy-shield-p4-contract.md](architecture/27-privacy-shield-p4-contract.md) / [28-privacy-shield-p4-closure-report.md](architecture/28-privacy-shield-p4-closure-report.md) — 系统级只读组织锁定策略治理与防篡改/防降级闭环（`privacy/governance.py`，Windows `SHGetFolderPathW` 防 `PROGRAMDATA` 欺骗、父目录/符号链接/重解析点/单 FD `O_NOFOLLOW` 校验、可选 SHA-256 完整性钉扎、运行期网关与 Web Studio/CLI/MCP 四入口统一执行）、SQLite v6 生命周期迁移（`EXPIRE`/`CLEANUP`）与 Z0/Z1 留存清理和安全删除执行器（`privacy/retention.py`）、授权撤销/过期闭环与无密无路径 JSON/Markdown 审计摘要导出、显式本地/企业代理信任边界配置（`PrivacyProxyTrustConfig` + `httpx.Proxy(ssl_context=ctx)` 分池路由）、CLI 与 Web Studio Privacy Center 完整中/EN 双语体验（含 `--watermark-attenuation` 透出）、`packaging/video_scribe_studio.spec` 与 `Dockerfile` 离线打包验收、以及 PR-001..PR-020 / T01..T30 全量追溯终审。

---

## 下一阶段排期（Planned Roadmap）

- **后续候选（Phase 16+）**：EPUB/Anki/LaTeX 导出扩展、复杂科学文档低置信度块定向重识、讲师口播与正文深度结构化融合。

---

## 架构技术选型备忘（已评估归档）

- **随机抽帧提速**：不引入已停更且 Windows/VFR 兼容风险高的 `decord`；未来处理数小时 4K 超长录屏若出现抓帧瓶颈，优先采用 **FFmpeg 单次 `select` 过滤批量导帧**或 **PyAV (`av`)**。
- **Word / Mermaid 导出**：继续保持 **Pandoc + 内置 MIT `mermaid@11.17.2` + 本机 headless Edge/Chrome** 路线，零 Node.js 与零外网依赖。
- **照片解码兼容**：核心链路仅依赖现有 Pillow + OpenCV + NumPy（零新增强制依赖）；苹果 `.heic/.heif` 走可选 `pillow-heif` 懒加载注册，未安装时给出明确可操作报错指引。
