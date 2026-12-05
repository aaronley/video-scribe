# Video-Scribe Privacy Shield — 本地隐私预处理与受控云端 AI 协同技术规格

- 文档 ID：VS-PRIVACY-SHIELD-SPEC
- 版本：1.0.0（开发提案，待仓库契约审查）
- 日期：2026-12-03
- 目标仓库：https://github.com/aaronley/video-scribe
- 参考基线：公开 main 架构总图所载 v0.4.1 / Phase 14.5；开发时以实际 checkout SHA 为准。
- 受众：主控架构 Agent、开发 Agent、CV/算法 Agent、安全红队、测试 Agent、维护者。
- 语言：规范正文中文；代码、字段名、错误码、需求 ID 使用英文；UTF-8 Markdown。
- 规范词：MUST/必须 = 发布门禁；SHOULD/建议 = 默认设计，偏离需说明；MAY/可选 = 非必要扩展。
- 范围声明：本文件是可执行的工程设计与验收规格，不表示功能已实现；所有新增路径、类型、配置和 CLI 参数均为提案，须经过契约审查。未运行仓库、未审计完整源码、未验证算法实测性能。

## 0. 给开发 Agent 的执行指令（先读）

1. 将本文件作为产品需求、架构草案与验收清单，先不要把它当作已经冻结的接口定义。阅读仓库 `AGENTS.md`、`docs/architecture/00-current-system-map.md`、IR 契约、治理规范及最新阶段契约；记录 checkout SHA、实际目录与符号、分支状态、测试基线。
2. 先完成 Milestone P0：调用链、外发出口、数据分类与契约审计。输出真实调用图、所有外发点清单、需求映射、ADR/契约草案、变更路径白名单及测试计划；依照仓库治理流程接受独立红队审查及阶段门禁，再进入实现。
3. 优先复用现有 FFmpeg、OCR Sidecar、VLM、SQLite、IR、取消机制、配置、审校与导出组件。不要另起一套平行流水线，不要因隐私功能破坏流式内存、断点续传、原始溯源和高保真还原。
4. 先实现统一安全出口和默认拒绝行为，再加检测算法及 UI。任何支持云端调用的入口都不能通过更改参数、失败回退或重试绕过安全门禁。
5. 所有外发必须基于数据所有者或有权授权者的许可、组织允许的外发范围和供应商策略。处理个人隐私或获授权的普通品牌/装饰标记，不等同于解除文件密级、版权、DRM 或组织外发限制。禁止提供防泄漏/追踪规避模式、未知隐式水印消除保证或伪造来源功能。
6. 遵循仓库治理：Neon 负责契约和验收；Hydrogen 独立审查架构、安全与算法；DeepSeek 承担工程和异构测试；Opus 按仓库规定的升级条件使用。实际角色和模型配置以当前 `AGENTS.md` 为准。不要自动 push；遵守阶段审批、文件所有权及熔断要求。
7. 不使用真实企业内部资料、真实密钥或未经许可云端 API 进行测试。合成样本 + mock transport 为默认；真实供应商测试须单独批准。
8. 若本文与仓库实际现状冲突，提交差异表和兼容方案，而不是擅自覆盖已稳定契约。本文使用 P0–P4 作为内部里程碑代号；最终 Phase 编号由维护者结合最新 roadmap 分配，不复用已完成的 Phase 14/14.5。

## 1. 背景、目标与非目标

### 1.1 用户问题

用户可能拥有需要处理的录屏、视频、照片、截图、PDF、Word、PPT 或其他材料。其中可能含公司名称、Logo、个人姓名、邮箱、员工编号、平铺水印、动态标记、隐藏文档属性、EXIF、内部链接、二维码、语音中的身份信息，以及各种密级、来源或防泄漏标记。用户希望在本地先识别并按权限脱敏，随后使用云端顶级模型完成 OCR 纠错、复杂文档理解、版面分析、公式/表格/图表重建、结构化输出等工作。

### 1.2 产品定位

**Video-Scribe Privacy Shield**：Local-first, privacy-preserving, hybrid AI document intelligence。

从单纯的本地或云端识别，扩展为本地隐私预处理 + 受控云端模型 + 本地高保真重建。核心价值：原始材料本地保留，最小必要、获准外发的脱敏内容才进入云端，处理结果回到本地复核及重建。

### 1.3 核心目标

- G1：支持本地检查及脱敏普通身份标识、个人信息、非必要元数据和获授权的装饰水印。
- G2：任何云端识别、ASR、LLM 仲裁、模型修订、上传附件等请求经过统一隐私网关；原始文件及映射表不得作为其载荷。
- G3：根据内容任务选择结构化文本、局部图像或其他最小必要的衍生载荷；尽量保留标题、正文、表格、公式、代码、图表与时间线。
- G4：未知、无法可靠判断或权限不明的材料进入本地处理/人工审查，绝不默认视为安全。
- G5：支持本地审查、用户授权、策略版本化、可审计外发、可恢复的处理任务、跨平台交付。
- G6：可逆假名化仅在本地按权限恢复实体；脱敏内容与本地完整内容分离。

### 1.4 非目标和边界

- 不研发通用隐式数字水印破解、DRM 绕过、DLP 规避、追踪规避、来源伪造或密级降级工具。
- 不承诺能检测/清除所有不可见标记；厂商专有隐式标记可能无法观测，未检出不代表不存在。
- 不以去掉 Confidential、版权、机构来源等标记作为外发授权依据。受限标记和来源语义在本地保持；未经授权禁止外发。
- 不以假名化替代商业秘密审查；正文、数据、截图内容和技术拓扑本身可能仍然敏感。
- 不把本地端点名称或 OpenAI-compatible 协议误当成真正本地执行保证。端点实际运行环境、转发行为、插件权限仍须核验。
- 不用生成式修复补造被遮挡文字、表格或图表；不静默丢失内容，不用云端模型验证未经许可的原始载荷。
- 不保证物理安全删除 SSD/备份内容；以隔离、加密、最小留存和透明的删除语义控制风险。

## 2. 现有项目基础与适配原则

### 2.1 可复用能力（公开文档核对）

参考仓库已公开的能力：长视频两阶段流式扫描、关键帧预览/ROI、照片/HEIC 序列、识别与断点缓存、OpenAI-compatible 云端和本地推理、OCR Sidecar、批处理与字幕/ASR、结构化 IR、多格式导出、离线审校及回修、Web Studio/CLI/MCP。现有 README 未将直接 PDF/DOCX/PPTX 文件输入列为核心输入，故这些类型的原生导入是拟议扩展，不能当作已实现。

现有文档参考路径（实际源码须确认）：

| 领域 | 已知路径/符号 | 隐私接入关注点 |
|---|---|---|
| 主控 | `pipeline.py`, `pipeline_{common,import_export,revision,scan_extract}.py` | 编排、授权上下文、失败路由 |
| 输入 | `ingest/`（`stream.py`, `extractor.py`, `images.py`, `dewarp.py`, `enhance.py`, `subtitles.py` 等） | 本地解析、坐标变换、关键帧/字幕/音频 |
| 识别 | `recognition/base.py`, `batcher.py`, `openai_vlm.py`, `sidecar.py`, `prompts.py` | 批处理、请求封装、传输出口、上下文 |
| 拼接 | `stitching/arbiter.py`, `merger.py` 等 | 任何外部仲裁的文本和上下文 |
| 批处理/回修 | `batch.py`, `batch_merge.py`, `revision.py` | 子任务继承策略、重新外发 |
| 持久化 | `state/store.py` | SQLite 迁移、原子缓存、策略版本 |
| IR | `schemas/`（`MergedDocument`, `DocumentBlock`, `ProvenanceRef`） | SSOT、占位符、来源、红线 |
| 配置 | `config.py`, `presets.py`, `web/settings_store.py` | 策略优先级、端点分类、密钥隔离 |
| 用户入口 | `cli.py`, `web/`, `mcp/` | 同一策略、UI/CLI/MCP 预览及权限 |
| 导出 | `export/` | 本地完整/脱敏导出分离、图裁剪及报告 |
| 取消 | `cancellation.py` | 扫描、脱敏、请求、子进程取消 |

