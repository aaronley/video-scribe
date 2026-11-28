# 06 · Phase 7.1 本地 OpenAI-Compatible 视觉后端契约（Local VLM Backend Contract）

> 文档状态：Locked v1.1 (Hydrogen APPROVED, 0 P0 / 0 P1)
> 发起人：Neon（主控架构师）
> 审查人：Hydrogen（独立冷上下文契约审查）

---

## 1. 目标与边界

打通本机 **RTX 5070 Ti (16 GB)** 等本地 GPU 视觉推理服务（Ollama / LM Studio / vLLM / llama.cpp）的零 API 成本接入，使 `video-scribe extract`、`resume`、`revise --vlm` 及边界仲裁（`SyncOpenAIBoundaryArbiter`）开箱支持本地模型，同时保持云端 OpenAI-Compatible 后端 100% 向后兼容。

### 严格不变量
- **零改动冻结核心契约**：不修改 `src/video_scribe/schemas/*` 与 `src/video_scribe/state/store.py`。
- **零重型依赖污染**：严禁在主 `pyproject.toml` 引入 PyTorch / PaddlePaddle / CUDA / Ollama Python SDK；全部通过现有轻量 `httpx` 客户端通信。
- **严格回环地址判定与凭据隔离（安全边界）**：
  - 仅当解析后的 `base_url` 合法、不含 `userinfo`（`username`/`password`）、`scheme in {"http", "https"}` 且主机名属于显式回环地址（`localhost`、`127.0.0.1`、`127.x.x.x`、`::1`）时才允许省略 `api_key`；远端端点与 `0.0.0.0` / `localhost.evil.com` 仍**严格要求非空 `api_key`**。
  - 当 `is_local_endpoint(config.base_url)` 且 `config.api_key` 为空时，`_effective_recognition_config()` **绝不回退读取环境中的云端 `OPENAI_API_KEY`**，防止把云端密钥误发给本机服务。
- **零密钥泄露**：任何日志、异常消息、`check-vlm --json` 输出、测试快照严禁打印 `api_key` 或 `Authorization` 头。
- **原始关键帧不可变**：VLM 编码前的 Phase 6 屏摄增强仅作用于内存 `PIL.Image` 副本，严禁修改磁盘上的 `work/<job_id>/keyframes/kf_*.png`。

---

## 2. 本地预设、分层配置与回环安全契约（`config.py` & `recognition/openai_vlm.py`）

### 2.1 支持的 `RecognitionConfig.provider` 与默认预设
支持 5 种 provider（`@field_validator("provider", mode="before")` 对字符串执行 `strip().lower()`，非字符串或未知值抛出 `ValidationError`）：

| `provider` | 默认 `base_url` | 默认 `model` | 默认 `batch_size_scroll` | 默认 `batch_size_page` | 默认 `concurrency` | 默认 `use_sequential_anchor` | 默认 `request_timeout_sec` | 默认 `image_detail` |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `openai_compatible`（默认） | `https://api.openai.com/v1` | `gpt-4o-mini` | `4` | `6` | `4` | `False` | `120.0` | `high` |
| `ollama` | `http://127.0.0.1:11434/v1` | `qwen2.5vl:7b` | `1` | `2` | `1` | `True` | `300.0` | `auto` |
| `lmstudio` | `http://127.0.0.1:1234/v1` | `qwen2.5-vl-7b-instruct` | `1` | `2` | `1` | `True` | `300.0` | `auto` |
| `vllm` | `http://127.0.0.1:8000/v1` | `Qwen/Qwen2.5-VL-7B-Instruct` | `2` | `2` | `2` | `False` | `300.0` | `auto` |
| `llama_cpp` | `http://127.0.0.1:8080/v1` | `local-vlm` | `1` | `2` | `1` | `True` | `300.0` | `omit` |

