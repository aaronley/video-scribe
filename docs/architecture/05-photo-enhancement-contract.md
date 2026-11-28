# 05 · Phase 6 屏摄/翻拍画质增强契约（Screen-Photo Enhancement Contract）

> 文档状态：Active Contract (v1.0)
> 发起人：Neon（主控架构师）
> 算法负责（Track A）：Hydrogen（CV/算法专家）
> 工程接线与异构对抗测试（Track B）：DeepSeek（主力研发 & 测试官）

---

## 1. 目标与边界

针对手机/相机翻拍电脑屏幕或纸质书籍类录屏（带 RGB 彩虹摩尔纹、灰雾反光不均阴影、轻微倾斜），提供纯本地、O(1) 单帧内存的文档图像增强管线，使裁剪出的插图接近扫描/出版级白底质感，同时保证**干净数字录屏（亮色或暗色主题）在 `auto` 模式下 100% 无损零改动直通**。

### 严格不变量
- **零改动冻结核心契约**：不修改 `src/video_scribe/schemas/*` 与 `src/video_scribe/state/store.py`。
- **原始关键帧不可变（Lossless Provenance）**：`work/<job_id>/keyframes/kf_*.png` 永久保持原始抓帧，绝不就地覆盖；增强仅作用于派生图资产（`assets/fig_*.png`）或在显式重新导出时从原始关键帧按选定模式重裁生成。
- **纯计算解耦 & O(1) 内存**：`src/video_scribe/ingest/enhance.py` 只接受 `np.ndarray`（BGR/RGB/Gray）或 `PIL.Image.Image`，禁止磁盘/网络 I/O；单帧独立处理，处理完即释放中间浮点缓冲。
- **零暗黑模式反色 / 零纯黑元素漂白**：
  - 暗色主题文档（中位亮度 `< 90` 或第 90 百分位亮度 `< 115`）严禁做白纸除法归一化（避免暗底被拉灰或反白）。
  - 亮底文档中的大块深色标题胶囊/黑底白字区域（如 `fig_001.png` 顶部的黑色胶囊）通过 `bg = max(bg_smooth, floor_ratio * paper_L)` 下限保护，绝不被漂白发灰。
- **干净数字截图 `auto` 零失真直通**：合成录屏基准、清晰数字截图（OBS/ShareX 亮色/暗色）在 `mode="auto"` 下必须被判定为 `is_screen_photo=False`，返回 `applied=False` 且像素完全不变（零模糊、零色偏、零回归）。

---

## 2. 算法模块契约（`src/video_scribe/ingest/enhance.py`）

### 2.1 类型与数据结构
```python
class EnhanceMode(StrEnum):
    AUTO = "auto"
    ON = "on"
    OFF = "off"

@dataclass(frozen=True, slots=True)
class ScreenPhotoAssessment:
    is_screen_photo: bool
    is_dark_theme: bool
    confidence: float                # [0.0, 1.0]
    paper_luminance: float           # L* 90th percentile in [0, 255]
    illumination_unevenness: float   # 背景亮度空间离散度/极差
    background_chroma_noise: float   # 背景区 a*/b* 高频/带状色度抖动指标
    moire_spectral_ratio: float      # 2D FFT 偏轴周期峰能量比
    reasons: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class EnhanceResult:
    image: np.ndarray                # 与输入同通道格式（uint8 BGR 或 Gray）
    applied: bool
    mode: EnhanceMode
    assessment: ScreenPhotoAssessment
    skew_angle_deg: float            # 实际旋转角度（未纠偏为 0.0）
    before_paper_l: float
    after_paper_l: float
    before_chroma_noise: float
    after_chroma_noise: float
```