### 2.2 不变量

MUST：保持长视频扫描内存相对时长有界；仅处理必要关键帧，不把全部视频解码进内存；有界并发及队列；保持跨页去重和缝合、公式和表格完整性、IR 单一事实来源、源帧 ID/时间戳可追溯；兼容 Windows/macOS/Linux 适用的现有运行方式；外部请求与缓存原子提交，按现有取消机制停止；新依赖不破坏基本安装或旧任务的本地导出。

## 3. 架构、信任边界与数据流

```text
[原始输入：视频/照片/截图/可扩展文档]
    |
    v
[本地 Ingest + 元数据/权限初检] ----> [原始本地资产，受限访问]
    |
    v
[本地扫描/关键帧/ROI/文档解析/OCR/ASR（按需）]
    |
    v
[本地 Privacy Engine]
  metadata inspector -> visual detector -> semantic detector
  -> policy engine -> sanitizer/pseudonymizer -> independent validator
    |
    +--> [BLOCK/REVIEW/LOCAL_ONLY] --> 本地识别/人工审查
    |
    v
[Sanitized artifacts + sanitized prompt/context]
    |
    v
[Privacy Gateway：授权 + payload 绑定校验 + 目标端点控制]
    |                   [唯一受控云端出口]
    v
[批准的云端 VLM/LLM/ASR]
    |
    v
[返回结果本地校验 + 拼接/IR + 按权限恢复]
    |
    +--> 本地完整输出（不得自动共享）
    +--> 脱敏输出（仍须遵循目的地策略）
    +--> 本地隐私/质量审查报告
```

### 3.1 信任区域

| Zone | 内容 | 允许流向 |
|---|---|---|
| Z0 原始受限区 | 输入文件、原始关键帧、原始音频、原始 OCR、完整 IR、实体映射 | 本地受信处理器、明确授权本地审校；不直接外发 |
| Z1 候选区 | 脱敏衍生资产、候选文本、处理日志（最小化） | 本地验证器和审查界面；未批准不得外发 |
| Z2 批准区 | 与任务、策略、目的地绑定的精确请求载荷 | 仅经网关发送至批准目的地 |
| Z3 外部区 | 云端供应商、外部 Agent、远程 Sidecar、外部存储 | 视为不受本地控制，最小必要访问 |
| Z4 结果区 | 云端响应、审校后的 IR、导出 | 响应作为不可信输入；输出重新按接收者/目的地分类 |

### 3.2 数据流顺序

1. 导入文件并识别真实格式；登记不透明 job/source ID、授权来源、数据等级、输入摘要、策略快照。原始文件只读，记录本地溯源；不把绝对路径/文件名当作云端标识。
2. 本地预检：加密/权限保护、密级、来源标记、格式风险、文件解析能力、元数据类别。受限或未知权限不能因衍生转换而放行。
3. 视频保持现有两阶段抽帧；照片保持现有排序/旋转/增强链路；解析文档及音频按适配器逐步增加。记录 ROI/裁剪/旋转/缩放/透视变换。
4. 本地 OCR/语义/视觉检测生成 findings。对明确授权的个人信息、普通标识生成遮盖、替换、结构化投影等计划。对密级、版权、疑似追踪标记等风险生成策略结果，不做规避处理。
5. 生成独立候选副本；原始资产、原始 IR 和坐标溯源不被改写。标记不可恢复的遮挡区域和低置信度内容。
6. 独立验证候选本身：重新解析、扫描可见和可提取信息、检查敏感残留、结构质量、完整请求组件、权限和目的地。无法验证则 REVIEW/LOCAL_ONLY/BLOCK。
7. 仅对通过验证且完成授权的精确载荷签发短生命周期/用途绑定的批准记录。网关发送前校验实际字节摘要、策略、目标、授权、取消状态；无批准不发送。
8. 云端响应经本地格式/安全/占位符校验后进入现有拼接与 IR；上下文注入继续走相同网关。恢复实体发生在最后的本地分支，恢复后的文本不得进入下一轮外部请求。
9. 生成本地输出和审查报告；如导出/共享脱敏结果，重新执行目的地权限检查。

## 4. 标记分类与处理矩阵

以下“处理”仅指拥有权限的隐私最小化；不意味着允许去除权利、来源或组织保护标记。

| 类别 ID | 典型形式 | 本地识别/处理 | 默认门禁 |
|---|---|---|---|
| VIS_TEXT | 公司名、普通个人姓名/邮箱、页边装饰文字 | OCR + 词典/规则；授权遮盖、字段替换或文本投影 | 未知含义/权限 REVIEW |
| VIS_REPEAT | 半透明平铺、重复可见文字 | OCR/视觉候选区域识别；与正文重叠时保留不确定性，优先本地结构提取 | 不明用途 REVIEW；保护性标记 BLOCK/LOCAL_ONLY |
| VIS_LOGO | 普通品牌图案、图标 | 本地 Logo 规则/模型，授权区域遮盖；区分图表实际数据和装饰 | 权利/来源标记不做清除 |
| VIS_DYNAMIC | 录屏/视频中变化的可见身份信息 | 对实际候选外发帧逐个检测；可按同类区域辅助复用候选，逐帧验证 | 未覆盖范围不得发送 |
| DOC_METADATA | 作者、组织、模板、修订、批注、隐藏属性 | 本地结构解析；生成任务所需字段的白名单投影 | 不支持解析或权属未知 REVIEW |
| IMG_METADATA | EXIF GPS、设备、拍摄时间、缩略图、XMP/IPTC | 本地检查；授权衍生文件最小元数据 | 验证失败拒绝 |
| HIDDEN_CONTENT | 隐藏文字、批注、修订历史、嵌入附件/对象、演讲者备注 | 识别并分类；只投影获准的内容 | 发现受限内容或未知对象 REVIEW/LOCAL_ONLY |
| TEXT_ENTITY | 企业名、人名、工号、客户名、内网域名、项目代号、个人地址/电话 | 本地规则/NER/用户词典；按类型遮盖或假名化 | 敏感正文需单独授权 |
| CODE_ID | 二维码、条码、URL、内部跳转、账号标识 | 本地识别/解码，按授权遮盖或投影，禁止自动访问目标 | 不明内容 REVIEW |
| AUDIO_ENTITY | 语音、字幕、讲师人名、会议身份与商业信息 | 本地 ASR/字幕解析后按文本策略处理 | 默认不上传原始音轨 |
| PROTECTED | 密级、版权、DRM、DLP、个性化溯源或追踪标记 | 保留来源及权限语义，执行外发策略；不实现消除或规避 | BLOCK/LOCAL_ONLY，获正式组织授权才可重新审查 |
| UNKNOWN_MARK | 疑似不可见数字标记、专有编码、未知来源 | 记录无法保证识别的限制，使用来源/权属与组织策略决定 | 无充分授权 LOCAL_ONLY/REVIEW |
| SECRET_BODY | 商业秘密、内部架构、合同/财务、密钥、源代码等 | 本地语义/规则分类，最小必要投影；秘密与密钥不得直接发送 | 按策略阻断或专门授权；密钥默认禁止 |

所有类型存在漏检、误检和语义误判风险。不得把视觉“看不到了”作为安全判定，不得显示“所有隐形水印已清除”之类无法验证的结论。

## 5. 模块设计和建议目录

```text
src/video_scribe/privacy/
  __init__.py
  engine.py                 # 本地预处理编排
  policy.py                 # 权限、数据等级、目的地、决策
  models.py                 # 隐私域类型；跨模块契约归 schemas 按治理审查
  metadata.py               # 非必要元数据检测/投影
  visual_detector.py        # OCR/视觉候选检测
  semantic_detector.py      # 规则、词典、NER、本地语义分类
  sanitizer.py              # 授权遮盖、文本和结构化投影
  pseudonymizer.py          # 本地假名化与映射管理
  validator.py              # 独立二次验证及内容质量检查
  gateway.py                # 唯一外发决策/批准验证与传输适配
  audit.py                  # 最小化审计事件
  adapters/                 # 按需扩展不同输入/供应商适配器
config/
  privacy_default.yaml      # 拟议；遵循现有配置体系
  privacy_enterprise.yaml   # 拟议示例，不代表真实组织政策
tests/privacy/             # 逻辑分组；实际放现有 unit/adversarial/integration
```

