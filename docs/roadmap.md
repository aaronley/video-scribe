# Video-Scribe 功能演进路线图与待办（Roadmap & Backlog）

> 维护人：Neon（主控架构师）
> 最近更新：Phase 3.3 完成，正式启动 Phase 4（提案 A）

---

## 已完成里程碑

- **Phase 1**：核心流水线 MVP — FFmpeg O(1) 内存流式扫描、自动 ROI/光标去噪、FFT 相位相关滚动追踪、翻页稳定帧检测、异步微批次 VLM 识别、SQLite 原子断点续传、三级去重拼接、Markdown + Pandoc/python-docx 导出。
- **Phase 2**：离线两段式工作流（`scan` / `import-batches`）、合成录屏基准测试（`benchmark`）、防抖/去重/路径安全加固。
- **Phase 3 – 3.3**：100% 离线可交互 HTML 抽检报告（`report`）— 左右联动与接缝定位、原生中文 UI 与即时 `中/EN` 切换、离线 Mermaid 11 渲染与原图/Mermaid 四档并排对照、块级修订批注与 `video-scribe-review/1.1` 导出。
- **Phase 4 – 4.1（提案 A）**：审阅回修闭环 — `video-scribe revise`（`--plan-only` / `--apply-patch` / `--vlm` 断点缓存 + 一键级联重导出）、离线报告审阅 JSON 导入、“刚修订”高亮筛选、**块内修订前后 Diff 对比视图**与**左侧修订历史时间轴面板**。
- **Phase 5 – 5.1（待办 B）**：Word (`.docx`) 与 Markdown 原生嵌入离线 Mermaid 高清重绘图（240 DPI 白底 `.png` + 净化 `.svg`，Pandoc / `python-docx` 双路径）+ 类 Markdown 代码块卡片、行内代码胶囊与引用框样式增强。
- **Phase 6（待办 C）**：屏摄/翻拍画质增强管线（[enhance.py](../src/video_scribe/ingest/enhance.py)）— 纯本地 OpenCV/NumPy/Pillow（O(1) 内存，`--enhance auto|on|off` 默认 `auto`），自动区分干净数字录屏（亮/暗黑模式 100% 无损直通）与手机屏摄（CIE Lab 色度摩尔纹抑制 + 2D FFT 偏轴周期峰衰减 + 保护深色胶囊的白底去阴影 + ±4° 轻度纠偏 + 温和微锐化），支持 `export --enhance` 基于原始关键帧无损即时重裁。

---

## 进行中（Active）

> 当前无进行中的新阶段；可从下方待办提案（待办 D / E）按需立项。

---

## 后续待办提案（Backlog — 待决策是否启动）

以下提案已记录归档，后续按实际使用优先级由人工拍板决定是否立项推进：

### 待办 D：复杂文档算法深化（双栏排版 / 跨多屏长表格 / 公式校验）
- **痛点**：双栏论文/教材 PDF、跨 3 屏以上大表格及复杂 `\begin{align}` 公式易出现左右栏串行、重复表头或列数错位。
- **规划方向**：双栏自动阅读序切分、跨屏表格列数对齐与重复表头剔除、LaTeX 括号/环境静态语法校验（异常自动打风险标签在报告高亮），同步扩充 `video-scribe benchmark` 合成对抗场景（双栏 + 跨多屏长表 + 模拟摩尔纹）。

### 待办 E：多视频合集批量提取（整章/整书一键成稿）
- **痛点**：整本书或系列课程常分为多段录屏（5–20 个文件），需要逐段执行并手工合并文档。
- **规划方向**：新增 `video-scribe batch-extract <dir>`，支持队列断点提取、按章/节顺序合并输出统一带目录的 Markdown / `.docx` 与跨视频全局时间戳溯源报告；可选支持音轨 ASR 字幕按时间戳对齐为讲师补充脚注。
