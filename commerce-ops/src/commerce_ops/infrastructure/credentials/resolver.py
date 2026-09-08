"""公开 FileCredentialResolver 与三个窄接口（AI / Mercado TokenProvider / Paris）。

``FileCredentialResolver`` 是读取侧统一公开解析器，**同时满足**三个窄接口（合同
§2.2/§2.3）：

- ``resolve(credential_ref) -> str``：kind=``ai_api_key`` 凭证的 Bearer API key
  （结构化满足 ``application.ai.contracts.CredentialResolver`` Provider 侧 Port；
  LM Studio 无 ``credential_ref`` 时不调用本 Port）。
- ``token_for(credential_ref) -> MercadoToken``：kind=``mercado_libre_oauth``
  OAuth token 窄 DTO（实现 ``MercadoTokenProvider``）；只返回未明确过期的
  access_token，不做刷新。
- ``paris_credentials_for(credential_ref) -> ParisCredential``：kind=``paris_api``
  窄 DTO（实现 ``ParisCredentialResolver``），DTO 分别承载 ``public_api_key``
  与可选 ``pim_bff_api_key``，装配方可区分两套 key。

失败语义（全部 fail-closed，稳定 ``configuration_error``，**不回显 ref/路径/
secret/正文**，只含固定 message 与稳定 reason token）：

- 未初始化 / 目录或路径链不安全 / 权限过宽 / 文件损坏 / 解析漂移：透传 Store
  的稳定原因。
- ref 不存在（缺失）：``missing``。
- 文档 kind 与窄接口要求的 kind 错配：``kind_mismatch``（details 只含稳定 kind
  token）。
- ``expires_at`` 存在且已到/已过当前 UTC 时间（明确过期）：``expired``。
- ref 语法非法（穿越/分隔符/空白/超长等）：``invalid_type``/``empty``/
  ``invalid_token``（与 Store 输入校验同一 reason，code 统一 configuration_error）。

本模块只读；无任何写操作、网络、shell、SQLite 或数据根访问。repr 不泄漏
secret/ref/路径。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts.errors import ConfigurationError, InvalidArgumentError

from ._common import (
    REASON_EXPIRED,
    REASON_INVALID_TYPE,
    REASON_KIND_MISMATCH,
    REASON_MISSING,
    now_utc,
)
from .model import (
    AICredential,
    CredentialKind,
    MercadoToken,
    ParisCredential,
    kind_of,
)
from .store import CredentialStore


@runtime_checkable
class AICredentialResolver(Protocol):
    """AI 窄接口：按 ref 返回 API key（与 Application Provider 侧 Port 结构一致）。"""

    def resolve(self, credential_ref: str) -> str:
        """按 ref 解析 AI Bearer API key；任何失败抛稳定配置错误（不回显 ref/key）。"""


@runtime_checkable
class MercadoTokenProvider(Protocol):
    """Mercado TokenProvider 窄接口：按 ref 返回 Mercado OAuth token DTO。"""

    def token_for(self, credential_ref: str) -> MercadoToken:
        """按 ref 解析 Mercado token；缺失/错配/损坏/明确过期抛稳定配置错误。"""


@runtime_checkable
class ParisCredentialResolver(Protocol):
    """Paris 窄接口：按 ref 返回 Paris API key 窄 DTO。"""

    def paris_credentials_for(self, credential_ref: str) -> ParisCredential:
        """按 ref 解析 Paris 凭证；任何失败抛稳定配置错误。"""


class FileCredentialResolver:
    """统一文件凭证解析器（只读；包装已初始化的 ``CredentialStore``）。"""

    __slots__ = ("_store",)

    def __init__(self, store: CredentialStore) -> None:
        if not isinstance(store, CredentialStore):
            raise TypeError("store must be a CredentialStore instance")
        self._store = store

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    # ------------------------------------------------------------ AI 窄接口

    def resolve(self, credential_ref: str) -> str:
        """kind=ai_api_key：返回 Bearer API key 字符串。"""
        document = self._resolve_document(
            credential_ref, expected=CredentialKind.AI_API_KEY
        )
        assert isinstance(document, AICredential)
        return document.api_key

    # ------------------------------------------------------------ Mercado TokenProvider

    def token_for(self, credential_ref: str) -> MercadoToken:
        """kind=mercado_libre_oauth：返回 MercadoToken 窄 DTO；明确过期抛配置错误。"""
        document = self._resolve_document(
            credential_ref, expected=CredentialKind.MERCADO_LIBRE_OAUTH
        )
        assert isinstance(document, MercadoToken)
        if document.expires_at is not None and document.expires_at <= now_utc():
            raise ConfigurationError(
                "the stored token has expired",
                details={"reason": REASON_EXPIRED},
            )
        return document

    # ------------------------------------------------------------ Paris 窄接口

    def paris_credentials_for(self, credential_ref: str) -> ParisCredential:
        """kind=paris_api：返回 ParisCredential 窄 DTO（区分 public/pim_bff key）。"""
        document = self._resolve_document(credential_ref, expected=CredentialKind.PARIS_API)
        assert isinstance(document, ParisCredential)
        return document

    # ------------------------------------------------------------ 内部

    def _resolve_document(self, credential_ref: str, *, expected: CredentialKind) -> object:
        try:
            document = self._store.read(credential_ref)
        except InvalidArgumentError as exc:
            # 语法非法 ref（store 输入层）：统一映射为稳定配置错误
            reason = exc.details.get("reason")
            raise ConfigurationError(
                "the credential reference is invalid",
                details={"field": "credential_ref", "reason": reason or REASON_INVALID_TYPE},
            ) from exc
        if document is None:
            raise ConfigurationError(
                "the requested credential is not present",
                details={"reason": REASON_MISSING},
            )
        actual = kind_of(document)
        if actual is not expected:
            raise ConfigurationError(
                "the stored credential kind does not match the requested kind",
                details={
                    "reason": REASON_KIND_MISMATCH,
                    "expected": expected.value,
                    "actual": actual.value,
                },
            )
        return document


__all__ = [
    "AICredentialResolver",
    "MercadoTokenProvider",
    "ParisCredentialResolver",
    "FileCredentialResolver",
]