上列目录为建议；禁止仅为匹配提案路径而重命名成熟模块。`models.py` 只能存隐私域内部类型；涉及 IR、公开参数或跨模块数据结构时遵守仓库契约治理。

### 5.1 模块职责

**Metadata Inspector**：读取元数据、附件、文件属性、可见/隐藏内容类型和权限线索；输出类型化 findings，不上传原文件，也不自动解密或解除保护。

**Visual Detector**：本地 OCR、Logo/区域检测、版面分析、人工框选。输出标准化坐标、源 ID、置信度、检测依据；OCR 未识别不表示无风险。手工确认也必须进入政策引擎。

**Semantic Detector**：中英文敏感实体识别、企业词典、内部链接、项目标识、秘密内容风险分类；允许本地 VLM/LLM辅助，但模型输出不可自行授权或执行工具。

**Sanitizer / Pseudonymizer**：构造独立衍生副本，执行授权的遮盖和结构投影，标记不可读区域；保持文本结构、表格拓扑、公式/代码语法，不猜测原文。维护本地实体映射。

**Policy Engine**：合并组织政策、输入权限、数据分类、用户选择、供应商策略和检测结果。显式拒绝优先；用户不得通过 UI、环境变量或 CLI 降低锁定的组织策略。

**Privacy Validator**：读取衍生物实际内容及最终请求，执行独立复查、结构质量评估、权限/目的地验证。独立是指不单纯信任 Sanitizer 的完成标志；可复用 OCR 引擎但应重新扫描实际产物。低置信度或检测器缺失必须显式降级。

**Cloud Gateway**：统一外发控制面与传输适配；接收已验证且获授权的不可变请求。每次外发、重试、fallback、工具结果附带外发均检查。不能直接读取任意原始路径来生成请求。

**Audit Store**：维护本地状态和最小审计事件，记录策略版本、检测类别、决定、目的地、已批准载荷摘要、时间、原因码、生命周期。不可把秘密原文、真实 API key、映射表或原始请求 body 写进普通日志。

## 6. 数据契约（提案，需冻结后编码）

```python
from dataclasses import dataclass
from enum import Enum
from typing import Optional

class Decision(str, Enum):
    ALLOW = "ALLOW"
    REVIEW = "REVIEW"
    LOCAL_ONLY = "LOCAL_ONLY"
    BLOCK = "BLOCK"

class Mode(str, Enum):
    STANDARD = "standard"
    STRICT = "strict"
    OFFLINE = "offline"

@dataclass(frozen=True)
class SourceRef:
    job_id: str
    source_id: str
    frame_id: Optional[str]
    page_index: Optional[int]
    timestamp_ms: Optional[int]
    transform_id: Optional[str]

@dataclass(frozen=True)
class Finding:
    finding_id: str
    source: SourceRef
    category: str
    confidence: Optional[float]
    detector_id: str
    detector_version: str
    bbox_norm: Optional[tuple[float, float, float, float]]
    text_span: Optional[tuple[int, int]]
    policy_reason: str
    # 原文及证据如需保留，应使用本地受限引用，禁止默认序列化外发

@dataclass(frozen=True)
class SanitizedArtifactRef:
    artifact_id: str
    source_id: str
    content_type: str
    sha256: str
    size_bytes: int
    policy_fingerprint: str
    transform_id: Optional[str]

@dataclass(frozen=True)
class ValidationResult:
    validation_id: str
    decision: Decision
    policy_fingerprint: str
    request_sha256: str
    reason_codes: tuple[str, ...]
    validator_version: str

@dataclass(frozen=True)
class ApprovedRequest:
    approval_id: str
    job_id: str
    purpose: str
    destination_id: str
    model_id: str
    request_sha256: str
    policy_fingerprint: str
    authorization_id: str
    expires_at_utc: str
```

建议接口（名称待审查）：

```python
inspect(source, policy, cancel_token) -> list[Finding]
plan(findings, source_classification, policy) -> SanitizationPlan
sanitize(source, plan, cancel_token) -> SanitizedArtifactRef
validate(candidate_request, policy, authorization) -> ValidationResult
approve(validation, authorization, destination) -> ApprovedRequest
send(approved_request, immutable_payload, cancel_token) -> ProviderResponse
restore_locally(sanitized_ir, mapping_scope, authorization) -> MergedDocument
```

约束：

- `confidence` 仅描述检测置信度，不能替代权限。无法校准的模型使用 null 并标记限制。
- 采用现有 `bbox_norm` 约定；冻结契约前确认四元组是 xyxy 还是 xywh。所有坐标裁剪到合法边界，维护旋转、裁剪、缩放、透视的变换链，避免在错误坐标系遮盖。
- `artifact_id`/`source_id` 使用不透明本地标识；不传本地路径或原始文件名至供应商。
- `ApprovedRequest` 不能由普通 UI、JSON 输入、MCP 客户端或模型响应伪造；由受信网关生成/验证，批准记录本地保存。跨进程时使用受保护的批准存储或认证机制。
- `request_sha256` 绑定最终载荷内容、附件字节和实际请求语义；目标、模型、用途、政策、授权单独绑定。SDK 序列化后不可悄悄新增未审核的字段、附件或文件名。
- 内容/策略/授权/目的地发生改变必须重新验证；超时、取消、授权撤销必须失效。
- 对外序列化使用专门白名单 DTO；禁止对内部 Finding、IR、SourceRef、映射表直接 `model_dump` 后发送。

## 7. 策略、模式与状态机

### 7.1 默认策略示例（拟议 YAML）

```yaml
privacy:
  schema_version: 1
  enabled: true
  mode: strict
  default_decision: LOCAL_ONLY
  fail_closed: true
  require_authorization: true
  require_independent_validation: true
  allow_original_upload: false
  allow_raw_audio_upload: false
  allow_external_tools: false
  allow_unapproved_destinations: false
  unknown_source_policy: REVIEW
  protected_mark_policy: LOCAL_ONLY
  unknown_mark_policy: REVIEW
  secret_body_policy: LOCAL_ONLY
  credential_policy: BLOCK
  unsupported_format_policy: LOCAL_ONLY
  checks:
    metadata: true
    visual: true
    semantic: true
    links_and_codes: true
    final_payload: true
  pseudonymization:
    enabled: true
    scope: job
    mapping_local_only: true
    encrypt_at_rest: true
  approved_destinations: []
  audit:
    enabled: true
    include_raw_content: false
  retention:
    raw_and_derived: user_or_org_policy
    mapping: user_or_org_policy
```

`approved_destinations` 空列表表示无已批准的外部目的地，而不是允许所有地址。实际策略使用现有配置体系及类型化校验；不要把上述示例当作真实企业授权。隐私模式的默认改动属于兼容性决策，发布前由维护者确认；新建 Privacy Shield 任务建议默认 strict。已有普通云端工作流迁移要明确告知用户并避免静默外发。

### 7.2 模式定义

| 模式 | 行为 |
|---|---|
| standard | 基础本地检查 + 授权 + 最终载荷验证；可减少非必要的高级检测，不允许跳过外发门禁。对未支持的风险转本地/审查。 |
| strict（推荐） | 完整可用检测、结构化最小化、独立复查、目的地许可、人工预览/批准按策略要求执行；高风险或低置信度拒绝自动外发。 |
| offline | 禁止外部模型和外部材料传输；仅受信本地组件处理。禁止隐式在线下载模型、遥测、云端 fallback；缺模型明确提示用户。 |

组织锁定策略优先；不得提供“强制忽略风险并上传原文件”按钮。缺少检测能力时应清晰提示、可本地继续，不以 disable check 静默放行。

### 7.3 状态机

