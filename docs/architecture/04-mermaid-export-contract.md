# 04 · Phase 5 离线 Mermaid 导出渲染契约（Word `.docx` & Markdown SVG）

> 文档状态：Locked v1.1 (Hydrogen APPROVED, 0 P0 / 0 P1)
> 发起人：Neon（主控架构师）
> 审查人：Hydrogen（独立冷上下文契约审查）

---

## 1. 目标与边界

复用仓库已打包的 MIT `mermaid@11.17.2`（`src/video_scribe/export/templates/vendor/mermaid.min.js`）与本机系统自带的 headless Edge/Chrome（**零 Node.js、零 Playwright、零 CairoSVG、零外网依赖**），在文档导出阶段将图表块的 Mermaid 源码批量离线渲染为：
- **高 DPI 出版级 PNG**（`assets/<stem>_mermaid.png`，带 `240 DPI` `pHYs` 元数据）：原生嵌入 Word (`.docx`)（同时覆盖 **Pandoc** 与 **`python-docx` 兜底** 两条路径），替代 Word 无法渲染的原始 ```` ```mermaid ```` 源码块与带摩尔纹的翻拍截图。
- **净化独立矢量 SVG**（`assets/<stem>_mermaid.svg`，可选 `--mermaid-svg`）：供 Markdown 及外部出版工具直接引用。

### 严格不变量
- **零改动冻结核心契约**：不修改 `src/video_scribe/schemas/` 与 `src/video_scribe/state/store.py`；新增配置项挂在 `src/video_scribe/config.py` 的 `ExportConfig`（子类继承 `ExportOptions`）以及导出函数的可选关键字参数上，通过 `getattr(options, ...)` 兼容纯 `ExportOptions` 基类实例。
- **零外网、零静默失控**：渲染页面仅加载本地同目录复制的 `mermaid.min.js`（相对引用 `<script src="mermaid.min.js">`），禁止外部字体/CDN；子进程严格采用列表参数（`shell=False`）、`stdin=subprocess.DEVNULL`、显式 `utf-8` 编码、有界超时，并使用 `tempfile.TemporaryDirectory(prefix="vs_mmd_", ignore_cleanup_errors=True)` 防 Windows 文件句柄释放竞态崩溃。
- **单次批处理浏览器复用 & 单次 `sync_assets`**：单次 `export_document()` 调用最多执行 **1 次** `sync_assets` 与最多启动 **1 次** headless 浏览器，共享渲染映射给 `export_markdown` 与 `export_docx`；`DiagramMode.CROP` 或文档无有效 Mermaid 块时 **0 次**启动浏览器。
- **按 `block_index` 建索引防空 ID 碰撞**：内部所有渲染队列与结果映射均以 `doc.blocks` 的 **0-based 整数索引 `block_index: int`** 为主键（兼容 `block_id == ""` 的未编号测试/中间文档，零碰撞）。
- **优雅降级不崩溃**：若本机未找到 Edge/Chrome、`VIDEO_SCRIBE_BROWSER` 无效、`mermaid.min.js` 缺失、浏览器超时或单项渲染失败，绝不中断导出——记录明确 warning，按矩阵降级为原图裁剪 PNG 或源码块。
- **双端深度安全净化**：JS 侧 `DOMParser("image/svg+xml")` 净化 + Mermaid `secure` 锁定防 `%%{init}%%` 绕过 + Python 侧 `ElementTree` XML 全树安全校验（拒 `<!DOCTYPE`/`<!ENTITY`）与 Pillow PNG 双步解码校验。

---

## 2. 离线渲染引擎契约（`src/video_scribe/export/mermaid_render.py`）

### 2.1 数据结构与可注入接口
```python
@dataclass(frozen=True, slots=True)
class MermaidRenderItem:
    block_index: int          # doc.blocks 中的 0-based 索引（主键，防空 block_id 碰撞）
    block_id: str             # 可为空，仅用于日志/告警显示
    code: str
    filename_stem: str        # 严格匹配 ^[A-Za-z0-9_-]+$

@dataclass(frozen=True, slots=True)
class MermaidRenderOutput:
    block_index: int
    ok: bool
    png_bytes: bytes | None = None
    svg_text: str | None = None
    width: int = 0
    height: int = 0
    error: str | None = None

