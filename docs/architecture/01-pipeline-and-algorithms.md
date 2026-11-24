# 01 · 核心流水线与关键算法规范

> 文档状态：Active Baseline (v1.0)
> 维护责任人：Neon（架构） / Hydrogen（算法核心）

---

## 1. 两阶段流式长视频抽帧（O(1) 内存架构）

面向几分钟至数小时（1080p/4K）录屏，严禁全量解码入内存：

1. **Pass 1：低分辨率流式扫描**
   - FFmpeg 按 `scan_fps`（默认 `2.0 fps`）解码并缩放到灰度宽 `scan_width`（默认 `480px`），通过 `stdout` 原始字节流送入 Python。
   - 内存中仅保留滚动缓冲窗口（默认前后 `0.5s` 至 `1.5s` 内的低分辨率灰度帧），常驻内存 < 80 MB，与视频总时长无关。
   - 超长视频按 `segment_duration_sec`（默认 15 分钟）逻辑分段，段间保留 `segment_overlap_sec`（5 秒），每完成一段即向 SQLite 写入进度与待抓取关键帧时间戳，支持断点续扫。
2. **Pass 2：按需精准全分辨率抓帧**
   - 仅针对 Pass 1 选出的关键帧时间戳，调用 FFmpeg 快速输入定位（`ffmpeg -ss <ts> -i <video> -frames:v 1`）按原分辨率落盘至 `work/<job_id>/keyframes/kf_00001.png`。

---

## 2. 自动视口定位（ROI）与录屏噪声抑制

1. **Auto-ROI**：从视频均匀抽样 `roi_sample_frames`（默认 60 帧），计算像素时间方差图与水平/垂直活动投影，定位核心文档变化区域 `(x, y, w, h)`；当视频接近全静态或边界不明显时，安全回退至整帧 ROI。
2. **粘性头尾与滚动条剔除**：在 ROI 内部识别上下长期零方差的固定导航栏/状态栏（`sticky_top_px` / `sticky_bottom_px`）及右侧极窄高方差滚动条轨道（`scrollbar_right_px`），差异与相位相关计算均在有效内容子区域执行。
3. **鼠标光标与小噪点过滤**：相邻帧绝对差分二值化后执行形态学开运算，并按连通域面积过滤（过滤面积 `< cursor_blob_max_area_ratio * ROI_area` 的孤立小变化块），防止鼠标移动与时钟秒跳误触关键帧。

---

## 3. 统一运动分类器（翻页 / 滚动 / 混合）

对有效内容区域内的锚点帧 $F_{\text{anchor}}$ 与当前帧 $F_t$：

1. **静止过滤**：`dhash_distance <= 2` 且去噪变化面积占比 `< 0.004` → 跳过。
2. **FFT 相位相关位移估计**：对 Sobel-Y（水平边缘特征图）应用汉宁窗并运行 `cv2.phaseCorrelate`，输出 $(\Delta x, \Delta y, r)$。
   - **注意坐标方向**：页面向上滚动（阅读下方新内容）时，图像内容向上平移，需统一符号约定：`dy > 0` 表示阅读位置向下推进（露出新底部内容），`dy < 0` 表示向上回滚。
3. **平滑滚动（`SCROLL`）**：
   - 判定条件：`r >= scroll_phase_confidence_min`（`0.35`）、`abs(dx) <= scroll_max_dx_px`（`6.0`）、`abs(dy) >= scroll_min_dy_px`（`3.0`）。
   - 维护虚拟阅读坐标 `virtual_y` 与历史最大覆盖深度 `max_covered_y`。
   - 向下推进且超过 `max_covered_y` 后累加有效推进量 `acc_dy`；当 `acc_dy >= scroll_stride_ratio * content_height`（默认 `0.70`，即 ~30% 安全重叠带）时，在触发点附近的缓冲窗口内选取 **Laplacian 方差最大**（最清晰）且速度平稳的帧作为关键帧。
   - 向上回滚（`dy < 0`）仅回退 `virtual_y`，不重复抓帧；仅当重新滚动超过 `max_covered_y` 或发生低置信场景跳变时恢复采样。
4. **翻页 / 场景切换（`PAGE_FLIP`）**：
   - 判定条件：非平滑滚动且 `1 - SSIM(F_anchor, F_t) >= page_flip_ssim_diff_min`（`0.08`）。
   - 进入稳定等待窗 `page_flip_settle_sec`（`0.5s`），待过渡动画完全静止后捕获最清晰帧，并重置滚动状态。
5. **末帧兜底**：扫描结束时，若末段有效内容相对最后一帧锚点有显著未捕获推进（如最后半屏滚动或最后一页），补抓最终清晰帧（`trigger_kind = FINAL`）。

---

## 4. 滑动窗口 VLM 批处理与三级去重拼接

1. **滑动窗口微批次**：按 `batch_size_scroll = 4` / `batch_size_page = 6` 将关键帧切分为批次，把上一批次末尾锚点上下文（当前标题路径、末尾 1–2 块纯文本预览、未闭合表格列名/代码语言）以只读参考形式注入本批 Prompt。
2. **三级重叠去重与缝合**：
   - **Level 1 断裂块修复（Healer）**：当 `left[-1].truncated_bottom` 与 `right[0].truncated_top`（或 `continued_from_prev`）同时成立且块类型兼容时，执行字符重叠段落拼接、跨屏长表格行合并（自动去重重复表头行）、跨屏代码块重叠行去重拼接。
   - **Level 2 确定性后缀-前缀对齐（Aligner）**：在左尾部 $M$ 块与右头部 $M$ 块间构造 `rapidfuzz` 相似度矩阵，搜索最优后缀-前缀对齐长度 $k$；当平均分 `>= 0.85` 时确定性去除重复前缀并择优保留边界完整块。
   - **Level 3 模糊边界轻量 LLM 仲裁（Arbiter）**：当灰区得分在 `[0.55, 0.85)` 时，可选调用轻量 LLM 对前后各 3 块执行精准缝合；若关闭或调用失败则安全回退至确定性保底策略（宁可保守保留也不丢失独有内容）。
3. **全局结构归一化与图表处理（Normalizer）**：
   - 归一化异常跳级标题；
   - 按 `bbox_norm` 从源关键帧高清裁剪图表 PNG；按 `hybrid | crop | mermaid` 模式校验 Mermaid 语法并在无效时自动降级为原图裁剪引用。
