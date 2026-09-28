"""Intake 薄 FastAPI API（S3-04D1，plans/2026-09-06-v2-s3-04-web-intake.md §3 + §6 补充合同）。

本模块把「网页商品入库」四步流程的浏览器操作映射为 8 个 JSON API + 1 个受控
GET 媒体端点（全部位于 ``/api/v1/intake`` 前缀下）：

- ``POST /sessions``：multipart 创建（``description`` 文本 + ``files``），
  ``file_ref`` 按请求顺序生成；``session_id`` 由 (actor, Idempotency-Key)
  单向确定性派生。创建返回后记一条**结构化计数**日志（accepted/duplicates/
  rejected/warnings 数量），不记文件名 / 正文 / 路径 / bytes / token / 凭证。
- ``GET /sessions/{session_id}``：受保护 Session 公开投影。
- ``POST /sessions/{session_id}/ai-runs``：启动一次 AI 生成。**顺序纪律**：
  READ/Session 门禁与全部投影依赖（media assets、product types 选项）在
  ``start`` **之前**准备；``start`` 成功持久 AI_RUNNING 后**立即**交给注入
  后台调度器恰一次 complete（其间无可失败查询 / 投影）；响应返回 AI_RUNNING
  投影。
- ``POST /sessions/{session_id}/ai-runs/{run_id}/cancel``：取消 AI 生成。
- ``POST /sessions/{session_id}/review/actions``：审核动作白名单编辑。
  浏览器**不得提交** ``adapter_version`` 或新建对象的内部 ID：
  ``switch_product_type`` 只收 ``product_type_key``（``adapter_version`` 经注入
  Product Type 选项查询内部取得）；``create_style`` 只收 ``name_es``；
  ``create_variant`` 只收**现有** ``style_id`` + ``review_name``；
  ``split_variant`` 只收**现有** ``variant_id`` / ``new_review_name`` / 可选媒体
  列表。新 ``style_id`` / ``variant_id`` 由 (actor, Idempotency-Key) 域隔离
  确定性派生后再构造 ``ReviewCommand``。其余动作严格透传白名单参数。
  ``edit_variant_color`` / ``edit_variant_size``（Codex follow-up #3）为**纯透传**
  动作：只收**现有** ``variant_id`` + ``current``（null = 清空为不适用，或恰含
  ``code``/``label_es`` 的对象），**不派生新内部 ID**；``current`` 的严格形状 /
  内容校验由 Application（``IntakeReviewService`` 的 ``_ACTION_SPECS``）在 Session
  IO 前执行。
- ``POST /sessions/{session_id}/validate``：确定性校验刷新（B6）。
- ``POST /sessions/{session_id}/apply``：提交入库。本层构造真实
  ``IntakeSubmissionCommand``（B5 合同）并**恰调用一次**
  ``IntakeSubmissionService.execute(command)``；成功返回 ``product_url``。
- ``POST /sessions/{session_id}/media``：追加本地详情图（multipart
  ``expected_version`` / 可选 ``variant_id`` / ``files``）；未选择变体时进入
  ``unused_media_ids``，返回更新后的完整 Session 投影
  与本批次逐文件上传结果。
- ``GET /sessions/{session_id}/media/{media_id}``：受控媒体读取（MIME/ETag）。
  读取前**必须**先通过 ``query.get``（等价 Application READ 门禁 + Session
  存在性），缺失 Session 不探测媒体。

设计边界（与根 AGENTS.md / S3-04 合同一致）：

- **薄映射**：router 由 ``create_intake_router`` 工厂创建；所有业务动作委托给
  工厂注入的 ``IntakeApiServices``。本模块**不直接访问** Repository、
  DataPaths、文件系统、AI Provider 或 Apply Executor；媒体 bytes 与 Product
  Type 选项经 Application-facing Protocol（``IntakeMediaService`` /
  ``IntakeProductTypesQuery``）受控取得，路径 / manifest 原文 / raw_text /
  credential 不进入公开输出。
- **能力由 Application 判定**：Viewer 可 GET Session / 媒体（READ）；所有写
  操作由注入服务自身的 Capability 检查拒绝（本层不重复实现授权）。CSRF /
  Origin / Host / Idempotency-Key 由全局安全中间件继续处理。
- **请求严格形状**：JSON 写请求只接受合同字段（未知字段拒绝、类型严格）；
  上传读取有 40 文件、逐文件 20 MiB、总 300 MiB 上限；不接受客户端路径 /
  正式 ID / SKU code / Profile / Prompt / adapter_version / hash。现有对象 ID
  作为点击目标引用可提交（白名单动作参数）。
- **错误卫生**：只回 ``{data}`` 成功体；错误一律交给既有异常处理器生成稳定
  ``{error:{code,message,details}}``，本层不输出异常 repr / 请求正文 / 媒体
  bytes / 路径；用户文本只出现在成功 data。
- **依赖冻结情况**：B1/B2/B3/B4/B5/B6 与 contracts 均已合入本分支 ——
  ``IntakeQueryService``（B6）、``IntakeReviewService``（B3）、
  ``IntakeValidationService``（B6）、``IntakeSubmissionService`` /
  ``IntakeSubmissionCommand``（B5）、``StartGenerationService`` /
  ``CompleteGenerationService``（B4）的真实服务类可由组合根注入；本模块以等名
  Protocol 声明其**最小消费面**（与真实签名一致），不在本模块复制 Application
  逻辑。

- **Product Type 选项公开面**：``ProductTypeOption.adapter_version`` 是**内部**
  受控值，只用于 ``switch_product_type`` 在服务端补齐参数；公开 ``product_types``
  每项只含 ``product_type_key`` / ``label_es``（浏览器只读显示，不可提交内部值）。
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
    Capability,
    ConfigurationError,
    ExecutionContext,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
    to_iso8601,
)
from commerce_ops.application.intake.contracts import (
    AiRunAuditStatus,
    Confidence,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDimension,
    ProposalDraft,
    ProposalField,
    PENDING_ADAPTER_VERSION,
    PENDING_PRODUCT_TYPE_KEY,
)
from commerce_ops.application.intake.category_catalog import (
    INTAKE_CATEGORY_CATALOG,
    category_catalog_public,
)
from commerce_ops.application.intake import review as intake_review
from commerce_ops.application.intake.workflow_generation import (
    StartGenerationCommand,
    StartedGenerationJob,
)
from commerce_ops.application.intake.workflow_review import (
    ReviewAction,
    ReviewCommand,
)
from commerce_ops.application.intake.workflow_submission import (
    IntakeSubmissionCommand,
)
from commerce_ops.application.intake.workflow_upload import (
    AcceptedUpload,
    AppendMediaCommand,
    AppendMediaResult,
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
#: 版本 token 形状（adapter_version；与 application 层 _VERSION_TOKEN_RE 一致）。
_VERSION_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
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
_REASON_INVALID_TYPE = "invalid_type"
_REASON_MEDIA_NOT_FOUND = "media_not_found"
_REASON_UNKNOWN_ACTION = "unknown_action"
_REASON_UNKNOWN_PARAM = "unknown_param"
_REASON_MISSING_PARAM = "missing_param"
_REASON_UNKNOWN_PRODUCT_TYPE = "unknown_product_type"

# 这些结构码由当前 Proposal 结构实时派生；公开投影不得继续显示已修复的旧码。
_STRUCTURE_DIAGNOSTIC_CODES = frozenset({
    "variant_missing_hero_media",
    "variant_missing_detail_media",
})
_SKU_PREFLIGHT_DIAGNOSTIC_CODE = "sku_preflight_duplicate"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr（与 Application 层纪律一致）。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# 确定性派生（session_id / run_id / 新建 style·variant 内部 ID）
# ---------------------------------------------------------------------------


def derive_intake_token(kind: str, *, actor: str, idempotency_key: str | None) -> str:
    """从 (actor, Idempotency-Key) **单向确定性**派生内部 token。

    - 相同输入 → 相同输出（重试 / 刷新映射到同一 token）；
    - 不可逆（SHA-256），**不回显原始 Idempotency-Key**；
    - ``kind`` 域隔离（session / ai-run / style / variant 互不碰撞）；
    - ``actor`` 是**已验证非空 str**（如 ``alice@example.com``）即参与哈希，
      不做字符集限制；
    - 输出满足 ``_OPAQUE_RE``（字母数字开头，仅 ``[A-Za-z0-9._-]``）。

    输入形状非法时抛稳定 ``InvalidArgumentError``（不回显 key / actor 内容）。
    """
    if not isinstance(kind, str) or not kind.strip():
        raise _invalid("kind", _REASON_INVALID_TOKEN, "kind must be a string")
    cleaned_kind = kind.strip()
    if _OPAQUE_RE.fullmatch(cleaned_kind) is None or len(cleaned_kind) > 48:
        raise _invalid("kind", _REASON_INVALID_TOKEN, "kind must be an opaque token")
    if not isinstance(actor, str) or not actor.strip():
        raise _invalid("actor", _REASON_INVALID_TOKEN, "actor must be a non-empty string")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise _invalid(
            "idempotency_key",
            _REASON_MISSING_IDEMPOTENCY,
            "an idempotency-key header is required for deterministic tokens",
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
    """AI 生成启动请求：类型可省略，省略时先走通用自动分类入口。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    expected_version: int
    product_type_key: str | None = None

    @field_validator("expected_version")
    @classmethod
    def _not_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("expected_version must be a non-negative integer")
        return value

    @field_validator("product_type_key")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("product_type_key must not be empty")
        return value