- **确定性分层合并（P1-1：`load_config` 统一接收 CLI 覆盖）**：
  ```python
  def load_config(
      config_path: Path | None = None,
      *,
      recognition_overrides: Mapping[str, Any] | None = None,
  ) -> AppConfig:
  ```
  合并顺序严格如下（彻底消除 `config/default.yaml` 盖掉本地预设的陷阱）：
  1. 分别读取 `default_yaml`（`config/default.yaml`）、`user_yaml`（用户 `--config`）、`env`（`EnvOverrides`）和 `cli_rec`（`recognition_overrides` 中非 `None` 项）。
  2. 解析最终生效 `final_provider`：`cli_rec.provider` > `env.vlm_provider` > `user_yaml.recognition.provider` > `default_yaml.recognition.provider` > `"openai_compatible"`（先归一化小写并校验，非法 provider 立即报配置错误）。
  3. 组装 `recognition` 基础层：
     - 从 `default_yaml.recognition` 起步；
     - 若 `final_provider != "openai_compatible"`（本地预设），先将 `PROVIDER_PRESETS[final_provider]` 覆写到该基础层（确保本地默认 `base_url` / `model` / `batch_size_*` / `concurrency` / `use_sequential_anchor` / `request_timeout_sec` / `image_detail` 正确生效，不被 `default.yaml` 中的云端默认值卡死）。
  4. 依次叠加显式用户层：`user_yaml.recognition` → `env`（`VIDEO_SCRIBE_VLM_*`）→ `cli_rec`（`--provider` / `--base-url` / `--model` / `--enhance`）。
  5. 若直接用 Python 代码构造 `RecognitionConfig(provider="ollama")`（未走 `load_config`），在 `@model_validator(mode="after")` 中对 `model_fields_set` 未显式设置的字段自动补齐 `PROVIDER_PRESETS[self.provider]` 默认值！

### 2.2 `RecognitionConfig` 新增字段（100% 向后兼容）
- `provider: Literal["openai_compatible", "ollama", "lmstudio", "vllm", "llama_cpp"] = "openai_compatible"`
- `image_detail: Literal["high", "low", "auto", "omit"] = "high"`（`"omit"` 时 `image_url` 对象不附带 `"detail"` 键）
- `photo_enhance: Literal["auto", "on", "off"] = "auto"`（复用 Phase 6 YAML 1.1 `on`/`off` 布尔归一化器；控制送入 VLM 前的内存屏摄增强）
- `EnvOverrides` 新增 `vlm_provider: str | None = None`（对应 `VIDEO_SCRIBE_VLM_PROVIDER`）。
- 附带即用配置模板：`config/local_ollama.yaml`（含 RTX 5070 Ti 16 GB 推荐模型与注释）。

### 2.3 回环判定与鉴权辅助函数（单一权威源，P2-1 / P2-3 / P2-4）
在 `src/video_scribe/recognition/openai_vlm.py` 提供纯函数：
- `is_local_endpoint(base_url: str) -> bool`：
  - 将 `urllib.parse.urlparse(base_url.strip())` 置于 `try/except ValueError` 保护内；
  - 拒绝非 `http`/`https` scheme、空 `hostname` 或含 `userinfo`（`parsed.username is not None or parsed.password is not None`）；
  - 当 `host.lower() == "localhost"` 时返回 `True`；否则尝试 `ipaddress.ip_address(host)`（捕获 `ValueError`），仅当 `.is_loopback` 为 `True`（覆盖 `127.0.0.1`、`127.x.x.x`、`::1`；排除 `0.0.0.0`）时返回 `True`；其他一律返回 `False`。
- `recognition_is_configured(config: RecognitionConfig) -> bool`：
  - `bool((config.api_key or "").strip()) or is_local_endpoint(config.base_url)`（绝不只看 `provider`，因此 `provider="ollama"` 配远端非回环 URL 仍要求 `api_key`！）。