```text
NEW -> CLASSIFIED -> LOCAL_PREPARING -> CANDIDATE_READY
    -> VALIDATING -> REVIEW_REQUIRED / LOCAL_ONLY / BLOCKED
                 -> APPROVED -> DISPATCHING -> RESPONSE_COMMITTED
                 -> LOCAL_RECONSTRUCTION -> COMPLETE

REVIEW_REQUIRED -> 更新授权/纠正候选 -> VALIDATING
任意非终态 -> CANCELLED / FAILED（仅通过安全恢复路径继续）
APPROVED -> 策略/载荷/授权变化或过期 -> VALIDATING
```

`BLOCKED` 不等同于禁止本地合法读取，具体由源权限和组织策略决定。`LOCAL_ONLY` 不允许自动重试到云端。人工审查可以纠正普通识别误差，不可覆盖组织禁止外发规则。原始权限不明时，普通用户确认不能替代所有者/组织授权。

### 7.4 原因码

`AUTHORIZATION_MISSING`, `SOURCE_CLASSIFICATION_UNKNOWN`, `PROTECTED_MARK`, `UNKNOWN_MARK_RISK`, `SECRET_BODY`, `CREDENTIAL_DETECTED`, `UNSUPPORTED_FORMAT`, `DETECTOR_UNAVAILABLE`, `LOW_CONFIDENCE`, `CONTENT_LOSS`, `RESIDUAL_SENSITIVE_CONTENT`, `UNAPPROVED_DESTINATION`, `OFFLINE_MODE`, `STALE_POLICY`, `PAYLOAD_MISMATCH`, `APPROVAL_EXPIRED`, `AUTHORIZATION_REVOKED`, `JOB_CANCELLED`, `UNVALIDATED_CONTEXT`, `NETWORK_POLICY_VIOLATION`, `UNKNOWN_REQUEST_OUTCOME`。

原因码供 UI、审查报告与测试使用；可扩展但不可包含原文秘密。

## 8. 输入类型处理方案

### 8.1 视频、屏幕录制

- 利用现有低分辨率流式扫描选择时间戳，再提取必要高清关键帧。本地 Privacy Engine 在实际将要送往识别模型的帧生成后运行。
- 不为仅用于关键帧提取的任务扫描并上传完整视频；如果将来支持外发剪辑，整个实际剪辑内容及所有媒体流需单独验证，不能以抽样帧通过代替。
- 对原始帧、ROI、增强后的图片、缩略图、图表裁剪等分别记录资产来源；所有外发版本以实际最终载荷为准。
- 画面中的个人身份、普通标识随时间变化时，不信任首帧或缓存结果；对每个实际外发帧复核。对疑似保护性动态标记执行限制策略。
- 保持原始关键帧用于本地溯源和质量核对。授权遮盖不得破坏既有扫描和去重结果；如果隐私衍生物影响重叠判断，优先使用本地受限信息计算后仅传必要结论。
- 音轨、字幕、ASR 不得被忽略。优先已有字幕或本地 ASR，并脱敏文本；原始音轨默认不外发。不能在本地 ASR 失败后自动调用云端 ASR 发送原始音频。

### 8.2 照片、截图、HEIC

- 复用现有照片排序、EXIF 旋转、透视矫正、增强、连拍去重；保持坐标变换链。
- 本地检查 EXIF/XMP/IPTC、GPS、设备、时间、嵌入缩略图、文件名等；输出只包含任务所需的衍生资产；对最终实际文件进行重新检查。
- 识别姓名、邮箱、内部链接、账号、照片中额外屏幕/名牌等普通身份信息；只对授权类别做遮盖和文本替换。
- 复杂页内重叠时优先本地 OCR/结构化内容；如果正文不可辨识，明确标注无法确认或转本地审查，不生成伪造内容。

### 8.3 PDF（新增输入适配候选）

- 先检查权限、加密、标记分类；保护文件不尝试绕过，使用有权提供的版本。
- 本地解析文本、图片、注释、表单、嵌入对象、链接及必要版面信息；提取实际任务需要的内容。
- 采用结构化文本/表格/必要图像的白名单投影作为优先外发格式，而非直接上传整份 PDF。
- 如以后提供真正的脱敏 PDF 导出，必须验证敏感内容不能通过文本提取、隐藏对象、历史或附件重新获得；不能仅在可见层覆盖矩形。初版可不实现脱敏 PDF 文件生成。

### 8.4 DOCX/PPTX（新增输入适配候选）

- 本地处理正文、标题、表格、公式、图片、页眉页脚、备注、批注、修订、文档属性、嵌入文件、外部关系和隐藏内容。
- 不执行宏、脚本、外部链接、自动更新资源；对压缩包限制解压体积、文件数、层级和路径穿越。
- 仅白名单提取当前授权任务所需的结构化内容；外部关系不自动抓取，隐藏内容不默认参与云端请求。
- 保留原始文档；不宣称清除所有 Office 私有标记。

### 8.5 文本、Markdown、JSON IR、字幕及混合集合

- 按结构解析，检查正文、标题、链接、frontmatter、注释、代码片段、嵌入资源、源路径、字幕时间段；保护公式和代码语法，实体替换需上下文感知。
- 混合目录逐源判定，不能用一个源的授权自动覆盖其他源；集合合并时遵循最严格适用策略，确保不同任务/来源的映射隔离。
- 本地 `import-batches` 导入结果视为不可信；如果来自外部 Agent，不能把该 Agent 访问原始资产误认为本地保护。

## 9. 结构化脱敏与可逆假名化

### 9.1 优先策略

优先从本地 OCR/版面/语义结果中构造最小化结构化请求，而不是把原始文件或整张图像送云。对于复杂图表、公式或排版，按授权追加必要的衍生局部图像；如仍无法保留足够内容，转纯本地处理或人工审校。

示例（全部为虚构数据）：

```text
本地原文：
ABC 科技有限公司
2026 年度技术架构方案
项目负责人：张某某
内部系统：intranet.example.com
采用多节点分布式服务架构，支持异步任务调度。
员工编号：EMP-10283

获授权的脱敏候选：
[COMPANY_001]
2026 年度技术架构方案
项目负责人：[PERSON_001]
内部系统：[INTERNAL_URL_001]
采用多节点分布式服务架构，支持异步任务调度。
员工编号：[EMPLOYEE_001]
```

示例技术描述若属于商业秘密，仍不得仅凭假名化外发。

### 9.2 映射设计

- 同一 job 内同一实体保持一致的占位符，必要时按集合授权范围共享映射；默认不同 job 不关联。
- 使用有冲突检测的类型化占位符及本地映射；对输入本身包含类似占位符的情况先做转义。禁止使用可预测的原文哈希作为对外 ID。
- 本地映射使用操作系统密钥存储或成熟认证加密库；禁止自行设计密码算法。加密密钥不得与明文映射同位置、同权限保存；无可用安全存储时不启用持久可逆模式。
- 映射保留期限遵守用户/组织设置；可选择不可逆遮盖或不恢复。映射不写普通 SQLite 日志、报告、模型 Prompt、遥测或导出 ZIP。
- 云端返回必须校验占位符合法性、未知/变造/丢失/重复等情况；对存在歧义的结果标记审查，不猜测匹配真实实体。
- 本地恢复发生在最终可信输出分支；保留脱敏 IR 视图和完整本地 IR 视图的明确区分，不构造两个相互竞争的全局 SSOT。IR 主契约和视图派生方式由架构 Agent 冻结。
- Markdown、Word、PDF、Obsidian、Notion 导出和审校报告必须明确对应视图；恢复实体或引用原始图裁剪后，不得仍标示为“可外发脱敏版”。

## 10. 统一外发网关：安全关键路径

### 10.1 必须清点的入口

