# 26 · Privacy Shield P3.1 Field Hardening & Watermark Attenuation Contract (Frozen Rev 1.1)

> **Status**: `FROZEN / APPROVED` — Hydrogen Cold-Context Re-Review (`ctx_b9330f6edb5a`): `APPROVE (0 P0, 0 P1, 2 P2 incorporated below)`
> **Milestone**: Phase 15 — Privacy Shield · **P3.1 Field Hardening** (衔接 Milestone P3 与 P4)  
> **Baseline Commit**: `main @ f337baf`  
> **Revision History**:
> - `Rev 1.0`: 初始草案；经 Hydrogen 冷上下文首审（`ctx_12e6c0f9b561`）检出 2 P0 / 2 P1 / 4 P2。
> - `Rev 1.1`: 闭环全部 2 P0 / 2 P1 / 4 P2（多编码 ICC 字节扫描 + `cprt` 全结构防走私 + 全串锚定白名单 + 稀疏页自适应墨迹阈值 + `PrivacyConfig` SSOT 绑定 `policy_fingerprint` + 彩色标题行同侪剔除 + 1px 贴边护栏 + 深色主题亮墨对称排除 + OpenCV 8-bit Lab 量纲与 `mypy` 覆盖项明确化）。
> **Author**: Neon（主控架构师） · **Independent Reviewer**: Hydrogen（冷上下文契约审查官）  
> **Field Input Reference**: [25-privacy-shield-p3-field-findings-and-remediation.md](25-privacy-shield-p3-field-findings-and-remediation.md)

---

## 1. Scope & Non-Regression Invariants

本契约锁定 P3.1 针对 12MP 真实手机屏摄照片集暴露的 3 项问题（FF-01 / FF-02 / FF-03）的接口边界、安全不变量与量化验收标准：

1. **零安全降级（Zero Security Downgrade）**：
   - EXIF / GPS / 设备指纹 / 缩略图 / XMP / IPTC / ICC / PNG 文本在 Z1 产物中仍必须 **100% 剥离清零**（`verify_image_metadata_clean == []`）。
   - EXIF `Copyright` (0x8298)、EXIF `UserComment`/XP 标签、XMP `dc:rights`/`xmpRights`、IPTC `CopyrightNotice` `(2, 116)`、PNG `tEXt`/`iTXt`/`zTXt`、JPEG `COM` 中的版权与机密声明仍 **100% 触发 `MarkCategory.PROTECTED` + `ReasonCode.PROTECTED_MARK` → `BLOCK`**。
   - 严禁将水印洗白（Watermark Attenuation）用于绕过 `PROTECTED` / `SECRET_BODY` 硬拦截策略：洗白阶段必须严格运行在 `inspect_frame` + `plan_frame_sanitization` **之后**的 `sanitize_frame_to_z1` 内，仅作用于已通过硬拦截检查的帧。
2. **零外网与 O(1) 内存**：全部新增检测、洗白与可选本地 OCR 适配器均 100% 本地离线运行，零 `httpx`/`socket`/`urllib`/`requests` 导入（45 项 AST 外发守卫 0 违规），单帧 O(1) 内存。
3. **向后兼容与策略单调性**：默认 `PrivacyConfig.watermark_attenuation = "off"`，并受 `OrgLockedPolicy` 单调收紧与 `policy_fingerprint` 绑定；既有 P0/P1/P2/P3 全部单测、对抗测试、集成测试与 8 场景 `benchmark_privacy` 100% 保持通过。

---

## 2. FF-01 Contract — Standard ICC Profile `cprt` Allowlist (`src/video_scribe/privacy/metadata.py`)

### 2.1 模式分层
将 `_PROTECTED_METADATA_PATTERNS` 显式拆分为两个常量并保留向后兼容的合集：
- `_STRICT_SECRET_METADATA_PATTERNS`（**全局永不豁免，包含 ICC `cprt` 内**）：
  `confidential`, `top secret`, `restricted`, `internal only`, `proprietary`, `do not distribute`, `drm`, `绝密/絕密`, `机密/機密`, `内部机密/內部機密`, `严禁外传/嚴禁外傳`, `禁止外发/禁止外發`, `仅供内部/僅供內部`。