- `build_auth_headers(config: RecognitionConfig) -> dict[str, str]`：
  - 基础 `{"Content-Type": "application/json"}`；仅当 `(config.api_key or "").strip()` 非空时添加 `"Authorization": f"Bearer {api_key}"`。
- **兼容既有测试（P2-4）**：保留 `OpenAIVLMRecognizer._ensure_api_key(self) -> str` 方法名：若 `api_key` 非空返回 `api_key`；若 `is_local_endpoint(self.config.base_url)` 返回 `""`；否则抛出原有 `VLMResponseError`。
- **四处统一接入**：`OpenAIVLMRecognizer`、`SyncOpenAIBoundaryArbiter`、`OpenAIBlockReviser`（`revision.py`）、`VideoScribePipeline`（`_effective_recognition_config` / `_build_recognizer` / `_build_stitcher` / `revise_with_vlm`）。
  - 在 `pipeline._effective_recognition_config()` 中：若 `is_local_endpoint(config.base_url)` 且 `config.api_key` 为空，**不**读取环境中的 `OPENAI_API_KEY`，直接保持 `api_key=""`。
- **本地端点零费用保护**：当 `is_local_endpoint(config.base_url)` 且未显式配置非零单价时，`cost_usd == 0.0`。

---

## 3. 本地小模型宽容 JSON 修复与内存增强契约（P1-2 / P1-3 / P1-4）

### 3.1 宽容 JSON 解码（`_decode_json_object` & `repair_json_text`，供 `revision.py` 复用）
1. **严格快速路径优先（P1-2）**：先对原始 `content.strip()` 执行完整严格 `json.loads(text)`；若直接解析成功为 `dict`（或在批识别路径中为 `list`），**立即返回，绝不触碰其中合法出现的 `<think>` 文本**！
2. **受控 `<think>` 清理**：仅当严格整段解析失败时，按以下顺序生成候选文本：
   - 剥离成对 `<think>...</think>`（忽略大小写、非贪婪匹配）；
   - 若残留未闭合 `<think>` 且其后存在 `{`（或 `[`），仅裁去首个 `{`（或 `[`）之前的前导思考前缀，绝不误删后面的 JSON 主体；
   - 收集围栏 ```` ```json ... ``` ```` 候选块与清理后全文候选。
3. **逐候选 `{` 偏移切片确定性修复（P1-3）**：
   - 先对每个候选尝试严格 `json.loads` / `raw_decode`；
   - 仅当严格解析失败时，**从每个候选的 `{` 偏移处切片 `candidate[start:]`（绝不从含前导散文引号的 index `0` 跑状态机！）**，执行单趟字符状态机修复 `repair_json_text(snippet)`：
     - 字符串外：移除 `]` / `}` 前紧邻的尾逗号（允许中间含空白）；
     - 字符串内：将原始未转义 `\n` / `\r` 转为 `\\n` / `\\r`；将非法单反斜杠（后随字符不在 `{"\"", "\\", "/", "b", "f", "n", "r", "t", "u"}`）或非法/截断 `\uXXXX`（后不足 4 位十六进制字符）补转为 `\\`，完好保留所有合法 JSON 转义。
   - 修复后用 `json.JSONDecoder().raw_decode(...)` 解析出首个 `dict`（或批识别路径支持 `list` -> `{"blocks": parsed}`）；仍失败则抛出 `VLMResponseError`。
4. **`revision.py` 复用**：`revision.py:_parse_json_object` 复用该清理与修复逻辑，并保持**严格仅接受 `dict`**（拒绝裸 JSON `list`），失败抛出 `RevisionError`。

### 3.2 VLM 内存图片增强、缩放与 `image_detail`（P1-4）
- `OpenAIVLMRecognizer._encode_image(image_path)` 与 `OpenAIBlockReviser` 图像编码：
  - 按 `config.photo_enhance`（`"auto" | "on" | "off"`）对内存中的 `PIL.Image` 调用 `enhance_pil_image(image, mode=config.photo_enhance)`，再按 `config.max_image_long_edge` 等比缩放并编码为 JPEG base64；**绝不修改磁盘上的原始关键帧文件**。
  - `image_url` 构造：`config.image_detail == "omit"` 时仅传 `{"url": data_uri}`，否则传 `{"url": data_uri, "detail": config.image_detail}`。
