"""AI Application 合同（V2 S3-02，plans/2026-09-05-v2-stage3-intake-ai-interface-contract.md §3）。

本模块冻结统一 AI Application Service 的**纯合同层**：不可变 DTO 与三个 Port。
只用 Python 标准库 + 已冻结 ``application.contracts``；**不导入**任何 HTTP 客户端、
文件 / secrets 实现、product-ingest、渠道 adapter、SQLite、Web / CLI / Worker、
``application.intake`` / ``application.product`` / ``application.mutation``。

公开对象：

- ``ProviderKind``：固定 provider 种类（``lm_studio`` / ``openai_compatible``）。
- ``AiCapability``：模型能力 token（``text`` / ``vision``）。
- ``ProfileSnapshot``：不可变 Profile 快照 —— profile key / task type / provider
  kind / base_url / model / prompt·schema 版本 / text·vision 能力 / JSON-safe
  参数 / 可选 ``credential_ref``。构造即做全部确定性校验（见模块 docstring 各节）；
  **参数/上下文/结果任何地方都不允许 secret**（敏感键名递归拒绝），
  ``credential_ref`` 只是引用，不携带密钥。
- ``AiRunMedia``：受控媒体 —— 只收显式 ``bytes`` + 受支持 MIME + 与内容一致的
  SHA-256；**拒绝 Path / 文件名 / 任意文件句柄**。
- ``AiRunRequest``：一次 AI run 的完整输入 —— run ID / Profile / prompt /
  JSON-safe 上下文 / 输出 Schema / 受控媒体；带媒体时要求 Profile 具备 vision
  能力（**调用前失败**）。
- ``AiRunStatus`` / ``AiRunResult``：成功/失败终态结果（raw 文本保留、结构化
  Proposal 或空、稳定 errors/warnings、起止时间、冻结配置摘要）。
- Port：``ModelProvider``（Application 调一次）、``OutputValidator``（注入纯
  校验器）、``CredentialResolver``（**Provider 侧**在调用瞬间按 ``credential_ref``
  解析；本层只定义 Port，不解析 secrets）。
- Provider 桥接异常：``AiProviderError`` 及子类（timeout / transport /
  credential / configuration）。异常公开输出安全（不携带 key / ref / repr）。

URL 与安全规则（``base_url``）：

- Remote（``openai_compatible``）只允许 **HTTPS** 绝对 URL。
- LM Studio（``lm_studio``）只允许显式 **loopback** 的 HTTP/HTTPS
  （localhost / 127.0.0.0/8 / ::1）。
- 一律拒绝 userinfo / query / fragment / 空白 / 控制字符 / 空 host / 非法端口；
  scheme 与 host 归一为小写，路径去掉尾部 ``/``。
"""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import math
import re
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ErrorCode,
    FieldIssue,
    InvalidArgumentError,
)

from .validation import is_sensitive_key_name, validate_schema_structure

# --------------------------------------------------------------------------
# 固定 token 与数值上限（模块内常量；测试可通过 monkeypatch 缩容验证）
# --------------------------------------------------------------------------

_OPERATION_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_SIMPLE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_VERSION_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_OPAQUE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f]")

SUPPORTED_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
MAX_MEDIA_BYTES = 32 * 1024 * 1024
MAX_MEDIA_COUNT = 64
MAX_MEDIA_TOTAL_BYTES = 64 * 1024 * 1024
MAX_PROMPT_CHARS = 200_000
MAX_MODEL_CHARS = 200
MAX_RUN_ID_CHARS = 128
MAX_MEDIA_ID_CHARS = 128

_DEFAULT_PARAMETERS: dict[str, Any] = {}


# --------------------------------------------------------------------------
# 通用清洗助手（全部失败抛 InvalidArgumentError，details 只含 field+稳定 reason，
# 不回显输入值）
# --------------------------------------------------------------------------