### 2.2 公开纯函数签名
1. `detect_screen_photo(image: np.ndarray) -> ScreenPhotoAssessment`
   - 接受 `uint8` 灰度 `(H, W)` 或 BGR `(H, W, 3)`（若为 BGRA `(H, W, 4)` 按前三通道评估）；对极小图（`min(H, W) < 32`）或纯色图安全返回 `is_screen_photo=False, confidence=0.0`。
   - 综合四类物理特征区分翻拍屏摄与干净数字截图：
     - **灰底/欠曝白纸信号**：亮色文档背景第 90 百分位亮度落于灰雾区间（例如 `115 <= paper_L <= 236`）且背景并非干净离散数字纯色（背景局部梯度噪声 / 直方图平滑度高于数字截图）。
     - **光照不均信号**：大尺度背景场（形态学闭运算 + 高斯平滑）在图像四象限/网格上的亮度极差或标准差显著。
     - **彩色彩虹摩尔纹信号**：在背景高亮度区，CIE Lab `a*`/`b*` 通道存在显著中低频/周期色度波动（`background_chroma_noise`），而非干净无彩背景或锐利边缘的彩色 UI 元素。
     - **2D FFT 偏轴周期摩尔纹峰**：降采样灰度图去均值加 Hann 窗后做 2D FFT，排除中心低频与水平/垂直主轴（保护文字行与表格框线），检测偏轴孤立尖峰能量比（`moire_spectral_ratio`）。
   - **防误判硬保护**：
     - 干净数字截图（即使含彩色代码高亮、表格、图表、灰卡片）背景像素高度离散（高占比精确纯白/纯灰峰、极低背景噪声底与零周期摩尔纹），必须稳定判定 `is_screen_photo=False`。
     - 暗色主题（`median_L < 90` 或 `paper_L < 115`）标记 `is_dark_theme=True`；干净暗色数字截图同样判定 `is_screen_photo=False`。

2. `enhance_document_image(image: np.ndarray, *, mode: EnhanceMode | str = EnhanceMode.AUTO, enable_deskew: bool = True, max_deskew_deg: float = 4.0) -> EnhanceResult`
   - `mode == OFF`：零处理直返原图拷贝，`applied=False`。
   - `mode == AUTO`：先跑 `detect_screen_photo(image)`；若 `not assessment.is_screen_photo`，直接返回未修改图像，`applied=False`。
   - `mode == ON` 或 `AUTO` 命中屏摄：执行四步无损保护流水线（输入为非连续数组 / RGBA / Gray 均安全处理，保留原始通道数与 Alpha 通道）：
     1. **Step 1 · 摩尔纹抑制（CIE Lab 空间）**：
        - **色度层（`a*`, `b*`）**：对高光背景区的彩色摩尔纹彩虹条纹执行保边平滑与背景弱色度抑制（对真实高饱和图表线条/高亮颜色按饱和度与边缘梯度自适应保护，不把彩色图表变黑白！）。
        - **亮度层（`L*`）**：当 `moire_spectral_ratio` 超过阈值时，在 2D FFT 频域对强偏轴周期峰做柔和对称高斯陷波衰减（严格排除 DC、低频结构区及 ±5° 水平/垂直轴，绝不模糊文字与表格线！）。
     2. **Step 2 · 白底去阴影与光照归一化（仅非暗色主题）**：
        - 对 `L*` 做大尺度形态学闭运算 + 高斯平滑得到背景光照场 `bg_raw`，施加下限保护 `bg = np.maximum(bg_raw, 0.72 * paper_L)`（保护大块纯黑胶囊/深色底块不被拉灰！）。
        - 计算归一化亮度 `L_norm = np.clip((L / np.maximum(bg, 1.0)) * 252.0, 0, 255)`，再施加温和黑/白点对比度拉伸（保留浅灰卡片填充层次，禁止粗暴 1-bit 二值化！）。
     3. **Step 3 · 轻度去倾斜（`enable_deskew=True`）**：
        - 仅在 `min(H, W) >= 120` 时估计微小倾角（范围 `[-max_deskew_deg, +max_deskew_deg]`，默认 `±4.0°`），仅当 `0.35° <= |angle| <= max_deskew_deg` 且置信度明确时做双三次仿射纠偏，边缘以干净背景色（亮底白/暗底中位底色）填充；否则保持 `skew_angle_deg = 0.0`（零重采样模糊）。
     4. **Step 4 · 温和清晰度微锐化**：
        - 仅在 `L*` 通道施加轻度 Unsharp Mask（`sigma ≈ 1.0`, `amount ≈ 0.35`），增强小号汉字与图表细线锐度且不产生白边振铃，绝不放大色度噪点。