class _ReviewBody(BaseModel):
    """审核动作请求：expected_version + 白名单 action + 严格 params。

    params 的逐动作 schema / 类型 / 缺省校验由 Application
    （``IntakeReviewService``）完成；本层只保证顶层形状，并对四类含内部
    派生字段的动作做浏览器参数白名单（见 ``_build_review_params``）。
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
# 审核动作：浏览器参数白名单与内部派生字段
# ---------------------------------------------------------------------------

#: 需 Web 层补齐内部派生字段的动作 → 浏览器**允许提交**的参数键集合。
#: 新增/删除须与 Application 的 ReviewAction 白名单（workflow_review
#: ``_ACTION_SPECS``）保持同步，由 Codex 审核。
_REVIEW_SPECIAL_ACTIONS: dict[ReviewAction, frozenset[str]] = {
    ReviewAction.RECOVER_PROPOSAL: frozenset(),
    # 只收 product_type_key；adapter_version 由注入 Product Type 选项内部解析。
    ReviewAction.SWITCH_PRODUCT_TYPE: frozenset({"product_type_key"}),
    # 只收 name_es；style_id 由 (actor, Idempotency-Key) 确定性派生。
    ReviewAction.CREATE_STYLE: frozenset({"name_es"}),
    # 只收现有 style_id + review_name + 可选媒体；variant_id 确定性派生。
    ReviewAction.CREATE_VARIANT: frozenset({"style_id", "review_name", "media_ids"}),
    # 只收现有 variant_id + new_review_name + 可选媒体列表；new_variant_id 派生。
    ReviewAction.SPLIT_VARIANT: frozenset(
        {"variant_id", "new_review_name", "move_hero_media", "move_detail_media"}
    ),
    # 人工建稿只收用户提供的五个真实名称；类型版本由服务端选项补齐。
    ReviewAction.CREATE_MANUAL_PROPOSAL: frozenset(
        {"name_es", "product_key_candidate", "style_name", "variant_name", "product_type_key"}
    ),
}

#: 上述特殊动作的**必填**浏览器键（缺失 → 稳定 missing_param，不做 raw[key]）。
_REVIEW_SPECIAL_REQUIRED_PARAMS: dict[ReviewAction, frozenset[str]] = {
    ReviewAction.RECOVER_PROPOSAL: frozenset(),
    ReviewAction.SWITCH_PRODUCT_TYPE: frozenset({"product_type_key"}),
    ReviewAction.CREATE_STYLE: frozenset({"name_es"}),
    ReviewAction.CREATE_VARIANT: frozenset({"style_id", "review_name"}),
    ReviewAction.SPLIT_VARIANT: frozenset({"variant_id", "new_review_name"}),
    ReviewAction.CREATE_MANUAL_PROPOSAL: frozenset(
        {"name_es", "product_key_candidate", "style_name", "variant_name", "product_type_key"}
    ),
}

#: 内部 ID 派生域（与 actor + Idempotency-Key 组成单向输入；域隔离防碰撞）。
_DERIVE_STYLE = "style"
_DERIVE_VARIANT = "variant"
_DERIVE_SPLIT = "variant-split"


def _require_mapping(value: object, field: str) -> dict[str, Any]:
    if isinstance(value, (str, bytes)) or not isinstance(value, dict):
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be a JSON object")
    return value


def _require_string(value: object, field: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be a string")
    return value


def _require_string_list(value: object, field: str) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, list):
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be a string array")
    if any(not isinstance(item, str) or isinstance(item, bool) for item in value):
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be a string array")
    return list(value)


def _build_review_params(
    action: ReviewAction,
    params: object,
    *,
    actor: str,
    idempotency_key: str | None,
    product_types: tuple["ProductTypeOption", ...],
) -> dict[str, Any]:
    """构造传给 ``ReviewCommand`` 的最终 params。

    对含内部派生字段的四类动作：先校验浏览器参数 ⊆ 白名单（拒绝内部字段，例如
    ``adapter_version``、新建对象 ``style_id``/``variant_id``/``new_variant_id``），
    再**显式**检查必填键（缺失 → 稳定 ``missing_param``，绝不 raw[key] 泄漏
    KeyError），随后补齐确定性派生的内部字段 / 由注入 Product Type 选项解析
    adapter_version。其余动作把浏览器 params 原样透传（Application 白名单二次
    把关）。

    任何失败抛稳定 ``InvalidArgumentError``（不回显业务值）。
    """
    allowed = _REVIEW_SPECIAL_ACTIONS.get(action)
    if allowed is None:
        return dict(_require_mapping(params, "params"))
    raw = _require_mapping(params, "params")
    for key in raw:
        if key not in allowed:
            raise _invalid(key, _REASON_UNKNOWN_PARAM, "this field is not accepted from the browser for this action")
    for key in _REVIEW_SPECIAL_REQUIRED_PARAMS[action]:
        if key not in raw:
            raise _invalid(key, _REASON_MISSING_PARAM, "this field is required for the action")

    if action is ReviewAction.RECOVER_PROPOSAL:
        return {}

    if action is ReviewAction.SWITCH_PRODUCT_TYPE:
        product_type_key = _require_string(raw["product_type_key"], "product_type_key")
        option = _find_product_type(product_types, product_type_key)
        if option is None:
            raise _invalid(
                "product_type_key",
                _REASON_UNKNOWN_PRODUCT_TYPE,
                "the requested product type is not available",
            )
        # adapter_version 是内部受控值：只来自注入选项，浏览器不可提交。
        return {"product_type_key": product_type_key, "adapter_version": option.adapter_version}

    if action is ReviewAction.CREATE_STYLE:
        return {
            "style_id": derive_intake_token(_DERIVE_STYLE, actor=actor, idempotency_key=idempotency_key),
            "name_es": _require_string(raw["name_es"], "name_es"),
        }

    if action is ReviewAction.CREATE_VARIANT:
        result = {
            "style_id": _require_string(raw["style_id"], "style_id"),
            "variant_id": derive_intake_token(_DERIVE_VARIANT, actor=actor, idempotency_key=idempotency_key),
            "review_name": _require_string(raw["review_name"], "review_name"),
        }
        if "media_ids" in raw:
            result["media_ids"] = _require_string_list(raw["media_ids"], "media_ids")
        return result

    if action is ReviewAction.CREATE_MANUAL_PROPOSAL:
        product_type_key = _require_string(raw["product_type_key"], "product_type_key")
        option = _find_product_type(product_types, product_type_key)
        if option is None:
            raise _invalid(
                "product_type_key",
                _REASON_UNKNOWN_PRODUCT_TYPE,
                "the requested product type is not available",
            )
        return {
            "name_es": _require_string(raw["name_es"], "name_es"),
            "product_key_candidate": _require_string(
                raw["product_key_candidate"], "product_key_candidate"
            ),
            "style_name": _require_string(raw["style_name"], "style_name"),
            "variant_name": _require_string(raw["variant_name"], "variant_name"),
            "product_type_key": product_type_key,
            # 浏览器不能提交此内部值；它来自受控 ProductTypeOption。
            "adapter_version": option.adapter_version,
        }

    # SPLIT_VARIANT
    params_out: dict[str, Any] = {
        "variant_id": _require_string(raw["variant_id"], "variant_id"),
        "new_variant_id": derive_intake_token(_DERIVE_SPLIT, actor=actor, idempotency_key=idempotency_key),
        "new_review_name": _require_string(raw["new_review_name"], "new_review_name"),
    }
    if "move_hero_media" in raw:
        params_out["move_hero_media"] = raw["move_hero_media"]
    if "move_detail_media" in raw:
        params_out["move_detail_media"] = raw["move_detail_media"]
    return params_out


def _find_product_type(
    options: tuple["ProductTypeOption", ...],
    product_type_key: str,
) -> "ProductTypeOption | None":
    for option in options:
        if option.product_type_key == product_type_key:
            return option
    return None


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
    """一次受控媒体读取结果（GET media 端点）：非空 bytes + 展示 MIME。

    组合根由 ``IntakeTemporaryStorage.read_media`` 等安全读取实现装配；
    构造拒绝空 bytes / 非 bytes / 畸形 MIME（fail-closed，错误不回显内容），
    ``repr`` 恒 ``<redacted>``（不含 bytes）。
    """

    content: bytes
    mime_type: str | None

    def __init__(self, *, content: object, mime_type: object = None) -> None:
        if not isinstance(content, bytes) or not content:
            raise _invalid("content", "empty", "media content must be non-empty bytes")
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
    """一个可选的 Product Type（公开投影 + switch_product_type 内部解析用）。

    由注入的 ``IntakeProductTypesQuery`` 从受控 Product Type 目录派生；
    ``label_es`` 为展示用西语标签（可为 None）；``adapter_version`` 为**内部**
    受控版本 token（浏览器可读但不可提交；switch 动作由本层用它补齐参数）。
    ``repr`` 恒 ``<redacted>``。
    """

    product_type_key: str
    label_es: str | None
    adapter_version: str

    def __init__(
        self,
        *,
        product_type_key: object,
        label_es: object = None,
        adapter_version: object = None,
    ) -> None:
        if not isinstance(product_type_key, str):
            raise _invalid("product_type_key", _REASON_INVALID_TYPE, "product_type_key must be a string")
        stripped = product_type_key.strip()
        # 机器 token：小写字母数字 + [._-]（与 _clean_machine 形状一致）。
        if not stripped or _MACHINE_TOKEN_RE.fullmatch(stripped) is None:
            raise _invalid("product_type_key", "invalid_token", "product_type_key must be a machine token")
        cleaned_label: str | None = None
        if label_es is not None:
            cleaned_label = _clean_plain_text(label_es, field="label_es", max_length=2000)
        if not isinstance(adapter_version, str) or _VERSION_TOKEN_RE.fullmatch(adapter_version.strip()) is None:
            raise _invalid("adapter_version", "invalid_token", "adapter_version must be a version token")
        object.__setattr__(self, "product_type_key", stripped)
        object.__setattr__(self, "label_es", cleaned_label)
        object.__setattr__(self, "adapter_version", adapter_version.strip())

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _switch_product_type_options(
    options: tuple[ProductTypeOption, ...],
) -> tuple[ProductTypeOption, ...]:
    """为审核页补齐历史类目候选。

    Product Type 下拉需要能显示并提交历史目录中的全部类目；尚未迁移成
    V2 Definition 的条目使用受控 pending 版本，生成/校验层会继续给出
    明确的适配器状态，不把它伪装成渠道 category id。
    """
    seen = {item.product_type_key for item in options}
    extra: list[ProductTypeOption] = []
    for hint in INTAKE_CATEGORY_CATALOG:
        if hint.key in seen:
            continue
        extra.append(ProductTypeOption(
            product_type_key=hint.key,
            label_es=hint.label_es,
            adapter_version=PENDING_ADAPTER_VERSION,
        ))
    return options + tuple(extra)


_MACHINE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")


def _clean_plain_name(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be a string")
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
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be a string")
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
        raise _invalid(field, _REASON_INVALID_TYPE, f"{field} must be a positive integer or None")
    if value <= 0:
        raise _invalid(field, "out_of_range", f"{field} must be a positive integer")
    return value


# ---------------------------------------------------------------------------
# Application-facing Protocol（最小消费面；组合根注入真实 Application 服务）
# ---------------------------------------------------------------------------


@runtime_checkable
class IntakeCreateService(Protocol):
    """创建 Intake Session 的 Application 服务面（S3-04B1 ``workflow_upload``）。"""

    def create(self, command: CreateIntakeCommand) -> CreateIntakeResult:
        """处理一次创建命令；capability / 重复 / 上传门禁由服务执行。"""
        ...


@runtime_checkable
class IntakeQueryService(Protocol):
    """只读 Session 查询服务面（B6 ``IntakeQueryService`` 签名）。"""

    def get(self, session_id: object, context: object) -> IntakeSession:
        """读取一个持久 Session（READ 先于 IO）；缺失抛 NotFoundError。"""
        ...


@runtime_checkable
class IntakeGenerationStartService(Protocol):
    """AI 生成 Job 启动服务面（B4 ``StartGenerationService`` 签名）。"""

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
    """AI 生成 Job 完成 / 取消服务面（B4 ``CompleteGenerationService`` 签名）。"""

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
    """审核动作白名单服务面（B3 ``IntakeReviewService`` 签名）。"""

    def execute(self, command: ReviewCommand) -> IntakeSession:
        """执行一次审核编辑（CAS）；返回持久化后的新 Session。"""
        ...


@runtime_checkable
class IntakeValidationService(Protocol):
    """确定性校验服务面（B6 ``IntakeValidationService`` 签名）。"""

    def execute(self, session_id: object, expected_version: object, context: object) -> IntakeSession:
        """刷新 Proposal 问题码（写操作；返回持久化后的新 Session）。"""
        ...


@runtime_checkable
class IntakeSubmissionService(Protocol):
    """Apply 提交门面（B5 ``IntakeSubmissionService`` 签名）。"""

    def execute(self, command: IntakeSubmissionCommand) -> Any:
        """执行提交；返回携带正式身份的 Apply 结果（``IntakeApplyResult``）。"""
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
class IntakeMediaUploadService(Protocol):
    """既有 Intake Session 的追加媒体上传服务面。"""

    def upload(self, command: AppendMediaCommand) -> Any:
        """把上传媒体追加并绑定到指定 Variant，返回带投影所需 Session 的结果。"""
        ...


@runtime_checkable
class IntakeProductTypesQuery(Protocol):
    """Product Type 选项查询 Port（组合根注入）。"""

    def list_product_types(self) -> tuple[ProductTypeOption, ...]:
        """返回可选 Product Type（含内部 adapter_version）。"""
        ...


@runtime_checkable
class IntakeRecoveryReviewService(Protocol):
    """失败 Apply 返审服务的最小 Web 消费面（可选组合依赖）。"""

    def create_review(
        self,
        *,
        source_session_id: str,
        context: ExecutionContext,
        expected_source_version: int,
    ) -> Any:
        """创建或幂等返回关联 REVIEW 子会话。"""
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
    # 追加详情图是可选依赖，保留 None 以兼容只读/测试路由组合。
    media_upload: IntakeMediaUploadService | None = None
    # APPLYING 失败返审是可选依赖，旧组合/测试 fixture 缺失时由路由返回受控配置错误。
    recovery_review: IntakeRecoveryReviewService | None = None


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
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把一个持久 ``IntakeSession`` 投影为公开 data（固定结构）。

    固定键：``session_id`` / ``status`` / ``version``（补充合同命名；写请求用
    户回传的乐观版本）／ ``created_at`` / ``updated_at`` /
    ``natural_language`` / ``ai`` / ``proposal`` / ``media`` /
    ``diagnostics`` / ``product_types`` / ``category_catalog`` / ``capabilities``。

    明确**不包含**：``input_manifest_json`` 原文、模型 ``raw_text``、Profile
    ``credential_ref`` / 摘要原文、``source_revision_id`` / Apply 恢复身份
    （mutation_id / apply hash）、文件路径、媒体 bytes 与任何敏感字段。
    ``natural_language`` 只出现于成功 data（本投影为受保护内部面）。
    """
    data = {
        "session_id": session.session_id,
        "status": session.status.value,
        "version": session.version,
        "created_at": to_iso8601(session.created_at),
        "updated_at": to_iso8601(session.updated_at),
        "natural_language": session.input_text,
        "proposal_source": _proposal_source(session),
        "ai": _ai_state(session),
        "proposal": _proposal_to_public(session.proposal),
        "media": {"assets": [_media_asset_to_public(asset, session.session_id) for asset in media_assets]},
        "diagnostics": dict(_diagnostics(session) if diagnostics is None else diagnostics),
        "product_types": [_option_to_public(option) for option in product_types],
        "category_catalog": category_catalog_public(
            option.product_type_key for option in product_types
        ),
        "capabilities": sorted(capabilities),
    }
    if session.recovery_of_session_id is not None:
        # 子会话只公开来源 Session token，供返审页面回链；不公开 mutation/计划哈希。
        data["recovery"] = {"source_session_id": session.recovery_of_session_id}
    return data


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


