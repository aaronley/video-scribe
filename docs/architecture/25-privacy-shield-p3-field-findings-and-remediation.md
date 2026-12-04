# 25 · Privacy Shield P3.1 真实屏摄照片集实测报告与专项修复任务书

> **文档性质**：基于真实高分屏摄照片集的 100% 本地离线实测记录 + 下一会话直接可执行的专项修复与去水印增强任务书（P3.1 Field Hardening，衔接 Milestone P3 与 P4）
> **实测基线**：`main @ a15a400`（Phase 15 · Milestone P0 / P1 / P2 / P3 均已 `CLOSED / ACCEPTED` 并推送至 `origin/main`）
> **测试样本（仅存本机，严禁上传云端或入库 Git）**：`E:\agent-proj\video-scribe\runs\input\lsc模块`（45 张 4068×3026 12MP vivo iQOO 15T 屏摄技术文档照片；均匀抽测 6 张 + `work/lsc_module_v2/merged_document.json` 194 块 IR；全程 `network_requests = 0`）
> **对比预览图（仅存本机 `runs/`，已被 `.gitignore` 忽略）**：`runs/output/lsc_privacy_demo/compare_kf_{0001,0003,0005}.jpg`

---

## 1. 实测结论总览：哪些已验证达标，哪些暴露实战短板

### 1.1 已达标能力（保持回归不退化）

| 验证维度 | 实测结果 | 证据 |
| :--- | :--- | :--- |
| **EXIF / GPS / 设备指纹清零** | **PASS（100%）**：6/6 张原图均含 12 项 EXIF（含精确 `GPSInfo`、`Make=vivo`、`Model=iQOO 15T`、`DateTime`、缩略图、ICC Profile）；Z1 输出后全部清零（`12 → 0`，`GPS: True → False`），且原图 Z0 逐字节 SHA-256 零修改 | `privacy/metadata.py`, `privacy/sanitizer.py` |
| **预处理速度与基础去底阴影** | **PASS**：12MP 照片单张本地检测仅 **0.25s**（6 张共 1.51s）；Z1 内置 `enhance_mode="auto"` 已能将屏摄灰底洗白，使页中上部大部分浅灰斜向水印明显变淡 | `ingest/enhance.py`, `privacy/engine.py` |
| **P3 可逆假名化 + AES-256-GCM + 双视图还原** | **PASS（100%）**：对 `lsc_module_v2` 194 块 IR 配置 `project_codes=["mABS_LSC"]` 后，精准替换为 `[PROJECT_001]`，加密落盘 `mappings.enc`（407B，SQLite v5 `mapping_version=1`），导出 `sanitized` 与 `local_full` 双视图，重载解密还原后 **194/194 块文本 100% 字节级一致** | `privacy/{pseudonymizer,projection,keystore}.py`, `export/privacy_export.py` |

### 1.2 真实照片集暴露的 3 项核心问题（本任务书修复目标）

| 编号 | 严重级 | 问题现象 | 精确代码定位与根因 |
| :--- | :---: | :--- | :--- |
| **FF-01** | **P0（阻断正常使用）** | **所有普通手机照片被直接 `BLOCK`**（`ReasonCode.PROTECTED_MARK`），尽管原图并非受版权保护文档且 Z1 会完全剥离 ICC | [metadata.py](../../src/video_scribe/privacy/metadata.py) L366–368 / L414–415 / L419：`icc_profile` / `jpeg:APP2_icc_*` 的原始字节被直接送入 `_contains_protected_keyword()`；几乎所有现代手机 Display P3 / sRGB 照片都在 ICC Profile `cprt` 字段自带标准色彩组织声明（如 `'Copyright Apple Inc., 2015'`、`'Copyright (c) 1998 Hewlett-Packard Company'`），误触 `copyright` 关键字导致整批照片 `PROTECTED → BLOCK` |
| **FF-02** | **P1（破坏正文可读性）** | **纯 CV 启发式视觉检测器误把中文大标题和普通段落涂黑**：`kf_0001` 标题里的「滑移」与 `kf_0003` 标题里的「控制阈」被 `logo_emblem` 误涂黑；`kf_0001` 底部两行正文被 `visual.repeat` 大面积误涂黑 | [visual_detector.py](../../src/video_scribe/privacy/visual_detector.py) `detect_logo_candidates`（L708–820，`privacy.visual.logo_emblem`）与 `detect_repeated_visual_marks`（L426–542，`privacy.visual.repeat`）：当前角标 Logo 启发式与重复图块匹配未区分「普通中文高对比度标题/正文文本行」与「独立图形徽标/低对比度周期性背景水印」，在 12MP 屏摄摩尔纹下产生误报 |
| **FF-03** | **P1（真实去水印体验差距）** | **漏检且无法无损清除「斜向平铺浅灰半透明个人水印」**：真实企业内网屏摄水印是斜向平铺的浅灰半透明文字（账号 + 机器码 + 日期），夹在摩尔纹中且部分压在正文与表格底纹上；当前既未被 `VIS_REPEAT` 准确框出（`kf_0001/0003/0005` 右侧与右下角仍有清晰可读残影），也不能用粗暴黑框覆盖（否则整页正文报废） | 1）当前视觉流水线仅有「检测 + 黑框遮盖」，缺少面向白底黑字文档的**纯本地浅灰半透明水印抑制 / 自适应背景洗白（Watermark Attenuation / Background Whitening）**阶段；2）本机 `.venv` 未安装轻量本地 OCR（如 `rapidocr-onnxruntime`），无法通过本地 OCR 读出水印账号/工号做定向识别 |