- **`--enhance` 联动（P1-4）**：`cli.py` 中 `extract` 与 `revise --vlm` 传入 `--enhance <auto|on|off>` 时，同步写入 `recognition_overrides["photo_enhance"]`（以及裁剪/导出配置），保证一次命令行参数同时控制送入 VLM 的增强与裁剪图增强。

---

## 4. 端点连通性体检与 CLI 契约（`cli.py` & `recognition/openai_vlm.py`）

### 4.1 端点健康检查（`check_vlm_endpoint`）与 CLI 命令 `video-scribe check-vlm`（P2-2）
```python
@dataclass(frozen=True, slots=True)
class VLMHealthCheck:
    provider: str
    base_url: str
    model: str
    is_local: bool
    configured: bool
    reachable: bool
    model_found: bool | None   # 不可达或服务端未返回模型列表时为 None
    available_models: list[str]  # 展示用截断至前 50 个
    latency_ms: float | None
    error: str | None = None
    hint: str | None = None
```
- 探测行为：
  - 先检查 `recognition_is_configured(config)`：若未配置（远端端点缺 `api_key`），直接零网络返回 `configured=False, reachable=False` + 明确 `hint`。
  - 使用 `with httpx.Client(timeout=httpx.Timeout(timeout_sec), headers=build_auth_headers(config), transport=transport) as client:` 发送 `GET <base_url.rstrip("/")>/models`。
  - 精确状态码映射：
    - `200`：解析 OpenAI `{"data": [{"id": "..."}]}` 或 Ollama `{"models": [{"name": "..."}]}` 全量模型 ID 列表；**先在完整全量列表上计算 `model_found`**（精确匹配，且当 `provider == "ollama"` 时双向兼容 `:latest`：`foo` 匹配 `foo:latest`，`foo:latest` 匹配 `foo`），再将 `available_models` 截断为前 50 项返回。
    - `401`/`403`：`reachable=True, configured=True, model_found=None, error="Authentication failed (HTTP 401/403)"`（绝不含 `api_key`！），附检查凭据 `hint`。
    - `404`：`reachable=True, model_found=None`（端点可达但未实现 `/models`），附提示；`>=500` 或网络/超时异常：`reachable=False` + 脱敏 `error` + 可执行启动提示（如 `ollama serve` / `ollama pull <model>`）。
- CLI 命令：`video-scribe check-vlm [OPTIONS]`
  - 选项：`--config / -c`、`--provider`、`--base-url`、`--model`、`--timeout`（默认 `10.0`）、`--json`。
  - **退出码与 `--json` 纯净度**：
    - 非法 `--provider` -> 错误写 `stderr_console`，退出码 `2`；
    - `--json` 模式下，**无论成功（退出码 `0`）还是失败（退出码 `1`），均向 `stdout` 输出完整合法 JSON**（绝不因失败吞掉 JSON 输出）；
    - 退出码 `0` 条件：`configured and reachable and (model_found is not False)`；否则退出码 `1`。

### 4.2 现有命令新增本地识别覆盖选项（`extract`、`resume`、`revise`）
- 三态可选参数（默认 `None`，传入时经 `load_config(..., recognition_overrides=...)` 统一分层解析）：
  - `--provider <openai_compatible|ollama|lmstudio|vllm|llama_cpp>`
  - `--base-url <url>`
  - `--model <model>`
- 冲突矩阵：
  - 非法 `--provider` -> 退出码 `2`；
  - `revise` 在非 `--vlm` 模式（`--plan-only` 或 `--apply-patch`）下传入 `--provider` / `--base-url` / `--model` -> 参数冲突，退出码 `2`！