def _proposal_source(session: IntakeSession) -> str | None:
    """Proposal 来源白名单：MANUAL 明确表示人工接管，失败审计仍由 ai 保留。"""
    audit = session.proposal_ai_run_audit
    if audit is None:
        return None
    if audit.status is AiRunAuditStatus.MANUAL:
        return "manual"
    if audit.status is AiRunAuditStatus.SUCCESS:
        return "ai"
    return None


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
        # AI 新类目候选（可选）：machine token + 可选西语 label；绝不是渠道
        # category ID（只由 AI 提议，正式 ID 由 channel adapter 后续搜索并经用户确认）。
        "product_type_candidate": proposal.product_type_candidate,
        "product_type_candidate_label_es":
            proposal.product_type_candidate_label_es,
        "product_type_confidence": (
            proposal.product_type_confidence.value
            if proposal.product_type_confidence is not None else None
        ),
        "product_type_reason": proposal.product_type_reason,
        "product_type_match_status": (
            proposal.product_type_match_status.value
            if proposal.product_type_match_status is not None else None
        ),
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


def _controlled_to_public(value: ControlledValue | None) -> dict[str, Any] | None:
    """受控值公开形状：``{code, label_es}``；None（不适用）→ null。"""
    if value is None:
        return None
    return {"code": value.code, "label_es": value.label_es}