- `_COPYRIGHT_ONLY_METADATA_PATTERNS`（仅允许在合法标准 ICC 的已校验 `cprt` 标签内按全串锚定白名单豁免）：
  `copyright`, `all rights reserved`, `©`, `版权所有/版權所有`, `受版权保护/受版權保護`。
- `_PROTECTED_METADATA_PATTERNS = _COPYRIGHT_ONLY_METADATA_PATTERNS + _STRICT_SECRET_METADATA_PATTERNS`。

### 2.2 专用多编码 ICC 字节扫描器（防 UTF-16-BE/LE 走私 · P0-1 闭环）
新增专用字节扫描函数 `_scan_icc_bytes_protected(data: bytes, patterns: tuple[re.Pattern[str], ...] = _PROTECTED_METADATA_PATTERNS) -> bool`：
- **禁止**仅靠 `_decode_metadata_value()`（其无 `utf-16-be` 且会被内嵌 `\x00` 破坏词边界）扫描 ICC 原始字节。
- 对任意被扫描的 ICC 字节区间 `data`，必须依次在以下全部解码视图下执行 `patterns` 匹配，任一命中即返回 `True`：
  1. `data.decode("utf-8", errors="replace")`；
  2. `data.decode("latin-1")`；
  3. `utf-16-be` 偶对齐（`data[: (len(data) // 2) * 2].decode("utf-16-be", errors="replace")`）与奇对齐（`data[1 : 1 + ((len(data) - 1) // 2) * 2].decode("utf-16-be", errors="replace")`，当 `len(data) >= 3`）；
  4. `utf-16-le` 偶对齐与奇对齐（同理，统一使用 `errors="replace"` 避免任意二进制字节触发孤立代理项 `UnicodeDecodeError`）。
- 该扫描器同时捕获 ASCII、UTF-8、UTF-16-BE/LE ASCII 与 UTF-16-BE/LE CJK 载荷，杜绝编码或偏移对齐走私。

### 2.3 ICC 二进制结构解析与全字节无死角校验（P0-2 闭环）
新增解析器 `_inspect_icc_payload_protected(payload: bytes) -> bool`：
1. **头部与标签表完整性校验（Fail-Closed）**：
   - 必须满足 `len(payload) >= 132`、`payload[36:40] == b"acsp"`、`profile_size = struct.unpack(">I", payload[0:4])[0]` 且 `132 <= profile_size <= len(payload)`。
   - 读取 `tag_count = struct.unpack(">I", payload[128:132])[0]`，强制上限 `tag_count <= 256`，且标签表结束偏移 `table_end = 132 + 12 * tag_count <= profile_size`。
   - 每个标签条目 `(sig, offset, size)` 必须满足 `size > 0`、`offset >= table_end` 且 `offset + size <= profile_size`。
   - **任何头部/长度/标签越界畸形**：立即 Fail-Closed，调用 `_scan_icc_bytes_protected(payload, _PROTECTED_METADATA_PATTERNS)`。
2. **多段 JPEG `APP2` `ICC_PROFILE` 严格重组**：
   - 在 `applist` 检查中，仅当 `marker == "APP2"` 且 `payload.startswith(b"ICC_PROFILE\x00")`（要求严格前缀而非子串匹配）且 `len(payload) >= 14` 时，解析 1-based `(seq_no, total_count)`（`1 <= seq_no <= total_count`）。
   - 若所有 `ICC_PROFILE` 分片的 `total_count` 一致、无重复序号且覆盖 `1..total_count`，按 `seq_no` 顺序拼接后交由 `_inspect_icc_payload_protected` 判定；始终登记 `privacy.metadata.icc` → `IMG_METADATA`。
   - 若分片不完整、序号冲突、`total_count` 冲突，或 `APP2` 含 `b"ICC_PROFILE"` 但不满足合法 14 字节头前缀：立即 Fail-Closed，对原始字节调用 `_scan_icc_bytes_protected`。
