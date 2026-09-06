"""Intake 薄 FastAPI API（S3-04D1，plans/2026-09-06-v2-s3-04-web-intake.md §3）。

本模块把「网页商品入库」四步流程的浏览器操作映射为 7 个 JSON API + 1 个受控
GET 媒体端点（全部位于 ``/api/v1/intake`` 前缀下）：

- ``POST /sessions``：multipart 创建（``description`` 文本 + ``files``），
  ``file_ref`` 按请求顺序生成；``session_id`` 由 (actor, Idempotency-Key)
  单向确定性派生。
- ``GET /sessions/{session_id}``：受保护 Session 公开投影。
- ``POST /sessions/{session_id}/ai-runs``：启动一次 AI 生成（先返回 AI_RUNNING
  投影，再交给注入的后台调度器**恰调用一次** complete）。
- ``POST /sessions/{session_id}/ai-runs/{run_id}/cancel``：取消 AI 生成。
- ``POST /sessions/{session_id}/review/actions``：审核动作白名单编辑。
- ``POST /sessions/{session_id}/validate``：确定性校验刷新。
- ``POST /sessions/{session_id}/apply``：提交入库（成功返回 ``product_url``）。
- ``GET /sessions/{session_id}/media/{media_id}``：受控媒体读取（MIME/ETag）。

设计边界（与根 AGENTS.md / S3-04 合同一致）：

- **薄映射**：router 由 ``create_intake_router`` 工厂创建；所有业务动作委托给
  工厂注入的 ``IntakeApiServices``。本模块**不直接访问** Repository、DataPaths、
  文件系统、AI Provider 或 Apply Executor；媒体 bytes 与 Product Type 选项经
  Application-facing Protocol（``IntakeMediaService`` / ``IntakeProductTypesQuery``）
  受控取得，路径 / manifest 原文 / raw_text / credential 不进入公开输出。
- **能力由 Application 判定**：Viewer 可 GET Session / 媒体；所有写操作由注入
  服务自身的 Capability 检查拒绝（本层不重复实现授权）。CSRF / Origin / Host /
  Idempotency-Key 由全局安全中间件（``web.security.gate``）继续处理。
- **请求严格形状**：JSON 写请求只接受合同字段（未知字段拒绝、类型严格、无
  路径 / 正式 ID / SKU code / Profile / Prompt / adapter_version / hash）；
  上传读取有 40 文件、逐文件 20 MiB、总 300 MiB 上限。
- **错误卫生**：只回 ``{data}`` 成功体；错误一律交给既有异常处理器生成稳定
  ``{error:{code,message,details}}``，本层不输出异常 repr / 请求正文 / 媒体
  bytes / 路径；用户文本只出现在成功 data。
- **依赖冻结情况**：``workflow_upload``（创建命令 / 上传 DTO）、
  ``workflow_generation``（StartGenerationCommand / StartedGenerationJob）、
  ``workflow_review``（ReviewCommand）与 ``contracts`` 已冻结并可直接使用；
  ``IntakeQueryService`` / ``IntakeValidationService``（S3-04B6）与提交门面
  （S3-04B5）所在分支尚未合入本 worktree —— 本模块以等名 Protocol 声明其
  **冻结形状**（见模块 docstring 中每个 Protocol），测试注入 fake，合入后由
  组合根直接装配，**不在本模块复制 Application 逻辑**。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Response, UploadFile
from fastapi import File as FileParam
from fastapi import Form as FormParam
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, field_validator

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
    NotFoundError,
    to_iso8601,
)
from commerce_ops.application.intake.contracts import (
    Confidence,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDimension,
    ProposalDraft,
    ProposalField,
)
from commerce_ops.application.intake.workflow_generation import (
    StartGenerationCommand,
    StartedGenerationJob,
)
from commerce_ops.application.intake.workflow_review import ReviewCommand
from commerce_ops.application.intake.workflow_upload import (
    AcceptedUpload,
    CreateIntakeCommand,
    CreateIntakeResult,
    DuplicateUpload,
    RejectedUpload,
    UploadFileInput,
    UploadWarning,
)

from ..deps import web_execution_context

logger = logging.getLogger("commerce_ops.web.api.intake")

# ---------------------------------------------------------------------------
# 冻结常量（改动须 Codex 审核；与 S3-04 上传合同一致）
# ---------------------------------------------------------------------------

#: API 路由前缀（contract §3）。
API_PREFIX = "/api/v1/intake"
#: 单次上传最大文件数。
MAX_UPLOAD_FILES = 40
#: 单文件最大读取字节（20 MiB）。
MAX_UPLOAD_BYTES_PER_FILE = 20 * 1024 * 1024
#: 单请求累计最大读取字节（300 MiB）。
MAX_UPLOAD_TOTAL_BYTES = 300 * 1024 * 1024
#: 分块读取大小（1 MiB）。
_READ_CHUNK_BYTES = 1024 * 1024

#: 不透明 token 形状（与 application.intake.contracts._OPAQUE_TOKEN_RE 一致）。
_OPAQUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
#: 普通文件名清洗（与 workflow_upload 的普通文件名规则一致）。
_FILENAME_PATH_SEP_RE = re.compile(r"[/\\]")
_FILENAME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
#: MIME ``type/subtype`` token。
_MIME_TOKEN = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*"
_MIME_RE = re.compile(rf"^{_MIME_TOKEN}/{_MIME_TOKEN}$")
#: 稳定 reason token（只进 details，不回显输入值）。
_REASON_EMPTY_INPUT = "empty_input"
_REASON_TOO_MANY_FILES = "too_many_files"
_REASON_FILE_TOO_LARGE = "too_large"
_REASON_BATCH_TOO_LARGE = "batch_too_large"
_REASON_MISSING_FILENAME = "missing_filename"
_REASON_MISSING_IDEMPOTENCY = "missing_idempotency_key"
_REASON_INVALID_TOKEN = "invalid_token"
_REASON_MEDIA_NOT_FOUND = "media_not_found"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr（与 Application 层纪律一致）。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# 确定性派生（session_id / run_id）
# ---------------------------------------------------------------------------


def derive_intake_token(kind: str, *, actor: str, idempotency_key: str | None) -> str:
    """从 (actor, Idempotency-Key) **单向确定性**派生会话 / 运行 token。

    - 相同输入 → 相同输出（重试 / 刷新映射到同一 token）；
    - 不可逆（SHA-256），**不回显原始 Idempotency-Key**；
    - ``kind`` 域隔离（session / ai-run 永不碰撞）；
    - 输出满足 ``_OPAQUE_RE``（字母数字开头，仅 ``[A-Za-z0-9._-]``）。

    输入形状非法时抛稳定 ``InvalidArgumentError``（不回显 key）。
    """
    if not isinstance(kind, str) or not kind.strip():
        raise _invalid("kind", _REASON_INVALID_TOKEN, "kind must be a string")
    cleaned_kind = kind.strip()
    if _OPAQUE_RE.fullmatch(cleaned_kind) is None or len(cleaned_kind) > 48:
        raise _invalid("kind", _REASON_INVALID_TOKEN, "kind must be an opaque token")
    if not isinstance(actor, str) or not actor.strip() or _OPAQUE_RE.fullmatch(actor.strip()) is None:
        raise _invalid("actor", _REASON_INVALID_TOKEN, "actor must be an opaque token")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise _invalid(
            "idempotency_key",
            _REASON_MISSING_IDEMPOTENCY,
            "an idempotency-key header is required for deterministic session and run ids",
        )
    raw = idempotency_key.strip()
    if _OPAQUE_RE.fullmatch(raw) is None:
        raise _invalid("idempotency_key", _REASON_INVALID_TOKEN, "idempotency key must be an opaque token")
    digest = hashlib.sha256(f"{cleaned_kind}\x00{actor.strip()}\x00{raw}".encode("utf-8")).hexdigest()
    return f"{cleaned_kind}-{digest[:48]}"


# ---------------------------------------------------------------------------
# 请求严格形状（Pydantic；未知字段拒绝；strict 类型）
# ---------------------------------------------------------------------------


class _ExpectedVersionBody(BaseModel):
    """只含 ``expected_version`` 的写请求（cancel / validate）。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    expected_version: int

    @field_validator("expected_version")
    @classmethod
    def _not_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("expected_version must be a non-negative integer")
        return value