def _require_machine_token(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "empty"},
        )
    if _has_control(cleaned):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "control_characters"},
        )
    if _OPERATION_TOKEN_RE.fullmatch(cleaned) is None:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "invalid_token"},
        )
    return cleaned


def _has_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _require_model_token(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "empty"},
        )
    if _has_control(cleaned):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "control_characters"},
        )
    if len(cleaned) > MAX_MODEL_CHARS or ".." in cleaned:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "invalid_model"},
        )
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*", cleaned) is None:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "invalid_model"},
        )
    return cleaned


def _require_version_token(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "empty"},
        )
    if _has_control(cleaned):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "control_characters"},
        )
    if _VERSION_TOKEN_RE.fullmatch(cleaned) is None:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "invalid_version"},
        )
    return cleaned


def _require_opaque_token(value: object, *, field: str, max_length: int = 255) -> str:
    """不透明 token：非空、无空白/控制字符/分隔符（拒绝路径形态）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_a_string"},
        )
    if len(value) > max_length:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "invalid_token"},
        )
    if _OPAQUE_TOKEN_RE.fullmatch(value) is None:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "invalid_token"},
        )
    return value


def _require_optional_opaque_token(value: object, *, field: str, max_length: int = 255) -> str | None:
    if value is None:
        return None
    return _require_opaque_token(value, field=field, max_length=max_length)


def _require_prompt(value: object, *, field: str) -> str:
    """必填 prompt 自由文本：允许 \t/\n/\r，拒绝其余控制字符与超长。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "empty"},
        )
    for ch in cleaned:
        if (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in "\t\n\r":
            raise InvalidArgumentError(
                f"invalid {field}",
                details={"field": field, "reason": "control_characters"},
            )
    if len(cleaned) > MAX_PROMPT_CHARS:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "too_long"},
        )
    return cleaned


def _require_json_safe_object(value: object, *, field: str, reject_sensitive_keys: bool) -> object:
    """要求顶层 Mapping 且递归 JSON-safe；返回递归冻结结构（只读映射/元组）。"""
    isolated = copy.deepcopy(value)
    return _freeze_json_safe(isolated, field=field, reject_sensitive_keys=reject_sensitive_keys, depth=0)


def _freeze_json_safe(value: Any, *, field: str, reject_sensitive_keys: bool, depth: int) -> Any:
    if depth > 64:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_json_safe"},
        )
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArgumentError(
                f"invalid {field}",
                details={"field": field, "reason": "not_json_safe"},
            )
        return value
    if isinstance(value, dict):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise InvalidArgumentError(
                    f"invalid {field}",
                    details={"field": field, "reason": "not_json_safe"},
                )
            if reject_sensitive_keys and is_sensitive_key_name(key):
                raise InvalidArgumentError(
                    f"invalid {field}",
                    details={"field": field, "reason": "sensitive_key"},
                )
            frozen[key] = _freeze_json_safe(item, field=field, reject_sensitive_keys=reject_sensitive_keys, depth=depth + 1)
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(
            _freeze_json_safe(item, field=field, reject_sensitive_keys=reject_sensitive_keys, depth=depth + 1)
            for item in value
        )
    raise InvalidArgumentError(
        f"invalid {field}",
        details={"field": field, "reason": "not_json_safe"},
    )


def _thaw_json(value: Any) -> Any:
    """把冻结结构还原为独立可变 JSON 副本（每次全新容器）。"""
    if isinstance(value, MappingProxyType):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return copy.deepcopy(value)


def _normalize_provider_kind(value: object) -> ProviderKind:
    if isinstance(value, ProviderKind):
        return value
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid provider kind",
            details={"field": "provider_kind", "reason": "invalid_provider"},
        )
    try:
        return ProviderKind(value)
    except ValueError as exc:
        raise InvalidArgumentError(
            "invalid provider kind",
            details={"field": "provider_kind", "reason": "invalid_provider"},
        ) from exc