3. **`cprt` 标签严格内结构校验与全串锚定白名单**：
   - 对每个 `sig == b"cprt"` 标签提取 `raw = payload[offset : offset + size]`：
     - **ICC v2 `text` 类型**（`len(raw) >= 8` 且 `raw[:4] == b"text"` 且 `raw[4:8] == b"\x00\x00\x00\x00"`）：
       - 截取 `body = raw[8:]`；若包含 `\x00`，将其分为 `head, tail = body.split(b"\x00", 1)`，**要求 `tail` 全部为 `\x00` 填充字节**（任何 NUL 后非零字节立即判非法并回退全量扫描，彻底杜绝 NUL 后走私）。
       - `head` 必须可严格按 `utf-8`（或 ASCII）解码为单个文本串 `text`。
     - **ICC v4 `mluc` 类型**（`len(raw) >= 16` 且 `raw[:4] == b"mluc"` 且 `raw[4:8] == b"\x00\x00\x00\x00"`）：
       - 读取 `record_count, record_size = struct.unpack(">II", raw[8:16])`，要求 `1 <= record_count <= 32` 且 `record_size == 12`，且 `rec_table_end = 16 + 12 * record_count <= len(raw)`。
       - 遍历全部 `record_count` 条记录（每条 12 字节：`lang(2), country(2), str_len(4), str_off(4)`）：
         - 要求 `str_len > 0`、`str_len % 2 == 0`、`rec_table_end <= str_off` 且 `str_off + str_len <= len(raw)`；
         - 按 `utf-16-be` 严格解码得到每条记录的 `record_text`（去除末尾 `\x00` 后，中间不得再含非零 NUL 后内容）。
       - **未引用内部间隙检查**：计算 `[rec_table_end, len(raw)]` 中未被任何已校验 `mluc` 记录覆盖的所有字节区间，若存在非 `\x00` 字节且命中 `_scan_icc_bytes_protected(..., _PROTECTED_METADATA_PATTERNS)`（或更严格：任何非零未引用字节直接判非法并回退全量扫描），则该 `cprt` 标签**不豁免**。
       - **全部记录逐条校验**：`mluc` 中**每一条**记录的 `record_text` 都必须同时通过机密词零命中与全串锚定白名单校验；任意一条不通过则整个 `cprt` 不豁免。
     - **其它未知或畸形 `cprt` 类型**：直接不豁免，走全量多编码扫描。
   - **全串锚定白名单 `_is_standard_icc_copyright(text: str) -> bool`**：
     1. 归一化空白并检查 `1 <= len(norm) <= 200`，且不含任何控制字符（`ord < 0x20` 或 `0x7F`）。
     2. 先执行 `_STRICT_SECRET_METADATA_PATTERNS` 扫描：命中任意机密词立即返回 `False`。
     3. 必须通过 **`re.fullmatch`**（严格 `^...$` 锚定，严禁子串 `search`）匹配标准色彩配置版权公告模板：
        - 仅接受标准公开色彩空间/设备/组织简明版权声明（如 `Copyright [©|(c)] [Year[-Year]] <StandardColorVendor/Consortium>[., optional "All rights reserved."]` 或 `No copyright, use freely` / `Public Domain` / `CC0 1.0` / `Copyright ... Display P3 / sRGB / IEC 61966 / Rec. 709 / DCI-P3 / BT.2020 / ProPhoto RGB`），其中 `<StandardColorVendor/Consortium>` 严格限定于已知公开色彩配置发布方（Apple Inc.、Hewlett-Packard / HP、International Color Consortium / ICC、IEC、Adobe Systems / Adobe Inc.、Google Inc. / Google LLC / Android / Skia、Microsoft Corp.、Samsung Electronics、Sony Corp.、Canon Inc.、Nikon Corp.、Fujifilm、Eastman Kodak、Leica、Marti Maria / Little CMS / LCMS、Color.org / X.Org / GNOME / Oyranos / argyllcms），**绝不允许任意尾随附加从句或拼贴第二段声明**。
   - 仅当某 `cprt` 标签的所有结构检查、间隙检查及全串锚定白名单均通过时，才将该 `cprt` 的字节区间 `(offset, offset + size)` 记入 `exempt_cprt_spans`；否则立即返回 `True`（若其命中 `_PROTECTED_METADATA_PATTERNS`）。