def _dimension_to_public(dimension: ProposalDimension | None) -> dict[str, Any] | None:
    """color / size 维度公开投影（Codex follow-up #3）。

    None（维度不适用）→ null；否则固定键：``current``（当前受控选择；人工清空
    为不适用时为 null）、``original_ai_value``（AI 原始建议；从“不适用”人工设置
    时为 null）、``confidence`` / ``evidence`` / ``warning_codes``（AI 审核元数据，
    人工编辑后保留）与 ``manually_edited``。不输出路径 / manifest 原文 /
    raw text / 内部版本。
    """
    if dimension is None:
        return None
    return {
        "current": _controlled_to_public(dimension.current),
        "original_ai_value": _controlled_to_public(dimension.original_ai_value),
        "confidence": dimension.confidence.value if dimension.confidence is not None else None,
        "evidence": [_evidence_to_public(item) for item in dimension.evidence],
        "warning_codes": list(dimension.warning_codes),
        "manually_edited": dimension.manually_edited,
    }


def _field_to_public(field: ProposalField) -> dict[str, Any]:
    return {
        "field_key": field.field_key,
        "label_zh": field.label_zh,
        "explanation_zh": field.explanation_zh,
        "confidence": field.confidence.value,
        # value_json 为 canonical JSON object 文本：可作为字段编辑值返回。
        "value_json": field.value_json,
        "evidence": [_evidence_to_public(item) for item in field.evidence],
        "warning_codes": list(field.warning_codes),
        "manually_edited": field.manually_edited,
    }


