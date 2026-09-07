"""渠道类目搜索词 AI 建议 concrete service（S6-05e，V2 §13；Application 层）。

本模块提供 **唯一的渠道 AI 建议入口**：把「渠道 + 用户当前自然语言」安全映射为
``AiRunRequest``，经统一 ``application.ai.AiService`` **恰执行一次**（不重试、不
切换模型、不降级、不 sleep），并把严格校验后的搜索词文本返回给调用方。**只输出搜索词
文本**：模型输出被严格限制为 ``{"terms": [字符串…]}``，任何类目 ID、标题/描述文案、
价格、库存或发布决定都无法进入结果。本服务**不做任何发布/价格/库存决策**，不写任何
存储。

公开协议（结构兼容 Web 冻结 ``ChannelAiSuggestionService``）：

- ``ChannelAiSuggestionService.suggest_category_search_terms(account, current)``
  **直接返回已校验的 ``tuple[str, ...]``**（与 Web ``web/api/channel.py`` 冻结
  ``@runtime_checkable Protocol`` 的返回契约一致；Web ``_execute_ai_suggestions``
  对其 ``tuple(...)`` 后逐项复核非空且 ≤200 字符）。因此真实组合处
  ``isinstance(service, web.api.channel.ChannelAiSuggestionService)`` 恒成立。
  run_id / clock 只作**内部**依赖：每次调用恰一次读取时钟并调用
  ``run_id_factory`` 生成 ``AiRunRequest.run_id``，不进入公开返回。

边界与安全（本模块 docstring 即契约）：

- **依赖注入、零环境读取**：构造只接收已冻结依赖 —— 统一 ``AiService``（每次调用恰
  一次 ``run(request, *, timeout_seconds)``）、**冻结** ``ProfileSnapshot``（Provider
  配置已由上游解析完毕；本模块不读取任何环境变量 / secrets / 凭证 / 配置解析器）、
  ``run_id_factory``（每次调用恰一次，接收注入时钟的读取值，返回合法 run_id token）
  与 ``clock``（每次调用恰一次读取 tz-aware 时间）。``timeout_seconds`` 为显式构造
  参数（默认 ``DEFAULT_TIMEOUT_SECONDS``），不从环境读取。
- **模型上下文最小化**：``AiRunRequest.context`` 只含渠道固定 token（``Channel``，
  如 ``mercado_libre``）与用户当前自然语言；**绝不**包含 ``channel_account_key`` /
  ``credential_ref`` / ``config_profile`` / 账号显示名或任何敏感值。注意 context 键名
  受统一 AI 合同敏感键过滤约束（键含 token/secret/password/… 会被结构拒绝），因此
  渠道 token 值放在 ``channel`` 键下（值与键都非敏感）。
- **输出 Schema + 二次严格校验**：``AiRunRequest.schema`` 使用冻结的
  ``CHANNEL_SEARCH_TERMS_SCHEMA``（只允许 ``terms`` 字符串数组，禁额外字段）；
  即使 Schema 校验器不强制 ``additionalProperties``，本模块仍对 SUCCESS 的
  proposal **二次校验**：只接受恰含 ``terms`` 的 object、数组元素必须为 str、
  逐项去首尾空白后非空且 ≤ ``MAX_TERM_LENGTH``、按原序去重后数量在
  ``MIN_TERMS..MAX_TERMS``（1..8）。任何越界/坏形状一律转稳定
  ``InvalidArgumentError``（field ``terms`` + 稳定 reason），**从不静默裁剪或修正
  模型输出**。
- **统一决策字段护栏**：上游 ``AiService`` 在 Schema 校验前递归移除
  price/cost/stock/inventory/publish 等禁止决策字段（大小写/嵌套不可绕过）；残余的
  ``category_id``/``title``/``description``/任何额外键在本模块被结构拒绝。两层保证
  「结果只含搜索词文本」。
- **失败均转稳定安全错误**：``AiRunResult`` FAILED（provider 超时/传输/凭证/解析/
  Schema 拒绝）→ 统一 ``InvalidArgumentError``（field ``ai``、reason
  ``provider_unavailable``、静态 message）；SUCCESS 但 proposal 缺失/坏返回类型 /
  依赖抛未知异常 → fail-closed ``ConfigurationError``（不透传原始异常、不回显模型
  原文 / prompt / 账号信息 / provider 异常内容）。所有公开错误 message 静态、details
  只含稳定 ``field``+``reason``。

本模块只用 Python 标准库、既有 ``application.contracts``、同包 ``_common`` /
``accounts``，以及 ``application.ai`` 的**公开导出**（AiRunRequest / AiRunResult /
AiRunStatus / ProfileSnapshot）。不导入 SQLite / Files / Web / CLI / Worker /
Infrastructure / 渠道 Adapter；不读取 Repository、环境变量或任何敏感路径。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Final

from commerce_ops.application.ai import (
    AiRunRequest,
    AiRunResult,
    AiRunStatus,
    ProfileSnapshot,
)
from commerce_ops.application.channel._common import clean_required_free_text
from commerce_ops.application.channel.accounts import ChannelAccount
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
)

__all__ = [
    "CHANNEL_SEARCH_TERMS_SCHEMA",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_TERM_LENGTH",
    "MAX_TERMS",
    "MIN_TERMS",
    "ChannelAiSuggestionService",
]

#: 返回搜索词的最小/最大数量（去重后）与单项最大长度（字符）。冻结，越界一律拒绝。
MIN_TERMS: Final[int] = 1
MAX_TERMS: Final[int] = 8
MAX_TERM_LENGTH: Final[int] = 200

#: ``AiService.run`` 的默认超时（秒）。显式构造参数，不从环境读取。
DEFAULT_TIMEOUT_SECONDS: Final[float] = 60.0

#: 渠道搜索词建议 AI 输出 Schema（冻结；作 ``AiRunRequest.schema``）。
#: 只接受 ``terms`` 字符串数组；``additionalProperties: false`` 从 Schema 层禁止
#: category_id/title/description/任何决策字段混入（本模块还会二次结构校验）。
CHANNEL_SEARCH_TERMS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["terms"],
    "properties": {
        "terms": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "additionalProperties": False,
}

#: 发给模型的静态指令（不含任何账号/凭证/用户输入；用户输入只经 context 传入）。
_SUGGESTION_PROMPT = (
    "你是一名电商渠道运营助手，正在为商品类目搜索生成候选搜索词。"
    "请根据上下文中的 channel（渠道 token）与 current（用户当前输入文本），"
    "只输出 JSON 对象：{\"terms\": [\"搜索词1\", \"搜索词2\", ...]}。"
    "要求：返回 1 到 8 个彼此不同、非空且简短的搜索词，每个不超过 200 字符；"
    "不要输出类目 ID、标题、描述、价格、库存数量或任何发布决定；不要输出除 JSON 外的任何内容。"
)


def _terms_error(reason: str, message: str) -> InvalidArgumentError:
    """terms 校验稳定错误（field ``terms`` + 稳定 reason，静态 message）。"""
    return InvalidArgumentError(message, details={"field": "terms", "reason": reason})


def _normalize_timeout(value: object) -> float:
    """timeout 必须为有限正数；bool/非数值/非有限/<=0 拒绝（不回显输入）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidArgumentError(
            "timeout_seconds must be a positive finite number",
            details={"field": "timeout_seconds", "reason": "invalid_type"},
        )
    if isinstance(value, float) and not math.isfinite(value):
        raise InvalidArgumentError(
            "timeout_seconds must be a positive finite number",
            details={"field": "timeout_seconds", "reason": "non_finite"},
        )
    if value <= 0:
        raise InvalidArgumentError(
            "timeout_seconds must be a positive finite number",
            details={"field": "timeout_seconds", "reason": "not_positive"},
        )
    return float(value)


