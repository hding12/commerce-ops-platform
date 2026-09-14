"""渠道账户配置 CLI 测试（``commerce-ops channel account``）。

覆盖：注册（默认 main 组合含 ``channel``；``register_default_commands`` 默认冻结集
不变）、帮助零副作用、``account list`` / ``account upsert`` 真实 OS 身份鉴权、
参数与 JSON 配置解析、Admin 上下文构造、受控错误安全映射与退出码；全部使用内存
替身与显式临时数据根，不触碰正式 workspace / state / secrets / 网络 / 渠道 API。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from commerce_ops.application.channel.accounts import ChannelAccount
from commerce_ops.application.channel.account_management import ChannelAccountUpsertResult
from commerce_ops.application.contracts import Capability
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    PermissionDeniedError,
)
from commerce_ops.cli import Registrar
from commerce_ops.cli.channel_accounts import (
    NAME,
    ChannelAccountCommandContext,
    build_parser,
    channel_command,
    register,
    run,
)
from commerce_ops.cli.main import (
    DEFAULT_COMMAND_NAMES,
    main,
    register_default_commands,
)

_ENV_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_ENV_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"


class FakeAuthorization:
    """``ChannelAccountAuthorization`` 替身：可切换未授权并记录调用次数。"""

    def __init__(self, *, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls = 0

    def require_system_operator(self) -> None:
        self.calls += 1
        if not self.allowed:
            raise ConfigurationError(
                "this operation must be run by an authorized OS user",
                details={"reason": "os_user_not_authorized"},
            )


class FakeQuery:
    """``ChannelAccountQueryPort`` 替身：记录上下文并返回固定账号。"""

    def __init__(self, accounts: tuple[ChannelAccount, ...] = ()) -> None:
        self._accounts = accounts
        self.contexts: list[object] = []

    def list_accounts(self, context: object):
        self.contexts.append(context)
        return self._accounts


class FakeManagement:
    """``ChannelAccountManagementPort`` 替身：记录调用并返回成功结果。"""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self._error = error

    def upsert_account(
        self,
        context: object,
        *,
        channel: object,
        channel_account_key: object,
        display_name: object,
        credential_ref: object,
        status: object | None = None,
        config_profile: object | None = None,
    ) -> ChannelAccountUpsertResult:
        if self._error is not None:
            raise self._error
        self.calls.append(
            {
                "context": context,
                "channel": channel,
                "channel_account_key": channel_account_key,
                "display_name": display_name,
                "credential_ref": credential_ref,
                "status": status,
                "config_profile": config_profile,
            }
        )
        account = ChannelAccount(
            channel=channel,  # type: ignore[arg-type]
            channel_account_key=channel_account_key,  # type: ignore[arg-type]
            display_name=display_name,  # type: ignore[arg-type]
            credential_ref=credential_ref,  # type: ignore[arg-type]
            status=status or "enabled",  # type: ignore[arg-type]
            config_profile=config_profile or {"listing_type_id": "gold_special"},  # type: ignore[arg-type]
        )
        return ChannelAccountUpsertResult(account=account, created=True, changed=True)


def make_context(
    *,
    query: FakeQuery | None = None,
    management: FakeManagement | None = None,
    authorization: FakeAuthorization | None = None,
    actor: str = "root",
) -> ChannelAccountCommandContext:
    return ChannelAccountCommandContext(
        query=query if query is not None else FakeQuery(),
        management=management if management is not None else FakeManagement(),
        authorization=authorization if authorization is not None else FakeAuthorization(),
        actor=lambda: actor,
    )


def _json_stdout(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    return json.loads(capsys.readouterr().out.strip())


# ---------------------------------------------------------------------------
# 注册与帮助
# ---------------------------------------------------------------------------


def test_default_registration_keeps_frozen_set_and_channel_is_opt_in() -> None:
    assert "channel" not in DEFAULT_COMMAND_NAMES
    plain = register_default_commands(Registrar())
    assert "channel" not in [command.name for command in plain.commands]
    with_channel = register_default_commands(Registrar(), include_channel=True)
    assert "channel" in [command.name for command in with_channel.commands]


def test_channel_command_metadata() -> None:
    command = channel_command(make_context())
    assert command.name == NAME
    assert "account" in command.help


def test_channel_help_is_side_effect_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sentinel = tmp_path / "sentinel"
    monkeypatch.setenv(_ENV_DATA_ROOT, str(sentinel / "data"))
    monkeypatch.setenv(_ENV_SECRETS_ROOT, str(sentinel / "secrets"))
    assert main(["channel", "--help"]) == 0
    out = capsys.readouterr().out
    assert NAME in out
    assert "account" in out
    assert not sentinel.exists()


def test_missing_action_prints_help_and_succeeds(capsys: pytest.CaptureFixture[str]) -> None:
    assert run([], context=make_context()) == 0
    assert "account" in capsys.readouterr().out


def test_upsert_requires_identity_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["account", "upsert"], context=make_context()) == 2
    capsys.readouterr()


def test_parser_help_exits_zero() -> None:
    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args(["--help"])
    assert excinfo.value.code == 0


# ---------------------------------------------------------------------------
# 真实 OS 身份鉴权（--actor 不得伪造 Admin）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["list", "upsert"])
def test_requires_os_operator_authorization_before_dispatch(
    action: str, capsys: pytest.CaptureFixture[str]
) -> None:
    authorization = FakeAuthorization(allowed=False)
    query = FakeQuery()
    management = FakeManagement()
    argv = (
        ["account", "list"]
        if action == "list"
        else [
            "account",
            "upsert",
            "--channel",
            "mercado_libre",
            "--key",
            "ml-1",
            "--display-name",
            "ML 1",
            "--credential-ref",
            "ref-1",
            "--config-json",
            '{"listing_type_id":"gold_special"}',
        ]
    )
    assert run(argv, context=make_context(
        query=query, management=management, authorization=authorization
    )) == 3
    assert authorization.calls == 1
    assert query.contexts == []  # 未授权：在任何查询/存储 IO 之前拒绝
    assert management.calls == []
    captured = capsys.readouterr()
    assert "authorized" in captured.err
    assert "Traceback" not in captured.err


def test_upsert_does_not_accept_actor_flag(capsys: pytest.CaptureFixture[str]) -> None:
    # 不存在 --actor：调用方不能自行铸造执行身份 / Admin。
    assert (
        run(
            [
                "account",
                "upsert",
                "--channel",
                "mercado_libre",
                "--key",
                "ml-1",
                "--display-name",
                "ML 1",
                "--credential-ref",
                "ref-1",
                "--config-json",
                '{"listing_type_id":"gold_special"}',
                "--actor",
                "admin:forged",
            ],
            context=make_context(),
        )
        == 2
    )
    capsys.readouterr()


# ---------------------------------------------------------------------------
# account list
# ---------------------------------------------------------------------------


def test_account_list_emits_json_with_read_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    account = ChannelAccount(
        channel="mercado_libre",
        channel_account_key="longsee-cl",
        display_name="Longsee Chile",
        credential_ref="ml-longsee-cl",
        config_profile={"listing_type_id": "gold_special", "site_id": "MLC"},
    )
    query = FakeQuery((account,))
    authorization = FakeAuthorization()
    assert run(
        ["account", "list"],
        context=make_context(query=query, authorization=authorization, actor="root"),
    ) == 0
    payload = _json_stdout(capsys)
    assert payload["kind"] == "commerce-ops-channel-account-list"
    assert payload["accounts"][0]["channel_account_key"] == "longsee-cl"
    assert authorization.calls == 1
    (context,) = query.contexts
    assert context.has_capability(Capability.READ)  # type: ignore[union-attr]
    assert not context.has_capability(Capability.ADMIN)  # type: ignore[union-attr]
    assert context.actor == "root"  # type: ignore[union-attr]  # 真实 OS 主身份，非参数


# ---------------------------------------------------------------------------
# account upsert：参数 / JSON 配置
# ---------------------------------------------------------------------------


def test_account_upsert_with_flags(capsys: pytest.CaptureFixture[str]) -> None:
    management = FakeManagement()
    assert (
        run(
            [
                "account",
                "upsert",
                "--channel",
                "mercado_libre",
                "--key",
                "longsee-cl",
                "--display-name",
                "Longsee Chile",
                "--credential-ref",
                "ml-longsee-cl",
                "--config",
                "listing_type_id=gold_special",
                "--config",
                "site_id=MLC",
            ],
            context=make_context(management=management, actor="root"),
        )
        == 0
    )
    payload = _json_stdout(capsys)
    assert payload["kind"] == "commerce-ops-channel-account-upsert"
    assert payload["created"] is True
    (call,) = management.calls
    assert call["channel"] == "mercado_libre"
    assert call["channel_account_key"] == "longsee-cl"
    assert call["status"] is None
    assert call["config_profile"] == {"listing_type_id": "gold_special", "site_id": "MLC"}
    context = call["context"]
    assert context.has_capability(Capability.ADMIN)  # type: ignore[union-attr]
    assert context.source.value == "cli"  # type: ignore[union-attr]
    assert context.actor == "root"  # type: ignore[union-attr]


def test_account_upsert_with_config_json(capsys: pytest.CaptureFixture[str]) -> None:
    management = FakeManagement()
    assert (
        run(
            [
                "account",
                "upsert",
                "--channel",
                "paris",
                "--key",
                "paris-main",
                "--display-name",
                "Paris Main",
                "--credential-ref",
                "paris-ref",
                "--status",
                "disabled",
                "--config-json",
                json.dumps({"public_base_url": "https://paris.example.test/api"}),
            ],
            context=make_context(management=management, actor="commerce-ops"),
        )
        == 0
    )
    _json_stdout(capsys)
    (call,) = management.calls
    assert call["config_profile"] == {"public_base_url": "https://paris.example.test/api"}
    assert call["status"] == "disabled"
    assert call["context"].actor == "commerce-ops"  # type: ignore[union-attr]


def test_account_upsert_config_and_config_json_are_mutually_exclusive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        run(
            [
                "account",
                "upsert",
                "--channel",
                "mercado_libre",
                "--key",
                "ml-1",
                "--display-name",
                "ML 1",
                "--credential-ref",
                "ref-1",
                "--config",
                "listing_type_id=gold_special",
                "--config-json",
                "{}",
            ],
            context=make_context(),
        )
        == 2
    )
    capsys.readouterr()


@pytest.mark.parametrize(
    "config_args",
    [
        ["--config-json", "{not-json"],
        ["--config-json", "[1,2,3]"],
        ["--config", "listing_type_id"],
        ["--config", "=gold_special"],
        ["--config", "listing_type_id=gold_special", "--config", "listing_type_id=silver"],
    ],
)
def test_account_upsert_invalid_config_input_is_configuration_error(
    config_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = run(
        [
            "account",
            "upsert",
            "--channel",
            "mercado_libre",
            "--key",
            "ml-1",
            "--display-name",
            "ML 1",
            "--credential-ref",
            "ref-1",
            *config_args,
        ],
        context=make_context(),
    )
    assert exit_code == 3
    captured = capsys.readouterr()
    assert captured.err
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# 受控错误安全映射
# ---------------------------------------------------------------------------


def test_run_maps_permission_error_to_business_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    management = FakeManagement(
        error=PermissionDeniedError(
            "actor lacks the admin capability",
            details={"reason": "admin_required"},
        )
    )
    assert run(["account", "list"], context=make_context()) == 0
    capsys.readouterr()
    exit_code = run(
        [
            "account",
            "upsert",
            "--channel",
            "mercado_libre",
            "--key",
            "ml-1",
            "--display-name",
            "ML 1",
            "--credential-ref",
            "ref-1",
            "--config-json",
            '{"listing_type_id":"gold_special"}',
        ],
        context=make_context(management=management),
    )
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "admin" in captured.err
    assert "Traceback" not in captured.err


def test_run_unknown_exception_is_safe(capsys: pytest.CaptureFixture[str]) -> None:
    management = FakeManagement(error=RuntimeError("secret /tmp/leak"))
    exit_code = run(
        [
            "account",
            "upsert",
            "--channel",
            "mercado_libre",
            "--key",
            "ml-1",
            "--display-name",
            "ML 1",
            "--credential-ref",
            "ref-1",
            "--config-json",
            '{"listing_type_id":"gold_special"}',
        ],
        context=make_context(management=management),
    )
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "secret" not in captured.err
    assert "/tmp" not in captured.err
    assert "发生未预期的内部错误。" in captured.err


# ---------------------------------------------------------------------------
# 与 main.Registrar 接线
# ---------------------------------------------------------------------------


def test_register_dispatches_through_main(capsys: pytest.CaptureFixture[str]) -> None:
    registrar = Registrar()
    register(registrar, context=make_context())
    assert main(["channel", "account", "list"], registrar=registrar) == 0
    payload = _json_stdout(capsys)
    assert payload["kind"] == "commerce-ops-channel-account-list"


def test_main_default_registers_channel_account_help() -> None:
    assert main(["channel", "account", "--help"]) == 0


# ---------------------------------------------------------------------------
# description backfill 叶（2026-09-14 紧急修复）
# ---------------------------------------------------------------------------


class FakeDescriptions:
    """``ChannelDescriptionPort`` 替身：记录上下文与入参并返回固定预览/结果。"""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.preview_calls: list[dict[str, object]] = []
        self.backfill_calls: list[dict[str, object]] = []
        self._error = error

    def preview_description_backfill(self, context: object, *, publish_submission_id: object):
        if self._error is not None:
            raise self._error
        self.preview_calls.append(
            {"context": context, "publish_submission_id": publish_submission_id}
        )
        return _Preview()

    def backfill_description(
        self,
        context: object,
        *,
        publish_submission_id: object,
        expected_description_sha256: object,
        at: object | None = None,
    ):
        if self._error is not None:
            raise self._error
        self.backfill_calls.append(
            {
                "context": context,
                "publish_submission_id": publish_submission_id,
                "expected": expected_description_sha256,
            }
        )
        return _BackfillResult()


class _Publication:
    def to_public(self) -> dict[str, object]:
        return {"submission_id": "sub-1", "status": "queued"}


class _Preview:
    def to_public(self) -> dict[str, object]:
        return {
            "publish_submission_id": "sub-1",
            "plain_text": "Texto",
            "description_sha256": "a" * 64,
            "sequence": 0,
        }


class _BackfillResult:
    preview = _Preview()
    submission = _Publication()
    job = _Publication()


def make_description_context(*, descriptions: FakeDescriptions | None = None):
    return ChannelAccountCommandContext(
        query=FakeQuery(),
        management=FakeManagement(),
        authorization=FakeAuthorization(),
        actor=lambda: "root",
        descriptions=descriptions if descriptions is not None else FakeDescriptions(),
    )


def test_description_backfill_preview_is_read_only(capsys: pytest.CaptureFixture[str]) -> None:
    descriptions = FakeDescriptions()
    context = make_description_context(descriptions=descriptions)
    assert run(["description", "backfill", "--publish-submission-id", "sub-1"], context=context) == 0
    payload = _json_stdout(capsys)
    assert payload["kind"] == "commerce-ops-channel-description-preview"
    assert payload["applied"] is False
    assert payload["preview"]["description_sha256"] == "a" * 64
    assert len(descriptions.preview_calls) == 1
    assert descriptions.backfill_calls == []
    # 预览使用 Viewer 只读上下文（不携带 channel.publish）。
    ctx = descriptions.preview_calls[0]["context"]
    assert Capability.CHANNEL_PUBLISH not in ctx.capabilities  # type: ignore[union-attr]


def test_description_backfill_apply_requires_expected_sha256(
    capsys: pytest.CaptureFixture[str],
) -> None:
    descriptions = FakeDescriptions()
    context = make_description_context(descriptions=descriptions)
    assert run(
        ["description", "backfill", "--publish-submission-id", "sub-1", "--apply"],
        context=context,
    ) == 3
    assert "expected-sha256" in capsys.readouterr().err
    assert descriptions.backfill_calls == []


def test_description_backfill_apply_uses_admin_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    descriptions = FakeDescriptions()
    context = make_description_context(descriptions=descriptions)
    assert run(
        [
            "description", "backfill", "--publish-submission-id", "sub-1",
            "--apply", "--expected-sha256", "a" * 64,
        ],
        context=context,
    ) == 0
    payload = _json_stdout(capsys)
    assert payload["kind"] == "commerce-ops-channel-description-backfill"
    assert payload["applied"] is True
    call = descriptions.backfill_calls[0]
    assert call["expected"] == "a" * 64
    assert Capability.CHANNEL_PUBLISH in call["context"].capabilities  # type: ignore[union-attr]


def test_description_backfill_requires_authorized_operator(
    capsys: pytest.CaptureFixture[str],
) -> None:
    context = ChannelAccountCommandContext(
        query=FakeQuery(),
        management=FakeManagement(),
        authorization=FakeAuthorization(allowed=False),
        actor=lambda: "root",
        descriptions=FakeDescriptions(),
    )
    assert run(["description", "backfill", "--publish-submission-id", "sub-1"], context=context) == 3
    assert "authorized OS user" in capsys.readouterr().err


def test_description_backfill_without_service_is_controlled_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    context = ChannelAccountCommandContext(
        query=FakeQuery(),
        management=FakeManagement(),
        authorization=FakeAuthorization(),
        actor=lambda: "root",
    )
    assert run(["description", "backfill", "--publish-submission-id", "sub-1"], context=context) == 3
    assert capsys.readouterr().err


def test_description_help_is_side_effect_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sentinel = tmp_path / "sentinel"
    monkeypatch.setenv(_ENV_DATA_ROOT, str(sentinel / "data"))
    monkeypatch.setenv(_ENV_SECRETS_ROOT, str(sentinel / "secrets"))
    assert main(["channel", "description", "--help"]) == 0
    assert "backfill" in capsys.readouterr().out
    assert not sentinel.exists()