MermaidRendererFn = Callable[
    [Sequence[MermaidRenderItem]],
    Mapping[int, MermaidRenderOutput],
]
```

### 2.2 浏览器探测（`find_headless_browser() -> tuple[Path | None, str | None]`）
返回 `(browser_path, diagnostic_error)`：
1. 环境变量 `VIDEO_SCRIBE_BROWSER`：若已设置且非空，严格只检查该路径；存在且为文件则返回 `(Path(val), None)`，否则返回 `(None, f"VIDEO_SCRIBE_BROWSER points to missing file: {val}")`（绝不静默回退到其他未知二进制）。
2. Windows 标准安装路径：`msedge.exe`（`Program Files (x86)` / `Program Files`）、`chrome.exe`（`Program Files` / `Program Files (x86)`）。
3. `shutil.which`：`msedge`、`google-chrome`、`chromium`、`chromium-browser`、`chrome`。
4. macOS 标准路径：`/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge`、`/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`。
5. 若均未找到，返回 `(None, "No headless Edge/Chrome/Chromium browser found")`。

### 2.3 单次离线批量渲染协议（`render_mermaid_batch`）
```python
def render_mermaid_batch(
    items: Sequence[MermaidRenderItem],
    *,
    scale: float = 2.5,
    padding: int = 16,
    max_dim: int = 4096,
    dpi: int = 240,
    timeout_sec: float | None = None,
    browser_path: Path | None = None,
) -> dict[int, MermaidRenderOutput]:
```
- 空列表直接返回 `{}`（零进程启动）。
- 在 `tempfile.TemporaryDirectory(prefix="vs_mmd_", ignore_cleanup_errors=True)` 中：
  - 复制本地 `mermaid.min.js` 至临时目录；`harness.html` 相对引用 `<script src="mermaid.min.js"></script>`，用 `_safe_json_for_script` 内联待渲染队列。
  - **Mermaid 强安全初始化（防 `%%{init}%%` 覆盖）**：
    ```js
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: "strict",
      theme: "default",
      htmlLabels: false,
      flowchart: { htmlLabels: false },
      class: { htmlLabels: false },
      state: { htmlLabels: false },
      secure: ["secure", "securityLevel", "startOnLoad", "htmlLabels", "flowchart", "class", "state"],
      themeVariables: { fontFamily: '"Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI", sans-serif' }
    });
    ```
  - **单图净化、非零 `viewBox` 白底注入与高 DPI 栅格化**：
    1. `const { svg } = await mermaid.render(renderId, item.code);`
    2. 用 `DOMParser().parseFromString(svg, "image/svg+xml")` 解析，检查无 `parsererror` 且根标签为 `svg`。
    3. **预检 `<foreignObject>`（P1-4）**：若解析结果在净化前就包含 `<foreignObject>`（表示某小众图种退化为 HTML 标签，直接剥离会导致白图），立即标记该项 `ok: false, error: "Mermaid diagram emitted unsupported foreignObject labels"` 并跳过，由调用方优雅降级为原图/源码！
    4. DOM 白名单净化：剔除 `script` / `foreignObject` / `iframe` / `object` / `embed` / `animate*` / `set`；剔除所有 `on*` 属性、`javascript:`/`data:`/`vbscript:` href（清洗控制字符/空白后按 `attr.localName` 校验）、外部 `<use>`、`<style>`/`style` 中的 `@import` 与外部 `url()`。
    5. **非零 / 负偏移 `viewBox` 精确白底（P0-1）**：解析 `viewBox` 四元组 `[minX, minY, vbW, vbH]`（`vbW > 0 && vbH > 0`，缺失则尝试 `width`/`height` 属性或回退 `0 0 800 400`），将 `minX, minY, w = Math.ceil(vbW), h = Math.ceil(vbH)` 作为基准，在 `<svg>` 首部插入：
       `<rect x="{minX}" y="{minY}" width="{w}" height="{h}" fill="#ffffff"/>`
       并设置 `xmlns="http://www.w3.org/2000/svg"`、`width="{w}"`、`height="{h}"`、移除冲突内联 `style`，序列化得到独立 `svgText`。
    6. **严格受控的 `effectiveScale`（P1-4）**：
       `const totalW = w + padding * 2, totalH = h + padding * 2;`
       `const effectiveScale = Math.min(scale, maxDim / Math.max(totalW, totalH));`（**无 0.25 越界下限**；若算得 `cw < 1 || ch < 1` 则标记 `ok: false`）。
       绘制白底 `<canvas>` 并经 `data:image/svg+xml;charset=utf-8,...` 导出 `canvas.toDataURL("image/png")`。
  - 浏览器命令参数：`--headless=new --disable-gpu --no-first-run --no-default-browser-check --user-data-dir=<tmp/profile> --virtual-time-budget=<budget_ms> --dump-dom <harness_uri>`；`budget_ms = min(60000, max(10000, 6000 + 2500 * len(items)))`；默认 `timeout_sec = min(180.0, max(30.0, 20.0 + 5.0 * len(items)))`。捕获 `subprocess.TimeoutExpired` / `OSError`，将受影响项标记 `ok: false` 返回而不抛异常。
- **Python 侧双端安全校验（P1-4）**：
  - 解析 `<pre id="vs-mmd-result">...</pre>` -> `html.unescape` -> `json.loads`。
  - **SVG XML 深度校验**（`_validate_sanitized_svg(svg_text)`）：拒绝含 `<!DOCTYPE` / `<!ENTITY`（防 XXE / 实体炸弹），用 `xml.etree.ElementTree.fromstring` 解析并全树检查：根 localname 为 `svg`，零禁止标签，零 `on*` 属性，零 `javascript:`/`data:`/`vbscript:` href（清洗控制字符后校验），零外部 `<use>`，零 `<style>`/`style` 中 `@import`/外部 `url()`。
  - **PNG 双步安全校验 + 240 DPI 封装**：
    1. `base64.b64decode` 校验。
    2. 打开 `BytesIO` #1：校验 `img.format == "PNG"`、`0 < w <= max_dim`、`0 < h <= max_dim`、`w * h <= max_dim * max_dim`，调用 `img.verify()`。
    3. 打开 `BytesIO` #2：`img.load()` 捕获 `_IMAGE_ERRORS`（含 `Image.DecompressionBombError`），并写出附带 `dpi=(dpi, dpi)`（默认 `240 DPI`）的清洁 PNG 字节（确保 Word/Pandoc 按清晰印刷尺寸排版）。

### 2.4 安全命名与原子落盘（`materialize_mermaid_assets`）
- 文件名 stem 派生：
  - 若块存在 `figure_asset_path`，先取 `Path(raw.replace("\\", "/")).stem`，经 `re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")` 净化（空串时回退 `block_id` 净化或 `f"fig_{block_index + 1:03d}"`）。
  - 派生 `<stem>_mermaid.png`（当 `write_png=True`）与 `<stem>_mermaid.svg`（当 `write_svg=True`）；同批次冲突自动追加 `_2` / `_3`。
