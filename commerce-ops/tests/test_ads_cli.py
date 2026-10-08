import json

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import PermissionDeniedError
from commerce_ops.cli.ads import build_context, register, run
from commerce_ops.cli.main import Registrar


class Authorization:
    def __init__(self): self.calls = 0
    def require_system_operator(self): self.calls += 1


class Access:
    def __init__(self): self.calls = []
    def grant(self, context, username, account, *, expected_revision, idempotency_key):
        self.calls.append(("grant", context, username, account, expected_revision, idempotency_key))
        return {"active": True, "revision": 1}
    def revoke(self, context, username, account, *, expected_revision, idempotency_key):
        self.calls.append(("revoke", context, username, account, expected_revision, idempotency_key))
        return {"active": False, "revision": expected_revision + 1}
    def list_grants(self, context, account_key=None):
        self.calls.append(("list", context, account_key))
        return []


def test_ads_cli_requires_os_operator_and_never_accepts_actor_override(capsys):
    access, auth = Access(), Authorization()
    context = build_context(access=access, authorization=auth, actor=lambda: "real-operator")
    assert run(["access", "grant", "--username", "reader", "--account-key", "ml-one",
                "--expected-revision", "0", "--idempotency-key", "grant-1"], context=context) == 0
    assert auth.calls == 1
    _, execution, user, account, revision, idem = access.calls[0]
    assert user == "reader" and account == "ml-one" and revision == 0 and idem == "grant-1"
    assert execution.actor == "real-operator" and execution.source is Source.CLI
    assert execution.capabilities == frozenset({Capability.ADMIN})
    assert '"active":true' in capsys.readouterr().out
    assert run(["access", "grant", "--actor", "forged"], context=context) == 2


def test_ads_cli_list_is_admin_application_call_and_registers_top_level(capsys):
    access, auth = Access(), Authorization()
    context = build_context(access=access, authorization=auth, actor=lambda: "operator")
    assert run(["access", "list", "--account-key", "ml-one"], context=context) == 0
    assert access.calls[0][0] == "list"
    assert access.calls[0][1].has_capability(Capability.ADMIN)
    output = json.loads(capsys.readouterr().out)
    assert output["items"] == []

    registrar = register(Registrar(), context=context)
    assert "ads" in {command.name for command in registrar.commands}


def test_ads_cli_denied_os_operator_never_calls_application(capsys):
    class Denied(Authorization):
        def require_system_operator(self):
            raise PermissionDeniedError("operator required")

    access = Access()
    context = build_context(access=access, authorization=Denied(), actor=lambda: "forged")
    assert run(["access", "list"], context=context) == 1
    assert access.calls == []
    assert capsys.readouterr().err == "operator required\n"