def _extract_terms(proposal: object) -> tuple[str, ...]:
    """对 SUCCESS proposal 做**二次严格校验**并返回清洗去重后的 terms。

    接受条件（任一不满足 → 稳定 ``InvalidArgumentError``，不裁剪、不修正模型输出）：

    - proposal 必须是 object，且**恰含** ``terms`` 一个键（category_id/title/
      description/嵌套对象等额外字段在此结构拒绝）。
    - ``terms`` 必须是字符串数组。
    - 每项去首尾空白后**非空**（``empty_term``）且长度 ≤ ``MAX_TERM_LENGTH``
      （``term_too_long``）。
    - 按原序去重后数量在 ``MIN_TERMS..MAX_TERMS``（``term_count_out_of_range``）。

    返回按首次出现顺序去重、已去除首尾空白的 ``tuple[str, ...]``。
    """
    if not isinstance(proposal, Mapping):
        raise _terms_error(
            "malformed_proposal",
            "the ai proposal must be an object with a single terms array",
        )
    if set(proposal) != {"terms"}:
        raise _terms_error(
            "malformed_proposal",
            "the ai proposal must not carry fields other than terms",
        )
    raw_terms = proposal["terms"]
    if not isinstance(raw_terms, list):
        raise _terms_error(
            "malformed_proposal",
            "the ai proposal terms must be an array of strings",
        )
    cleaned: list[str] = []
    for item in raw_terms:
        if not isinstance(item, str):
            raise _terms_error(
                "malformed_proposal",
                "the ai proposal terms must be an array of strings",
            )
        term = item.strip()
        if not term:
            raise _terms_error(
                "empty_term",
                "each search term must be a non-empty string",
            )
        if len(term) > MAX_TERM_LENGTH:
            raise _terms_error(
                "term_too_long",
                f"each search term must not exceed {MAX_TERM_LENGTH} characters",
            )
        cleaned.append(term)
    ordered: list[str] = []
    seen: set[str] = set()
    for term in cleaned:
        if term not in seen:
            seen.add(term)
            ordered.append(term)
    if not (MIN_TERMS <= len(ordered) <= MAX_TERMS):
        raise _terms_error(
            "term_count_out_of_range",
            f"between {MIN_TERMS} and {MAX_TERMS} unique search terms are required",
        )
    return tuple(ordered)