def _normalize_capabilities(value: object) -> frozenset[AiCapability]:
    if isinstance(value, frozenset) and all(isinstance(item, AiCapability) for item in value):
        parsed = value
    else:
        if value is None or isinstance(value, (str, bytes)):
            parsed = frozenset()
        else:
            try:
                items = list(value)
            except TypeError:
                parsed = frozenset()
            else:
                parsed = frozenset(_parse_capability(item) for item in items)
    if not parsed:
        raise InvalidArgumentError(
            "invalid capabilities",
            details={"field": "capabilities", "reason": "missing_text_capability"},
        )
    unknown = parsed - frozenset({AiCapability.TEXT, AiCapability.VISION})
    if unknown:
        raise InvalidArgumentError(
            "invalid capabilities",
            details={"field": "capabilities", "reason": "invalid_capabilities"},
        )
    if AiCapability.TEXT not in parsed:
        raise InvalidArgumentError(
            "invalid capabilities",
            details={"field": "capabilities", "reason": "missing_text_capability"},
        )
    return frozenset(parsed)


def _parse_capability(value: object) -> AiCapability:
    if isinstance(value, AiCapability):
        return value
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid capabilities",
            details={"field": "capabilities", "reason": "invalid_capabilities"},
        )
    try:
        return AiCapability(value)
    except ValueError as exc:
        raise InvalidArgumentError(
            "invalid capabilities",
            details={"field": "capabilities", "reason": "invalid_capabilities"},
        ) from exc


# --------------------------------------------------------------------------
# base_url 校验
# --------------------------------------------------------------------------