4. **全文件字节无遗漏扫描**：
   - **Header 与标签目录字节 `[0:table_end]`**（含 128B Header、4B `tag_count` 与全部标签目录条目，防止 4 字节标签签名走私如 `DRM `）以及 **尾部多出字节 `[profile_size:]`**：强制执行 `_scan_icc_bytes_protected(..., _PROTECTED_METADATA_PATTERNS)`。
   - **全部非 `cprt` 标签**（即使其偏移与 `cprt` 区间重叠！）：强制对其完整切片 `payload[offset : offset + size]` 执行 `_scan_icc_bytes_protected(..., _PROTECTED_METADATA_PATTERNS)`（防止标签别名/区间重叠绕过）。
   - **所有未豁免区间**：将 `[table_end, profile_size]` 减去 `exempt_cprt_spans` 后的每一段剩余字节区间（含标签间间隙与未豁免标签）全部执行 `_scan_icc_bytes_protected(..., _PROTECTED_METADATA_PATTERNS)`。
5. **不变项**：无论 `cprt` 是否豁免，`privacy.metadata.icc`（`IMG_METADATA`）均照常产出，且 `strip_image_metadata()` 100% 剥离 ICC。

---

## 3. FF-02 Contract — Visual Detector Precision Hardening (`src/video_scribe/privacy/visual_detector.py`)

### 3.1 `_compute_subtle_watermark_map` 与 `detect_repeated_visual_marks`（`privacy.visual.repeat`）
1. **稀疏页安全 + 深浅主题对称的自适应正文墨迹排除（P1-1 & P2-3 闭环）**：
   - 废除硬编码 `diff > 120` 阈值，同时**禁止**用 `p02(gray)` 估计动态范围（防稀疏页上 `p02` 崩塌导致把 `DECOR` 级水印误当墨迹抹掉）。
   - 根据背景中位亮度 `bg_med = float(np.median(bg_gray))` 区分浅色主题（`bg_med >= 115.0`）与深色主题（`bg_med < 115.0`）：
     - 浅色主题计算正向暗度 `ink_diff = np.maximum(0.0, bg_gray - gray)`；
     - 深色主题对称计算正向亮度 `ink_diff = np.maximum(0.0, gray - bg_gray)`（排除深色模式纯白/高亮正文墨迹）。
   - 在中性像素 `(ch_max - ch_min) < 28` 上筛选 `strong_mask = ink_diff >= 40.0`：
     - 仅当 `strong_mask` 占比 `>= 0.0015` 且 `ink_peak = float(np.percentile(ink_diff[strong_mask], 95)) >= 98.0` 时，启用自适应阈值：
       - 浅色主题：`ink_thresh = min(115.0, max(0.38 * bg_med, 0.58 * ink_peak))`；
       - 深色主题：`ink_thresh = min(115.0, max(0.38 * (255.0 - bg_med), 0.58 * ink_peak))`。
     - 否则（稀疏无深色正文页或纯浅水印页），维持保守上限 `ink_thresh = 115.0`。
   - **三场景数学验证**：
     - 数字白底稀疏页（仅含 `DECOR` `diff≈75`）：`ink_peak ≈ 75 < 98` → `ink_thresh = 115.0`（`DECOR` 100% 保留）。
     - 数字白底正文页（`bg_med=250`, 正文 `diff≈220`, `DECOR` `diff≈75`）：`ink_thresh = 115.0`（正文排除，`DECOR` 100% 保留）。
     - 12MP 屏摄灰底文档（`bg_med≈200`, 中文正文 `diff≈100..165`, `ink_peak≈145`, 浅灰水印 `diff≈10..45`）：`ink_thresh ≈ 84.1`（中文正文经膨胀后干净排除，浅灰水印 100% 保留）。
2. **抑制普通正文段落与 1px 贴边屏幕黑框误报（P2-2 闭环）**：
   - 过滤纯贴边屏幕边框暗影条带时，**仅限字面触及帧外边缘（`<= 1px` 容差，即 `x1 <= 0.002` 或 `x2 >= 0.998` 或 `y1 <= 0.002` 或 `y2 >= 0.998`）且呈低纹理暗条/边框特征的候选框**；绝不误伤右侧留白区（如 `x = 0.945..0.99` 的 `DECOR` 水印）。
   - 对匹配到的重复图块簇（模板路径与周期回退路径），过滤属于单一水平文本行的中性高对比度正文段落误报（要求保留 `PROTECTED` OCR 叠加升级 `privacy.visual.repeat_protected` 及现有 P2/P3 全部单测与 8 场景基准 100% 通过）。