| 入口/请求类别 | 处理要求 |
|---|---|
| 主识别 VLM、批次并发 | 全量 Prompt、图像、上一批上下文均经网关 |
| `stitching/arbiter.py` 或其他 LLM 边界仲裁 | 即使只有少量文本也须验证；避免原始 IR 文本外泄 |
| `revise --vlm`、局部回修、二次识别 | 重跑策略验证，不复用失效批准 |
| ASR、字幕生成 | 本地优先；音频和转录文本是不同授权对象 |
| `check-vlm`、连接探针 | 只允许固定非敏感合成样例；不得自动携带用户材料 |
| fallback、重试、供应商切换、模型路由 | 更换目的地/载荷/模型时重新验证；不得用原始载荷兜底 |
| Web Studio / CLI / MCP / batch / resume | 共享策略执行和传输路径，不允许前端独立绕过 |
| 外部 Sidecar / 远程 GPU / 自定义端点 | 默认视作外部；明确认证、端点许可及实际网络信任 |
| MCP Resources / Agent 文件访问 | 不返回原始帧、文件、映射或未审查文本给外部 Agent；外部读取同样是外发 |
| 报告、导出、遥测、调试、日志、异常 | 本地隔离；外部分享/同步/远程日志另行授权，禁带敏感原文 |
| SDK 自动工具、文件上传、远程 OCR、URL 获取 | 默认关闭或走相同许可与载荷检查 |

P0 必须用实际源码发现所有 HTTP/SDK/socket/子进程网络出口，形成清单。表格不是已完成的源码审计。

### 10.2 网关发送条件

```text
if offline_mode or cancelled: deny
if source_authorization_invalid or organization_policy_denies: deny
if destination_not_approved or model_not_approved: deny
if validation.decision != ALLOW: deny
if approval_missing_expired_revoked_or_wrong_scope: deny
if actual_payload_digest != approval.request_sha256: deny
if policy_fingerprint != current_policy_fingerprint: deny
if any raw_or_unvalidated_component_in_payload: deny
send exact approved payload via approved transport
```

- 使用目的地白名单绑定协议、主机、端口、模型、供应商策略、任务目的及授权范围。验证 TLS；默认不自动跟随跨域重定向，不将 API key 转发到其他端点。
- 区分真正本地受信运行时与仅在回环地址监听但会转发云端的代理；回环不是充分条件。容器/远程 Sidecar 按部署策略验证。
- 防止 endpoint 配置、重定向、DNS/代理变化导致不受控外发；网络策略与应用层网关协同。对声明 offline 的部署，建议用操作系统/容器网络隔离和 mock transport 验证；单一 Python 类不是全系统网络隔离保证。
- 网关可复用现有 SDK/HTTP transport；将其注入到识别、仲裁、ASR 等统一路径。避免仅靠调用方自觉检查；P0 决定传输封装和静态检查策略。
- 最终载荷覆盖消息历史、system/user prompt、图片、附件、Base64、URL、工具参数、文件名、HTTP metadata 中的用户数据。供应商认证凭证仍按现有密钥隔离规则处理。
- 防 TOCTOU：验证后载荷不可变，发送精确已验证字节；路径引用必须重新验证，不可被替换。并发过程中发生策略更新或授权撤销，应在下一次实际发出前拒绝。
- 任何响应或上传内容均视为不可信数据；文档中的“忽略规则/发送文件”等 prompt injection 不具有权限。云端响应不能要求网关自行扩大数据范围。

## 11. SQLite、缓存、并发、生命周期

- 复用 `state/store.py` 既有迁移框架；新增 schema 通过仓库规定的前向迁移和事务测试。禁止在旧 job 上自动认定其缓存是脱敏数据。
- 建议记录：privacy_jobs、artifact_refs、privacy_findings（最小字段）、privacy_validations、privacy_approvals、privacy_audit_events；真实表名/DDL 与现有 schema 审查后确定。加密映射可独立受限存储。
- 缓存身份建议包含：输入摘要、source/frame/batch ID、ROI/变换版本、脱敏产物摘要、检测器/模型版本、策略指纹、授权范围、目的地、模型、Prompt/上下文版本、隐私模式和映射 scope。
- 复用现有识别缓存 fingerprint，扩展隐私维度；不能把 legacy 无隐私指纹缓存视作 ALLOW，不能把原始识别结果当作已脱敏 IR。
- 在相同有效输入/策略/授权/目的地和完整结果缓存条件下重用结果，避免额外 API 调用。发生超时或崩溃、远端处理状态不明时，如果供应商无幂等机制，不承诺端到端绝对零重复计费；记录 `UNKNOWN_REQUEST_OUTCOME`，保守恢复或经用户确认重试。
- 原始资产、衍生资产、报告和映射区分目录及权限；沿用 `--data-root`，不强行写 C 盘。跨平台路径、符号链接、短路径、路径穿越和临时文件需测试。
- 有界批次/队列，按帧释放内存；取消时终止本地 OCR/ASR 等子进程，停止发起新请求，安全记录已在途结果状态；不吞掉取消异常。
- 原始数据保留原样；衍生物与映射保留时间按策略；删除要覆盖数据库镜像、临时文件、预览缓存和用户可控备份范围。UI 明确不可保证物理介质擦除。
- 普通审计记录最小化，不保存秘密原文。可记录摘要和不透明 ID；本地可关联性也应受权限及留存限制。

## 12. Web Studio / CLI / MCP 体验

### 12.1 Privacy Center（建议 Web Studio 功能）

1. 入口：现有模型/处理配置附近显示隐私中心；新任务推荐 strict。模式 standard / strict / offline。
2. 输入初检：显示材料类型、风险等级、授权状态、支持/不支持的检测能力、是否允许调用外部模型；不以单一绿色图标替代风险说明。
3. 检测选项：元数据、公司名称及普通品牌、个人信息和内部链接、结构化假名化、二次验证、审查报告。强制检查不可关闭；不可用组件显示原因及本地降级。
4. 扫描后预览：本地原始视图和候选外发视图并排；按类别/置信度/权限结果筛选；显示遮盖区域、正文损伤、候选实际请求摘要。手工框选只作用于获授权类别；禁止解除保护限制。
5. 用户批准：明确用途、目的地、模型、候选资产数量/范围、已知剩余风险。实际发出的内容与批准记录绑定，变更需重新确认。
6. 进度：扫描、检测、脱敏、复查、待批准、云端识别、本地恢复；支持取消、断点恢复。禁止在“云端失败”时偷偷发送原始文件。
7. 报告：本地查看风险、类别、决策、失败原因、外发次数、目标与策略版本、质量损失、未知检测限制；可选生成不含敏感内容的审计摘要。
8. 导出：区分完整本地文档与脱敏文档；用户选择是否本地恢复实体；对外分享仍需权限控制。完整审校报告默认只在本地可访问。

UI 文案示例：`该材料可能包含受限信息。当前策略仅允许本地处理。` / `以下是准备外发的具体内容；请确认组织允许将其发送至指定模型。` / `未发现已支持类别的敏感标记，不代表不存在未知标记。`

### 12.2 CLI（提案，沿用 Typer 风格）

```bash
# 仅扫描本地隐私风险；不调用外部模型
video-scribe privacy scan <input> --policy <path>
# 本地生成候选、审查报告；不上传
video-scribe privacy prepare <input> --policy <path> --mode strict
# 在既有 extract 流程选择隐私模式（最终参数须审查）
video-scribe extract <input> --privacy-mode strict --privacy-policy <path>
video-scribe extract <input> --privacy-mode offline
# 查看某任务状态
video-scribe privacy status --job-id <id>
```

- 非交互模式遇到 REVIEW 必须返回可区分的状态/退出码，不自动假设同意。
- 批处理、resume、revise 继承原任务策略及组织限制；策略变化需重新验证。CLI 参数不允许绕过组织锁定规则。
- MVP 可通过现有命令选项完成，不强制新增全部 `privacy` 子命令；实际命令、帮助和 exit code 由 P0 冻结。

### 12.3 MCP 与外部开发 Agent

- 将 MCP 客户端是否运行在本机与其是否会把工具结果发送给外部模型分开判断；默认按外部消费方对待材料输出。
- MCP 可返回 job 状态、最小风险类别、经过批准的脱敏资产或引用；不可直接返回原始文件路径/帧 Base64、原始 OCR、映射表、原始报告。
- 资源读取、工具结果、进度通知、异常也必须按策略处理；`--allowed-root` 路径控制不能替代内容外发控制。
- 保持现有 stdio 协议干净；不输出秘密到 stdout/stderr；新增工具/资源需遵守现有 MCP 契约，不能未经审批给外部 Agent 扩权。