def _is_loopback_host(host: str) -> bool:
    """严格 loopback 语义：仅字面 localhost 或真正 is_loopback 的 IP。

    用 ``ipaddress`` 判定，杜绝 ``127.example.com`` / ``127.0.0.1.evil`` 这类
    字符串前缀绕过；域名只接受精确 ``localhost``。
    """
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _normalize_base_url(value: object, *, provider_kind: ProviderKind) -> str:
    """校验并按合同规则归一 base_url；失败抛 InvalidArgumentError。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        )
    if _CONTROL_OR_SPACE_RE.search(value) is not None:
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        )
    try:
        parts = urllib.parse.urlsplit(value)
        scheme = parts.scheme.lower()
        hostname = parts.hostname
        explicit_port = parts.port
    except ValueError as exc:
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        ) from exc
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        )
    if not hostname:
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        )
    if not scheme:
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        )
    try:
        hostname.encode("ascii")
    except UnicodeEncodeError as exc:
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        ) from exc
    hostname = hostname.lower()
    if provider_kind is ProviderKind.OPENAI_COMPATIBLE:
        if scheme != "https":
            raise InvalidArgumentError(
                "invalid base_url",
                details={"field": "base_url", "reason": "invalid_scheme"},
            )
    elif provider_kind is ProviderKind.LM_STUDIO:
        if scheme not in ("http", "https"):
            raise InvalidArgumentError(
                "invalid base_url",
                details={"field": "base_url", "reason": "invalid_scheme"},
            )
        if not _is_loopback_host(hostname):
            raise InvalidArgumentError(
                "invalid base_url",
                details={"field": "base_url", "reason": "invalid_url"},
            )
    else:  # pragma: no cover - 构造已校验 provider kind
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        )
    if explicit_port is not None and not (1 <= explicit_port <= 65535):
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        )
    netloc_host = f"[{hostname}]" if ":" in hostname else hostname
    if parts.port is not None:
        netloc = f"{netloc_host}:{parts.port}"
    else:
        netloc = netloc_host
    path = parts.path or ""
    while path.endswith("/"):
        path = path[:-1]
    normalized = urllib.parse.urlunsplit((scheme, netloc, path, "", ""))
    if not normalized:
        raise InvalidArgumentError(
            "invalid base_url",
            details={"field": "base_url", "reason": "invalid_url"},
        )
    return normalized


def _redacted_repr(name: str) -> str:
    return f"{name}(<redacted>)"


# --------------------------------------------------------------------------
# 固定枚举
# --------------------------------------------------------------------------


class ProviderKind(StrEnum):
    """固定 provider 种类（两种实现共用同一 Provider Port）。"""

    LM_STUDIO = "lm_studio"
    OPENAI_COMPATIBLE = "openai_compatible"


class AiCapability(StrEnum):
    """模型能力固定 token（text 恒有；vision 可选）。"""

    TEXT = "text"
    VISION = "vision"


# --------------------------------------------------------------------------
# ProfileSnapshot
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ProfileSnapshot:
    """不可变模型任务 Profile 快照（构造即校验；不含任何 secret）。"""

    profile_key: str
    task_type: str
    provider_kind: ProviderKind
    base_url: str
    model: str
    prompt_version: str
    schema_version: str
    capabilities: frozenset[AiCapability]
    credential_ref: str | None
    _parameters: object

    def __init__(
        self,
        *,
        profile_key: object,
        task_type: object,
        provider_kind: object,
        base_url: object,
        model: object,
        prompt_version: object,
        schema_version: object,
        capabilities: object,
        parameters: object = None,
        credential_ref: object = None,
    ) -> None:
        cleaned_profile_key = _require_machine_token(profile_key, field="profile_key")
        cleaned_task_type = _require_machine_token(task_type, field="task_type")
        normalized_kind = _normalize_provider_kind(provider_kind)
        normalized_url = _normalize_base_url(base_url, provider_kind=normalized_kind)
        cleaned_model = _require_model_token(model, field="model")
        cleaned_prompt_version = _require_version_token(prompt_version, field="prompt_version")
        cleaned_schema_version = _require_version_token(schema_version, field="schema_version")
        normalized_capabilities = _normalize_capabilities(capabilities)
        cleaned_credential_ref = _require_optional_opaque_token(credential_ref, field="credential_ref")
        if parameters is None:
            frozen_parameters: object = MappingProxyType({})
        else:
            if not isinstance(parameters, Mapping):
                raise InvalidArgumentError(
                    "invalid parameters",
                    details={"field": "parameters", "reason": "invalid_type"},
                )
            frozen_parameters = _require_json_safe_object(
                dict(parameters), field="parameters", reject_sensitive_keys=True
            )
        object.__setattr__(self, "profile_key", cleaned_profile_key)
        object.__setattr__(self, "task_type", cleaned_task_type)
        object.__setattr__(self, "provider_kind", normalized_kind)
        object.__setattr__(self, "base_url", normalized_url)
        object.__setattr__(self, "model", cleaned_model)
        object.__setattr__(self, "prompt_version", cleaned_prompt_version)
        object.__setattr__(self, "schema_version", cleaned_schema_version)
        object.__setattr__(self, "capabilities", normalized_capabilities)
        object.__setattr__(self, "credential_ref", cleaned_credential_ref)
        object.__setattr__(self, "_parameters", frozen_parameters)

    @property
    def parameters(self) -> dict[str, Any]:
        """返回独立可变 JSON 副本（含嵌套）；修改不影响内部冻结值。"""
        return _thaw_json(self._parameters)

    @property
    def supports_vision(self) -> bool:
        return AiCapability.VISION in self.capabilities

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构；**不含** credential_ref（只引用 secrets）。"""
        return {
            "profile_key": self.profile_key,
            "task_type": self.task_type,
            "provider_kind": self.provider_kind.value,
            "base_url": self.base_url,
            "model": self.model,
            "prompt_version": self.prompt_version,
            "schema_version": self.schema_version,
            "capabilities": sorted(cap.value for cap in self.capabilities),
            "parameters": self.parameters,
        }

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


# --------------------------------------------------------------------------
# AiRunMedia（受控媒体）
# --------------------------------------------------------------------------