---

## 2. 修复与增强设计目标（下一会话执行准则）

### 目标 1：彻底根治标准 ICC 色彩配置误报（闭环 FF-01，严守安全不降级）
- **核心原则**：**继续 100% 剥离 `icc_profile`**（`IMG_METADATA` 照常记录并清零），但**绝不能**把标准色彩空间（Apple Display P3 / HP sRGB / IEC / Adobe / Google / LCMS 等标准 ICC `cprt` 版权标签）误判为文档级 `PROTECTED` 版权声明！
- **安全边界（不可绕过）**：
  - 仅豁免 ICC Profile 中已知标准色彩配置文件版权字段（或先解析 ICC header/tag 表，区分标准 `cprt` 与非标准/恶意夹带的 `CONFIDENTIAL` / `TOP SECRET` / `INTERNAL ONLY` / `DO NOT DISTRIBUTE` / `DRM` 等机密标记）；
  - EXIF `Copyright` (0x8298)、XMP `dc:rights` / `xmpRights`、IPTC `CopyrightNotice`、PNG `tEXt`/`iTXt` 中的版权与机密声明**必须继续严格触发 `PROTECTED_MARK → BLOCK`**，零安全降级。

### 目标 2：收紧视觉检测器防误涂正文与标题（闭环 FF-02）
- **`detect_logo_candidates`（`logo_emblem`）**：
  - 无模板时的角标启发式应避开常规文档正文/标题区（或检查连通域是否属于连续水平文字行 / 字符高度节奏），仅对孤立图形/徽标、高色度或非正文行块触发，且不误框中文大标题；
  - 保留用户提供 `logo_template_paths` 时的模板匹配召回率（确保现有 P2 `test_privacy_visual.py` 与 `privacy_protected_photo` 基准 100% 全绿）。
- **`detect_repeated_visual_marks`（`visual.repeat`）**：
  - 区分**低对比度/半透明周期性重复水印**与**普通高对比度正文段落行**；禁止将普通连续中文正文段落误判为重复水印并打黑块；
  - 加强对斜向周期性重复水印（含频域/自相关或低对比度残差图分析）的识别精度，同时保持高对比度重复 `PROTECTED` 水印的零漏检与 `VIS_REPEAT` 现有全部单测/基准全绿。

### 目标 3：新增纯本地「浅灰平铺水印无损洗白」能力（闭环 FF-03）
- **核心思路（纯本地 OpenCV / NumPy，O(1) 内存，零外网）**：
  - 针对白底黑字 + 浅灰半透明斜向平铺水印（如企业屏幕防泄密水印、含浅灰表格底纹）的屏摄/录屏文档，设计可配置的**局部自适应浅灰水印抑制 / 背景洗白（Faint Watermark Attenuation）**算法：
    1. 在 CIE Lab / YCrCb 亮度通道上，先估计大尺度不均匀光照背景（消除屏摄暗角与色偏）；
    2. 利用「深色正文墨迹（高局部对比度、低亮度） vs 浅灰水印底纹（低局部对比度、近背景高亮度、低饱和度）」的双峰分布，构建安全保护掩码（保护正文笔画、细表格框线、深色表头与彩色图表），将浅灰水印像素平滑推回纯白背景；
    3. **严守隐私安全红线**：
       - 仅作用于低对比度背景水印洗白（画质/隐私脱敏预处理），**绝不**绕过 `PROTECTED` / `SECRET_BODY` 硬拦截策略；
       - 严格保持 `body_retention >= 98%`（无损正文、表格与公式清晰度）与 1080p/12MP 处理耗时可控；
       - 可在 `PrivacyConfig` / `IngestConfig` 中以显式开关控制（如 `watermark_attenuation: Literal["off", "auto", "on"]`），默认兼容既有行为与 8 场景基准。
