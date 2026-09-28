"""``commerce_ops.application.intake.workflow_generation``：Intake AI 生成 Job 编排（S3-04B4）。

本模块实现 S3-04 网页入库「生成审核稿」的**纯 Application** 生成 Job 用例
（plans/2026-09-06-v2-s3-04-web-intake.md §2 步骤 3、§5 S3-04B4）。它把
Intake Session + 受控输入 Port + 受控配置 Resolver 编排成一次 AI Run：

- 先 ``StartGenerationService.start``（固定顺序，见下）：检查 ``ai.invoke`` →
  读取 Session 并核对 ``expected_version`` → ``IntakeAiInputPort`` **恰调用一次**
  → 按是否含媒体调用 ``IntakeGenerationConfigResolver`` **恰一次** → 构造
  ``AiRunRequest(INTAKE_PROPOSAL_SCHEMA)`` → 调用 ``IntakeAiWorkflowService.start``
  持久 **AI_RUNNING**。任何前置失败都在持久化之前（零 CAS / 零 Provider 调用）。
- 返回携带已持久 ``running_session`` + ``AiRunRequest`` + ``product_type_key`` +
  ``adapter_version`` + ``timeout`` 的不可变 ``StartedGenerationJob``，供 Web
  后台随后调度；后台 ``CompleteGenerationService.complete`` 转调
  ``IntakeAiWorkflowService.complete``（用 ``running_session.version``）；
  Provider 慢 / 失败 / 非法输出语义完全复用 B2（``IntakeAiWorkflowService``）。
- ``CompleteGenerationService.cancel`` 提供对 ``IntakeAiWorkflowService.cancel`` 的
  薄转调；取消后的迟到完成由 B2 的 run/version CAS 拒绝。本服务**不自动重试、不切
  模型、不降级、不 sleep**。

编排边界（纯 Application 纪律，与同包 apply/compile/review/workflow_upload 一致）：

- ``product_type_key`` 由用户 / 系统命令**显式给出**（``StartGenerationCommand``），
  模型不得伪造；``adapter_version``、Profile 与 Prompt **只来自受控**
  ``IntakeGenerationConfigResolver``。Web 不拼 Prompt、不读媒体：正文上下文与媒体
  bytes 只经 ``IntakeAiInputPort``（S3-04C 的 product-ingest 适配）受控传递，不进入
  本模块公开输出或错误响应。
- 媒体存在但 Profile 不支持 vision 时在 AI_RUNNING 持久化**之前**拒绝（构造
  ``AiRunRequest`` 即 fail-closed，见 ``application.ai.contracts``）。
- 本模块不导入 infrastructure / adapters / product-ingest / web / worker / SQLite /
  渠道实现，不读取或写入数据根、环境变量或路径。错误 details 一律不回显正文、
  文件名、Prompt、媒体 bytes、repr 或 secret；所有携带正文/媒体/凭据的 ``repr``
  恒为 ``<redacted>``（含 ``credential_ref`` —— ProfileSnapshot 自身 repr 已脱敏）。

错误约定（与 review/apply/workflow_upload 一致）：capability 缺失抛
``PermissionDeniedError``；Session 不存在抛 ``NotFoundError``；版本漂移抛
``ConflictError``；参数/形状/非法 Port 结果抛 ``InvalidArgumentError`` /
``ConfigurationError``。公开错误 details 只含稳定 ``field`` / ``reason``。
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.ai.contracts import (
    AiRunMedia,
    AiRunRequest,
    MAX_PROMPT_CHARS,
    ProfileSnapshot,
)
from commerce_ops.application.ai.validation import is_sensitive_key_name
from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.contracts.errors import CommerceOpsError

from .contracts import (
    IntakeSession,
    IntakeSessionRepository,
    IntakeSessionStatus,
    _clean_machine,
    _clean_non_negative_int,
    _clean_opaque,
    _clean_version_token,
)
from .workflow_ai import DEFAULT_TIMEOUT_SECONDS, INTAKE_PROPOSAL_SCHEMA, IntakeAiWorkflowService

__all__ = [
    "IntakeAiInput",
    "IntakeAiInputPort",
    "IntakeGenerationConfig",
    "IntakeGenerationConfigResolver",
    "StartGenerationCommand",
    "StartedGenerationJob",
    "StartGenerationService",
    "CompleteGenerationService",
    "DEFAULT_TIMEOUT_SECONDS",
    "MEDIA_TIMEOUT_PER_IMAGE_SECONDS",
]

# 视觉模型按单次请求内的媒体数量线性增加预算：每张图片预留 300 秒。文本请求仍
# 使用配置的基础超时；全部媒体在同一次 Vision 请求中发送（不再逐图 + 汇总），
# 因此预算不额外追加调用次数。
MEDIA_TIMEOUT_PER_IMAGE_SECONDS: float = 300.0


def _timeout_for_media(base_timeout: float, media_count: int) -> float:
    """按单次请求的媒体数量计算本次 Job 的 Provider 预算（文本请求用基础值）。"""
    return max(base_timeout, float(media_count) * MEDIA_TIMEOUT_PER_IMAGE_SECONDS)

# ---------------------------------------------------------------------------
# 稳定 reason（追加须 Codex 审核；错误不回显正文 / 媒体 / Prompt）
# ---------------------------------------------------------------------------

#: 命令类型 / 形状非法
_REASON_REQUEST_INVALID = "request_invalid"
#: 依赖注入不满足契约
_REASON_DEPENDENCY_INVALID = "dependency_invalid"
#: 缺少 ai.invoke 能力（与 B2 同一语义）
_REASON_AI_INVOKE_REQUIRED = "ai_invoke_required"
#: Session 不存在（与 B2 同一 reason）
_REASON_SESSION_NOT_FOUND = "session_not_found"
#: 乐观版本漂移（与 B2 同一 reason）
_REASON_VERSION_MISMATCH = "version_mismatch"
#: context 非 JSON-safe / 含敏感键
_REASON_CONTEXT_INVALID = "context_invalid"
#: media 非 AiRunMedia 序列 / media_id 重复
_REASON_MEDIA_INVALID = "media_invalid"
#: prompt 形状非法
_REASON_PROMPT_INVALID = "prompt_invalid"
#: 非法 timeout
_REASON_TIMEOUT_INVALID = "timeout_invalid"
#: 输入 Port 返回非 IntakeAiInput（Port 违约）
_REASON_INPUT_RESULT_INVALID = "input_result_invalid"
#: 输入 Port 抛未知异常（不透传 repr）
_REASON_INPUT_PORT_FAILED = "input_port_failed"
#: 配置 Resolver 返回非 IntakeGenerationConfig（Resolver 违约）
_REASON_CONFIG_RESULT_INVALID = "config_result_invalid"
#: 配置 Resolver 抛未知异常（不透传 repr）
_REASON_CONFIG_RESOLVER_FAILED = "config_resolver_failed"
#: Job 不是 StartedGenerationJob / 字段不一致
_REASON_JOB_INVALID = "job_invalid"
#: 非法 command（context 类型等）
_REASON_INVALID_ARGUMENT = "invalid_argument"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _config(field: str, reason: str, message: str) -> ConfigurationError:
    """稳定 ConfigurationError（details 只含 field+reason）。"""
    return ConfigurationError(message, details={"field": field, "reason": reason})


def _require_dependency(value: object, protocol: type, field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       f"the service requires a {field} dependency")


# ---------------------------------------------------------------------------
# JSON-safe context 冻结 / 解冻（context 只含 JSON-safe 结构，拒绝敏感键）
# ---------------------------------------------------------------------------


def _freeze_json_safe_object(value: object) -> Any:
    """把顶层 Mapping 冻结为只读 JSON-safe 结构；递归拒绝敏感键。

    数字必须是有限数；键必须为 str 且非敏感键名；深度上限 64。失败抛
    ``InvalidArgumentError``（不回显内容）。``None`` 视为空对象。
    """
    source: Mapping[str, Any]
    if value is None:
        source = {}
    elif isinstance(value, Mapping):
        source = value
    else:
        raise _invalid("context", _REASON_CONTEXT_INVALID,
                       "context must be a JSON object")
    return _freeze(source, field="context", depth=0)


def _freeze(value: Any, *, field: str, depth: int) -> Any:
    if depth > 64:
        raise _invalid(field, _REASON_CONTEXT_INVALID,
                       "context must be JSON-safe")
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _invalid(field, _REASON_CONTEXT_INVALID,
                           "context must be JSON-safe")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _invalid(field, _REASON_CONTEXT_INVALID,
                               "context must be JSON-safe")
            if is_sensitive_key_name(key):
                raise _invalid(field, _REASON_CONTEXT_INVALID,
                               "context must not carry sensitive keys")
            frozen[key] = _freeze(item, field=field, depth=depth + 1)
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item, field=field, depth=depth + 1) for item in value)
    raise _invalid(field, _REASON_CONTEXT_INVALID,
                   "context must be JSON-safe")


def _thaw_json(value: Any) -> Any:
    """把冻结结构还原为独立可变 JSON 副本（每次全新容器）。"""
    if isinstance(value, MappingProxyType):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return copy.deepcopy(value)


# ---------------------------------------------------------------------------
# IntakeAiInput / IntakeAiInputPort（受控输入：JSON-safe context + 媒体 bytes）
# ---------------------------------------------------------------------------


def _clean_media(value: object) -> tuple[AiRunMedia, ...]:
    """校验媒体序列为 AiRunMedia 元组且 media_id 全局唯一；None → ()。"""
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise _invalid("media", _REASON_MEDIA_INVALID,
                       "media must be an iterable of AiRunMedia")
    items = tuple(value)
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, AiRunMedia):
            raise _invalid("media", _REASON_MEDIA_INVALID,
                           "media must contain only AiRunMedia values")
        if item.media_id in seen:
            raise _invalid("media", _REASON_MEDIA_INVALID,
                           "media ids must be unique")
        seen.add(item.media_id)
    return items


@dataclass(frozen=True, slots=True, init=False, repr=False)
class IntakeAiInput:
    """一次 AI 生成 Job 的**受控输入**（不可变；构造即校验，fail-closed）。

    - ``context``：JSON-safe 上下文（映射，递归拒绝敏感键 / 非有限数 / 非 JSON
      值）。由 ``IntakeAiInputPort``（S3-04C product-ingest 适配）从 Session 的
      自然语言 / manifest 受控派生；本对象内部冻结，``context`` 属性每次返回独立
      可变副本。
    - ``media``：受控媒体（``AiRunMedia`` —— bytes-only + 受支持 MIME + 内容一致
      SHA-256；**不含 Path / 文件句柄**）。media_id 全局唯一。

    本对象不承载 Prompt（Prompt 只来自受控 config resolver），不承载正文原始
    字符串（除 context 内的 JSON-safe 值），不承载 credential / secret。
    ``repr`` 恒 ``<redacted>``（不含正文、媒体 bytes 或 Prompt）。
    """

    _context: object
    media: tuple[AiRunMedia, ...]

    def __init__(
        self,
        *,
        context: object = None,
        media: object = (),
    ) -> None:
        frozen_context = _freeze_json_safe_object(context)
        object.__setattr__(self, "_context", frozen_context)
        object.__setattr__(self, "media", _clean_media(media))

    @property
    def context(self) -> Any:
        """返回独立可变 JSON 副本（含嵌套）；修改不影响内部冻结值。"""
        return _thaw_json(self._context)

    @property
    def has_media(self) -> bool:
        """本次输入是否携带任何受控媒体（决定选择文本 / 视觉 Profile）。"""
        return bool(self.media)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@runtime_checkable
class IntakeAiInputPort(Protocol):
    """受控输入 Port（S3-04C 用 product-ingest 实现；本层无实现）。

    ``load`` 把一个 ``session_id`` 的待入库内容（自然语言 / 已暂存媒体）派生为
    一次生成 Job 所需的 ``IntakeAiInput``（JSON-safe context + ``AiRunMedia``
    bytes）。实现负责读媒体/解 manifest；本服务保证对该 Port **恰调用一次**。
    媒体以受控 ``AiRunMedia`` 传递，Port 不得返回 Path / 文件句柄 / 未校验 bytes，
    也不得把正文、Prompt 或 secret 混入 context。
    """

    def load(self, *, session_id: str) -> IntakeAiInput:
        """按 ``session_id`` 派生受控输入；非法内容 fail-closed。"""
        ...


# ---------------------------------------------------------------------------
# IntakeGenerationConfig / IntakeGenerationConfigResolver（受控配置）
# ---------------------------------------------------------------------------


def _normalize_timeout(value: object, *, field: str = "timeout_seconds") -> float:
    """timeout 必须为有限正数；bool / 非数值 / 非有限 / <=0 拒绝（不回显输入）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(field, _REASON_TIMEOUT_INVALID,
                       "timeout_seconds must be a positive finite number")
    if isinstance(value, float) and not math.isfinite(value):
        raise _invalid(field, _REASON_TIMEOUT_INVALID,
                       "timeout_seconds must be a positive finite number")
    if value <= 0:
        raise _invalid(field, _REASON_TIMEOUT_INVALID,
                       "timeout_seconds must be a positive finite number")
    return float(value)


