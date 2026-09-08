"""Stage 7 组合根窄凭证注入适配（S7-01c4b）。

把统一文件凭证解析器（``infrastructure.credentials.FileCredentialResolver``，
返回平台窄 DTO）安全适配为**渠道包与 AI Provider 实际消费的注入形态**，供组合根
装配 Channel Adapter / Bridge 使用。本模块**不注册 bootstrap / CLI 入口、不读取
真实凭证、不调用真实网络、不解析旧 store/env 配置**，只做只读解析与显式注入构造。

公开面：

- ``MercadoStringTokenProvider``：把 ``FileCredentialResolver.token_for(ref)``
  （平台窄接口 ``MercadoTokenProvider``，返回 ``MercadoToken`` DTO）适配为
  ``mercado_ops.adapters.v2`` 消费的 **string ``TokenProvider``**
  （``token_for(ref) -> str``，与 ``MeliClient``/``MercadoChannelAdapter`` 的
  ``token_provider`` 参数结构一致）。每次调用**恰好一次**底层 resolver 解析，
  且只返回 ``MercadoToken.access_token`` 字符串；缺失 / kind 错配 / 损坏 /
  明确过期由 resolver 抛稳定 ``ConfigurationError``，进入渠道 client 既有
  ``CredentialFailure`` 边界后在**任何 HTTP 发送之前**被安全分类。
- ``build_paris_session``：Paris 只读解析面 + 显式注入 client/session 构造。
  经 ``resolver.paris_credentials_for(ref)`` 解析 ``ParisCredential``（区分必填
  ``public_api_key`` 与可选 ``pim_bff_api_key`` 两套 key），并把值**只**传入既有
  显式注入 client 构造路径——``PublicApiClient(base_url=..., api_key=...)`` 与
  ``PimBffClient(base_url=..., api_key=...)``——再组装 ``ParisSession`` 返回；
  本模块**从不**使用旧 store 构造（``PublicApiClient(store=...)`` /
  ``PimBffClient(store=...)``）或 ``paris_ops.runtime.env`` 的 legacy 解析。

安全与边界不变量：

- 顶层导入**零 env / 文件 / 网络副作用**且不导入任何渠道包（paris client 在
  builder 内延迟导入，渠道包缺失时本模块仍可导入）；组合根经本包
  ``adapters/channel/__init__`` 再导出（见该模块 docstring）。
- 解析失败（``missing`` / ``kind_mismatch`` / ``corrupt`` / ``expired`` /
  路径/权限不安全等）为稳定 ``ConfigurationError``，原样传播**不重包、不吞**；
  其 message/details 为固定安全内容，不回显 ref/路径/secret；包装器与 builder
  自身不持有 ref/secret，repr 固定安全。
- 所有进入渠道侧请求头（Mercado ``Authorization`` / Paris ``Authorization``·
  ``apikey``）的 key 值在凭证 DTO 解码/构造时已保证非空且**不含空白或控制字符**
  （`credential 模型清洗`）；渠道 client 仍保留各自 token 形状守卫作为纵深防御，
  超长/畸形值同样在任何 HTTP 之前按既有边界 fail-closed。
- PIM BFF 可选语义：credential 存有 ``pim_bff_api_key`` 但未显式提供
  ``bff_base_url`` → fail-closed ``ConfigurationError``（已存 key 不可静默弃用）；
  未存 key 但调用方带 ``bff_base_url`` → 明确按“BFF 能力缺失”处理（session.bff
  为 None，不猜测、不构造 client）。
- 本模块只读：不写文件、不改 secrets/state、不调用生产 API；所有公开对象都要求
  调用方显式注入已初始化的解析器与显式端点，不读取任何环境变量。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.credentials import MercadoToken, ParisCredential

if TYPE_CHECKING:
    from paris_ops.adapters.v2.session import ParisSession
    from paris_ops.clients.pim_bff import PimBffClient
    from paris_ops.clients.public_api import PublicApiClient


class MercadoStringTokenProvider:
    """Mercado V2 string TokenProvider：FileCredentialResolver → access_token。

    ``mercado_ops.adapters.v2`` 的 ``TokenProvider`` 要求
    ``token_for(credential_ref) -> str``（token 只用于 Authorization header）；
    而平台 ``FileCredentialResolver.token_for`` 返回 ``MercadoToken`` 窄 DTO。
    本包装器是两者之间的窄适配：

    - 每次 ``token_for`` **恰好调用一次**底层 resolver 的 ``token_for(ref)``；
    - 只返回 ``MercadoToken.access_token`` 字符串（refresh_token / client_id /
      client_secret 等其它字段不返回、不持有）；
    - 底层失败（缺失/kind 错配/损坏/明确过期）为安全 ``ConfigurationError``，
      原样传播——渠道 client 既有 ``CredentialFailure`` 边界会在 HTTP 前分类；
    - 返回值不是 ``MercadoToken``（如误注入 string provider 造成双重包装）或
      access_token 为空 → 固定安全 ``ConfigurationError``；
    - 本对象不持有 ref/secret/路径，``repr`` 固定安全。
    """

    __slots__ = ("_resolver",)

    def __init__(self, resolver: object) -> None:
        if not callable(getattr(resolver, "token_for", None)):
            raise TypeError("resolver must provide token_for(...)")
        self._resolver = resolver

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    def token_for(self, credential_ref: str) -> str:
        """按 ref 解析并只返回 access_token 字符串（恰一次 resolver 调用）。"""
        document = self._resolver.token_for(credential_ref)
        if not isinstance(document, MercadoToken):
            # 误注入错误解析器（如已适配的 string provider）：编程/装配错误，
            # 按稳定配置错误失败，不 AttributeError 泄漏、不回显任何值。
            raise ConfigurationError("the credential provider returned an unusable token")
        token = document.access_token
        if not isinstance(token, str) or not token:
            raise ConfigurationError("the credential provider returned an unusable token")
        return token


def _require_explicit_url(value: object, *, field: str) -> str:
    """显式 base_url 词法校验（端点非 secret；仍不回显值，只回显字段名）。

    必须为去除首尾空白后非空的 ``str``；首尾空白拒绝（fail-closed，不悄悄
    trim）。与 paris client 显式注入构造的字段校验语义一致，但统一映射为稳定
    ``ConfigurationError``。
    """
    if not isinstance(value, str) or not value or value != value.strip():
        raise ConfigurationError(
            "an explicit client base url must be a non-empty string without surrounding whitespace",
            details={"field": field, "reason": "invalid_explicit_value"},
        )
    return value


def build_paris_session(
    *,
    resolver: object,
    credential_ref: str,
    public_base_url: str,
    bff_base_url: str | None = None,
) -> ParisSession:
    """Paris 只读解析面 + 显式注入 client/session 构造。

    - 经 ``resolver.paris_credentials_for(credential_ref)`` 解析凭证（缺失 / kind
      错配 / 损坏 / 路径不安全等 fail-closed 由 resolver 以稳定 ConfigurationError
      抛出不回显）；返回非 ``ParisCredential`` → 固定安全配置错误。
    - ``public_api_key`` **只**经 ``PublicApiClient(base_url=..., api_key=...)``
      显式注入构造；``pim_bff_api_key``（可选）**只**经
      ``PimBffClient(base_url=..., api_key=...)`` 显式注入构造。两套 key 分属两个
      client，从不进入 ``ParisSession`` 本身、不进日志/repr。
    - **从不**调用旧 store / ``paris_ops.runtime.env`` 解析（不传 ``store=``）。
    - client/session 构造零网络（paris client 的 HTTP 延迟到请求时才建立）；
      端点由调用方按 Channel Account 配置显式传入（端点不是凭证）。
    - PIM BFF 可选语义见模块 docstring：已存 pim key 缺端点 → fail-closed；
      无 pim key 时 bff=None（能力缺失，不猜测）。
    """
    reader = getattr(resolver, "paris_credentials_for", None)
    if not callable(reader):
        raise TypeError("resolver must provide paris_credentials_for(...)")
    document = reader(credential_ref)
    if not isinstance(document, ParisCredential):
        raise ConfigurationError("the credential provider returned an unusable credential")
    public_url = _require_explicit_url(public_base_url, field="public_base_url")

    bff: PimBffClient | None = None
    if document.pim_bff_api_key is not None:
        if bff_base_url is None:
            raise ConfigurationError(
                "a stored PIM BFF api key requires an explicit bff base url",
                details={"field": "bff_base_url", "reason": "missing"},
            )
        bff_url = _require_explicit_url(bff_base_url, field="bff_base_url")
        # 延迟导入：保持本模块顶层导入零副作用且不依赖 paris-ops 包可导入。
        from paris_ops.clients.pim_bff import PimBffClient

        bff = PimBffClient(base_url=bff_url, api_key=document.pim_bff_api_key)
    # 未存 pim key：即使调用方带 bff_base_url 也明确按能力缺失处理（bff=None）。

    from paris_ops.adapters.v2.session import ParisSession
    from paris_ops.clients.public_api import PublicApiClient

    public = PublicApiClient(base_url=public_url, api_key=document.public_api_key)
    return ParisSession(public=public, bff=bff)  # type: ignore[arg-type]


__all__ = ["MercadoStringTokenProvider", "build_paris_session"]