### 3.2 `_detect_corner_header_footer_emblems`（`privacy.visual.logo_emblem`）
1. **水平文本行同侪剔除（覆盖 `"mono"` 与 `"chroma"` 双分支 · P2-1 闭环）**：
   - 构造同分支前景连通域集合，对候选块检查其水平同带（`|yc_other - yc| <= 0.60 * ch`）、相近高度（`0.45 * ch <= h_other <= 2.2 * ch`）且水平距离在 `[-6 * ch, +6 * ch]` 内的非重叠同侪连通域数量；若 `>= 2` 个同侪（即 `>= 3` 字连续水平标题/正文行，无论黑字或彩色大标题），判定为文档文字行而非独立 Logo 徽标，予以剔除。
   - 独立彩色角标徽标（如 `test_privacy_visual.py` 圆形徽标、`benchmark_privacy.py` 蓝金角标）同带无等高文字同侪，100% 保持召回。
2. **单色角标（`"mono"` 分支）额外收紧**：
   - 角落区域收窄至四角：`(bbox.x2 <= 0.18 or bbox.x1 >= 0.82) and (bbox.y2 <= 0.18 or bbox.y1 >= 0.82)`；
   - 剔除直接触及外边界的屏摄黑边连通域（`cx <= 1 or cy <= 1 or cx + cw >= w - 1 or cy + ch >= h - 1`）；
   - 图形致密度收紧为 `0.55 <= aspect <= 1.80` 且 `fill_ratio >= 0.38`。
3. **模板匹配（`privacy.visual.logo_template`）**：保持 100% 不变（含缺失模板 Fail-Closed `DETECTOR_UNAVAILABLE`）。

---

## 4. FF-03 Contract — Pure-Local Faint Watermark Attenuation & Optional Local OCR Adapter

### 4.1 配置契约与 SSOT 绑定 (`src/video_scribe/config.py` · P1-2 闭环)
- 在 `PrivacyConfig` 新增字段（SSOT）：
  ```python
  watermark_attenuation: Literal["off", "auto", "on"] = "off"
  ```
  - 兼容 YAML 1.1 布尔值与大小写不敏感字符串（复用 `_normalize_photo_enhance`）。
  - `merge_privacy_configs` 与 `tighten_with_org_policy` 按单调序 `off (0) < auto (1) < on (2)` 取更严格值：组织策略缺省 `off` 不影响用户显式开启，组织策略锁定 `auto` 或 `on` 时下游严禁降级。
  - `PrivacyPolicyEngine.policy_fingerprint` 自动将 `watermark_attenuation` 纳入规范 JSON 哈希，配置变化必然触发 Z1 与缓存指纹失效重算。
- **`PrivacyEngine` 禁止未绑定指纹的调用期降级覆盖（P1-2 闭环）**：
  - `PrivacyEngine.prepare_frame()` 与 `PrivacyEngine.prepare_job()` **不提供可绕过 `PrivacyConfig` 的自由降级 `watermark_attenuation` 覆盖参数**，一律以 `self._policy_config().watermark_attenuation`（缺省 `"off"`）为唯一真源（SSOT），确保生成出的 Z1 像素与 `policy_fingerprint` 及 `OrgLockedPolicy` 100% 一致。
  - 底层纯函数 `sanitize_frame_to_z1(..., watermark_attenuation: WatermarkAttenuationMode | str = WatermarkAttenuationMode.OFF)` 保留显式参数，供 `PrivacyEngine` 与底层单测/工具调用。