class _AiStartBody(BaseModel):
    """AI 生成启动请求：只接受 expected_version + product_type_key。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    expected_version: int
    product_type_key: str

    @field_validator("expected_version")
    @classmethod
    def _not_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("expected_version must be a non-negative integer")
        return value

    @field_validator("product_type_key")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("product_type_key must not be empty")
        return value


class _ReviewBody(BaseModel):
    """审核动作请求：expected_version + 白名单 action + 严格 params。

    params 的逐动作 schema / 类型 / 缺省校验由 Application
    （``IntakeReviewService``）完成，本层只保证顶层形状。
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    expected_version: int
    action: str
    params: dict[str, Any]

    @field_validator("expected_version")
    @classmethod
    def _not_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("expected_version must be a non-negative integer")
        return value


class _ApplyBody(BaseModel):
    """Apply 请求：expected_version + warnings_confirmed。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    expected_version: int
    warnings_confirmed: bool

    @field_validator("expected_version")
    @classmethod
    def _not_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("expected_version must be a non-negative integer")
        return value


# ---------------------------------------------------------------------------
# Web 侧中性值 DTO（组合根 / Application-facing 服务返回；非 Repository DTO）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class MediaAsset:
    """一条**脱敏**媒体资产（公开投影用；不含路径、hash、bytes 或 manifest 原文）。

    由注入的 ``IntakeMediaService`` 从 Session 持久 manifest 受控派生：只携带
    展示所需元数据。构造即校验（不回显输入值）；``repr`` 恒 ``<redacted>``。
    """

    media_id: str
    filename: str | None
    mime_type: str | None
    width: int | None
    height: int | None

    def __init__(
        self,
        *,
        media_id: object,
        filename: object = None,
        mime_type: object = None,
        width: object = None,
        height: object = None,
    ) -> None:
        if not isinstance(media_id, str) or _OPAQUE_RE.fullmatch(media_id) is None:
            raise _invalid("media_id", "invalid_token", "media_id must be an opaque token")
        cleaned_filename: str | None = None
        if filename is not None:
            cleaned_filename = _clean_plain_name(filename, field="filename")
        cleaned_mime: str | None = None
        if mime_type is not None:
            if not isinstance(mime_type, str) or _MIME_RE.fullmatch(mime_type.strip()) is None:
                raise _invalid("mime_type", "invalid_mime", "mime_type must be a type/subtype token")
            cleaned_mime = mime_type.strip()
        object.__setattr__(self, "media_id", media_id)
        object.__setattr__(self, "filename", cleaned_filename)
        object.__setattr__(self, "mime_type", cleaned_mime)
        object.__setattr__(self, "width", _clean_positive_int(width, field="width"))
        object.__setattr__(self, "height", _clean_positive_int(height, field="height"))

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class MediaContent:
    """一次受控媒体读取结果（GET media 端点）：bytes + 展示 MIME。

    组合根由 ``IntakeTemporaryStorage.read_media`` 等安全读取实现装配；
    本对象不含路径 / 原始文件名，MIME 只用于 HTTP Content-Type。
    """

    content: bytes
    mime_type: str | None

    def __init__(self, *, content: object, mime_type: object = None) -> None:
        if not isinstance(content, bytes):
            raise _invalid("content", "invalid_type", "content must be bytes")
        cleaned_mime: str | None = None
        if mime_type is not None:
            if not isinstance(mime_type, str) or _MIME_RE.fullmatch(mime_type.strip()) is None:
                raise _invalid("mime_type", "invalid_mime", "mime_type must be a type/subtype token")
            cleaned_mime = mime_type.strip()
        object.__setattr__(self, "content", content)
        object.__setattr__(self, "mime_type", cleaned_mime)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ProductTypeOption:
    """一个可选的 Product Type（公开投影用）。

    由注入的 ``IntakeProductTypesQuery`` 从受控 Product Type 目录派生；
    ``label_es`` 为展示用西语标签（可为 None）。``repr`` 恒 ``<redacted>``。
    """

    product_type_key: str
    label_es: str | None

    def __init__(self, *, product_type_key: object, label_es: object = None) -> None:
        if not isinstance(product_type_key, str):
            raise _invalid("product_type_key", "invalid_type", "product_type_key must be a string")
        stripped = product_type_key.strip()
        # 机器 token：小写字母数字 + [._-]（与 _clean_machine 形状一致）。
        if not stripped or _MACHINE_TOKEN_RE.fullmatch(stripped) is None:
            raise _invalid("product_type_key", "invalid_token", "product_type_key must be a machine token")
        cleaned_label: str | None = None
        if label_es is not None:
            cleaned_label = _clean_plain_text(label_es, field="label_es", max_length=2000)
        object.__setattr__(self, "product_type_key", stripped)
        object.__setattr__(self, "label_es", cleaned_label)

    def __repr__(self) -> str:
        return _redacted_repr(self)


_MACHINE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")


def _clean_plain_name(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _FILENAME_PATH_SEP_RE.search(stripped) is not None or _FILENAME_CONTROL_RE.search(stripped) is not None:
        raise _invalid(field, "invalid_name", f"{field} must be a plain name without separators or control characters")
    if len(stripped.encode("utf-8")) > 180:
        raise _invalid(field, "too_long", f"{field} is too long")
    return stripped


def _clean_plain_text(value: object, *, field: str, max_length: int) -> str:
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if len(stripped) > max_length:
        raise _invalid(field, "too_long", f"{field} is too long")
    if _FILENAME_CONTROL_RE.search(stripped) is not None:
        raise _invalid(field, "control_characters", f"{field} must not contain control characters")
    return stripped


def _clean_positive_int(value: object, *, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, "invalid_type", f"{field} must be a positive integer or None")
    if value <= 0:
        raise _invalid(field, "out_of_range", f"{field} must be a positive integer")
    return value


# ---------------------------------------------------------------------------
# Application-facing Protocol（冻结形状；组合根注入实现）
# ---------------------------------------------------------------------------


@runtime_checkable
class IntakeCreateService(Protocol):
    """创建 Intake Session 的 Application 服务面（S3-04B1 ``workflow_upload``）。"""

    def create(self, command: CreateIntakeCommand) -> CreateIntakeResult:
        """处理一次创建命令；capability / 重复 / 上传门禁由服务执行。"""
        ...


@runtime_checkable
class IntakeQueryService(Protocol):
    """只读 Session 查询服务面（S3-04B6 ``workflow_query``；Reader 可查）。"""

    def get(self, session_id: str, context: ExecutionContext) -> IntakeSession:
        """读取一个持久 Session；缺失抛 NotFoundError。"""
        ...


@runtime_checkable
class IntakeGenerationStartService(Protocol):
    """AI 生成 Job 启动服务面（S3-04B4 ``StartGenerationService``）。"""

    def start(
        self,
        command: StartGenerationCommand,
        *,
        at: object = None,
    ) -> StartedGenerationJob:
        """持久 AI_RUNNING 并返回已启动 Job。"""
        ...


@runtime_checkable
class IntakeGenerationCompleteService(Protocol):
    """AI 生成 Job 完成 / 取消服务面（S3-04B4 ``CompleteGenerationService``）。"""

    def complete(
        self,
        job: StartedGenerationJob,
        *,
        context: ExecutionContext,
        at: object = None,
    ) -> IntakeSession:
        """后台完成一次已启动 Job（恰一次转调；迟到 / 失败由 Application 处理）。"""
        ...

    def cancel(
        self,
        *,
        session_id: object,
        expected_version: object,
        context: ExecutionContext,
        run_id: object,
        at: object = None,
    ) -> IntakeSession:
        """取消一次 AI Run（薄转调）。"""
        ...


@runtime_checkable
class IntakeReviewService(Protocol):
    """审核动作白名单服务面（S3-04B3 ``workflow_review``）。"""

    def execute(self, command: ReviewCommand) -> IntakeSession:
        """执行一次审核编辑（CAS）；返回持久化后的新 Session。"""
        ...


@runtime_checkable
class IntakeValidationService(Protocol):
    """确定性校验服务面（S3-04B6 ``workflow_validation``）。"""

    def execute(self, session_id: str, expected_version: int, context: ExecutionContext) -> IntakeSession:
        """刷新 Proposal 问题码（写操作；返回持久化后的新 Session）。"""
        ...


@runtime_checkable
class IntakeSubmissionService(Protocol):
    """Apply 提交门面（S3-04B5 ``workflow_submission``）。

    命令字段形状与 S3-04B5 ``IntakeSubmissionCommand`` 一致（session_id /
    expected_version / warnings_confirmed / context / 可选 change_reason）；
    组合根装配时可用适配函数把关键字调用映射为真实命令对象，本层不复制
    Application 逻辑。
    """

    def execute(
        self,
        *,
        session_id: str,
        expected_version: int,
        warnings_confirmed: bool,
        context: ExecutionContext,
    ) -> Any:
        """执行提交；成功返回携带正式身份的 Apply 结果。"""
        ...


@runtime_checkable
class IntakeMediaService(Protocol):
    """安全媒体读取 / 目录查询 Port（组合根注入）。

    只接收 ``session_id`` / ``media_id`` token，返回脱敏值（本层定义的
    ``MediaAsset`` / ``MediaContent``）或 None；不接收客户端路径、不暴露
    文件路径 / manifest 原文 / bytes 之外的元数据。
    """

    def list_assets(self, *, session_id: str) -> tuple[MediaAsset, ...]:
        """列出 Session 的脱敏媒体资产（持久 manifest 顺序）。"""
        ...

    def read(self, *, session_id: str, media_id: str) -> MediaContent | None:
        """读取一条受控媒体 bytes；不存在返回 None。"""
        ...


@runtime_checkable
class IntakeProductTypesQuery(Protocol):
    """Product Type 选项查询 Port（组合根注入）。"""

    def list_product_types(self) -> tuple[ProductTypeOption, ...]:
        """返回可选的 Product Type 选项。"""
        ...


@runtime_checkable
class IntakeAiScheduler(Protocol):
    """进程内 AI 后台调度 Port。

    ``schedule`` 负责把已启动的 Job 安排为**恰一次** ``complete``（迟到结果 /
    失败语义由 Application 处理）。实现可选用线程 / ASGI 后台任务 / 队列；
    本模块提供默认线程实现 ``InProcessAiBackgroundScheduler``。
    """

    def schedule(self, *, job: StartedGenerationJob, context: ExecutionContext) -> None:
        """安排一次后台 complete；本方法自身必须快速返回。"""
        ...


@dataclass(frozen=True, slots=True)
class IntakeApiServices:
    """Intake API 的全部注入服务（工厂创建 router 时提供）。"""

    query: IntakeQueryService
    create: IntakeCreateService
    generation_start: IntakeGenerationStartService
    generation_complete: IntakeGenerationCompleteService
    review: IntakeReviewService
    validation: IntakeValidationService
    submission: IntakeSubmissionService
    media: IntakeMediaService
    product_types: IntakeProductTypesQuery


class InProcessAiBackgroundScheduler:
    """进程内（线程）AI 后台调度最小实现（Stage 3；持久 Worker 属后续阶段）。

    每个 Job 启动一个 daemon 线程，在后台**恰调用一次**注入
    ``IntakeGenerationCompleteService.complete(job, context=...)``；任何异常只
    进入受控服务端日志，不回显给浏览器。迟到 / 失败语义全部由 Application
    判定（不自动重试 / 不切模型 / 不 sleep）。
    """

    __slots__ = ("_complete",)

    def __init__(self, *, complete: IntakeGenerationCompleteService) -> None:
        if complete is None or not hasattr(complete, "complete"):
            raise InvalidArgumentError(
                "a completion service is required to build the in-process scheduler",
                details={"field": "complete", "reason": "dependency_invalid"},
            )
        self._complete = complete

    def schedule(self, *, job: StartedGenerationJob, context: ExecutionContext) -> None:
        thread = threading.Thread(
            target=self._run,
            args=(job, context),
            name="intake-ai-complete",
            daemon=True,
        )
        thread.start()

    def _run(self, job: StartedGenerationJob, context: ExecutionContext) -> None:
        try:
            self._complete.complete(job=job, context=context)
        except Exception:  # noqa: BLE001 - 后台失败只进受控服务端日志
            logger.exception("background ai completion failed")


# ---------------------------------------------------------------------------
# 公开投影（受保护 Session data；不泄漏内部值）
# ---------------------------------------------------------------------------


def project_session(
    session: IntakeSession,
    *,
    capabilities: frozenset[str],
    media_assets: tuple[MediaAsset, ...],
    product_types: tuple[ProductTypeOption, ...],
) -> dict[str, Any]:
    """把一个持久 ``IntakeSession`` 投影为公开 data（固定结构）。

    固定键：``session_id`` / ``status`` / ``expected_version`` /
    ``created_at`` / ``updated_at`` / ``natural_language`` / ``ai`` /
    ``proposal`` / ``media`` / ``diagnostics`` / ``product_types`` /
    ``capabilities``。

    明确**不包含**：``input_manifest_json`` 原文、模型 ``raw_text``、Profile
    ``credential_ref`` / 摘要原文、``source_revision_id`` / Apply 恢复身份
    （mutation_id / apply hash）、文件路径、媒体 bytes 与任何敏感字段。
    ``natural_language`` 只出现于成功 data（本投影为受保护内部面）。
    """
    return {
        "session_id": session.session_id,
        "status": session.status.value,
        "expected_version": session.version,
        "created_at": to_iso8601(session.created_at),
        "updated_at": to_iso8601(session.updated_at),
        "natural_language": session.input_text,
        "ai": _ai_state(session),
        "proposal": _proposal_to_public(session.proposal),
        "media": {"assets": [_media_asset_to_public(asset, session.session_id) for asset in media_assets]},
        "diagnostics": _diagnostics(session),
        "product_types": [_option_to_public(option) for option in product_types],
        "capabilities": sorted(capabilities),
    }


def _ai_state(session: IntakeSession) -> dict[str, Any]:
    """Session 的安全 AI 状态（白名单，无 raw_text / profile 摘要原文）。"""
    audit = session.ai_run_audit
    running = session.status is IntakeSessionStatus.AI_RUNNING
    if audit is None:
        return {
            "status": "idle",
            "run_id": None,
            "resume_status": None,
            "model": None,
            "started_at": None,
            "finished_at": None,
            "errors": [],
            "warnings": [],
        }
    return {
        "status": "running" if running else audit.status.value,
        "run_id": session.ai_run_id if running else audit.run_id,
        "resume_status": session.resume_status.value if running and session.resume_status is not None else None,
        "model": _model_from_profile_summary(audit.profile_summary),
        "started_at": to_iso8601(audit.started_at),
        "finished_at": to_iso8601(audit.finished_at) if audit.finished_at is not None else None,
        "errors": list(audit.errors),
        "warnings": list(audit.warnings),
    }


def _model_from_profile_summary(profile_summary: str) -> str | None:
    """从冻结 Profile 摘要（白名单 canonical JSON）取 ``model``（安全字段）。

    任何解析 / 形状异常都返回 None（不把摘要原文泄漏给浏览器，不抛错）。
    """
    try:
        parsed = json.loads(profile_summary)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    model = parsed.get("model")
    if isinstance(model, str) and model.strip() and _FILENAME_CONTROL_RE.search(model) is None:
        return model.strip()
    return None


def _proposal_to_public(proposal: ProposalDraft | None) -> dict[str, Any] | None:
    """Proposal 完整可审核结构（无 raw_text / manifest / 内部审计）。"""
    if proposal is None:
        return None
    return {
        "ai_run_id": proposal.ai_run_id,
        "product_type_key": proposal.product_type_key,
        "adapter_version": proposal.adapter_version,
        "product_key_candidate": proposal.product_key_candidate,
        "name_es": proposal.name_es,
        "initial_hero_version_name": proposal.initial_hero_version_name,
        "product_fields": [_field_to_public(field) for field in proposal.product_fields],
        "styles": [_style_to_public(style) for style in proposal.styles],
        "unused_media_ids": list(proposal.unused_media_ids),
        "warnings": list(proposal.warnings),
        "errors": list(proposal.errors),
        "generated_at": to_iso8601(proposal.generated_at),
    }


def _style_to_public(style: DraftStyle) -> dict[str, Any]:
    return {
        "style_id": style.style_id,
        "name_es": style.name_es,
        "fields": [_field_to_public(field) for field in style.fields],
        "variants": [_variant_to_public(variant) for variant in style.variants],
    }


def _variant_to_public(variant: DraftVariant) -> dict[str, Any]:
    return {
        "variant_id": variant.variant_id,
        "review_name": variant.review_name,
        "color": _dimension_to_public(variant.color_dimension),
        "size": _dimension_to_public(variant.size_dimension),
        "fields": [_field_to_public(field) for field in variant.fields],
        "hero_media_ids": list(variant.hero_media_ids),
        "detail_media_ids": list(variant.detail_media_ids),
    }


def _dimension_to_public(dimension: ProposalDimension | None) -> dict[str, Any] | None:
    """color / size 维度：None（不适用）→ null；否则返回当前受控选择。"""
    if dimension is None:
        return None
    current = dimension.current
    return {
        "current": (
            {"code": current.code, "label_es": current.label_es} if current is not None else None
        ),
        "confidence": dimension.confidence.value if dimension.confidence is not None else None,
        "manually_edited": dimension.manually_edited,
    }


def _field_to_public(field: ProposalField) -> dict[str, Any]:
    return {
        "field_key": field.field_key,
        "label_zh": field.label_zh,
        "explanation_zh": field.explanation_zh,
        "confidence": _confidence_value(field.confidence),
        # value_json 为 canonical JSON object 文本：可作为字段编辑值返回。
        "value_json": field.value_json,
        "evidence": [_evidence_to_public(item) for item in field.evidence],
        "warning_codes": list(field.warning_codes),
        "manually_edited": field.manually_edited,
    }


def _confidence_value(confidence: Confidence) -> str:
    return confidence.value


def _evidence_to_public(item: EvidenceItem) -> dict[str, Any]:
    return {
        "evidence_type": item.evidence_type,
        "source_id": item.source_id,
        "summary_zh": item.summary_zh,
    }


def _diagnostics(session: IntakeSession) -> dict[str, Any]:
    """确定性诊断：proposal 级问题码（无 proposal → 空）。"""
    if session.proposal is None:
        return {"errors": [], "warnings": []}
    return {
        "errors": list(session.proposal.errors),
        "warnings": list(session.proposal.warnings),
    }


def _media_asset_to_public(asset: MediaAsset, session_id: str) -> dict[str, Any]:
    return {
        "media_id": asset.media_id,
        "filename": asset.filename,
        "mime_type": asset.mime_type,
        "width": asset.width,
        "height": asset.height,
        "thumbnail_url": _media_url(session_id, asset.media_id),
    }


def _option_to_public(option: ProductTypeOption) -> dict[str, Any]:
    return {
        "product_type_key": option.product_type_key,
        "label_es": option.label_es,
    }


def _media_url(session_id: str, media_id: str) -> str:
    return f"{API_PREFIX}/sessions/{session_id}/media/{media_id}"


# ---------------------------------------------------------------------------
# 上传读取（multipart；硬上限；不接受客户端路径）
# ---------------------------------------------------------------------------


def _require_session_token(value: str, *, field: str) -> str:
    """路径上的不透明 token：非法形状 → NotFoundError（与未知资源同语义）。"""
    if isinstance(value, str) and _OPAQUE_RE.fullmatch(value) is not None:
        return value
    raise NotFoundError(
        "no intake session found for the requested session_id",
        details={"field": field, "reason": "session_not_found"},
    )


def _clean_client_filename(value: str | None, *, index: int) -> str:
    """multipart 文件必须携带普通文件名（拒绝空 / 路径 / 控制字符）。"""
    if value is None or not value.strip():
        raise _invalid("files", _REASON_MISSING_FILENAME, "every uploaded file must carry a plain filename")
    stripped = value.strip()
    if _FILENAME_PATH_SEP_RE.search(stripped) is not None or _FILENAME_CONTROL_RE.search(stripped) is not None:
        raise _invalid("files", "invalid_filename", "uploaded filenames must be plain names without separators")
    if len(stripped.encode("utf-8")) > 180:
        raise _invalid("files", "filename_too_long", "uploaded filename is too long")
    return stripped


def _declared_mime(upload: UploadFile) -> str:
    content_type = getattr(upload, "content_type", None)
    if isinstance(content_type, str) and content_type.strip() and _MIME_RE.fullmatch(content_type.strip()):
        return content_type.strip()
    return "application/octet-stream"


async def _read_upload_files(uploads: list[UploadFile]) -> list[UploadFileInput]:
    """按请求顺序读取上传文件并构造 ``UploadFileInput``（硬上限，fail-closed）。

    违反上限（文件数 / 逐文件 / 总字节）抛稳定 ``InvalidArgumentError``，
    details 只含 field + reason（不回显文件名 / 内容）。file_ref 按请求顺序
    生成（``file-1`` … ``file-N``）。
    """
    if len(uploads) > MAX_UPLOAD_FILES:
        raise _invalid("files", _REASON_TOO_MANY_FILES, "the request carries too many files")
    inputs: list[UploadFileInput] = []
    total = 0
    for index, upload in enumerate(uploads, start=1):
        filename = _clean_client_filename(getattr(upload, "filename", None), index=index)
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = await upload.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES_PER_FILE:
                raise _invalid("files", _REASON_FILE_TOO_LARGE, "an uploaded file exceeds the size limit")
            chunks.append(chunk)
        if size > MAX_UPLOAD_TOTAL_BYTES - total:
            raise _invalid("files", _REASON_BATCH_TOO_LARGE, "the uploaded batch exceeds the total size limit")
        total += size
        inputs.append(
            UploadFileInput(
                file_ref=f"file-{index}",
                client_filename=filename,
                declared_mime=_declared_mime(upload),
                content=b"".join(chunks),
            )
        )
    return inputs


# ---------------------------------------------------------------------------
# 上传结果 → 公开 JSON
# ---------------------------------------------------------------------------


def _accepted_to_public(item: AcceptedUpload) -> dict[str, Any]:
    fact = item.fact
    return {
        "file_ref": item.file_ref,
        "media_id": fact.media_id,
        "filename": fact.filename,
        "format": fact.image_format,
        "width": fact.width,
        "height": fact.height,
    }


def _duplicate_to_public(item: DuplicateUpload) -> dict[str, Any]:
    return {"file_ref": item.file_ref, "media_id": item.media_id}


def _rejected_to_public(item: RejectedUpload) -> dict[str, Any]:
    return {"file_ref": item.file_ref, "issues": [issue.value for issue in item.issues]}


def _warning_to_public(item: UploadWarning) -> dict[str, Any]:
    return {
        "left_media_id": item.left_media_id,
        "right_media_id": item.right_media_id,
        "distance": item.distance,
    }


def _create_result_to_public(result: CreateIntakeResult) -> dict[str, Any]:
    return {
        "session_id": result.session_id,
        "status": result.status.value,
        "files": {
            "accepted": [_accepted_to_public(item) for item in result.accepted],
            "duplicates": [_duplicate_to_public(item) for item in result.duplicates],
            "rejected": [_rejected_to_public(item) for item in result.rejected],
            "warnings": [_warning_to_public(item) for item in result.warnings],
        },
    }


# ---------------------------------------------------------------------------
# Router 工厂
# ---------------------------------------------------------------------------


def create_intake_router(
    services: IntakeApiServices,
    *,
    ai_scheduler: IntakeAiScheduler | None = None,
) -> APIRouter:
    """构造 Intake API router（显式注入；不读取环境 / 数据根 / 文件）。

    ``ai_scheduler`` 缺省时使用 ``InProcessAiBackgroundScheduler``（用
    ``services.generation_complete`` 构造），保证 Stage 3 进程内主链路可用；
    组合装配可注入自定义调度器（持久 Worker 属后续阶段）。
    """
    if not isinstance(services, IntakeApiServices):
        raise InvalidArgumentError(
            "services must be an IntakeApiServices bundle",
            details={"field": "services", "reason": "dependency_invalid"},
        )
    scheduler: IntakeAiScheduler = (
        ai_scheduler
        if ai_scheduler is not None
        else InProcessAiBackgroundScheduler(complete=services.generation_complete)
    )

    router = APIRouter(prefix=API_PREFIX)

    # -- 创建（multipart：description + files；Viewer 由 Application 拒绝） ------

    @router.post("/sessions", name="intake:create_session")
    async def create_session(
        ctx: ExecutionContext = Depends(web_execution_context),
        description: str | None = FormParam(default=None),
        files: list[UploadFile] = FileParam(default=[]),
    ) -> Response:
        session_id = derive_intake_token(
            "session",
            actor=ctx.actor,
            idempotency_key=ctx.idempotency_key,
        )
        natural_language = None
        if description is not None and description.strip():
            natural_language = description
        inputs = await _read_upload_files(list(files))
        if natural_language is None and not inputs:
            raise _invalid("description", _REASON_EMPTY_INPUT, "a create requires description text or files")
        command = CreateIntakeCommand(
            session_id=session_id,
            natural_language=natural_language,
            uploads=tuple(inputs),
            context=ctx,
        )
        result = await run_in_threadpool(services.create.create, command)
        return Response(
            content=json.dumps({"data": _create_result_to_public(result)}, ensure_ascii=False),
            media_type="application/json",
        )

    # -- GET Session（受保护公开投影） ------------------------------------------

    @router.get("/sessions/{session_id}", name="intake:get_session")
    def get_session(
        session_id: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        session = services.query.get(session_id=session_id, context=ctx)
        assets = services.media.list_assets(session_id=session.session_id)
        types = services.product_types.list_product_types()
        return _json_data(
            project_session(
                session,
                capabilities=frozenset(item.value for item in ctx.capabilities),
                media_assets=assets,
                product_types=types,
            )
        )

    # -- AI 生成启动 ------------------------------------------------------------

    @router.post("/sessions/{session_id}/ai-runs", name="intake:start_ai_run")
    def start_ai_run(
        session_id: str,
        body: _AiStartBody,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        run_id = derive_intake_token(
            "ai-run",
            actor=ctx.actor,
            idempotency_key=ctx.idempotency_key,
        )
        command = StartGenerationCommand(
            session_id=session_id,
            expected_version=body.expected_version,
            context=ctx,
            run_id=run_id,
            product_type_key=body.product_type_key,
        )
        job = services.generation_start.start(command)
        # 先构造 AI_RUNNING 投影，再交后台调度器**恰一次** complete。
        data = project_session(
            job.running_session,
            capabilities=frozenset(item.value for item in ctx.capabilities),
            media_assets=services.media.list_assets(session_id=session_id),
            product_types=services.product_types.list_product_types(),
        )
        scheduler.schedule(job=job, context=ctx)
        return _json_data(data)

    # -- AI 生成取消 ------------------------------------------------------------

    @router.post(
        "/sessions/{session_id}/ai-runs/{run_id}/cancel",
        name="intake:cancel_ai_run",
    )
    def cancel_ai_run(
        session_id: str,
        run_id: str,
        body: _ExpectedVersionBody,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        run_id = _require_run_token(run_id)
        session = services.generation_complete.cancel(
            session_id=session_id,
            expected_version=body.expected_version,
            context=ctx,
            run_id=run_id,
        )
        return _projected(session, ctx, services)

    # -- 审核动作 --------------------------------------------------------------

    @router.post("/sessions/{session_id}/review/actions", name="intake:review_action")
    def review_action(
        session_id: str,
        body: _ReviewBody,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        command = ReviewCommand(
            session_id=session_id,
            expected_version=body.expected_version,
            action=body.action,
            params=body.params,
            context=ctx,
        )
        session = services.review.execute(command)
        return _projected(session, ctx, services)

    # -- 校验 ------------------------------------------------------------------

    @router.post("/sessions/{session_id}/validate", name="intake:validate")
    def validate_session(
        session_id: str,
        body: _ExpectedVersionBody,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        session = services.validation.execute(
            session_id=session_id,
            expected_version=body.expected_version,
            context=ctx,
        )
        return _projected(session, ctx, services)

    # -- Apply -----------------------------------------------------------------

    @router.post("/sessions/{session_id}/apply", name="intake:apply")
    def apply_session(
        session_id: str,
        body: _ApplyBody,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        result = services.submission.execute(
            session_id=session_id,
            expected_version=body.expected_version,
            warnings_confirmed=body.warnings_confirmed,
            context=ctx,
        )
        data = _apply_result_to_public(result)
        return _json_data(data)

    # -- 受控媒体 ---------------------------------------------------------------

    @router.get("/sessions/{session_id}/media/{media_id}", name="intake:media")
    def get_media(
        session_id: str,
        media_id: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        del ctx  # 媒体读取的安全门禁由注入的 IntakeMediaService 承担
        session_id = _require_session_token(session_id, field="session_id")
        if not isinstance(media_id, str) or _OPAQUE_RE.fullmatch(media_id) is None:
            raise NotFoundError(
                "no media found for the requested media_id",
                details={"field": "media_id", "reason": _REASON_MEDIA_NOT_FOUND},
            )
        content = services.media.read(session_id=session_id, media_id=media_id)
        if content is None:
            raise NotFoundError(
                "no media found for the requested media_id",
                details={"field": "media_id", "reason": _REASON_MEDIA_NOT_FOUND},
            )
        etag = hashlib.sha256(content.content).hexdigest()
        return Response(
            content=content.content,
            media_type=content.mime_type if content.mime_type is not None else "application/octet-stream",
            headers={"ETag": f'"{etag}"'},
        )

    return router


def _require_run_token(value: str) -> str:
    if isinstance(value, str) and _OPAQUE_RE.fullmatch(value) is not None:
        return value
    raise _invalid("run_id", _REASON_INVALID_TOKEN, "run_id must be an opaque token")


def _projected(
    session: IntakeSession,
    ctx: ExecutionContext,
    services: IntakeApiServices,
) -> Response:
    data = project_session(
        session,
        capabilities=frozenset(item.value for item in ctx.capabilities),
        media_assets=services.media.list_assets(session_id=session.session_id),
        product_types=services.product_types.list_product_types(),
    )
    return _json_data(data)


def _apply_result_to_public(result: Any) -> dict[str, Any]:
    """Apply 结果公开输出（成功返回 product_url）。

    接受携带正式身份的 Apply 结果（S3-04B5 门面 / ``IntakeApplyResult``）；
    只读稳定字段，不回显正文 / 媒体 / 路径。
    """
    session_id = getattr(result, "session_id", None)
    status = getattr(result, "status", None)
    product_key = getattr(result, "product_key", None)
    status_value = getattr(status, "value", status)
    if not isinstance(status_value, str) or not status_value:
        raise InvalidArgumentError(
            "the submission result is invalid",
            details={"field": "result", "reason": "submission_result_invalid"},
        )
    if not isinstance(product_key, str) or not product_key:
        raise InvalidArgumentError(
            "the submission result is missing the product identity",
            details={"field": "result", "reason": "submission_result_invalid"},
        )
    data: dict[str, Any] = {
        "session_id": session_id if isinstance(session_id, str) else "",
        "status": status_value,
        "product_key": product_key,
        "product_url": f"/products/{product_key}",
    }
    cleanup_warning = getattr(result, "cleanup_warning", False)
    if isinstance(cleanup_warning, bool):
        data["cleanup_warning"] = cleanup_warning
    return data


def _json_data(data: dict[str, Any]) -> Response:
    return Response(content=json.dumps({"data": data}, ensure_ascii=False), media_type="application/json")


__all__ = [
    # 常量
    "API_PREFIX",
    "MAX_UPLOAD_FILES",
    "MAX_UPLOAD_BYTES_PER_FILE",
    "MAX_UPLOAD_TOTAL_BYTES",
    # 工厂与注入
    "create_intake_router",
    "IntakeApiServices",
    # Application-facing Protocol（冻结形状；组合根装配）
    "IntakeCreateService",
    "IntakeQueryService",
    "IntakeGenerationStartService",
    "IntakeGenerationCompleteService",
    "IntakeReviewService",
    "IntakeValidationService",
    "IntakeSubmissionService",
    "IntakeMediaService",
    "IntakeProductTypesQuery",
    "IntakeAiScheduler",
    "InProcessAiBackgroundScheduler",
    # Web 侧中性值
    "MediaAsset",
    "MediaContent",
    "ProductTypeOption",
    # 投影 / 派生
    "project_session",
    "derive_intake_token",
]
