"""S7-03A 公开错误脱敏跨模块验收：路径/secret/token/payload 不回显。

范围与定位：

- 验收「公开输出（to_public/str/repr）与 CLI 面向用户文本只含安全 message，
  __cause__/traceback/动态输入不回显」的跨模块不变量；只使用合成泄漏标记。
- 覆盖：contracts 错误族、AI Provider 错误、媒体服务 DTO、系统 WriteEnable
  前置条件 DTO、Web CSRF 对象的 repr，以及 CLI 统一错误面（未知异常/受控错误/
  配置错误/用法错误的稳定退出码与固定文本）。
- 只导入纯 Python 模块；web/CSRF 对象在函数内惰性装载。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import pytest

from commerce_ops.application.ai import (
    AiRunResult,
    AiRunStatus,
    ProfileSnapshot,
    ProviderKind,
    ProviderCredentialError,
)
from commerce_ops.application.contracts import (
    ConfigurationError,
    ErrorCode,
    PermissionDeniedError,
)
from commerce_ops.application.media.gallery_service import GalleryUploadResult
from commerce_ops.application.system import WriteEnablePreconditions

from commerce_ops.cli.main import main

MARKER_PATH = "/var/lib/commerce-ops/secrets/prod.db"
MARKER_TOKEN = "sk-live-prod-token-abcdef"
MARKER_REF = "cred-ref-live-0001"


def _boom_cause(message: str) -> RuntimeError:
    return RuntimeError(f"{MARKER_TOKEN} at {MARKER_PATH}")


# ---------------------------------------------------------------------------
# 异常公开面：__cause__ / repr / 输入值一律不回显
# ---------------------------------------------------------------------------


def test_public_error_surface_never_leaks_cause_or_markers() -> None:
    cause = _boom_cause("probe")
    error = PermissionDeniedError(
        "actor lacks the read capability",
        details={"reason": "read_required"},
    )
    error.__cause__ = cause  # 模拟 with raise ... from cause

    assert str(error) == "actor lacks the read capability"
    assert repr(error) == "PermissionDeniedError(message='actor lacks the read capability')"
    public_text = json.dumps(error.to_public())
    assert MARKER_PATH not in public_text
    assert MARKER_TOKEN not in public_text
    assert "RuntimeError" not in public_text


@pytest.mark.parametrize(
    "factory",
    [
        lambda: PermissionDeniedError("not permitted"),
        lambda: ConfigurationError("data root configuration is invalid"),
        lambda: ProviderCredentialError("model provider credential is unavailable"),
    ],
)
def test_various_error_classes_keep_stable_public_surface(factory: Any) -> None:
    error = factory()
    error.__cause__ = _boom_cause("probe")
    public = error.to_public()
    assert set(public) == {"code", "message", "details"}
    assert isinstance(public["code"], str)
    assert isinstance(public["details"], dict)
    text = json.dumps(public) + str(error) + repr(error)
    assert MARKER_PATH not in text
    assert MARKER_TOKEN not in text


def test_error_repr_contains_only_class_and_safe_message() -> None:
    error = ConfigurationError("configuration message")
    assert repr(error) == "ConfigurationError(message='configuration message')"
    assert MARKER_PATH not in repr(error)


# ---------------------------------------------------------------------------
# DTO / 安全对象 repr 脱敏
# ---------------------------------------------------------------------------


def test_write_enable_preconditions_repr_redacts_report_hash() -> None:
    pre = WriteEnablePreconditions(
        migration_complete=True,
        migration_report_sha256="ff" * 32,
        schema_current=True,
        data_root_verified=True,
        write_lock_verified=True,
    )
    assert "ff" not in repr(pre)
    assert "<redacted>" in repr(pre)


def test_ai_and_media_dto_reprs_are_redacted() -> None:
    profile = ProfileSnapshot(
        profile_key="acceptance_profile",
        task_type="acceptance_task",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://model.example.test/v1",
        model="acceptance-model",
        prompt_version="v1",
        schema_version="v1",
        capabilities=frozenset({"text"}),
        credential_ref=MARKER_REF,
    )
    assert repr(profile) == "ProfileSnapshot(<redacted>)"
    assert MARKER_REF not in repr(profile)

    result = AiRunResult(
        run_id="run-1",
        profile=profile,
        status=AiRunStatus.SUCCESS,
        proposal={"title": "x"},
        raw_text='{"secret_payload": true}',
        errors=(),
        warnings=(),
    )
    assert repr(result) == "AiRunResult(<redacted>)"
    public = json.dumps(result.to_public())
    assert MARKER_REF not in public
    assert "secret_payload" not in public
    assert "raw_text" not in public

    upload = GalleryUploadResult(
        mutation_id="mutation-1",
        product_key="product-1",
        sha256="ab" * 32,
        basename="foto.jpg",
        image_format="jpeg",
        width=1200,
        height=1200,
        byte_size=10,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        replayed=False,
    )
    assert "<redacted>" in repr(upload)


def test_csrf_protection_repr_never_includes_secret() -> None:
    from commerce_ops.web.security.csrf import CsrfProtection

    csrf = CsrfProtection("s7-03a-acceptance-synthetic-csrf-secret-0123456789")
    assert "s7-03a" not in repr(csrf)
    assert "state=enabled" in repr(csrf)


# ---------------------------------------------------------------------------
# CLI 统一错误面：未知/受控/配置/用法 —— 稳定退出码与固定文本，无泄漏
# ---------------------------------------------------------------------------


def test_cli_unknown_exception_prints_fixed_text_without_markers(capsys: Any) -> None:
    def dispatch(_namespace: Any) -> int:
        raise RuntimeError(f"{MARKER_TOKEN} at {MARKER_PATH}")

    code = main(argv=[], dispatch=dispatch)
    captured = capsys.readouterr()
    assert code == 1
    assert MARKER_TOKEN not in captured.err
    assert MARKER_PATH not in captured.err
    assert "Traceback" not in captured.err
    assert "发生未预期的内部错误。" in captured.err


def test_cli_commerce_error_prints_only_safe_message(capsys: Any) -> None:
    def dispatch(_namespace: Any) -> int:
        error = ConfigurationError("data root configuration is invalid")
        error.__cause__ = _boom_cause("probe")
        raise error

    code = main(argv=[], dispatch=dispatch)
    captured = capsys.readouterr()
    assert code == 3  # configuration_error → 3
    assert captured.err.strip() == "data root configuration is invalid"
    assert MARKER_PATH not in captured.err
    assert MARKER_TOKEN not in captured.err


def test_cli_runtime_error_code_and_message(capsys: Any) -> None:
    def dispatch(_namespace: Any) -> int:
        raise PermissionDeniedError("actor lacks the admin capability")

    code = main(argv=[], dispatch=dispatch)
    captured = capsys.readouterr()
    assert code == 1  # 非配置受控错误 → 1
    assert captured.err.strip() == "actor lacks the admin capability"


def test_cli_usage_error_exit_code(capsys: Any) -> None:
    code = main(argv=["--definitely-not-a-flag"])
    captured = capsys.readouterr()
    assert code == 2
    assert MARKER_PATH not in captured.err


def test_error_code_surface_is_stable_machine_strings() -> None:
    values = [member.value for member in ErrorCode]
    assert len(values) == len(set(values))
    assert ErrorCode.UNAUTHORIZED.value == "unauthorized"
    assert ErrorCode.FORBIDDEN.value == "forbidden"
    assert ErrorCode.INTERNAL_ERROR.value == "internal_error"


def test_web_error_response_builder_uses_stable_envelope(capsys: Any) -> None:
    """web 错误响应构建（error_response）不依赖动态 detail 之外的任何输入。"""
    from commerce_ops.web.errors import error_response

    response = error_response(status=500, code=ErrorCode.INTERNAL_ERROR, message="internal server error")
    body = json.loads(response.body.decode("utf-8"))
    assert body == {"error": {"code": "internal_error", "message": "internal server error", "details": {}}}
    assert response.status_code == 500