- **可选增强（本地 OCR）**：
  - 评估在可选 extras 中支持 `rapidocr-onnxruntime`（纯本地、无外网、Apache-2.0），为 `PrivacyEngine(ocr_provider=...)` 提供开箱即用的本地 OCR 适配器工厂，使高对比度个人账号/工号/邮箱水印可被精准识字并打码。

---

## 3. 推荐的 3+1 多 Agent 施工编排（供下一会话直接沿用）

1. **契约与范围微调（Neon → Hydrogen 冷上下文审）**：若新增配置字段（如 `watermark_attenuation`）或调整 `metadata.py` 豁免策略，先锁定小契约并经 Hydrogen 独立复审。
2. **核心 CV / 隐私算法攻坚（Hydrogen）**：
   - 修复 `privacy/metadata.py` ICC 误报边界；
   - 优化 `privacy/visual_detector.py` 消除中文标题/正文误报，提升低对比度斜向水印检出；
   - 实现纯本地浅灰水印无损洗白算法（`ingest/enhance.py` 或 `privacy/watermark_cleaner.py` + `privacy/sanitizer.py` 接线）。
3. **工程化、合成基准与对抗回归测试（DeepSeek）**：
   - 新增真实复现用例：Display P3 / sRGB 标准 ICC 照片不误报 + 夹带 `CONFIDENTIAL` 的恶意 ICC 仍拦截 + 中文黑体标题不误涂 + 斜向浅灰平铺水印洗白前后残留对比（量化水印对比度衰减率 & 正文 OCR/SSIM 保留率）；
   - （可选）封装 `rapidocr-onnxruntime` 本地 OCR 适配器。
4. **真机离线实测验收与终审（Neon + Hydrogen 冷上下文 Code Review）**：
   - 在本机 `E:\agent-proj\video-scribe\runs\input\lsc模块` 上 100% 离线复跑前后对比图（核验：不再误 `BLOCK`、不再误涂标题/正文、右侧/右下角浅灰斜向水印明显消失且表格正文清晰可读）；
   - 全量 `ruff` + 4 矩阵 `mypy` + 全量 `pytest` + 8 场景 `benchmark` + Hydrogen 冷上下文 `APPROVE (0 P0 / 0 P1)` 后本地提交并待维护者确认推送。

---

## 4. 新会话开场 Prompt（可直接复制使用）

```text
基线提交：main @ a15a400（Privacy Shield P0/P1/P2/P3 已完成并推送）。
请先读取 docs/architecture/00-current-system-map.md 和 docs/architecture/25-privacy-shield-p3-field-findings-and-remediation.md。
目标：按 3+1 多 Agent 编排完成 P3.1 真实屏摄照片集问题修复与去水印增强：
1. 修复 FF-01：标准手机 ICC Profile（Display P3 / sRGB 的 cprt 声明）不再误触发 PROTECTED_MARK -> BLOCK（仍 100% 剥离 ICC，且不降级 EXIF/XMP/IPTC/恶意机密关键字拦截）；
2. 修复 FF-02：收紧 visual_detector.py 的 logo_emblem 与 visual.repeat，杜绝把中文大标题和普通正文段落误涂黑；
3. 实现 FF-03：纯本地无损「浅灰斜向平铺屏幕水印洗白（Watermark Attenuation）」，并评估接入轻量本地 OCR（rapidocr-onnxruntime）可选适配器；
4. 用本机 E:\agent-proj\video-scribe\runs\input\lsc模块 照片集做 100% 离线前后对比验收（严禁上传云端或提交真实照片），完成独立冷上下文红队审查与全量质量门禁。
```
