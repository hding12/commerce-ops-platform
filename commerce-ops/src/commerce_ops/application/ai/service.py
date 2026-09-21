"""统一 AI Application Service（V2 S3-02，plans/2026-09-05-v2-stage3-intake-ai-interface-contract.md §3）。

``AiService`` 是 Application 侧唯一编排入口：对每个 run **恰调用一次**注入的
``ModelProvider``；**不重试、不切换模型、不降级、不 sleep**；不写任何外部状态
（不覆盖既有审核稿 / Repository / 文件）。

职责链（一次 run）：

1. 校验入参（request 类型、timeout 有限正数）→ 记录 ``started_at``。
2. 调用 ``provider.complete`` 一次；timeout / transport / credential /
   configuration / 未知 provider 异常 → 稳定**终态失败结果**（issue code 稳定、
   message 静态、不回显异常 repr / key / ref），原始响应文本不可得时为 None。
3. 对原始文本做**严格单一 JSON object** 解析（validation 模块）；非法即失败并
   保留原稿。
4. **Schema 验证前**递归移除禁止决策字段（price/cost/stock/inventory/publish/
   publish_decision，大小写/嵌套不可绕过）并记录稳定 warning。
5. 注入的纯 ``OutputValidator``（默认 ``PureSchemaValidator``）执行 Schema 校验；
   有字段问题 → 失败并保留原稿；无问题 → 成功 Proposal（不含禁止字段）。

全部 run 级失败都返回 ``AiRunResult(status=FAILED)``，不抛异常；只有调用方
构造/调用错误（非 ``AiRunRequest``、非法 timeout）抛 ``InvalidArgumentError``。

本模块只用 Python 标准库 + ``application.ai`` 内部模块，不导入任何 HTTP 客户端、
文件 / secrets 实现或其它 Application 子包。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any

from commerce_ops.application.contracts import InvalidArgumentError, utc_now
from commerce_ops.application.contracts.errors import FieldIssue

from .contracts import (
    AiProviderError,
    AiRunRequest,
    AiRunResult,
    AiRunStatus,
    ModelProvider,
    OutputValidator,
    ProviderConfigurationError,
    ProviderCredentialError,
    ProviderTextResponse,
    ProviderTimeoutError,
    ProviderTransportError,
)
from .validation import (
    AiResponseFormatError,
    PureSchemaValidator,
    filter_forbidden_decision_fields,
    parse_single_json_object,
    strip_sensitive_fields,
)

DEFAULT_TIMEOUT_SECONDS = 60.0

# 稳定 issue code 与静态 message（不回显任何动态值）
_PROVIDER_TIMEOUT_ISSUE = ("provider_timeout", "model provider request timed out")
_PROVIDER_TRANSPORT_ISSUE = ("provider_transport_error", "model provider is unavailable")
_PROVIDER_CREDENTIAL_ISSUE = ("credential_unavailable", "model provider credential is unavailable")
_PROVIDER_CONFIG_ISSUE = ("provider_configuration_error", "model provider configuration is invalid")
_PROVIDER_GENERIC_ISSUE = ("provider_error", "model provider failed")
_PROVIDER_BAD_RESPONSE_ISSUE = ("provider_error", "model provider returned an invalid response")
_VALIDATION_ISSUE = ("validation_error", "output validation failed")
_PARSE_ISSUE_CODE = {
    "empty": "empty_response",
    "markdown_fence": "markdown_fence",
    "invalid_json": "invalid_json",
    "duplicate_key": "duplicate_key",
    "non_finite_number": "non_finite_number",
    "trailing_content": "trailing_content",
    "non_object": "non_object",
}

_PROVIDER_HTTP_MESSAGES = {
    400: "model provider rejected the request parameters",
    401: "model provider rejected the credential",
    402: "model provider requires more credits or a lower completion budget",
    403: "model provider refused the request",
    404: "model provider or model endpoint was not found",
    408: "model provider request timed out",
    413: "model provider rejected an oversized request",
    422: "model provider rejected the request parameters",
    429: "model provider rate limit was exceeded",
    500: "model provider returned an internal error",
    502: "model provider returned a bad gateway response",
    503: "model provider is temporarily unavailable",
    504: "model provider gateway timed out",
}


def _provider_transport_issue(error: ProviderTransportError) -> tuple[str, str]:
    """保留安全 HTTP 状态分类，不携带远端响应正文或异常文本。"""
    status = error.details.get("status")
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        return (
            f"provider_http_{status}",
            _PROVIDER_HTTP_MESSAGES.get(status, "model provider returned an error response"),
        )
    return _PROVIDER_TRANSPORT_ISSUE


class AiService:
    """AI run 编排服务（注入 Provider + 纯 OutputValidator；无存储依赖）。"""

    def __init__(
        self,
        *,
        provider: object,
        validator: OutputValidator | None = None,
        output_normalizer: Callable[..., tuple[dict[str, Any], tuple[FieldIssue, ...]]] | None = None,
    ) -> None:
        if not isinstance(provider, ModelProvider):
            raise InvalidArgumentError(
                "AiService requires a ModelProvider",
                details={"field": "provider", "reason": "invalid_type"},
            )
        self._provider: ModelProvider = provider
        self._validator: OutputValidator = validator if validator is not None else PureSchemaValidator()
        if output_normalizer is not None and not callable(output_normalizer):
            raise InvalidArgumentError(
                "AiService output_normalizer must be callable",
                details={"field": "output_normalizer", "reason": "invalid_type"},
            )
        self._output_normalizer = output_normalizer

    def run(self, request: AiRunRequest, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> AiRunResult:
        """执行一次 AI run；返回不可变终态结果，不抛 run 级异常。"""
        if not isinstance(request, AiRunRequest):
            raise InvalidArgumentError(
                "run requires an AiRunRequest",
                details={"field": "request", "reason": "invalid_type"},
            )
        timeout = _normalize_timeout(timeout_seconds)
        started_at = utc_now()

        raw_text, parse_phase = self._invoke(request, timeout)
        if parse_phase is not None:
            # invoke 失败：终态失败结果（无 Proposal / 无 raw）
            code, message = parse_phase
            return self._failed(
                request=request,
                started_at=started_at,
                finished_at=utc_now(),
                raw_text=None,
                issues=(FieldIssue(field="provider", code=code, message=message),),
                warnings=(),
            )
        assert raw_text is not None
        finished_at = utc_now()
        return self._finalize(request=request, raw_text=raw_text, started_at=started_at, finished_at=finished_at)

    # -- 内部步骤 ----------------------------------------------------------

    def _invoke(self, request: AiRunRequest, timeout: float) -> tuple[str | None, tuple[str, str] | None]:
        """恰调用一次 Provider；失败返回 (None, (issue_code, message))。"""
        try:
            response = self._provider.complete(request, timeout_seconds=timeout)
        except ProviderTimeoutError:
            return None, _PROVIDER_TIMEOUT_ISSUE
        except ProviderCredentialError:
            return None, _PROVIDER_CREDENTIAL_ISSUE
        except ProviderConfigurationError:
            return None, _PROVIDER_CONFIG_ISSUE
        except ProviderTransportError as exc:
            return None, _provider_transport_issue(exc)
        except AiProviderError:
            return None, _PROVIDER_GENERIC_ISSUE
        except Exception:
            # fail-closed：任何意外 Provider 异常都转稳定终态，不泄漏 repr/secret
            return None, _PROVIDER_GENERIC_ISSUE
        if not isinstance(response, ProviderTextResponse):
            return None, _PROVIDER_BAD_RESPONSE_ISSUE
        if not isinstance(response.raw_text, str):
            return None, _PROVIDER_BAD_RESPONSE_ISSUE
        return response.raw_text, None

    def _finalize(
        self,
        *,
        request: AiRunRequest,
        raw_text: str,
        started_at: Any,
        finished_at: Any,
    ) -> AiRunResult:
        """解析 → 禁止字段过滤 → Schema 校验 → 成功/失败终态。"""
        # 1. 严格单一 JSON object（失败保留原稿，不产生 Proposal）
        try:
            parsed = parse_single_json_object(raw_text)
        except AiResponseFormatError as exc:
            return self._failed(
                request=request,
                started_at=started_at,
                finished_at=finished_at,
                raw_text=raw_text,
                issues=(FieldIssue(field="response", code=_PARSE_ISSUE_CODE[exc.reason], message=str(exc)),),
                warnings=(),
            )
        # 2. Schema 验证前递归移除禁止决策字段（大小写/嵌套不可绕过）
        filtered, warnings = filter_forbidden_decision_fields(parsed)
        # 2b. 同一阶段剥离模型输出中的敏感键（token/secret/credential 等），
        #     确保敏感键不得进入 Proposal（含大小写/分隔符/嵌套变体）。
        filtered, sensitive_warnings = strip_sensitive_fields(filtered)
        warnings = warnings + sensitive_warnings
        # 3. Intake 等受控调用方可在过滤后、校验前注入纯归一化；其它调用方
        # 不注入，保持既有严格行为和结果不变。归一化异常 fail-closed，原始
        # 文本仍完整保留，Provider 仍只调用一次。
        if self._output_normalizer is not None:
            try:
                normalized = self._output_normalizer(value=filtered, schema=request.schema)
                if (
                    not isinstance(normalized, tuple)
                    or len(normalized) != 2
                    or not isinstance(normalized[0], Mapping)
                    or not isinstance(normalized[1], tuple)
                    or not all(isinstance(issue, FieldIssue) for issue in normalized[1])
                ):
                    raise TypeError("invalid output normalizer result")
                filtered = dict(normalized[0])
                warnings.extend(normalized[1])
                # 防止回调重新注入禁止决策或敏感字段。过滤器返回新容器，因此也
                # 不会让回调的内部对象成为后续结果的可变别名。把二次过滤放在
                # 同一 fail-closed 区域内，异常结构不会逃逸为 run 级异常。
                filtered, post_filter_warnings = filter_forbidden_decision_fields(filtered)
                filtered, post_sensitive_warnings = strip_sensitive_fields(filtered)
                warnings = warnings + post_filter_warnings + post_sensitive_warnings
            except Exception:
                return self._failed(
                    request=request,
                    started_at=started_at,
                    finished_at=finished_at,
                    raw_text=raw_text,
                    issues=(FieldIssue(
                        field="response",
                        code="normalization_error",
                        message="output normalization failed",
                    ),),
                    warnings=tuple(warnings),
                )

        # 4. 注入纯 validator 执行 Schema 校验
        try:
            issues = list(self._validator.validate(value=filtered, schema=request.schema))
        except Exception:
            # validator 意外失败同样 fail-closed 为稳定终态
            code, message = _VALIDATION_ISSUE
            return self._failed(
                request=request,
                started_at=started_at,
                finished_at=finished_at,
                raw_text=raw_text,
                issues=(FieldIssue(field="response", code=code, message=message),),
                warnings=tuple(warnings),
            )
        if issues:
            return self._failed(
                request=request,
                started_at=started_at,
                finished_at=finished_at,
                raw_text=raw_text,
                issues=tuple(issues),
                warnings=tuple(warnings),
            )
        return AiRunResult(
            run_id=request.run_id,
            profile=request.profile,
            status=AiRunStatus.SUCCESS,
            raw_text=raw_text,
            errors=(),
            warnings=tuple(warnings),
            proposal=filtered,
            started_at=started_at,
            finished_at=finished_at,
        )

    def _failed(
        self,
        *,
        request: AiRunRequest,
        started_at: Any,
        finished_at: Any,
        raw_text: str | None,
        issues: tuple[FieldIssue, ...],
        warnings: tuple[FieldIssue, ...],
    ) -> AiRunResult:
        return AiRunResult(
            run_id=request.run_id,
            profile=request.profile,
            status=AiRunStatus.FAILED,
            raw_text=raw_text,
            errors=issues,
            warnings=warnings,
            proposal=None,
            started_at=started_at,
            finished_at=finished_at,
        )


def _normalize_timeout(value: object) -> float:
    """timeout 必须为有限正数；bool/非数值/非有限/<=0 一律拒绝（不回显输入）。"""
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
            details={"field": "timeout_seconds", "reason": "out_of_range"},
        )
    return float(value)