def _evidence_to_public(item: EvidenceItem) -> dict[str, Any]:
    return {
        "evidence_type": item.evidence_type,
        "source_id": item.source_id,
        "summary_zh": item.summary_zh,
    }


def _diagnostics(session: IntakeSession) -> dict[str, Any]:
    """公开当前结构诊断，并保留其它已持久化问题码（无 proposal → 空）。

    结构诊断是只读派生值：不触发校验写入、模型调用或其它 IO。持久化的旧结构码
    会被过滤，避免用户补图后页面仍显示已修复问题；Product Type/字段等其它问题码
    仍按 Proposal 持久化结果保留，真正的 Apply 门禁仍由 Application compile 权威判定。
    """
    if session.proposal is None:
        return {"errors": [], "warnings": [], "structure_issues": []}
    structure_issues = intake_review.diagnose_structure(session.proposal)
    structure_codes = []
    seen: set[str] = set()
    for issue in structure_issues:
        if issue.code not in seen:
            seen.add(issue.code)
            structure_codes.append(issue.code)
    persisted_errors = [
        code for code in session.proposal.errors
        if code not in _STRUCTURE_DIAGNOSTIC_CODES
    ]
    return {
        "errors": structure_codes + persisted_errors,
        "warnings": list(session.proposal.warnings),
        "structure_issues": [
            {
                "code": issue.code,
                "style_id": issue.style_id,
                "variant_id": issue.variant_id,
            }
            for issue in structure_issues
        ],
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
    # 公开 product_types 每项只含 product_type_key / label_es；adapter_version 是
    # 内部受控值，仅供 switch_product_type 内部解析，不进公开响应。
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


def _clean_client_filename(value: str | None) -> str:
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
        filename = _clean_client_filename(getattr(upload, "filename", None))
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
        # 结构化计数日志（未来排障用）：只记数量，不记文件名 / 正文 / 路径 /
        # bytes / token / 凭证。
        logger.info(
            "intake create processed: accepted=%d duplicates=%d rejected=%d warnings=%d",
            len(result.accepted),
            len(result.duplicates),
            len(result.rejected),
            len(result.warnings),
        )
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
        return _projected(session, ctx, services)

    # -- AI 生成启动（顺序纪律：投影依赖先于 start；start 后立即 schedule） ----

    @router.post("/sessions/{session_id}/ai-runs", name="intake:start_ai_run")
    def start_ai_run(
        session_id: str,
        body: _AiStartBody,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        # 1) READ/Session 门禁 + 全部投影依赖在 start 前准备：任何失败都发生在
        #    AI_RUNNING 持久化之前（start 零调用、零 schedule）。
        services.query.get(session_id=session_id, context=ctx)
        assets = services.media.list_assets(session_id=session_id)
        types = services.product_types.list_product_types()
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
            product_type_key=body.product_type_key or PENDING_PRODUCT_TYPE_KEY,
        )
        # 2) start：持久 AI_RUNNING（B4）。
        job = services.generation_start.start(command)
        # 3) start 成功后**立即**调度 complete（其间无可失败查询/投影）。
        scheduler.schedule(job=job, context=ctx)
        return _json_data(
            project_session(
                job.running_session,
                capabilities=frozenset(item.value for item in ctx.capabilities),
                media_assets=assets,
                product_types=types,
            )
        )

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
        action = _coerce_review_action(body.action)
        # 纯能力预检（与 Application 同一 reason）：在任何 Product Type 查询 /
        # ID 派生 / Service 调用之前拒绝 Viewer；Application ReviewService 仍是
        # 最终权威门禁。
        if not ctx.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        # 仅在需要服务端解析 adapter_version 的动作查询 Product Type 选项；浏览器
        # 不得提交 adapter_version。
        options = (
            services.product_types.list_product_types()
            if action in (ReviewAction.SWITCH_PRODUCT_TYPE, ReviewAction.CREATE_MANUAL_PROPOSAL)
            else ()
        )
        if action in (ReviewAction.SWITCH_PRODUCT_TYPE, ReviewAction.CREATE_MANUAL_PROPOSAL):
            options = _switch_product_type_options(options)
        params = _build_review_params(
            action,
            body.params,
            actor=ctx.actor,
            idempotency_key=ctx.idempotency_key,
            product_types=options,
        )
        command = ReviewCommand(
            session_id=session_id,
            expected_version=body.expected_version,
            action=action,
            params=params,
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

    # -- 失败 Apply 返审 ------------------------------------------------------

    @router.post(
        "/sessions/{session_id}/recover-review",
        name="intake:recover_review",
    )
    def recover_review(
        session_id: str,
        body: _ExpectedVersionBody,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        # Viewer 在依赖检查之前拒绝，避免把缺失的可选服务暴露为配置细节。
        if not ctx.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        recovery = services.recovery_review
        if recovery is None:
            raise ConfigurationError(
                "intake recovery review is not configured",
                details={"field": "recovery_review", "reason": "dependency_invalid"},
            )
        result = recovery.create_review(
            source_session_id=session_id,
            context=ctx,
            expected_source_version=body.expected_version,
        )
        child = getattr(result, "child_session", None)
        created = getattr(result, "created", None)
        if not isinstance(child, IntakeSession) or type(created) is not bool:
            raise ConfigurationError(
                "the recovery review service returned an invalid result",
                details={"field": "recovery_review", "reason": "result_invalid"},
            )
        data = project_session(
            child,
            capabilities=frozenset(item.value for item in ctx.capabilities),
            media_assets=services.media.list_assets(session_id=child.session_id),
            product_types=services.product_types.list_product_types(),
        )
        data["created"] = created
        return _json_data(data)

    # -- Apply（B5 提交门面：构造真实 IntakeSubmissionCommand 并恰一次调用）-----

    @router.post("/sessions/{session_id}/apply", name="intake:apply")
    def apply_session(
        session_id: str,
        body: _ApplyBody,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        command = IntakeSubmissionCommand(
            session_id=session_id,
            expected_version=body.expected_version,
            warnings_confirmed=body.warnings_confirmed,
            context=ctx,
        )
        result = services.submission.execute(command)
        data = _apply_result_to_public(result)
        return _json_data(data)

    # -- 追加详情图（multipart：expected_version + 可选 variant_id + files）---

    @router.post("/sessions/{session_id}/media", name="intake:append_media")
    async def append_media(
        session_id: str,
        expected_version: int = FormParam(...),
        variant_id: str | None = FormParam(default=None),
        role: str = FormParam(default="detail"),
        files: list[UploadFile] = FileParam(default=[]),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        """上传图片；指定 variant 时追加详情图，否则保留在未使用媒体。"""
        session_id = _require_session_token(session_id, field="session_id")
        if services.media_upload is None:
            raise ConfigurationError(
                "intake media upload is not configured",
                details={"field": "media_upload", "reason": "dependency_invalid"},
            )
        inputs = await _read_upload_files(list(files))
        command = AppendMediaCommand(
            session_id=session_id,
            expected_version=expected_version,
            variant_id=variant_id,
            role=role,
            uploads=tuple(inputs),
            context=ctx,
        )
        result = await run_in_threadpool(services.media_upload.upload, command)
        if not isinstance(result, AppendMediaResult):
            raise ConfigurationError(
                "the intake media upload service returned an invalid result",
                details={"field": "media_upload", "reason": "result_invalid"},
            )
        data = project_session(
            result.session,
            capabilities=frozenset(item.value for item in ctx.capabilities),
            media_assets=services.media.list_assets(session_id=session_id),
            product_types=services.product_types.list_product_types(),
        )
        data["upload"] = {
            "accepted": [_accepted_to_public(item) for item in result.accepted],
            "duplicates": [_duplicate_to_public(item) for item in result.duplicates],
            "rejected": [_rejected_to_public(item) for item in result.rejected],
            "warnings": [_warning_to_public(item) for item in result.warnings],
        }
        return _json_data(data)

    # -- 受控媒体（先过 READ/Session 门禁，缺失 Session 不探测媒体）-------------

    @router.get("/sessions/{session_id}/media/{media_id}", name="intake:media")
    def get_media(
        session_id: str,
        media_id: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        session_id = _require_session_token(session_id, field="session_id")
        # 媒体读取前必须先通过 Application READ / Session 存在性门禁。
        services.query.get(session_id=session_id, context=ctx)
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


def _coerce_review_action(value: str) -> ReviewAction:
    """把浏览器 action token 解析为 ``ReviewAction``；未知动作 fail-closed。"""
    try:
        return ReviewAction(value)
    except ValueError:
        raise _invalid("action", _REASON_UNKNOWN_ACTION, "unknown review action") from None


def _require_run_token(value: str) -> str:
    if isinstance(value, str) and _OPAQUE_RE.fullmatch(value) is not None:
        return value
    raise _invalid("run_id", _REASON_INVALID_TOKEN, "run_id must be an opaque token")


def _projected(
    session: IntakeSession,
    ctx: ExecutionContext,
    services: IntakeApiServices,
) -> Response:
    diagnostics = _diagnostics(session)
    # SKU 预检是当前 Proposal 的只读派生诊断：先移除持久化的旧码，再按本次
    # preflight 结果加入，避免结构已修正后初始 GET 仍把旧码当作 Apply 阻断项。
    diagnostics["errors"] = [
        code for code in diagnostics.get("errors", [])
        if code != _SKU_PREFLIGHT_DIAGNOSTIC_CODE
    ]
    diagnose = getattr(services.validation, "diagnose", None)
    if callable(diagnose):
        for item in diagnose(session):
            code = getattr(item, "code", None)
            variant_ids = getattr(item, "variant_ids", None)
            if not isinstance(code, str) or not isinstance(variant_ids, tuple):
                continue
            diagnostics.setdefault("sku_preflight", []).append({
                "code": code,
                "variant_ids": list(variant_ids),
            })
    if diagnostics.get("sku_preflight"):
        diagnostics["errors"].append(_SKU_PREFLIGHT_DIAGNOSTIC_CODE)
    else:
        diagnostics.pop("sku_preflight", None)
    data = project_session(
        session,
        capabilities=frozenset(item.value for item in ctx.capabilities),
        media_assets=services.media.list_assets(session_id=session.session_id),
        product_types=services.product_types.list_product_types(),
        diagnostics=diagnostics,
    )
    # 字段整理诊断是可选的只读 Application 能力，旧组合 / fake 没有该方法时
    # 保持旧投影。方法一旦存在，任何实际异常都必须继续向异常处理中继，不能
    # 静默变成“无问题”；返回值也要先确认确实可 JSON 编码再公开。
    diagnose_fields = getattr(services.review, "diagnose_fields", None)
    if session.proposal is not None and callable(diagnose_fields):
        field_repair = diagnose_fields(session)
        if not isinstance(field_repair, dict):
            raise ConfigurationError(
                "intake field diagnosis returned an invalid result",
                details={"field": "field_repair", "reason": "diagnose_result_invalid"},
            )
        try:
            json.dumps(field_repair, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(
                "intake field diagnosis returned an invalid result",
                details={"field": "field_repair", "reason": "diagnose_result_invalid"},
            ) from exc
        data["field_repair"] = field_repair
    return _json_data(data)


def _apply_result_to_public(result: Any) -> dict[str, Any]:
    """Apply 结果公开输出（成功返回 product_url）。

    接受 B5 门面返回的 ``IntakeApplyResult``（只读稳定字段），不回显正文 /
    媒体 / 路径。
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
    # Application-facing Protocol（最小消费面；组合根装配真实服务）
    "IntakeCreateService",
    "IntakeQueryService",
    "IntakeGenerationStartService",
    "IntakeGenerationCompleteService",
    "IntakeReviewService",
    "IntakeValidationService",
    "IntakeSubmissionService",
    "IntakeMediaService",
    "IntakeMediaUploadService",
    "IntakeProductTypesQuery",
    "IntakeRecoveryReviewService",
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