### 4.2 纯本地浅灰平铺水印无损洗白模块 (`src/video_scribe/privacy/watermark_cleaner.py`)
- **依赖约束**：纯本地 `cv2` + `numpy` + `PIL` + stdlib，零网络，O(1) 帧内存。
- **色彩空间量纲声明（P2-4 闭环）**：以下所有 `L*` / `a*` / `b*` 阈值均明确采用 **OpenCV 8-bit `cv2.COLOR_BGR2LAB` 量纲**（`L ∈ [0, 255]`、`a, b ∈ [0, 255]` 且中性点为 `128`，与 `ingest/enhance.py` 完全一致）。
- **公开 API**（同时从 `video_scribe.privacy` 导出）：
  - `WatermarkAttenuationMode(StrEnum)`：`OFF = "off"`, `AUTO = "auto"`, `ON = "on"`
  - `WatermarkAttenuationResult`（frozen dataclass）：
    - `image: np.ndarray`
    - `applied: bool`
    - `mode: WatermarkAttenuationMode`
    - `detected_faint_watermark: bool`
    - `watermark_pixel_ratio: float`
    - `before_bg_std: float`
    - `after_bg_std: float`
    - `ink_retention_ratio: float`
  - `attenuate_faint_watermarks(image: np.ndarray, *, mode: WatermarkAttenuationMode | str = WatermarkAttenuationMode.AUTO, strength: float = 0.92, cancel_token: CancelToken | None = None) -> WatermarkAttenuationResult`
  - `attenuate_faint_watermarks_pil(img: Image.Image, *, mode: WatermarkAttenuationMode | str = WatermarkAttenuationMode.AUTO, strength: float = 0.92, copy_if_unchanged: bool = True, cancel_token: CancelToken | None = None) -> tuple[Image.Image, WatermarkAttenuationResult]`
- **算法核心不变量**：
  1. **深色主题护栏**：OpenCV 8-bit Lab 下 `median_L < 95.0` 或 `paper_L < 120.0` 时直接无操作返回（`applied=False`）。
  2. **局部亮底包络（Local Paper Envelope）**：在下采样（最大边 `320`）CIE Lab `L*` 上用自适应中等核（约为短边 `2.5%–3.5%`）做形态学闭运算 + 平滑并线性插值回原分辨率，估计 `local_paper_L` 与局部背景色度 `(bg_a, bg_b)`。
     - 均匀浅灰表格表头与代码块内部 `local_paper_L - L ≈ 0`，自然免于漂白；斜向浅灰水印压在浅灰单元格上时则平滑收敛回单元格底色。
  3. **深色正文 / 细表格线 / 彩色图表保护掩码**：
     - 核心深色墨迹（`local_drop >= ink_thresh`，其中 `ink_thresh` 随动态范围自适应并钳制在 OpenCV 8-bit Lab `[36.0, 68.0]`）与高梯度细笔画/1px 表格框线（`l_grad >= 26.0` 且 `local_drop >= 24.0`，或水平/垂直长直线结构）经保护带免受衰减；
     - 彩色像素（相对背景色度 `> 22.0` 适度膨胀）完全保护。
  4. **平滑权重洗白**：对非保护区内低色度（`< 18.0`）、低至中度局部暗度（`4.0 <= local_drop < ink_thresh`）像素计算平滑权重 `w_wm ∈ [0, 1]`，执行 `L_out = L + strength * w_wm * (local_paper_L - L)` 并同步向 `(bg_a, bg_b)` 收敛微弱色偏。
  5. **`AUTO` 零退化门控**：在无浅灰水印的干净数字截图（含柔和 UI 渐变/细灰边框）上，结合离散背景占比与候选弱水印像素分布门控，确保 `applied=False` 且输出与输入逐字节一致。
- **Z1 流水线接线（`sanitizer.py` + `engine.py`）**：
  - `sanitize_frame_to_z1(..., watermark_attenuation=WatermarkAttenuationMode.OFF)` 在 `enhance_pil_image` 之后、可选 `resize` 与实心遮盖框/元数据剥离之前执行 `attenuate_faint_watermarks_pil`（无几何形变，不改变坐标变换链）。
  - `PrivacyEngine.prepare_frame()` 与 `PrivacyEngine.prepare_job()` 仅在 `plan.decision != PrivacyDecision.BLOCK` 之后调用 `sanitize_frame_to_z1(..., watermark_attenuation=self._watermark_attenuation_mode())`。

