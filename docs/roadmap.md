# Video-Scribe 功能演进路线图与待办（Roadmap & Backlog）

> 维护人：Neon（主控架构师）
> 最近更新：Phase 6 完成，确认 Phase 7（本地 GPU 识别后端）→ Phase 8（多视频合集批量提取）演进排期

---

## 已完成里程碑

- **Phase 1**：核心流水线 MVP — FFmpeg O(1) 内存流式扫描、自动 ROI/光标去噪、FFT 相位相关滚动追踪、翻页稳定帧检测、异步微批次 VLM 识别、SQLite 原子断点续传、三级去重拼接、Markdown + Pandoc/python-docx 导出。
- **Phase 2**：离线两段式工作流（`scan` / `import-batches`）、合成录屏基准测试（`benchmark`）、防抖/去重/路径安全加固。
- **Phase 3 – 3.3**：100% 离线可交互 HTML 抽检报告（`report`）— 左右联动与接缝定位、原生中文 UI 与即时 `中/EN` 切换、离线 Mermaid 11 渲染与原图/Mermaid 四档并排对照、块级修订批注与 `video-scribe-review/1.1` 导出。
- **Phase 4 – 4.1（提案 A）**：审阅回修闭环 — `video-scribe revise`（`--plan-only` / `--apply-patch` / `--vlm` 断点缓存 + 一键级联重导出）、离线报告审阅 JSON 导入、“刚修订”高亮筛选、**块内修订前后 Diff 对比视图**与**左侧修订历史时间轴面板**。
- **Phase 5 – 5.1（待办 B）**：Word (`.docx`) 与 Markdown 原生嵌入离线 Mermaid 高清重绘图（240 DPI 白底 `.png` + 净化 `.svg`，Pandoc / `python-docx` 双路径）+ 类 Markdown 代码块卡片、行内代码胶囊与引用框样式增强。
- **Phase 6（待办 C）**：屏摄/翻拍画质增强管线（[enhance.py](../src/video_scribe/ingest/enhance.py)）— 纯本地 OpenCV/NumPy/Pillow（O(1) 内存，`--enhance auto|on|off` 默认 `auto`），自动区分干净数字录屏（亮/暗黑模式 100% 无损直通）与手机屏摄（CIE Lab 色度摩尔纹抑制 + 2D FFT 偏轴周期峰衰减 + 保护深色胶囊的白底去阴影 + ±4° 轻度纠偏 + 温和微锐化），支持 `export --enhance` 基于原始关键帧无损即时重裁。

---

## 下一阶段排期（Planned Roadmap）

### Phase 7.1（下一优先）：本地 OpenAI-Compatible 视觉后端增强（RTX 5070 Ti 零 API 费用）
- **定位**：直接对接本机 Ollama / LM Studio / vLLM / llama.cpp 的 `localhost` OpenAI 兼容视觉接口（如 Qwen2.5-VL-7B / Qwen3-VL-8B / olmOCR-7B），**不向主 `.venv` 引入任何 CUDA/PyTorch 重依赖**。
- **核心改动**：
  - 允许 `localhost`/`127.0.0.1` 免填云端 `api_key`（内置本地 provider/preset 配置与零费用统计）。
  - 支持本地模型友好的小批/单帧识别（`batch_size: 1–2`）+ 宽松 JSON 容错修复（兼容无 strict `json_schema` 的本地推理端）。
  - 串联 Phase 6 `enhance_document_image`（仅对送入 VLM 的内存副本做白底去摩尔纹增强，保持 `keyframes/` 原始无损），提升本地模型小字/公式识别率。
  - 与 Phase 4 `revise --vlm` 形成 **“本地 95% 零费用初提 + 云端 5% 疑难图/Mermaid 精准返工”** 混合闭环。

### Phase 7.2（专业文档引擎 + 消化待办 D）：PaddleOCR-VL / MinerU 独立后端插件 & 复杂排版校验
- **定位**：通过独立 HTTP Sidecar 或独立进程插件接入 **PaddleOCR-VL / MinerU**（独立虚拟环境隔离 CUDA 依赖），输出标准 `BatchRecognitionResult` IR 无缝接入现有拼接、导出与审阅闭环。
- **联动待办 D（复杂文档算法深化）**：
  - 借助专业文档模型天然改善双栏论文阅读序、学术公式与密集表格提取，同时在 `stitching/` 层补齐跨多屏长表格列数对齐与重复表头剔除、LaTeX 括号/环境静态语法校验（异常自动打风险标签并在报告高亮）。
  - 扩充 `video-scribe benchmark` 合成对抗场景（双栏 + 跨多屏长表 + 模拟摩尔纹）。

### Phase 8（待办 E）：多视频合集批量提取（整章/整书一键成稿）
- **前提**：建在 Phase 7 本地零费用识别之上，使多段章节录屏（5–20 个视频）批量连跑零 API 压力。
- **规划方向**：新增 `video-scribe batch-extract <dir>`，支持队列断点提取、按章/节顺序合并输出统一带目录的 Markdown / `.docx` 与跨视频全局时间戳溯源报告；可选支持音轨 ASR 字幕按时间戳对齐为讲师补充脚注。

---

## 架构技术选型备忘（已评估归档）

- **随机抽帧提速**：不引入已停更且 Windows/VFR 兼容风险高的 `decord`；未来处理数小时 4K 超长录屏若出现抓帧瓶颈，优先采用 **FFmpeg 单次 `select` 过滤批量导帧**或 **PyAV (`av`)**。
- **Word / Mermaid 导出**：继续保持 **Pandoc + 内置 MIT `mermaid@11.17.2` + 本机 headless Edge/Chrome** 路线，零 Node.js 与零外网依赖。