3. `enhance_pil_image(img: PIL.Image.Image, *, mode: EnhanceMode | str = EnhanceMode.AUTO, enable_deskew: bool = True, max_deskew_deg: float = 4.0) -> tuple[PIL.Image.Image, EnhanceResult]`
   - 供 `normalizer.py` / `revision.py` 直接调用的 Pillow 友好封装（支持 `RGB` / `RGBA` / `L` / `P` 模式安全转换并还原）。

### 2.3 量化验收指标（须在单测与异构对抗测试中硬断言）
- **数字截图零误伤**：干净白底数字文档、干净暗色主题 IDE、含彩色语法高亮/柱状图的数字截图在 `auto` 模式下 100% 返回 `applied=False` 且 `np.array_equal(out, inp)`。
- **真实与合成屏摄显著改善**：
  - 合成灰底阴影 + RGB 彩虹摩尔纹 + 1.8° 倾斜文档图：
    - `detect_screen_photo` 准确命中 `is_screen_photo=True`。
    - 白底亮度提升：`after_paper_l >= 238` 且 `after_paper_l > before_paper_l + 30`。
    - 背景色度摩尔纹噪声下降至少 **50%**（`after_chroma_noise <= 0.5 * before_chroma_noise`）。
    - 倾斜残差收敛至 `< 0.5°`。
    - 深色标题胶囊中心亮度仍保持深黑（`< 65`，未被漂白）。
  - 真实样本 `work/phase3_sample/assets/fig_001.png` 与 `fig_002.png`（实拍核验）：白底纯净、彩虹条纹大幅消退、文字与线条更清晰、黑色顶部胶囊与浅灰卡片层次完整保留。

---

## 3. 工程接线与 CLI 契约（Track B · DeepSeek）

- **配置（`src/video_scribe/config.py`）**：
  - `ExportConfig` 增加 `photo_enhance: Literal["auto", "on", "off"] = "auto"`（通过 `getattr(options, "photo_enhance", "auto")` 保持对冻结 `ExportOptions` 基类 100% 兼容）。
  - `IngestConfig` 增加 `photo_enhance: Literal["auto", "on", "off"] = "auto"`。
- **图表裁剪接线**：
  - `src/video_scribe/stitching/normalizer.py`：`crop_figure_assets(..., photo_enhance: str = "auto")` 与 `normalize_document_blocks(..., photo_enhance: str = "auto")`（默认 `"auto"`，向后兼容所有旧调用方）。
  - `src/video_scribe/stitching/pipeline.py`：`DocumentStitcher.stitch(..., photo_enhance: str = "auto")` 透传至 `normalize_document_blocks`。
  - `src/video_scribe/revision.py`：`_crop_png(source, bbox, *, photo_enhance: str = "auto")` 与 `apply_patch_to_document(..., photo_enhance: str = "auto")` 透传。
  - `src/video_scribe/pipeline.py`：
    - `extract` / `import_batches` / `apply_revision_patch` / `revise_with_vlm` 将 `photo_enhance` 透传到裁剪路径。
    - `re_export(..., photo_enhance: str | None = None)`：当显式传入 `photo_enhance`（`"auto"|"on"|"off"`）且工作目录存在原始 `keyframes` 时，从原始 `keyframes` 按该模式重裁文档图表到 `output_dir/assets/`（不修改原始 `keyframes/`，也不破坏无关键帧时的普通 `re_export`！）。
- **CLI 选项（`src/video_scribe/cli.py`）**：
  - 在 `extract`、`import-batches`、`export`、`revise` 上增加三态可选参数 `--enhance <auto|on|off>`（默认 `None`，继承 YAML 配置；非法值退出码 `2`；在 `revise --plan-only` 中传入返回冲突退出码 `2`）。