def _normalize_media_content(value: object) -> bytes:
    if not isinstance(value, bytes):
        raise InvalidArgumentError(
            "invalid media content",
            details={"field": "content", "reason": "invalid_type"},
        )
    if not value:
        raise InvalidArgumentError(
            "invalid media content",
            details={"field": "content", "reason": "empty"},
        )
    if len(value) > MAX_MEDIA_BYTES:
        raise InvalidArgumentError(
            "invalid media content",
            details={"field": "content", "reason": "too_large"},
        )
    return value


def _normalize_mime_type(value: object) -> str:
    if not isinstance(value, str) or value not in SUPPORTED_IMAGE_MIME_TYPES:
        raise InvalidArgumentError(
            "invalid media mime type",
            details={"field": "mime_type", "reason": "unsupported_mime"},
        )
    return value


def _normalize_content_sha256(value: object, *, content: bytes) -> str:
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid media sha256",
            details={"field": "sha256", "reason": "not_a_string"},
        )
    lowered = value.strip().lower()
    if len(lowered) != 64 or any(char not in "0123456789abcdef" for char in lowered):
        raise InvalidArgumentError(
            "invalid media sha256",
            details={"field": "sha256", "reason": "hash_mismatch"},
        )
    computed = hashlib.sha256(content).hexdigest()
    if lowered != computed:
        raise InvalidArgumentError(
            "invalid media sha256",
            details={"field": "sha256", "reason": "hash_mismatch"},
        )
    return lowered


@dataclass(frozen=True, slots=True, init=False, repr=False)
class AiRunMedia:
    """受控媒体输入（不可变；bytes-only + 受支持 MIME + 内容一致 SHA-256）。"""

    media_id: str
    mime_type: str
    sha256: str
    content: bytes

    def __init__(
        self,
        media_id: object,
        mime_type: object,
        sha256: object,
        content: object,
    ) -> None:
        cleaned_id = _require_opaque_token(media_id, field="media_id", max_length=MAX_MEDIA_ID_CHARS)
        cleaned_mime = _normalize_mime_type(mime_type)
        cleaned_content = _normalize_media_content(content)
        cleaned_sha = _normalize_content_sha256(sha256, content=cleaned_content)
        object.__setattr__(self, "media_id", cleaned_id)
        object.__setattr__(self, "mime_type", cleaned_mime)
        object.__setattr__(self, "sha256", cleaned_sha)
        object.__setattr__(self, "content", cleaned_content)

    @property
    def size(self) -> int:
        return len(self.content)

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


# --------------------------------------------------------------------------
# AiRunRequest
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class AiRunRequest:
    """一次 AI run 的完整输入（构造即校验；不含路径/句柄/secret）。"""

    run_id: str
    profile: ProfileSnapshot
    prompt: str
    media: tuple[AiRunMedia, ...]
    _context: object
    _schema: object

    def __init__(
        self,
        *,
        run_id: object,
        profile: object,
        prompt: object,
        schema: object,
        context: object = None,
        media: object = (),
    ) -> None:
        cleaned_run_id = _require_opaque_token(run_id, field="run_id", max_length=MAX_RUN_ID_CHARS)
        if not isinstance(profile, ProfileSnapshot):
            raise InvalidArgumentError(
                "request profile must be a ProfileSnapshot",
                details={"field": "profile", "reason": "invalid_type"},
            )
        cleaned_prompt = _require_prompt(prompt, field="prompt")
        if schema is None:
            raise InvalidArgumentError(
                "request requires an output schema",
                details={"field": "schema", "reason": "invalid_schema"},
            )
        frozen_context = _require_json_safe_object(
            context if context is not None else _DEFAULT_PARAMETERS,
            field="context",
            reject_sensitive_keys=True,
        )
        frozen_schema = _require_json_safe_object(schema, field="schema", reject_sensitive_keys=False)
        validate_schema_structure(frozen_schema, field="schema")
        cleaned_media = _normalize_media_items(media, profile=profile)
        object.__setattr__(self, "run_id", cleaned_run_id)
        object.__setattr__(self, "profile", profile)
        object.__setattr__(self, "prompt", cleaned_prompt)
        object.__setattr__(self, "media", cleaned_media)
        object.__setattr__(self, "_context", frozen_context)
        object.__setattr__(self, "_schema", frozen_schema)

    @property
    def context(self) -> Any:
        """返回独立可变 JSON 副本（含嵌套）；修改不影响内部冻结值。"""
        return _thaw_json(self._context)

    @property
    def schema(self) -> Any:
        """返回输出 Schema 的独立可变 JSON 副本。"""
        return _thaw_json(self._schema)

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