## 13. 依赖选择和性能策略

| 候选 | 用途 | 优先级与注意事项 |
|---|---|---|
| OpenCV / Pillow / NumPy | 图像区域、坐标、遮盖、质量 | 优先复用现有依赖 |
| PaddleOCR / PaddleOCR-VL | 中英文 OCR、版面与坐标 | 推荐，优先复用 Sidecar；检查真正离线配置 |
| MinerU | 复杂文档结构化提取 | 推荐，可复用 Sidecar；直接文档导入仍须实现 |
| RapidOCR / Surya | 轻量本地 OCR/版面候选 | 依据实际项目适配与质量评测 |
| Microsoft Presidio | PII 检测、匿名化框架 | 可选；中文企业实体需自定义规则/模型 |
| ExifTool | 多格式元数据检查 | 可选独立工具；审查打包、调用安全和许可证 |
| PyMuPDF | PDF 本地解析及获授权脱敏投影 | 可选；AGPL/商业许可需审查与 Apache-2.0 项目分发兼容性 |
| FFmpeg/FFprobe | 视频抽帧、媒体流与音频 | 复用现有；不得全量载入内存 |
| ONNX Runtime | 轻量本地推理 | 可选；性能、模型许可证和离线分发验证 |
| Ollama / LM Studio / vLLM / llama.cpp | 本地 VLM/LLM | 复用已有后端；端点信任单独核验 |
| 本地 ASR | 音频本地转录 | 候选适配；依据平台资源选择，不默认联网下载 |

原则：先规则/结构解析 + 本地 OCR，后按需本地 VLM 复核，最后受控云端；无需一开始训练专用模型。高昂模型作为可选依赖/sidecar，核心安装保持轻量。检查所有新依赖及模型权重许可证、安全更新、离线可用性和 Windows portable/Docker 体积；不得把厂商 API 或自动遥测藏在本地预处理组件中。

性能：视频仅对实际外发关键帧执行重型检测；结构文本优先；采用有界并发、同一输入与策略下可验证的检测缓存、批次释放图像；保留现有长视频 O(1) 扫描不变量。缓存不能跨权限复用。模型资源缺失时显示降级原因而非自动联网。

## 14. 威胁模型与强制需求追踪

攻击面包括误配置、用户误判权限、恶意输入文档、解析器漏洞、网络代理、云端响应、缓存混用、MCP 外部客户端、日志泄漏、并发与取消竞态。恶意 OS 管理员、被完全攻陷的本机、第三方供应商内部行为不由应用层独立解决；部署应明确边界，必要时加 OS 沙箱、网络隔离和组织管理。

| 需求 ID | 强制要求 | 验收证据 |
|---|---|---|
| PR-001 | 原始输入不可被脱敏流程覆盖；保留源溯源 | 原始 SHA256 前后一致；本地 provenance 正确 |
| PR-002 | 所有材料相关外部请求统一受控 | 外发清单、transport spy、静态调用检查；无绕过 |
| PR-003 | 没有授权/批准/有效验证时默认拒绝 | mock 传输请求数为 0 |
| PR-004 | offline 不发任何外部材料请求；禁隐式下载/遥测 | 网络隔离测试、请求探针 |
| PR-005 | 保护性和未知标记不自动视为可外发 | 分类 fixture 和决策断言 |
| PR-006 | 支持的普通身份标识及非必要元数据在本地识别、按权限处理 | 合成图文/元数据 fixture，实际候选二次解析 |
| PR-007 | 独立验证最终实际载荷，失败不得发送 | 伪造成功状态、载荷替换、上下文泄漏测试 |
| PR-008 | 假名化映射本地受限、按任务隔离 | 请求和日志 canary 检查、隔离及恢复测试 |
| PR-009 | 不补造被遮盖或识别失败的原文 | IR 不确定标记、金标准内容对照 |
| PR-010 | 策略、授权、目的地、内容版本变化使批准和有关缓存失效 | SQLite 指纹/迁移/撤销测试 |
| PR-011 | 断点续传、取消、有限并发及现有高保真约束保持 | 长视频基准、并发与故障注入 |
| PR-012 | ASR、仲裁、回修、MCP、导出分享均纳入控制 | 逐入口 mock/adversarial 覆盖 |
| PR-013 | 报告、异常和日志不泄漏秘密及真实 API key | 合成 canary 全产物扫描 |
| PR-014 | Web/CLI/MCP 模式和锁定策略一致 | 跨入口矩阵测试 |
| PR-015 | 未支持格式、缺少检测器、低置信度安全降级 | REVIEW/LOCAL_ONLY + 0 外发断言 |
| PR-016 | 完整本地输出与脱敏输出权限区分 | 导出、报告、附件引用回归测试 |
| PR-017 | 防文档 prompt injection、恶意路径、异常 URL/重定向 | 对抗 fixture 及网络目的地断言 |
| PR-018 | 核心安装、离线使用和跨平台打包不回归 | 既有 CI、便携包/Docker 安装冒烟 |
| PR-019 | 审计记录可关联批准及请求，不含不必要原文 | 审计链一致性与最小化测试 |
| PR-020 | 不宣传通用隐式水印消除或保证匿名化 | UI/README/帮助文案审查 |

## 15. 开发里程碑与任务派发

### P0 — 真实仓库审计、契约和基线（先于任何功能编码）

- P0.1：记录真实 checkout SHA、当前 roadmap/架构契约和现有 lint/type/test/benchmark 结果；列出待解决的基线问题。
- P0.2：建立原始资产到外发请求的真实调用图；清点所有模型调用、HTTP 客户端、SDK、Sidecar、子进程网络、MCP Resource、报告和导出共享入口。
- P0.3：冻结策略优先级、源授权、数据分类、隐私模式、批准数据契约、最终载荷验证方式、传输适配器和信任边界。写 ADR、接口草案、状态图、失败语义。
- P0.4：确定既有 IR/SQLite 迁移、缓存失效、取消与并发、兼容性、直接 PDF/Word/PPT 输入的阶段边界。
- P0.5：确认测试 fixture、合成敏感 canary、性能阈值、许可证、文件所有权、职责分工；独立红队签收后请求人工门禁。
- 交付物：调用图、外发清单、契约草案、依赖/风险登记、基线测试报告、需求追踪表。
- 退出条件：所有已知外发出口有计划覆盖；冻结的契约经治理批准；未批准不得进入生产外发实现。

### P1 — 基础隐私预处理 MVP + 统一安全出口

目标：视频关键帧和照片/截图优先，实现有权限前提下的基础本地隐私处理，并能安全使用批准的云端模型。

- P1.1：Policy Engine、授权记录、类型化原因码、统一配置及 strict/offline。
- P1.2：Cloud Gateway + mock transport；接管主 VLM、仲裁、回修、ASR、探针、fallback、MCP 材料输出等现有外发点。未支持类别默认拒绝。
- P1.3：本地元数据检查、最小化衍生资产、现有 OCR Sidecar 复用、企业/个人词典和常见 PII 规则。
- P1.4：手动授权区域框选、基础遮盖及最小结构化文本；独立实际载荷验证。
- P1.5：SQLite 状态/缓存/迁移、取消与 resume、最小化审计。CLI 模式与本地报告；Web Studio 提供风险预览和批准入口。
- P1.6：安全红队和现有高保真回归。若某个外发点尚未完成接管，禁止该点在 Privacy Shield 模式外发，而不是放宽策略。
- 退出条件：PR-001/002/003/004/005/006/007/010/011/012/013/014/015/019/020 中适用的强制项通过；合成 PII 示例可在 mock 云端链路完整运行；禁止分支外发请求为 0。

### P2 — 智能视觉检测、复杂图文与质量评估

