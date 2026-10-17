"""Admin CLI preview and explicit confirmation contract for Paris review repair."""
from __future__ import annotations

import json
from types import SimpleNamespace

from commerce_ops.application.contracts import Capability, Source
from commerce_ops.application.contracts.errors import PermissionDeniedError
from commerce_ops.cli.channel_accounts import run


class ReviewPreview:
    def __init__(self):
        self.calls = []
        self.confirm_calls = []

    def preview(self, context, *, publish_submission_id):
        self.calls.append((context, publish_submission_id))
        return {"remote_fingerprint": "a" * 64, "repair_supported": False}

    def confirm(self, context, *, publish_submission_id, expected_remote_fingerprint, reason):
        self.confirm_calls.append((context, publish_submission_id, expected_remote_fingerprint, reason))
        return {"submission": {"submission_id": "synthetic-repair"}, "jobs": [], "replayed": False}


def make_context(allowed: bool = True):
    service = ReviewPreview()

    def authorize():
        if not allowed:
            raise PermissionDeniedError("拒绝访问")

    return SimpleNamespace(
        authorization=SimpleNamespace(require_system_operator=authorize),
        actor=lambda: "synthetic-admin",
        review_repairs=service,
    )


def test_review_repair_command_is_read_only_admin_preview(capsys):
    context = make_context()
    assert run(["review-repair", "--publish-submission-id", "synthetic-publish"], context=context) == 0
    output = json.loads(capsys.readouterr().out)
    execution, source_id = context.review_repairs.calls[0]
    assert output["confirmed"] is False
    assert execution.actor == "synthetic-admin"
    assert execution.source is Source.CLI
    assert execution.has_capability(Capability.ADMIN)
    assert source_id == "synthetic-publish"


def test_review_repair_preview_requires_system_operator_before_gateway_read():
    context = make_context(False)
    assert run(["review-repair", "--publish-submission-id", "synthetic-publish"], context=context) != 0
    assert context.review_repairs.calls == []


def test_review_repair_cli_does_not_expose_confirmation_flags():
    context = make_context()
    assert run(["review-repair", "--publish-submission-id", "synthetic-publish", "--expected-fingerprint", "x"], context=context) != 0
    assert context.review_repairs.calls == []


def test_review_repair_confirm_requires_all_fields_and_calls_service(capsys):
    context = make_context()
    assert run([
        "review-repair", "--publish-submission-id", "synthetic-publish", "--confirm",
        "--expected-fingerprint", "a" * 64, "--reason", "approved by operator",
        "--idempotency-key", "repair-attempt-1",
    ], context=context) == 0
    output = json.loads(capsys.readouterr().out)
    execution, source_id, fingerprint, reason = context.review_repairs.confirm_calls[0]
    assert output["confirmed"] is True
    assert execution.source is Source.CLI and execution.has_capability(Capability.ADMIN)
    assert execution.idempotency_key == "repair-attempt-1"
    assert (source_id, fingerprint, reason) == ("synthetic-publish", "a" * 64, "approved by operator")


def test_review_repair_confirm_rejects_missing_confirmation_inputs():
    context = make_context()
    assert run([
        "review-repair", "--publish-submission-id", "synthetic-publish", "--confirm",
    ], context=context) != 0
    assert context.review_repairs.confirm_calls == []