class ChannelAiSuggestionService:
    """渠道类目搜索词 AI 建议服务（Web 冻结 ``ChannelAiSuggestionService`` 的 concrete）。

    结构兼容：公开方法 ``suggest_category_search_terms(account, current)`` 与
    ``web.api.channel.ChannelAiSuggestionService``（``@runtime_checkable Protocol``）
    同名同签名且**直接返回 ``tuple[str, ...]``**（每项非空、≤200 字符；本实现保证
    1..8 个按原序去重），因此 ``isinstance(service, web.api.channel.
    ChannelAiSuggestionService)`` 恒成立，可直接注入 Web 组合（``create_channel_router``
    在调用前也执行该 isinstance 结构门禁）。run_id / clock 仅作**内部**依赖，不进入
    公开返回。

    构造注入**已冻结**的最小依赖（不读取环境变量 / secrets / 配置解析器）：

    - ``ai``：统一 ``AiService``（须暴露 ``run(request, *, timeout_seconds)``）。
    - ``profile``：冻结 ``ProfileSnapshot``（调用方已按账号解析完成）。
    - ``run_id_factory``：``Callable[[datetime], str]``，每次调用**恰一次**，接收注入
      clock 的读取值，返回合法 run_id token（字母/数字/``-``/``_``，无空白）。
    - ``clock``：``Callable[[], datetime]``，每次 ``suggest_category_search_terms``
      **恰一次**读取 tz-aware 时间（run_id 的确定时间基）。
    - ``timeout_seconds``：显式超时（默认 ``DEFAULT_TIMEOUT_SECONDS``；有限正数）。

    每次调用 ``suggest_category_search_terms`` 对 ``ai.run`` **恰调用一次**；不重试、
    不切换模型、不降级。失败语义见模块 docstring。
    """

    __slots__ = ("_ai", "_profile", "_run_id_factory", "_clock", "_timeout_seconds")

    def __init__(
        self,
        *,
        ai: object,
        profile: object,
        run_id_factory: object,
        clock: object,
        timeout_seconds: object = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if ai is None or not hasattr(ai, "run") or not callable(ai.run):  # type: ignore[attr-defined]
            raise InvalidArgumentError(
                "ai must expose a run(request, *, timeout_seconds) method",
                details={"field": "ai", "reason": "invalid_type"},
            )
        if not isinstance(profile, ProfileSnapshot):
            raise InvalidArgumentError(
                "profile must be a frozen ProfileSnapshot",
                details={"field": "profile", "reason": "invalid_type"},
            )
        if not callable(run_id_factory):
            raise InvalidArgumentError(
                "run_id_factory must be callable",
                details={"field": "run_id_factory", "reason": "invalid_type"},
            )
        if not callable(clock):
            raise InvalidArgumentError(
                "clock must be callable",
                details={"field": "clock", "reason": "invalid_type"},
            )
        timeout = _normalize_timeout(timeout_seconds)
        self._ai: Any = ai
        self._profile: ProfileSnapshot = profile
        self._run_id_factory: Callable[[datetime], str] = run_id_factory  # type: ignore[assignment]
        self._clock: Callable[[], datetime] = clock  # type: ignore[assignment]
        self._timeout_seconds: float = timeout

    def suggest_category_search_terms(
        self,
        account: ChannelAccount,
        current: str,
    ) -> tuple[str, ...]:
        """返回该账号上下文下的类目搜索词建议文本（每项非空、≤200 字符）。

        **返回契约**：直接返回已校验的 ``tuple[str, ...]``（Web 冻结
        ``ChannelAiSuggestionService`` 协议同形；调用方对其 ``tuple(...)`` 即得
        建议列表）。只把 ``account.channel``（渠道固定 token）与清洗后的 ``current``
        传入模型上下文；``account`` 其余字段（``channel_account_key`` /
        ``credential_ref`` / ``config_profile`` / 显示名）**绝不**进入 prompt /
        context / 结果。
        """
        if not isinstance(account, ChannelAccount):
            raise InvalidArgumentError(
                "account must be a ChannelAccount",
                details={"field": "account", "reason": "invalid_type"},
            )
        current_term = clean_required_free_text(current, field="current")
        # 一次注入时钟读取 → run_id_factory 的确定时间基（每次调用恰一次）。
        # factory / clock 属于注入依赖：未知异常一律 fail-closed（不透传内容）。
        try:
            now = self._clock()
            run_id = self._run_id_factory(now)
            context: dict[str, str] = {
                "channel": account.channel.value,
                "current": current_term,
            }
            request = AiRunRequest(
                run_id=run_id,
                profile=self._profile,
                prompt=_SUGGESTION_PROMPT,
                context=context,
                schema=CHANNEL_SEARCH_TERMS_SCHEMA,
                media=(),
            )
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "failed to build the ai run request",
                details={"field": "ai", "reason": "request_invalid"},
            ) from exc
        try:
            result = self._ai.run(request, timeout_seconds=self._timeout_seconds)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "the ai service failed unexpectedly",
                details={"field": "ai", "reason": "ai_run_failed"},
            ) from exc
        if not isinstance(result, AiRunResult):
            raise ConfigurationError(
                "the ai service returned an invalid result",
                details={"field": "ai", "reason": "invalid_result"},
            )
        if result.status is not AiRunStatus.SUCCESS:
            raise InvalidArgumentError(
                "AI search term suggestions are unavailable; please retry later.",
                details={"field": "ai", "reason": "provider_unavailable"},
            )
        if result.proposal is None:
            raise ConfigurationError(
                "the ai service returned an invalid result",
                details={"field": "ai", "reason": "invalid_result"},
            )
        return _extract_terms(result.proposal)