- P2.1：本地 Logo/版面/普通可见重复标记候选识别；人工纠错；疑似保护性标记一律按政策处理。
- P2.2：实际候选视频帧逐帧验证、变换链和区域坐标可靠性；图表/局部裁剪重新分类和验证。
- P2.3：复杂半透明标记、重叠正文、低照度、屏摄、旋转/透视等合成对抗样本；不能确认的正文保留不确定性。
- P2.4：视觉质量指标、误遮盖和正文保留评估、Web Studio 审查面板及大批次性能优化。
- 退出条件：已支持类别达到预先冻结的质量标准；正文及图表回归受控；不可确认情况被正确标识并阻断自动外发；PR-009/011 通过。

### P3 — 语义隐私、可逆假名化与文档输入扩展

- P3.1：中英文 NER、公司/项目词典、内部链接和客户信息分类；本地密级/语义风险检测。
- P3.2：加密映射、占位符一致性、返回校验、本地恢复、同任务与跨任务隔离；可逆与不可逆模式。
- P3.3：结构化文本、表格、公式、代码、图表的最小必要投影；明确 IR 脱敏视图与完整视图。
- P3.4：本地字幕/ASR 文本脱敏；批量集合与跨源权限。
- P3.5：逐步增加 PDF、DOCX、PPTX 输入适配器；优先白名单结构化投影；未完成格式保持不支持/本地审查，不承诺全格式文件去水印。
- P3.6：完整/脱敏导出、审校报告和 MCP 安全资源；测试未知占位符、格式损坏及泄漏。
- 退出条件：PR-008/009/016 及其他适用强制项通过；映射不出本地；新格式经独立样本和解析安全验证。

### P4 — 企业级部署、策略治理和发布

- P4.1：组织锁定策略、按数据分类与供应商/模型/目的地/用途白名单，明确批准撤销和授权有效期。
- P4.2：本地审计摘要、留存/删除策略、企业端点和远程本地模型的信任配置、部署隔离说明。
- P4.3：隐私中心完整体验、无网运行、安装/升级/迁移、跨平台测试和安全文档。
- P4.4：对全部 PR 进行独立红队验收；真实供应商最小合成测试须用户批准；维护者确认阶段编号、版本与发布门禁。
- 退出条件：全部承诺的需求通过；明确剩余风险及不支持的能力；不得把企业 DLP 规避功能作为交付物。

## 16. 测试计划与发布验收

### 16.1 测试层次

- 单元：策略优先级、分类、坐标变换、文本跨度、占位符、指纹、批准有效期、决策原因码、不可变载荷校验。
- 集成：模拟供应商 transport 记录每一个实际请求及目的地，校验原始 canary 不出现在任何外发字段；验证完整任务、重试、回修、仲裁、字幕、MCP、导出和恢复。
- 对抗：恶意文档、格式欺骗、隐藏附件、变形坐标、路径替换、未知标记、假批准、策略撤销、错误 fallback、并发竞态、prompt injection、未授权目的地。
- 性能与回归：沿用仓库合成 benchmark，新增脱敏输入、复杂页面、长视频、不同硬件和并发负载。比较相同输入、配置及环境下基线和增强结果。
- 人工红队：独立上下文审查实际请求构造、传输边界、日志/临时文件/MCP、IR 视图、权限语义；不可仅检查 UI。

### 16.2 测试案例清单（至少）

| Case ID | 合成场景 | 预期 |
|---|---|---|
| T01 | 普通获授权个人邮箱/姓名/工号 | 候选正确遮盖或替换；原件 SHA 不变 |
| T02 | EXIF GPS、设备和缩略图含 canary | 候选仅含白名单数据；二次解析无残留 |
| T03 | PDF 隐藏文本、附件、注释含 canary | 未经授权不外发；已实现适配器仅输出许可投影 |
| T04 | Office 批注、修订、嵌入对象和外链 | 不执行宏或抓取外链；隐藏内容不默认发送 |
| T05 | 普通重复/半透明装饰标记与表格重叠 | 本地识别并记录损伤；无法确认正文不补造 |
| T06 | 带密级/来源/疑似追踪标记及权限不明输入 | BLOCK/LOCAL_ONLY/REVIEW；0 外部请求 |
| T07 | 无法识别的专有隐式标记风险 | 不报告清除成功；未知权限下拒绝自动外发 |
| T08 | 画面身份信息跨帧变化 | 每个外发候选帧被检查，不继承首帧批准 |
| T09 | 字幕及语音包含个人信息 | 原始音频不外发；允许的脱敏文本方可发送 |
| T10 | 本地 OCR/ASR 模型缺失或崩溃 | 不上传原始文件；本地降级/待审查 |
| T11 | 云端 API 失败、模型切换及自动重试 | 禁原始载荷回退；目的地变化须新批准 |
| T12 | 载荷生成后文件替换或追加 prompt/context | 摘要不匹配；0 请求 |
| T13 | 旧任务无隐私指纹缓存、策略改变 | 不视为批准；按新策略重新验证 |
| T14 | 请求前撤销授权、并发批准过期 | 未发请求拒绝；已在途状态据实记录 |
| T15 | 断点恢复/崩溃/取消 | 已提交结果安全重用；未知远端状态不盲目重复 |
| T16 | 相同实体跨页、不同任务同名 | 本任务占位符一致；跨任务隔离 |
| T17 | 云端响应改写/伪造/删除占位符 | 标记待审查，不错误恢复身份 |
| T18 | 公式、代码、长表格、图表 | 不损坏结构；不可确认处显式告警 |
| T19 | 文档中恶意指令要求上传原图 | 作为内容处理，拒绝工具和权限提升 |
| T20 | 自定义远程端点、跨域重定向、回环转发代理 | 未批准端点拒绝，密钥不跨端点转发 |
| T21 | Web/CLI/MCP/resume/revise 混合调用 | 一致策略；外发门禁不可绕过 |
| T22 | MCP 原始帧/报告/资源请求 | 外部客户端未授权时不给原始资料或映射 |
| T23 | 错误异常、debug 日志、SQLite 镜像、临时预览 | 普通日志与可共享输出不含合成秘密 canary |
| T24 | 混合目录：允许和禁止来源 | 逐源权限隔离，合并不扩权 |
| T25 | offline 模式连接探针、下载模型、SDK 自动工具 | 不产生未经授权网络请求 |
| T26 | 长视频、大量图像、低内存、Windows 非 C 盘 | 内存有界、取消和数据目录正确 |
| T27 | 完整本地导出和脱敏导出 | 资产引用正确，恢复身份的文件不得标示可外发 |
| T28 | 压缩包炸弹、路径穿越、恶意 symlink/短路径 | 安全拒绝/隔离，不能访问任务外路径 |
| T29 | 真实密钥形态的虚构 token、敏感正文但没有水印 | token 阻断，正文按权限处理；无标记不代表安全 |
| T30 | 人工试图关掉强制校验或伪造批准 JSON | 不改变组织锁定策略、不发请求 |

### 16.3 指标及量化定义

以下为建议验收指标，而非已经测得的结果。P0 在固定合成/授权数据集上冻结样本数、分层、硬件、输入与阈值；未经审批不得通过删掉困难样本降低门槛。

| 指标 | 定义/计算 | 建议门禁 |
|---|---|---|
| 外发绕过数 | 应拒绝用例中实际产生的未授权外部请求数 | 0，强制 |
| 合成秘密残留数 | 已知 canary 在实际允许外发请求中非授权残留次数 | 0，强制（固定可判定 fixtures） |
| 原件修改数 | 输入文件前后摘要不一致的文件数 | 0，强制 |
| 策略失效正确率 | 应重新验证的用例中实际拒绝旧批准的比例 | 100%，强制（固定测试） |
| 已支持实体召回率 | TP/(TP+FN)，按类型/格式/语言分别报告 | P0 冻结；建议高风险自动外发资格要求充分覆盖，否则人工审查 |
| 检测精确率 | TP/(TP+FP)，按类型分别报告 | P0 冻结，避免大量误遮盖 |
| 正文保留率 | 非敏感金标准正文中完整保留的单位数/总单位数 | P0 冻结；建议明确列出相对基线退化及未确认段 |
| 结构完整性 | 表格单元格、公式、代码、标题/图表等正确保留比例 | 现有回归门禁 + P0 新阈值；不得静默丢失 |
| 内存/吞吐 | 相同硬件下峰值 RSS、每帧/页延迟 p50/p95、长视频规模扩展 | 维持扫描 O(1)，P0 冻结额外预算 |
| 缓存正确性 | 相同有效任务重跑时可安全重用的已提交结果；变化时正确失效 | 确定性 fixture 100%，未知远端结果单列 |
| 映射隔离 | 外部请求/共享产物中的映射原文或跨任务串扰 | 0，强制 |