def _normalize_media_items(value: object, *, profile: ProfileSnapshot) -> tuple[AiRunMedia, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise InvalidArgumentError(
            "invalid media",
            details={"field": "media", "reason": "invalid_type"},
        )
    items: list[AiRunMedia] = []
    total_bytes = 0
    for item in value:
        if not isinstance(item, AiRunMedia):
            raise InvalidArgumentError(
                "invalid media",
                details={"field": "media", "reason": "invalid_type"},
            )
        items.append(item)
        total_bytes += item.size
    if not items:
        return ()
    if not profile.supports_vision:
        raise InvalidArgumentError(
            "media requires a vision-capable profile",
            details={"field": "media", "reason": "vision_required"},
        )
    if len(items) > MAX_MEDIA_COUNT:
        raise InvalidArgumentError(
            "too many media items",
            details={"field": "media", "reason": "too_many"},
        )
    if total_bytes > MAX_MEDIA_TOTAL_BYTES:
        raise InvalidArgumentError(
            "media total size exceeds the limit",
            details={"field": "media", "reason": "too_large"},
        )
    return tuple(items)


# --------------------------------------------------------------------------
# AiRunStatus / AiRunResult
# --------------------------------------------------------------------------


class AiRunStatus(StrEnum):
    """AI run 终态固定 token：success / failed。"""

    SUCCESS = "success"
    FAILED = "failed"


def _normalize_run_status(value: object) -> AiRunStatus:
    if isinstance(value, AiRunStatus):
        return value
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid run status",
            details={"field": "status", "reason": "invalid_status"},
        )
    try:
        return AiRunStatus(value)
    except ValueError as exc:
        raise InvalidArgumentError(
            "invalid run status",
            details={"field": "status", "reason": "invalid_status"},
        ) from exc


def _normalize_time(value: object, *, field: str) -> datetime:
    if value is None:
        return utc_now()
    if not isinstance(value, datetime):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_a_datetime"},
        )
    try:
        return ensure_aware_datetime(value, field=field)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_timezone_aware"},
        ) from exc


def _normalize_issues(value: object, *, field: str) -> tuple[FieldIssue, ...]:
    if value is None:
        return ()
    if isinstance(value, FieldIssue):
        return (value,)
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
        issues = list(value)
        if all(isinstance(issue, FieldIssue) for issue in issues):
            return tuple(issues)
    raise InvalidArgumentError(
        f"invalid {field}",
        details={"field": field, "reason": "invalid_issues"},
    )