def _clean_prompt(value: object) -> str:
    """受控 Prompt：必填非空字符串，允许 \\t/\\n/\\r，拒绝其余控制字符与超长。"""
    if not isinstance(value, str):
        raise _invalid("prompt", _REASON_PROMPT_INVALID,
                       "prompt must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise _invalid("prompt", _REASON_PROMPT_INVALID,
                       "prompt must not be empty")
    for ch in cleaned:
        if (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in "\t\n\r":
            raise _invalid("prompt", _REASON_PROMPT_INVALID,
                           "prompt must not contain control characters")
    if len(cleaned) > MAX_PROMPT_CHARS:
        raise _invalid("prompt", _REASON_PROMPT_INVALID,
                       "prompt exceeds the length limit")
    return cleaned


@dataclass(frozen=True, slots=True, init=False, repr=False)
class IntakeGenerationConfig:
    """一次生成 Job 的**受控配置**（不可变；构造即校验，fail-closed）。

    携带冻结 ``ProfileSnapshot``（含可选 ``credential_ref`` —— 仅引用，不携带
    密钥；其 repr 已脱敏）、本次 run 的受控 ``prompt``（只来自 resolver，不来自
    Web / 模型）、``adapter_version``（随 Proposal 入库）与 ``timeout_seconds``。

    ``repr`` 恒 ``<redacted>``：不泄漏 Prompt、正文、媒体或 credential_ref。
    """

    profile: ProfileSnapshot
    prompt: str
    adapter_version: str
    timeout_seconds: float

    def __init__(
        self,
        *,
        profile: object,
        prompt: object,
        adapter_version: object,
        timeout_seconds: object = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not isinstance(profile, ProfileSnapshot):
            raise _invalid("profile", _REASON_CONFIG_RESULT_INVALID,
                           "profile must be a ProfileSnapshot")
        object.__setattr__(self, "profile", profile)
        object.__setattr__(self, "prompt", _clean_prompt(prompt))
        object.__setattr__(self, "adapter_version",
                           _clean_version_token(adapter_version, field="adapter_version"))
        object.__setattr__(self, "timeout_seconds",
                           _normalize_timeout(timeout_seconds))

    def __repr__(self) -> str:
        return _redacted_repr(self)


@runtime_checkable
class IntakeGenerationConfigResolver(Protocol):
    """受控配置 Resolver Port（Infrastructure / 上层注入；本层无实现）。

    ``resolve`` 按显式 ``product_type_key`` 与 ``has_media``（是否携带媒体，决定
    选文本 / 视觉 Profile）返回一次生成 Job 的冻结 ``IntakeGenerationConfig``。
    Profile / Prompt / adapter_version **只来自本 Port**（模型与 Web 均不得拼
    Prompt / 伪造 Profile）；媒体存在时本 Port 应返回 vision 能力 Profile（若违约，
    构造 ``AiRunRequest`` 会在 AI_RUNNING 持久化之前拒绝）。
    """

    def resolve(
        self,
        *,
        product_type_key: str,
        has_media: bool,
    ) -> IntakeGenerationConfig:
        """按 product type + 是否含媒体返回受控配置。"""
        ...


# ---------------------------------------------------------------------------
# StartGenerationCommand / StartedGenerationJob
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class StartGenerationCommand:
    """一次「生成审核稿」调度的命令（不可变；构造即校验，fail-closed）。

    只承载调度输入：``session_id``（Intake Session token）、``expected_version``
    （乐观并发）、``context``（``ExecutionContext``，须持 ``ai.invoke``）、
    ``run_id``（本次 AI run 的不透明 token，后续 ``complete`` 复用）与
    ``product_type_key``（**用户 / 系统命令显式给出**的受控 Product Type；模型不得
    伪造）。本命令**不含** Prompt / 正文 / 媒体 bytes（它们只来自受控 Port /
    Resolver）；``repr`` 恒 ``<redacted>``。
    """

    session_id: str
    expected_version: int
    context: ExecutionContext
    run_id: str
    product_type_key: str

    def __init__(
        self,
        *,
        session_id: object,
        expected_version: object,
        context: object,
        run_id: object,
        product_type_key: object,
    ) -> None:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID,
                           "context must be an ExecutionContext")
        object.__setattr__(self, "session_id", _clean_opaque(session_id, field="session_id"))
        object.__setattr__(self, "expected_version",
                           _clean_non_negative_int(expected_version, field="expected_version"))
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "run_id", _clean_opaque(run_id, field="run_id"))
        object.__setattr__(self, "product_type_key",
                           _clean_machine(product_type_key, field="product_type_key"))

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class StartedGenerationJob:
    """一次已启动 AI 生成 Job 的不可变值（构造即校验，fail-closed）。

    由 ``StartGenerationService.start`` 在持久 AI_RUNNING 之后构建，供后台
    ``CompleteGenerationService.complete`` 使用。携带：

    - ``running_session``：**已持久化**的 AI_RUNNING ``IntakeSession``（其
      ``version`` 用作后台 complete 的 ``expected_version``）。
    - ``request``：本次 run 的 ``AiRunRequest``（INTAKE_PROPOSAL_SCHEMA；封装
      Profile / Prompt / context / 媒体）。
    - ``product_type_key`` / ``adapter_version`` / ``timeout_seconds``：由
      ``IntakeAiWorkflowService.complete`` 需要的正式身份与超时（模型不得伪造）。

    构造即校验：``running_session`` 必须为 AI_RUNNING、``request`` 必须为
    ``AiRunRequest`` 且 ``request.run_id`` 等于 ``running_session.ai_run_id``
    （自洽不变量）；``product_type_key`` / ``adapter_version`` / timeout 合法。
    ``repr`` 恒 ``<redacted>``（不含正文 / 媒体 bytes / Prompt / credential_ref）。
    """

    running_session: IntakeSession
    request: AiRunRequest
    product_type_key: str
    adapter_version: str
    timeout_seconds: float

    def __init__(
        self,
        *,
        running_session: object,
        request: object,
        product_type_key: object,
        adapter_version: object,
        timeout_seconds: object = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not isinstance(running_session, IntakeSession):
            raise _invalid("running_session", _REASON_JOB_INVALID,
                           "running_session must be an IntakeSession")
        if running_session.status is not IntakeSessionStatus.AI_RUNNING:
            raise _invalid("running_session", _REASON_JOB_INVALID,
                           "a started job requires an AI_RUNNING session")
        if not isinstance(request, AiRunRequest):
            raise _invalid("request", _REASON_JOB_INVALID,
                           "request must be an AiRunRequest")
        run_id = running_session.ai_run_id
        if run_id is None or request.run_id != run_id:
            raise _invalid("request", _REASON_JOB_INVALID,
                           "request run_id must match the running session ai_run_id")
        object.__setattr__(self, "running_session", running_session)
        object.__setattr__(self, "request", request)
        object.__setattr__(self, "product_type_key",
                           _clean_machine(product_type_key, field="product_type_key"))
        object.__setattr__(self, "adapter_version",
                           _clean_version_token(adapter_version, field="adapter_version"))
        object.__setattr__(self, "timeout_seconds",
                           _normalize_timeout(timeout_seconds))

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# StartGenerationService
# ---------------------------------------------------------------------------


class StartGenerationService:
    """启动一次 Intake AI 生成 Job 的组合服务（固定顺序见模块 docstring）。

    依赖（全部为 Application Port / 服务实例）：

    - ``sessions``：``IntakeSessionRepository``（读取 Session + 乐观并发核对）。
    - ``input``：``IntakeAiInputPort``（S3-04C 的 product-ingest 适配；恰一次）。
    - ``config``：``IntakeGenerationConfigResolver``（受控 Profile / Prompt /
      adapter_version；恰一次）。
    - ``workflow``：``IntakeAiWorkflowService``（B2；其 ``start`` 持久 AI_RUNNING，
      每次启动唯一一次 CAS）。

    本服务不导入任何基础设施实现，不读取环境变量 / 路径，不解析 manifest /
    媒体业务内容。capability ``ai.invoke``、Session / 版本核对发生在 input /
    config 两个 Port 调用之前；``AiRunRequest`` 在 ``workflow.start`` 之前构造
    （媒体存在但 Profile 不支持 vision 时于 AI_RUNNING 持久化之前拒绝）。
    """

    __slots__ = ("_sessions", "_input", "_config", "_workflow")

    def __init__(
        self,
        *,
        sessions: IntakeSessionRepository,
        input: IntakeAiInputPort,
        config: IntakeGenerationConfigResolver,
        workflow: IntakeAiWorkflowService,
    ) -> None:
        _require_dependency(sessions, IntakeSessionRepository, "sessions")
        _require_dependency(input, IntakeAiInputPort, "input")
        _require_dependency(config, IntakeGenerationConfigResolver, "config")
        _require_dependency(workflow, IntakeAiWorkflowService, "workflow")
        self._sessions = sessions
        self._input = input
        self._config = config
        self._workflow = workflow

    # ------------------------------------------------------------- start

    def start(
        self,
        command: StartGenerationCommand,
        *,
        at: object = None,
    ) -> StartedGenerationJob:
        """执行一次生成启动（固定顺序，任何前置失败零 CAS / 零 Provider）。

        1. capability ``ai.invoke``（任何 IO / Port 调用之前）。
        2. 读取 Session 并核对 ``expected_version``（缺失 NotFound，版本漂移
           Conflict —— 在 input / config Port 调用之前失败）。
        3. ``IntakeAiInputPort`` **恰一次** → ``IntakeAiInput``。
        4. 按是否含媒体调用 ``IntakeGenerationConfigResolver`` **恰一次** →
           ``IntakeGenerationConfig``。
        5. 构造 ``AiRunRequest``（INTAKE_PROPOSAL_SCHEMA；媒体存在但 Profile 不
           支持 vision 在此 fail-closed，先于持久化）。
        6. ``IntakeAiWorkflowService.start`` 持久 **AI_RUNNING**（唯一一次 CAS）。
        返回携带已持久 running_session / request / product_type_key /
        adapter_version / timeout 的 ``StartedGenerationJob``。
        """
        if not isinstance(command, StartGenerationCommand):
            raise _invalid("command", _REASON_REQUEST_INVALID,
                           "command must be a StartGenerationCommand")
        # 1. capability（先于 input / config / 任何写入）
        self._require_ai_invoke(command.context)
        # 2. 读取 Session + 版本核对（先于 input / config Port）
        self._require_readable(command)
        # 3. 受控输入 Port 恰一次
        ai_input = self._load_input_once(command)
        # 4. 受控配置 Resolver 恰一次（按是否含媒体）
        config = self._resolve_config_once(command, ai_input)
        # 5. 构造 AiRunRequest（vision 能力在持久化之前校验）
        request = self._build_request(command, config, ai_input)
        # 6. B2 start 持久 AI_RUNNING（唯一一次 CAS）
        running = self._workflow.start(
            session_id=command.session_id,
            expected_version=command.expected_version,
            context=command.context,
            profile=config.profile,
            run_id=command.run_id,
            at=at,
        )
        return StartedGenerationJob(
            running_session=running,
            request=request,
            product_type_key=command.product_type_key,
            adapter_version=config.adapter_version,
            timeout_seconds=_timeout_for_media(
                config.timeout_seconds,
                len(ai_input.media),
            ),
        )

    # ------------------------------------------------------------ 门禁

    def _require_ai_invoke(self, context: ExecutionContext) -> None:
        """capability ``ai.invoke`` 在任何 IO / Port 调用前判定。"""
        if not context.has_capability(Capability.AI_INVOKE):
            raise PermissionDeniedError(
                "ai.invoke is required to start an intake generation job",
                details={"reason": _REASON_AI_INVOKE_REQUIRED},
            )

    def _require_readable(self, command: StartGenerationCommand) -> None:
        """读取 Session 并核对 expected_version（input / config 之前失败）。"""
        session = self._sessions.get(command.session_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": _REASON_SESSION_NOT_FOUND},
            )
        if session.version != command.expected_version:
            raise ConflictError(
                "optimistic version mismatch",
                details={"reason": _REASON_VERSION_MISMATCH},
            )

    # ------------------------------------------------------------ Ports

    def _load_input_once(self, command: StartGenerationCommand) -> IntakeAiInput:
        """把本次输入委托给 ``IntakeAiInputPort`` **一次**并校验返回值。

        返回非 ``IntakeAiInput`` / Port 抛未知异常 → 在任何持久化前以稳定
        ``ConfigurationError`` 失败（不透传未知 repr / 异常内容）；已冻结的稳定
        ``CommerceOpsError`` 原样透传。
        """
        try:
            ai_input = self._input.load(session_id=command.session_id)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise _config("input", _REASON_INPUT_PORT_FAILED,
                          "the ai input port failed") from exc
        if not isinstance(ai_input, IntakeAiInput):
            raise _config("input", _REASON_INPUT_RESULT_INVALID,
                          "the ai input port must return an IntakeAiInput")
        return ai_input

    def _resolve_config_once(
        self,
        command: StartGenerationCommand,
        ai_input: IntakeAiInput,
    ) -> IntakeGenerationConfig:
        """按是否含媒体调用 ``IntakeGenerationConfigResolver`` **一次**并校验。

        返回非 ``IntakeGenerationConfig`` / Resolver 抛未知异常 → 稳定
        ``ConfigurationError``；已冻结的稳定 ``CommerceOpsError`` 原样透传。
        """
        try:
            config = self._config.resolve(
                product_type_key=command.product_type_key,
                has_media=ai_input.has_media,
            )
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise _config("config", _REASON_CONFIG_RESOLVER_FAILED,
                          "the generation config resolver failed") from exc
        if not isinstance(config, IntakeGenerationConfig):
            raise _config("config", _REASON_CONFIG_RESULT_INVALID,
                          "the config resolver must return an IntakeGenerationConfig")
        return config

    def _build_request(
        self,
        command: StartGenerationCommand,
        config: IntakeGenerationConfig,
        ai_input: IntakeAiInput,
    ) -> AiRunRequest:
        """构造 ``AiRunRequest``（INTAKE_PROPOSAL_SCHEMA）。

        在 ``workflow.start``（持久化 AI_RUNNING）**之前**构造：媒体存在但 Profile
        不支持 vision 时 ``AiRunRequest`` 构造器抛 ``InvalidArgumentError``（reason
        ``vision_required``），在持久化之前拒绝。构造器同时校验 run_id token /
        prompt / JSON-safe context / 媒体 —— 任何非法都在零 CAS 下失败。
        """
        try:
            request = AiRunRequest(
                run_id=command.run_id,
                profile=config.profile,
                prompt=config.prompt,
                schema=INTAKE_PROPOSAL_SCHEMA,
                context=ai_input.context,
                media=ai_input.media,
            )
            build_target = getattr(self._config, "build_target_request", None)
            if callable(build_target):
                request = build_target(request, command.product_type_key, config.adapter_version)
                if not isinstance(request, AiRunRequest):
                    raise _config("request", _REASON_REQUEST_INVALID, "invalid scoped generation request")
            return request
        except InvalidArgumentError:
            raise
        except Exception as exc:
            raise _config("request", _REASON_REQUEST_INVALID,
                          "failed to build the ai run request") from exc


# ---------------------------------------------------------------------------
# CompleteGenerationService（后台完成 + 取消）
# ---------------------------------------------------------------------------


class CompleteGenerationService:
    """后台完成 / 取消一次 Intake AI 生成 Job（B2 的薄编排）。

    依赖注入 ``IntakeAiWorkflowService``（B2）。``complete`` 转调
    ``IntakeAiWorkflowService.complete``（用 ``StartedGenerationJob`` 已持久
    ``running_session.version`` 作为 expected_version；Provider 慢 / 失败 / 非法
    输出语义完全复用 B2）；``cancel`` 只转调 ``IntakeAiWorkflowService.cancel``。
    不自动重试、不切模型、不降级、不 sleep；取消后的迟到完成由 B2 的 run/version
    CAS 拒绝。
    """

    __slots__ = ("_workflow",)

    def __init__(self, *, workflow: IntakeAiWorkflowService) -> None:
        _require_dependency(workflow, IntakeAiWorkflowService, "workflow")
        self._workflow = workflow

    # ---------------------------------------------------------- complete

    def complete(
        self,
        job: StartedGenerationJob,
        *,
        context: ExecutionContext,
        at: object = None,
    ) -> IntakeSession:
        """后台完成一次已启动 Job：转调 B2 ``complete``（多图在同一次请求内处理）。

        ``job.running_session`` 是启动时**已持久**的 AI_RUNNING Session；以其
        ``version`` 作为 expected_version 交给 B2。若此后 Session 已被取消 / 推进
        （迟到完成），B2 在调用 Provider **之前**按 run / version 拒绝。
        """
        if not isinstance(job, StartedGenerationJob):
            raise _invalid("job", _REASON_JOB_INVALID,
                           "job must be a StartedGenerationJob")
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_INVALID_ARGUMENT,
                           "context must be an ExecutionContext")
        running = job.running_session
        return self._workflow.complete(
            session_id=running.session_id,
            expected_version=running.version,
            context=context,
            request=job.request,
            product_type_key=job.product_type_key,
            adapter_version=job.adapter_version,
            timeout_seconds=job.timeout_seconds,
            at=at,
        )

    # ------------------------------------------------------------ cancel

    def cancel(
        self,
        *,
        session_id: object,
        expected_version: object,
        context: ExecutionContext,
        run_id: object,
        at: object = None,
    ) -> IntakeSession:
        """取消一次 AI 生成 Job：薄转调 B2 ``cancel``（保留旧稿、CANCELLED 审计）。

        run / version 核对全部由 B2 完成；迟到取消与并发都按 B2 语义拒绝。
        """
        return self._workflow.cancel(
            session_id=session_id,
            expected_version=expected_version,
            context=context,
            run_id=run_id,
            at=at,
        )