- 所有写盘路径严格校验 `target.resolve().is_relative_to((output_dir / "assets").resolve())`，采用临时文件 + `os.replace`（含 Windows `PermissionError` 3 次重试）原子写入。

---

## 3. 导出函数签名与行为矩阵（`export/__init__.py`, `export/docx.py`, `export/markdown.py`）

### 3.1 统一选项解析与精确函数签名（P1-1, P1-5）
- 兼容 `ExportOptions` 基类与 `ExportConfig` 子类：
  - `effective_render_docx = render_mermaid if render_mermaid is not None else bool(getattr(options, "render_mermaid_for_docx", True))`
  - `effective_export_svg = render_mermaid_svg if render_mermaid_svg is not None else bool(getattr(options, "export_mermaid_svg", False))`
- **`render_markdown(...)`** 新增可选关键字参数（默认值保持 100% 向后兼容）：
  ```python
  def render_markdown(
      document: MergedDocument,
      options: ExportOptions,
      *,
      asset_names: dict[str, str] | None = None,
      mermaid_image_map: Mapping[int, str] | None = None,
      replace_crop_with_mermaid_image: bool = False,
  ) -> tuple[str, list[str]]:
  ```
  - 当 `mermaid_image_map` 包含当前块索引 `idx` 时：
    - `DiagramMode.MERMAID`：输出 `![alt](<mapped_path>)`（替代 ```` ```mermaid ```` 源码块）。
    - `DiagramMode.HYBRID`：若 `replace_crop_with_mermaid_image=True`（Word/Pandoc 专用），仅输出 `![alt](<mapped_path>)`（替代源码块与翻拍图）；若 `replace_crop_with_mermaid_image=False`（Markdown `--mermaid-svg` 模式），输出 `![alt](<mapped_path>)` + 原图裁剪链接。
    - `DiagramMode.CROP`：忽略 `mermaid_image_map`，仅输出原图裁剪。
- **`export_markdown(...)`** 新增可选关键字参数：
  - `render_mermaid_svg: bool | None = None`
  - `mermaid_svg_map: Mapping[int, str] | None = None`
  - `mermaid_renderer: MermaidRendererFn | None = None`
  - `sync_source_assets: bool = True`
  - 独立调用且 `effective_export_svg=True`、`mermaid_svg_map is None`、`options.diagram_mode != DiagramMode.CROP` 时，自动执行单次批量渲染并落盘 `.svg`。
- **`export_docx(...)`** 新增可选关键字参数：
  - `render_mermaid: bool | None = None`
  - `mermaid_png_map: Mapping[int, str] | None = None`
  - `mermaid_renderer: MermaidRendererFn | None = None`
  - `sync_source_assets: bool = True`
- **`export_document(...)`** 新增可选关键字参数与编排（单次同步 + 单次渲染 + 准确 `assets_count`）：
  ```python
  def export_document(
      doc: MergedDocument,
      output_dir: Path,
      options: ExportOptions,
      *,
      source_assets_dir: Path | None = None,
      render_mermaid: bool | None = None,
      render_mermaid_svg: bool | None = None,
      mermaid_renderer: MermaidRendererFn | None = None,
  ) -> ExportResult:
  ```
  1. 执行 **1 次** `sync_assets(source_assets_dir, output)`。
  2. 判断是否需要 PNG（含 `DOCX` 且 `effective_render_docx`）与 SVG（含 `MARKDOWN` 且 `effective_export_svg`），在 `options.diagram_mode != DiagramMode.CROP` 且需要任一产物时执行 **1 次**批量渲染并原子落盘至 `output/assets/`。
  3. 调用 `export_markdown(..., sync_source_assets=False, mermaid_svg_map=...)` 与 `export_docx(..., sync_source_assets=False, mermaid_png_map=...)`。
  4. `ExportArtifact.assets_count` 统一反映该格式导出完成后 `output / "assets"` 目录下的实际有效资产文件总数（含同步裁剪图 + 本次生成的 Mermaid PNG/SVG）。
  5. `_write_pandoc_input(...)` 对渲染失败的 `HYBRID`/`MERMAID` 块（即 `block_index` 不在 `mermaid_png_map` 且启用了渲染）严格遵循表 3.2：有原图裁剪则仅嵌入原图裁剪（不向 Word 倾倒源码块），无原图裁剪则降级保留源码块。

### 3.2 Word (`.docx`) 行为矩阵与防 SVG 泄漏规则（P0-2, P2-2）
| `diagram_mode` | `render_mermaid=True` 且渲染成功 | 渲染失败 / 无浏览器 / `render_mermaid=False` | 块无有效 Mermaid |
| :--- | :--- | :--- | :--- |
| **`HYBRID`**（默认） | 嵌入**高 DPI Mermaid PNG**（无源码块、不重复塞翻拍原图） | 记 warning；有原图裁剪则嵌入原图裁剪（`render_mermaid=False` 保留旧行为：源码+原图）；**无原图裁剪时降级保留 Mermaid 源码块**（绝不丢失图表） | 嵌入原图裁剪 PNG |
| **`MERMAID`** | 嵌入**高 DPI Mermaid PNG**（无源码块） | 记 warning；有原图裁剪则嵌入原图裁剪，无原图裁剪则保留 Mermaid 源码块 | 记 warning，降级嵌入原图裁剪 PNG |
| **`CROP`** | **不调用渲染器**，仅嵌入原图裁剪 PNG | 同左 | 嵌入原图裁剪 PNG |

- **Pandoc 防 `.svg` 泄漏硬规则（P0-2）**：
  - 只要文档包含任何有效 Mermaid 块且 `options.diagram_mode != DiagramMode.CROP`（或者 `effective_export_svg=True`、`mermaid_png_map` 非空），`export_docx` **一律通过 `_write_pandoc_input(doc, options, output, warnings, mermaid_png_map=...)` 生成独立的 `.docx` 专用 Pandoc 输入 Markdown**，严禁复用可能含 `.svg` 或源码块的外部 `markdown_path`！仅当文档无有效 Mermaid 块（或 `diagram_mode == CROP`）且 `markdown_path` 存在时才可直接复用 `markdown_path`。
- **`python-docx` 图片尺寸约束**：按原图宽高比缩放，限制 `width <= Inches(6.0)` 且 `height <= Inches(7.5)`（防止超高纵向流程图撑爆 Word 页面）。

---

## 4. 配置与 CLI 契约（`config.py`, `cli.py`, `pipeline.py`）

- `ExportConfig`（`src/video_scribe/config.py`，继承 `ExportOptions`）：
  - `render_mermaid_for_docx: bool = True`
  - `export_mermaid_svg: bool = False`
- CLI 选项（`video-scribe export` 与 `video-scribe revise`，**三态 `bool | None = None` 避免覆盖 YAML 配置并精准检测冲突**，P1-3）：
  - `--render-mermaid / --no-render-mermaid`（默认 `None`：继承 `ExportConfig.render_mermaid_for_docx`；显式传值则覆盖）
  - `--mermaid-svg / --no-mermaid-svg`（默认 `None`：继承 `ExportConfig.export_mermaid_svg`；显式传值则覆盖）
  - 在 `video-scribe revise --plan-only` 中，只要 `render_mermaid is not None` 或 `mermaid_svg is not None`，即报参数冲突并返回退出码 `2`。