@dataclass(frozen=True, slots=True, init=False, repr=False)
class AiRunResult:
    """AI run 的不可变终态结果。

    ``raw_text`` 为模型原始文本（原稿保留，含失败场景）；``proposal`` 为经
    禁止字段过滤与 Schema 校验后的结构化 Proposal（失败为 None）。两者都属
    内部值，**不进入** ``to_public()``（raw/proposal 可能含任意模型输出）。
    """

    run_id: str
    profile: ProfileSnapshot
    status: AiRunStatus
    raw_text: str | None
    errors: tuple[FieldIssue, ...]
    warnings: tuple[FieldIssue, ...]
    started_at: datetime
    finished_at: datetime
    _proposal: object

    def __init__(
        self,
        *,
        run_id: object,
        profile: object,
        status: object,
        raw_text: object = None,
        errors: object = (),
        warnings: object = (),
        proposal: object = None,
        started_at: object = None,
        finished_at: object = None,
    ) -> None:
        cleaned_run_id = _require_opaque_token(run_id, field="run_id", max_length=MAX_RUN_ID_CHARS)
        if not isinstance(profile, ProfileSnapshot):
            raise InvalidArgumentError(
                "result profile must be a ProfileSnapshot",
                details={"field": "profile", "reason": "invalid_type"},
            )
        normalized_status = _normalize_run_status(status)
        if raw_text is not None and not isinstance(raw_text, str):
            raise InvalidArgumentError(
                "invalid raw_text",
                details={"field": "raw_text", "reason": "not_a_string"},
            )
        normalized_errors = _normalize_issues(errors, field="errors")
        normalized_warnings = _normalize_issues(warnings, field="warnings")
        normalized_started = _normalize_time(started_at, field="started_at")
        normalized_finished = _normalize_time(finished_at, field="finished_at")
        if normalized_finished < normalized_started:
            raise InvalidArgumentError(
                "finished_at must not be before started_at",
                details={"field": "finished_at", "reason": "invalid_time"},
            )
        if proposal is None:
            frozen_proposal: object = None
        else:
            if not isinstance(proposal, Mapping):
                raise InvalidArgumentError(
                    "invalid proposal",
                    details={"field": "proposal", "reason": "invalid_type"},
                )
            frozen_proposal = _require_json_safe_object(
                dict(proposal), field="proposal", reject_sensitive_keys=True
            )
        if normalized_status is AiRunStatus.SUCCESS:
            # 终态不变量：SUCCESS 必须携带 Proposal 且不得带错误。
            if frozen_proposal is None:
                raise InvalidArgumentError(
                    "success results must carry a proposal",
                    details={"field": "proposal", "reason": "success_requires_proposal"},
                )
            if normalized_errors:
                raise InvalidArgumentError(
                    "success results must not carry errors",
                    details={"field": "errors", "reason": "success_requires_no_errors"},
                )
        else:
            # 终态不变量：FAILED 必须至少一个错误且不得带 Proposal。
            if frozen_proposal is not None:
                raise InvalidArgumentError(
                    "failed results must not carry a proposal",
                    details={"field": "proposal", "reason": "failed_requires_no_proposal"},
                )
            if not normalized_errors:
                raise InvalidArgumentError(
                    "failed results must carry at least one error",
                    details={"field": "errors", "reason": "failed_requires_errors"},
                )
        object.__setattr__(self, "run_id", cleaned_run_id)
        object.__setattr__(self, "profile", profile)
        object.__setattr__(self, "status", normalized_status)
        object.__setattr__(self, "raw_text", raw_text)
        object.__setattr__(self, "errors", normalized_errors)
        object.__setattr__(self, "warnings", normalized_warnings)
        object.__setattr__(self, "started_at", normalized_started)
        object.__setattr__(self, "finished_at", normalized_finished)
        object.__setattr__(self, "_proposal", frozen_proposal)

    @property
    def proposal(self) -> Any:
        """返回 Proposal 的独立可变 JSON 副本；无 Proposal 返回 None。"""
        return None if self._proposal is None else _thaw_json(self._proposal)

    @property
    def profile_key(self) -> str:
        return self.profile.profile_key

    def to_public(self) -> dict[str, Any]:
        """确定性安全公开结构：**不含** raw_text / proposal / credential_ref。"""
        return {
            "run_id": self.run_id,
            "profile_key": self.profile_key,
            "status": self.status.value,
            "errors": [issue.to_public() for issue in self.errors],
            "warnings": [issue.to_public() for issue in self.warnings],
            "started_at": to_iso8601(self.started_at),
            "finished_at": to_iso8601(self.finished_at),
            "config": {
                "provider_kind": self.profile.provider_kind.value,
                "base_url": self.profile.base_url,
                "model": self.profile.model,
                "prompt_version": self.profile.prompt_version,
                "schema_version": self.profile.schema_version,
                "capabilities": sorted(cap.value for cap in self.profile.capabilities),
            },
        }

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)


