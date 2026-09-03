"""ExecutionContext 合同测试（S1-01，V2 2.2）。"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source
from commerce_ops.application.contracts.capabilities import capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidArgumentError


def test_source_values_frozen() -> None:
    assert {s.value for s in Source} == {"web", "cli", "worker"}


def test_default_capabilities_are_viewer_set() -> None:
    ctx = ExecutionContext(actor="alice", source=Source.WEB)
    assert ctx.capabilities == capabilities_for_role(Role.VIEWER)
    assert Capability.CHANNEL_PUBLISH not in ctx.capabilities
    assert ctx.has_capability(Capability.READ)


def test_explicit_capabilities_from_tokens() -> None:
    ctx = ExecutionContext(
        actor="alice",
        source=Source.WEB,
        capabilities=["read", "product.write", "product.write"],
    )
    assert ctx.capabilities == frozenset({Capability.READ, Capability.PRODUCT_WRITE})


def test_explicit_empty_capabilities_means_deny_all() -> None:
    ctx = ExecutionContext(actor="alice", source=Source.WEB, capabilities=[])
    assert ctx.capabilities == frozenset()
    assert not ctx.has_capability(Capability.READ)


@pytest.mark.parametrize("actor", ["", "   ", "\t\n"])
def test_empty_identity_rejected(actor: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        ExecutionContext(actor=actor, source=Source.WEB)
    assert exc_info.value.details == {"field": "actor", "reason": "empty"}


def test_actor_with_control_character_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        ExecutionContext(actor="ali\nce", source=Source.WEB)
    assert exc_info.value.details["reason"] == "control_characters"


def test_invalid_source_token_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        ExecutionContext(actor="alice", source="api")  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "source", "reason": "invalid_source"}


def test_source_parse_rejects_illegal_source() -> None:
    assert Source.parse("cli") is Source.CLI
    with pytest.raises(InvalidArgumentError):
        Source.parse("service")
    with pytest.raises(InvalidArgumentError):
        Source.parse(3)


def test_unknown_capability_token_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        ExecutionContext(actor="alice", source=Source.WEB, capabilities=["read", "admin2"])
    assert exc_info.value.details["field"] == "capabilities"
    assert exc_info.value.details["reason"] == "unknown_capability"


def test_worker_requires_system_actor() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        ExecutionContext(
            actor="alice",
            source=Source.WORKER,
            triggered_by="bob",
        )
    assert exc_info.value.details["reason"] == "invalid_worker_actor"


@pytest.mark.parametrize(
    "bad_actor",
    [
        "system:",  # 无 job_type
        "system: ",  # 只有空白
        "system:\t",
        "system:job type",  # 含空白
        "system:job\ntype",  # 含控制字符
        "system:\x00type",
        "system:job:",
    ],
)
def test_worker_actor_requires_nonempty_clean_job_type(bad_actor: str) -> None:
    # 控制字符在 token 清洗阶段拒绝；空白/空 job_type 在 worker 形态校验拒绝；
    # 两者都必须拒绝且归因到 actor 字段。
    with pytest.raises(InvalidArgumentError) as exc_info:
        ExecutionContext(actor=bad_actor, source=Source.WORKER, triggered_by="bob")
    assert exc_info.value.details["field"] == "actor"


def test_worker_actor_with_only_prefix_is_rejected_as_bad_shape() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        ExecutionContext(actor="system:", source=Source.WORKER, triggered_by="bob")
    assert exc_info.value.details == {"field": "actor", "reason": "invalid_worker_actor"}


@pytest.mark.parametrize(
    "good_actor",
    [
        "system:channel.publish",
        "system:publish",
        "system:publish_worker-2",
        "system:product.apply",
    ],
)
def test_worker_actor_accepts_clean_job_type(good_actor: str) -> None:
    ctx = ExecutionContext(actor=good_actor, source=Source.WORKER, triggered_by="bob")
    assert ctx.actor == good_actor
    assert ctx.triggered_by == "bob"


def test_worker_requires_triggered_by() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        ExecutionContext(actor="system:publish", source=Source.WORKER)
    assert exc_info.value.details == {"field": "triggered_by", "reason": "missing"}


def test_valid_worker_context() -> None:
    ctx = ExecutionContext(
        actor="system:channel.publish",
        source=Source.WORKER,
        triggered_by="bob",
        request_id="req-1",
    )
    assert ctx.actor == "system:channel.publish"
    assert ctx.triggered_by == "bob"


def test_optional_tokens_are_trimmed() -> None:
    ctx = ExecutionContext(
        actor=" alice ",
        source=Source.CLI,
        request_id="  req-1  ",
        idempotency_key=" key-1 ",
    )
    assert ctx.actor == "alice"
    assert ctx.request_id == "req-1"
    assert ctx.idempotency_key == "key-1"


def test_context_is_immutable() -> None:
    ctx = ExecutionContext(actor="alice", source=Source.WEB)
    with pytest.raises(FrozenInstanceError):
        ctx.actor = "bob"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        ctx.capabilities = frozenset()  # type: ignore[misc]


def test_context_equality_and_hash() -> None:
    left = ExecutionContext(actor="alice", source=Source.WEB, idempotency_key="k")
    right = ExecutionContext(actor="alice", source=Source.WEB, idempotency_key="k")
    assert left == right
    assert hash(left) == hash(right)
    assert left != ExecutionContext(actor="bob", source=Source.WEB)


def test_to_public_is_json_safe_and_deterministic() -> None:
    import json

    ctx = ExecutionContext(
        actor="alice",
        source=Source.WEB,
        capabilities=["channel.publish", "read"],
        request_id="req-1",
    )
    payload = ctx.to_public()
    assert payload["actor"] == "alice"
    assert payload["source"] == "web"
    assert payload["capabilities"] == ["channel.publish", "read"]
    assert payload["request_id"] == "req-1"
    # 可安全 JSON 序列化（StrEnum 已归一为字符串值）
    assert json.loads(json.dumps(payload)) == payload
    # 再次调用结构一致（确定性）
    assert ctx.to_public() == payload