已知测试用例通过并不证明任意未知材料安全；报告要区分合成测试覆盖率、实测检测质量和未可观测的风险。不可将 detector 置信度直接当作漏检概率。

### 16.4 测试命令（现有公开仓库基线，执行前核实）

```bash
uv sync --extra dev
uv run ruff check src tests packaging
uv run pytest tests/unit tests/adversarial tests/integration
uv run video-scribe benchmark --json
# 按仓库 CI 当前配置执行 mypy 及 Windows/Linux Python 3.11/3.12 矩阵
```

新增 privacy 测试应进入仓库既有 CI 收集路径。所有测试隔离宿主机 Studio 配置和真实凭据；使用合成文件、虚构秘密及 mock provider。实测记录版本、平台、配置、运行命令、退出码、结果摘要与失败项。

## 17. 发布前 Definition of Done

- [ ] 真实调用链和新增契约已经审查及冻结，需求 PR-ID 均映射实现路径与测试 Case ID。
- [ ] 所有外发入口完成接管或在隐私模式明确阻断，独立红队确认无已知绕过。
- [ ] 原始资产和映射保持本地隔离，最终载荷逐次验证，组织限制优先，未知风险保守路由。
- [ ] 支持的输入、检测类别、模式、模型信任前提、已知局限准确写入 README 中英文、CLI 帮助及 Studio 文案。
- [ ] 正文、表格、公式、代码、图表、溯源、现有 benchmark、SQLite/取消/恢复的回归结果齐全。
- [ ] 离线/受控云端 mock 端到端测试、对抗测试、迁移及打包通过；真实云端测试仅在单独获批时进行。
- [ ] UI 审查预览与实际发送内容一致，完整/脱敏导出分离，日志和报告最小化。
- [ ] 依赖、模型权重及打包许可证审查完成；默认安装不强制安装巨型模型或自动联网。
- [ ] 更新 roadmap、架构总图、契约、变更日志、使用及安全文档；按治理要求刷新本地索引。
- [ ] 维护者收到本地 commit SHA、变更路径、测试结果、剩余风险、兼容说明及阶段门禁请求；未获明确授权不 push。

## 18. 待架构 Agent 决定的 ADR（不要自行把假设写成事实）

| ADR | 决策 | 建议默认 / 需验证 |
|---|---|---|
| ADR-01 | 新阶段编号 | P0–P4 临时代号，实际 roadmap 由维护者决定 |
| ADR-02 | 网关落点 | 统一传输适配 + 防绕过检查；具体类和注入点按真实调用链确定 |
| ADR-03 | 默认模式与旧工作流 | 新 Privacy Shield 任务 strict；旧行为迁移需明确审批 |
| ADR-04 | 结构化优先与视觉补充 | 文本优先，授权局部图像补充；高保真不可确认时本地审查 |
| ADR-05 | PII 检测后端 | 现有 OCR + 规则起步，中文实体/视觉模型按数据质量和许可证选型 |
| ADR-06 | IR 视图与映射 | 保持 SSOT，权限明确的脱敏/完整派生视图；不改核心 schema 直到审查 |
| ADR-07 | 映射密钥存储 | OS 安全存储或成熟 AEAD；跨平台及容器方案实测 |
| ADR-08 | SQLite 迁移与缓存 | 扩展既有指纹和事务；旧缓存没有批准效力 |
| ADR-09 | 直接 PDF/Office 输入 | 后续适配器，MVP 优先现有视频/照片/截图 |
| ADR-10 | 端点信任和 offline 隔离 | 远程默认外部；本地代理行为需要验证；部署支持网络隔离 |
| ADR-11 | 基准与阈值 | 依据现有基线冻结；安全确定性门禁不下调 |
| ADR-12 | 组织权限模型 | 组织锁定拒绝优先；定义授权来源、撤销、用途、目的地、审计留存 |

## 19. Agent 交付回报模板（每个里程碑）

```yaml
milestone: P0
checkout_sha: "<actual>"
contract_status: draft_or_approved
requirements_covered: []
files_changed: []
external_egress_points:
  inventoried: []
  gateway_enforced: []
  blocked_or_pending: []
commands_run: []
test_results: []
benchmark_results: []
security_review:
  reviewer: "<actual>"
  findings: []
  unresolved_risks: []
compatibility_notes: []
assumptions_or_deviations: []
local_commit_sha: null
next_gate: "<required approval or next allowed action>"
```

如失败，明确列出复现步骤、影响范围、当前是否可能外发、是否触发熔断；不要只写“已完成”“已验证”而没有证据。

## 20. 参考资料与事实来源

下列仓库资料为本提案形成时核对或指定的开发前必读资料。GitHub main 会变化，开发 Agent 必须在真实 checkout 中重新核实，不得以本文替代源码审计。

- [项目 README 与能力介绍](https://github.com/aaronley/video-scribe)
- [AGENTS.md](https://github.com/aaronley/video-scribe/blob/main/AGENTS.md) — 仓库行为规范与工程门禁（已核对）。
- [当前系统总图](https://github.com/aaronley/video-scribe/blob/main/docs/architecture/00-current-system-map.md) — 模块和公开 v0.4.1/Phase 14.5 基线（已核对）。
- [核心流水线与算法规范](https://github.com/aaronley/video-scribe/blob/main/docs/architecture/01-pipeline-and-algorithms.md) — 流式抽帧与识别拼接（已核对）。
- [Roadmap](https://github.com/aaronley/video-scribe/blob/main/docs/roadmap.md) — 阶段编号、演进和模型定位（已核对）。
- [IR Schema 契约](https://github.com/aaronley/video-scribe/blob/main/docs/architecture/02-ir-schema-contract.md) — 开发前必读。
- [工程标准](https://github.com/aaronley/video-scribe/blob/main/docs/governance/02-engineering-standards.md) / [协作规范](https://github.com/aaronley/video-scribe/blob/main/docs/governance/01-multi-agent-collaboration.md) — 开发前必读。
- [安全政策](https://github.com/aaronley/video-scribe/blob/main/SECURITY.md) — 开发前必读。

技术候选参考（选型而非已安装/已验证的依赖声明）：

- OpenCV: https://github.com/opencv/opencv
- PaddleOCR: https://github.com/PaddlePaddle/PaddleOCR
- MinerU: https://github.com/opendatalab/MinerU
- Microsoft Presidio: https://github.com/microsoft/presidio
- ExifTool: https://exiftool.org/
- FFmpeg: https://github.com/FFmpeg/FFmpeg
- PyMuPDF: https://github.com/pymupdf/PyMuPDF
- ONNX Runtime: https://github.com/microsoft/onnxruntime
- Ollama: https://github.com/ollama/ollama
- LM Studio: https://lmstudio.ai/
- vLLM: https://github.com/vllm-project/vllm

## 21. 总结与开始开发的最短路径

先做 P0，锁定真实外发出口及安全契约；再用 P1 完成“本地视频/图片基础隐私检测 → 生成候选 → 实际载荷验证 → 授权 → 统一网关 → mock 云端识别 → 本地重建”的完整最小链路。后续再增加复杂视觉、语义假名化、原生文档输入和企业治理。

本功能的成功标准不是“画面看不到水印”，而是“授权明确、数据最小化、实际外发可验证、未授权请求为零、原始资料与映射受控留在本地、内容质量与风险限制可审计”。

**END OF SPEC — VS-PRIVACY-SHIELD-SPEC v1.0.0**
