"""仅合成入口契约：不调用平台，不读凭证。"""
from types import SimpleNamespace
import json
import pytest
from commerce_ops.cli.channel_accounts import run
from commerce_ops.application.contracts import Capability, Source
from commerce_ops.application.contracts.errors import PermissionDeniedError


class Replacement:
    def __init__(self):
        self.calls = []

    def preview_replacement(self, context, **kwargs):
        self.calls.append(("preview", context, kwargs))
        return {"fingerprint": "a" * 64}

    def prepare_replacement(self, context, **kwargs):
        self.calls.append(("apply", context, kwargs))
        return {"jobs": [{"job_id": "synthetic-job"}]}


def make_context(allowed=True):
    def auth():
        if not allowed:
            raise PermissionDeniedError("拒绝访问")
    return SimpleNamespace(authorization=SimpleNamespace(require_system_operator=auth),
                           actor=lambda: "synthetic-operator", replacements=Replacement())


BASE = ["replacement", "--plan-id", "synthetic-plan",
        "--previous-listing-key", "synthetic-old-1",
        "--previous-listing-key", "synthetic-old-2"]


def test_preview_default_and_admin_cli_identity(capsys):
    ctx = make_context()
    assert run(BASE, context=ctx) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["applied"] is False
    name, execution, args = ctx.replacements.calls[0]
    assert name == "preview" and execution.source is Source.CLI
    assert execution.actor == "synthetic-operator"
    assert args["previous_listing_keys"] == ("synthetic-old-1", "synthetic-old-2")


@pytest.mark.parametrize("extra", [["--apply"], ["--apply", "--reason", "approved"],
    ["--apply", "--expected-fingerprint", "a" * 64]])
def test_missing_confirmation_never_calls_application(extra):
    ctx = make_context()
    assert run(BASE + extra, context=ctx) != 0
    assert ctx.replacements.calls == []


def test_explicit_apply_delegates_exact_arguments(capsys):
    ctx = make_context()
    assert run(BASE + ["--apply", "--expected-fingerprint", "a" * 64,
                       "--reason", "user approved replacement"], context=ctx) == 0
    name, _, args = ctx.replacements.calls[0]
    assert name == "apply" and args["expected_fingerprint"] == "a" * 64
    assert json.loads(capsys.readouterr().out)["applied"] is True


def test_unauthorized_before_read_or_write():
    ctx = make_context(False)
    assert run(BASE, context=ctx) != 0
    assert ctx.replacements.calls == []


def test_actor_cannot_be_supplied():
    ctx = make_context()
    assert run(BASE + ["--actor", "root"], context=ctx) == 2
    assert ctx.replacements.calls == []


def test_approved_targets_default_closed_and_bounded():
    from commerce_ops.cli.channel_replacement_settings import resolve_replacement_targets, ENV_NAME
    assert resolve_replacement_targets({}) == ()
    assert resolve_replacement_targets({ENV_NAME: '[["test-account","MLC123"]]'}) == (("test-account", "MLC123"),)


@pytest.mark.parametrize("value", ['*', '[]', '[["*","MLC123"]]',
    '[["test-account","*"]]', '[["test-account","MLC123"],["test-account","MLC123"]]',
    json.dumps([["test-account", f"MLC{n}"] for n in range(11)]), '{}'])
def test_approved_targets_invalid_rejected_without_echo(value):
    from commerce_ops.cli.channel_replacement_settings import resolve_replacement_targets, ENV_NAME
    from commerce_ops.application.contracts.errors import ConfigurationError
    with pytest.raises(ConfigurationError) as e:
        resolve_replacement_targets({ENV_NAME: value})
    assert value not in str(e.value)