# --------------------------------------------------------------------------
# 三个 Port 与 Provider 桥接异常
# --------------------------------------------------------------------------


@runtime_checkable
class CredentialResolver(Protocol):
    """Credential Resolver Port（**Provider 侧**消费；本层不实现 secrets 解析）。

    ``resolve`` 只接受 ``credential_ref`` 引用并按引用返回 API key；失败抛稳定
    ``CommerceOpsError``（ConfigurationError 等），公开错误**不得回显 ref/key**。
    LM Studio 无 ``credential_ref`` 时不得调用本 Port。
    """

    def resolve(self, credential_ref: str) -> str:
        """按 ref 解析 API key；未知/损坏 ref 抛稳定配置错误。"""


@runtime_checkable
class OutputValidator(Protocol):
    """注入式纯输出 Schema 校验器 Port。

    ``validate`` 在**禁止字段过滤之后**对 Proposal 执行 Schema 校验并返回稳定
    字段问题（``Sequence[FieldIssue]``）；有任一问题即判定 run 失败（保留原稿）。
    """

    def validate(self, *, value: object, schema: object) -> Sequence[FieldIssue]:
        """校验结构化输出值；返回稳定字段问题（空序列 = 通过）。"""


class ProviderTextResponse:
    """Provider 返回的原始模型文本（单次调用结果）。"""

    __slots__ = ("raw_text",)

    def __init__(self, *, raw_text: str) -> None:
        if not isinstance(raw_text, str):
            raise InvalidArgumentError(
                "provider raw_text must be a string",
                details={"field": "raw_text", "reason": "not_a_string"},
            )
        self.raw_text = raw_text

    def __repr__(self) -> str:
        return _redacted_repr(type(self).__name__)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ProviderTextResponse):
            return NotImplemented
        return self.raw_text == other.raw_text


@runtime_checkable
class ModelProvider(Protocol):
    """Model Provider Port：Application 对每个 run **恰调用一次** ``complete``。

    实现（infrastructure 侧）负责把 Profile / prompt / JSON-safe 上下文 / 受控
    媒体 / Schema 组装为远端请求并经注入 Transport 发送；API key 只在调用瞬间
    经 ``CredentialResolver`` 解析，失败抛 ``AiProviderError`` 子类。Provider
    不打开文件、不遍历目录、不导入渠道 adapter / Repository / shell / 数据库。
    """

    def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> ProviderTextResponse:
        """执行单次模型调用并返回原始文本；失败抛 AiProviderError 子类。"""


class AiProviderError(CommerceOpsError):
    """Provider 运行失败基类（仅内部桥接）。

    公开出口是 ``AiRunResult`` 的稳定 issues；异常本身继承 ``CommerceOpsError``
    的安全公开语义：不携带 key / ref / 路径 / 传输内容 repr。
    """

    default_code = ErrorCode.INTERNAL_ERROR


class ProviderConfigurationError(AiProviderError):
    """Profile/参数与 Provider 契约冲突（参数遮蔽保留键等）。"""

    default_code = ErrorCode.CONFIGURATION


class ProviderCredentialError(AiProviderError):
    """Credential 解析失败 / 空 key / 非法 key；公开错误不回显 ref 或 key。"""

    default_code = ErrorCode.CONFIGURATION


class ProviderTransportError(AiProviderError):
    """远端不可用 / 非 200 / 响应体损坏等传输层失败。"""

    default_code = ErrorCode.INVALID_STATE


class ProviderTimeoutError(ProviderTransportError):
    """显式 timeout 内未收到响应（调用方配置原样生效）。"""

    default_code = ErrorCode.INVALID_STATE
