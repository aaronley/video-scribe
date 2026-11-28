# Video-Scribe 功能演进路线图与待办（Roadmap & Backlog）

> 维护人：Neon（主控架构师）
> 最近更新：Phase 7.1 & 7.1.1 实测完成；确立「云端顶级模型优先保证成稿质量、本地 8B 作为零费用/离线备选」定位，并将 **Phase 8（原生照片集文档复刻）** 插队为下一阶段首要里程碑。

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

---

## 下一阶段排期（Planned Roadmap）

### Phase 8（下一阶段 · 优先插队）：原生照片集 / 文档图片序列复刻管线
> 面向高频真实场景：**将多张功能文档照片（手机拍屏幕 / 手机拍纸质页 / 多张长截图）直接高保真复刻还原为 Markdown 与 Word `.docx`**，默认直连云端顶级模型以保证最佳排版质量。

- **Phase 8.1（核心 MVP · 立即开工）** — 契约见 [07-image-sequence-contract.md](architecture/07-image-sequence-contract.md)：
  - 新增 `video-scribe extract-images <目录或图片...>` 与 `video-scribe scan-images <目录或图片...>` 原生 CLI 及 `VideoScribePipeline.extract_images` / `scan_images`；
  - 支持 `.jpg/.jpeg/.png/.webp/.bmp/.tif/.tiff`（及安装 `pillow-heif` 时的 `.heic/.heif`），逐张 O(1) 内存加载、**EXIF 自动旋转矫正**、RGBA 透明通道白底合成、**零二次视频压缩**落盘至 `work/<job_id>/keyframes/`，并写出原始照片映射溯源 `image_sources.json`；
  - 支持 `--sort auto|natural|input|mtime|exif`（目录默认自然页序、显式文件列表默认保持输入顺序）、`--recursive`、`--mode page|scroll`（默认 `page`，重叠长截屏可选 `scroll`）、`--enhance auto|on|off`；
  - **零冻结 Schema 改动**，完整无缝复用 SQLite 断点续传（含 `video-scribe resume`）、三级跨页缝合、Markdown/Pandoc `.docx`/离线 Mermaid/代码卡片导出、中文质检报告（`report`）与 `revise` 回修闭环。
- **Phase 8.2（照片专项增强 · 视 8.1 真实照片集实测反馈推进）**：
  - 纸质/屏摄四角自动透视拉直（4-point Document Dewarp / Perspective Rectification）；
  - 连拍重复照 / 严重模糊照自动择优剔除（dHash 聚类 + Laplacian 清晰度优选）；
  - 功能文档照片专用 Prompt 增强（更精准还原 UI 标注、需求编号表格、架构流程图与批注框）。

### Phase 9（原待办 D）：复杂文档跨页算法与排版深化
- 跨多页/多屏长表格的列数对齐与重复表头自动剔除；
- 双栏论文/复杂多栏版面的阅读序校验；
- LaTeX 括号与环境静态语法校验（异常自动打风险标签并在质检报告高亮）；
- 扩充 `video-scribe benchmark` 合成对抗场景（照片序列 + 双栏 + 跨页长表 + 模拟摩尔纹）。

### Phase 10（原待办 E）：多视频 / 多照片集合集批量处理
- 新增 `video-scribe batch-extract <dir>`，支持混合批量目录（多段录屏 + 多个照片子目录）队列断点提取；
- 按章/节顺序合并输出统一带目录的 Markdown / `.docx` 与跨来源全局溯源报告；
- 可选支持视频音轨 ASR 字幕按时间戳对齐为讲师补充脚注。

---

## 按需备选 Backlog（低优先级）

- **本地文档解析引擎 Sidecar（原 Phase 7.2：PaddleOCR-VL / MinerU）**：因当前以云端顶级模型作为主力基线，暂降级为按需备选；仅在未来出现强离线/涉密环境且需要进一步拉高本地识别排版上限时再行启动（通过独立进程/HTTP Sidecar 隔离 CUDA 依赖，输出标准 `BatchRecognitionResult` IR）。

---

## 架构技术选型备忘（已评估归档）

- **随机抽帧提速**：不引入已停更且 Windows/VFR 兼容风险高的 `decord`；未来处理数小时 4K 超长录屏若出现抓帧瓶颈，优先采用 **FFmpeg 单次 `select` 过滤批量导帧**或 **PyAV (`av`)**。
- **Word / Mermaid 导出**：继续保持 **Pandoc + 内置 MIT `mermaid@11.17.2` + 本机 headless Edge/Chrome** 路线，零 Node.js 与零外网依赖。
- **照片解码兼容**：核心链路仅依赖现有 Pillow + OpenCV + NumPy（零新增强制依赖）；苹果 `.heic/.heif` 走可选 `pillow-heif` 懒加载注册，未安装时给出明确可操作报错指引。
