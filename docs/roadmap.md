# Video-Scribe 功能演进路线图与待办（Roadmap & Backlog）

> 维护人：Neon（主控架构师）
> 最近更新：Phase 3.3 完成，正式启动 Phase 4（提案 A）

---

## 已完成里程碑

- **Phase 1**：核心流水线 MVP — FFmpeg O(1) 内存流式扫描、自动 ROI/光标去噪、FFT 相位相关滚动追踪、翻页稳定帧检测、异步微批次 VLM 识别、SQLite 原子断点续传、三级去重拼接、Markdown + Pandoc/python-docx 导出。
- **Phase 2**：离线两段式工作流（`scan` / `import-batches`）、合成录屏基准测试（`benchmark`）、防抖/去重/路径安全加固。
- **Phase 3 – 3.3**：100% 离线可交互 HTML 抽检报告（`report`）— 左右联动与接缝定位、原生中文 UI 与即时 `中/EN` 切换、离线 Mermaid 11 渲染与原图/Mermaid 四档并排对照、块级修订批注与 `video-scribe-review/1.1` 导出。

---

## 进行中（Active）

### Phase 4（提案 A）：审阅回修闭环 — `video-scribe revise` + 报告导入/修订复核
- 架构与接口契约见：[docs/architecture/03-revision-loop-contract.md](architecture/03-revision-loop-contract.md)
- 目标：打通 `审阅 JSON → 修订计划 / 原子打补丁 / 可选局部 VLM 返工 → 一键级联重导出 (md/docx/json/report) → 报告导入历史审阅 &“刚修订”高亮复核` 的端到端闭环。

---

## 后续待办提案（Backlog — 待决策是否启动）

以下提案已记录归档，后续按实际使用优先级由人工拍板决定是否立项推进：

### 待办 B：Word (`.docx`) 原生嵌入离线 Mermaid 高清重绘图
- **痛点**：HTML 报告已实现 100% 离线 Mermaid 矢量渲染，但 Word (`.docx`) 中仍仅嵌入原图裁剪 PNG 与 Mermaid 源码块（Word 本身不渲染 Mermaid 语法）。
- **规划方向**：复用仓库内置 MIT `mermaid.min.js` + 本地系统 headless Edge/Chrome（零外网、零 Node.js 依赖），在 `export` 阶段将图表 Mermaid 渲染为高 DPI PNG/SVG 嵌入 `.docx`（并支持 Markdown 导出纯净 SVG 配图），配合 `diagram_mode: hybrid | mermaid | crop` 输出出版级配图。

### 待办 C：屏摄/翻拍视频画质增强管线（去摩尔纹 / 白底去阴影）
- **痛点**：手机翻拍屏幕录屏常带有像素网格摩尔纹、反光灰雾与轻微斜视角，裁剪出的插图观感偏暗。
- **规划方向**：纯本地 OpenCV / NumPy / Pillow 增强管线（保持 O(1) 内存，支持 `--enhance auto|off`）：频域/双边滤波抑制摩尔纹、自适应光照归一化（灰底还原白底黑字）、轻微透视纠偏（deskew）与文字锐化；同时提升图表观感与 VLM 小字识别率。

### 待办 D：复杂文档算法深化（双栏排版 / 跨多屏长表格 / 公式校验）
- **痛点**：双栏论文/教材 PDF、跨 3 屏以上大表格及复杂 `\begin{align}` 公式易出现左右栏串行、重复表头或列数错位。
- **规划方向**：双栏自动阅读序切分、跨屏表格列数对齐与重复表头剔除、LaTeX 括号/环境静态语法校验（异常自动打风险标签在报告高亮），同步扩充 `video-scribe benchmark` 合成对抗场景（双栏 + 跨多屏长表 + 模拟摩尔纹）。

### 待办 E：多视频合集批量提取（整章/整书一键成稿）
- **痛点**：整本书或系列课程常分为多段录屏（5–20 个文件），需要逐段执行并手工合并文档。
- **规划方向**：新增 `video-scribe batch-extract <dir>`，支持队列断点提取、按章/节顺序合并输出统一带目录的 Markdown / `.docx` 与跨视频全局时间戳溯源报告；可选支持音轨 ASR 字幕按时间戳对齐为讲师补充脚注。