### 4.3 可选轻量本地 OCR 适配器 (`src/video_scribe/privacy/ocr_adapter.py`)
- **依赖与类型配置（P2-4 闭环）**：
  - 在 `pyproject.toml` 新增 `[project.optional-dependencies].ocr = ["rapidocr-onnxruntime>=1.4"]`；
  - 在 `pyproject.toml` `[[tool.mypy.overrides]]` 的 `module` 列表同时加入 `"rapidocr_onnxruntime"` 与 `"rapidocr_onnxruntime.*"`。
- **公开 API**（同时从 `video_scribe.privacy` 导出）：
  - `is_rapidocr_available() -> bool`
  - `RapidOcrLocalProvider`：实现 `LocalOcrProvider` 协议（`__call__(self, image: Image.Image) -> Sequence[OcrTextBox]`），线程安全惰性初始化，将 RapidOCR 4 点多边形转换为严格 `[0, 1]` 裁剪的 `NormBBox` 与 `OcrTextBox(text, bbox_norm, confidence)`，对空图/过小图安全返回 `()`。
  - `create_local_ocr_provider(backend: Literal["auto", "rapidocr"] = "auto", *, require_available: bool = False) -> LocalOcrProvider | None`：缺失依赖时，`require_available=True` 抛出 `PrivacyValidationError(..., reason_codes=(ReasonCode.DETECTOR_UNAVAILABLE,))`，`require_available=False` 返回 `None`。
- **AST 外发守卫兼容**：采用标准 `try: from rapidocr_onnxruntime import RapidOCR` 惰性导入，不使用 `importlib.import_module`，零网络调用。

---

## 5. Quantitative Acceptance Criteria (DoD)

1. **FF-01**：
   - 标准 Apple Display P3 / HP sRGB / IEC / Adobe / Google / LCMS（含 ICC v2 `text` 与 ICC v4 `mluc`）照片：`privacy.metadata.icc` (`IMG_METADATA`) 照常产出，`PROTECTED` 误报 = `0`，Z1 剥离后 `verify_image_metadata_clean == []`。
   - 恶意对抗用例（UTF-16-BE 偶数/奇数偏移 `CONFIDENTIAL` 与 `绝密`、`text` `cprt` NUL 后走私、多记录 `mluc` 夹带恶意第二记录、`mluc` 未引用间隙走私、拼贴尾随从句如 `Copyright Apple Inc., 2015 — Proprietary Acme`、非 `cprt` 标签与 `cprt` 重叠别名、非标准第三方 `cprt`、截断/乱序多段 `APP2`、以及 EXIF/XMP/IPTC/PNG `Copyright`）：**100% 触发 `PROTECTED_MARK → BLOCK`**。
2. **FF-02**：
   - 真实 `runs/input/lsc模块` 抽检 6 张及全量 45 张照片：中文大标题误涂 = `0`，普通中文正文段落 `visual.repeat` 误涂 = `0`，屏幕边框暗影 `logo_emblem` 误报 = `0`。
   - 稀疏页含 `DECOR` 水印、既有 `test_privacy_visual.py` 与 8 场景 `benchmark_privacy` 100% 全绿。
3. **FF-03**：
   - 合成斜向浅灰平铺水印文档测试：水印区域对比度衰减率 `>= 75%`，正文墨迹保留率 `>= 98%`，干净无水印数字截图 `AUTO` 模式 `applied=False`（逐字节一致），深色主题 `applied=False`，彩色图表与均匀浅灰表格底纹保持完好。
   - `OrgLockedPolicy` 锁定 `watermark_attenuation` 单调不可降级，且变更后 `policy_fingerprint` 改变。
   - 真实 `runs/input/lsc模块` 照片集 100% 离线前后对比：无 `BLOCK`、无误涂正文、浅灰斜向平铺水印明显洗白且表格与正文清晰可读，全流程 `network_requests = 0`。
4. **全量质量门禁**：
   - `ruff check src tests packaging` 零错误；
   - `mypy` 4 矩阵（`win32`/`linux` × `3.11`/`3.12`）零错误；
   - `pytest` 全量绿灯（含 45 项 AST 外发守卫 + 新增 P3.1 单测与异构对抗测试）；
   - 8 场景 `benchmark_privacy` 全绿；
   - Hydrogen 独立冷上下文红队 Code Review 签发 `APPROVE (0 P0 / 0 P1)`。
