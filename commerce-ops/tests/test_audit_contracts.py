"""Audit 合同测试（S1-05A，V2 18.4）。

覆盖：AuditEvent frozen+slots DTO（ExecutionContext 派生身份、action/对象、
JSON 安全 change_summary 深拷贝、result/reason、时间）、AuditResult 固定 token、
拒绝非有限数值/非法嵌套/控制字符/非法来源、worker 必须带 triggered_by、
to_public 确定性 JSON 安全输出，以及 AuditEventRepository Port 只暴露
append/get/list。
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import FrozenInstanceError
from enum import StrEnum
from pathlib import Path

import pytest

from commerce_ops.application.audit import AuditEvent, AuditEventRepository, AuditResult
from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _event(**overrides: object) -> AuditEvent:
    defaults: dict[str, object] = {
        "event_id": "evt-0001",
        "actor": "alice",
        "source": Source.WEB,
        "request_id": "req-1",
        "triggered_by": None,
        "action": "product.apply",
        "object_type": "variant",
        "object_id": "var-0001",
        "change_summary": {"price": 100, "currency": "CLP", "tags": ["a", "b"]},
        "result": AuditResult.SUCCESS,
        "reason": None,
        "occurred_at": _at(10),
    }
    defaults.update(overrides)
    return AuditEvent(**defaults)  # type: ignore[arg-type]


# ------------------------------------------------------------ 结果枚举


def test_audit_result_tokens_frozen_to_three_values() -> None:
    assert isinstance(AuditResult, type) and issubclass(AuditResult, StrEnum)
    assert {result.value for result in AuditResult} == {"success", "failure", "denied"}


# ------------------------------------------------------------ 结构


def test_audit_event_is_frozen_with_slots_and_no_dict() -> None:
    event = _event()
    assert not hasattr(event, "__dict__")
    with pytest.raises(FrozenInstanceError):
        event.actor = "bob"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        event.request_id = "other"  # type: ignore[misc]


def test_audit_event_has_required_fields() -> None:
    event = _event()
    assert event.event_id == "evt-0001"
    assert event.actor == "alice"
    assert event.source is Source.WEB
    assert event.request_id == "req-1"
    assert event.triggered_by is None
    assert event.action == "product.apply"
    assert event.object_type == "variant"
    assert event.object_id == "var-0001"
    assert event.change_summary == {"price": 100, "currency": "CLP", "tags": ["a", "b"]}
    assert event.result is AuditResult.SUCCESS
    assert event.reason is None
    assert event.occurred_at == _at(10)


def test_audit_event_defaults_occurred_at_to_utc_now() -> None:
    before = dt.datetime.now(dt.timezone.utc)
    event = _event(occurred_at=None)
    after = dt.datetime.now(dt.timezone.utc)
    assert before <= event.occurred_at <= after
    assert event.occurred_at.utcoffset() == dt.timedelta(0)


def test_audit_event_equality_compares_content() -> None:
    assert _event() == _event()
    assert _event(actor="bob") != _event()
    assert _event(change_summary={"a": 1}) == _event(change_summary={"a": 1})
    assert _event(change_summary={"a": 1}) != _event(change_summary={"a": 2})


# ------------------------------------------------------------ ExecutionContext 派生身份


def test_from_context_derives_identity_from_web_context() -> None:
    context = ExecutionContext(actor="alice", source=Source.WEB, request_id="req-9")
    event = AuditEvent.from_context(
        context,
        event_id="evt-2",
        action="pricing.set_price",
        object_type="sku",
        object_id="sku-0001",
        result=AuditResult.SUCCESS,
        change_summary={"price": 4990},
        reason="  cambio de precio  ",
        occurred_at=_at(5),
    )
    assert event.actor == "alice"
    assert event.source is Source.WEB
    assert event.request_id == "req-9"
    assert event.triggered_by is None
    assert event.action == "pricing.set_price"
    assert event.object_id == "sku-0001"
    assert event.reason == "cambio de precio"


def test_from_context_derives_worker_identity_with_triggered_by() -> None:
    context = ExecutionContext(
        actor="system:channel.publish",
        source=Source.WORKER,
        triggered_by="bob",
        request_id="req-worker",
    )
    event = AuditEvent.from_context(
        context,
        event_id="evt-3",
        action="channel.publish",
        object_type="listing",
        object_id="lst-0001",
        result=AuditResult.SUCCESS,
    )
    assert event.actor == "system:channel.publish"
    assert event.source is Source.WORKER
    assert event.request_id == "req-worker"
    assert event.triggered_by == "bob"


def test_from_context_accepts_cli_context() -> None:
    context = ExecutionContext(actor="ops-user", source=Source.CLI)
    event = AuditEvent.from_context(
        context,
        event_id="evt-4",
        action="backup.create",
        object_type="backup",
        object_id="backup-1",
        result=AuditResult.SUCCESS,
    )
    assert event.source is Source.CLI
    assert event.triggered_by is None


# ------------------------------------------------------------ token 清洗与校验


@pytest.mark.parametrize(
    "field",
    ["event_id", "actor", "action", "object_type", "object_id"],
)
def test_required_identity_tokens_reject_empty(field: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(**{field: ""})
    assert exc_info.value.details == {"field": field, "reason": "empty"}
    with pytest.raises(InvalidArgumentError):
        _event(**{field: "   "})


@pytest.mark.parametrize("field", ["event_id", "actor", "action", "object_type", "object_id"])
def test_required_identity_tokens_reject_non_string(field: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(**{field: None})  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": field, "reason": "not_a_string"}


@pytest.mark.parametrize("field", ["event_id", "actor", "request_id", "triggered_by"])
def test_tokens_reject_control_characters(field: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(**{field: "ali\nce"})  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": field, "reason": "control_characters"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("actor", "al ice"),
        ("request_id", "req 1"),
        ("event_id", "evt 1"),
    ],
)
def test_tokens_reject_internal_whitespace(field: str, value: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(**{field: value})  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": field, "reason": "whitespace"}


def test_optional_identity_tokens_are_trimmed() -> None:
    event = _event(request_id="  req-2  ")
    assert event.request_id == "req-2"


def test_optional_identity_tokens_blank_becomes_none() -> None:
    event = _event(request_id="", triggered_by="   ")
    assert event.request_id is None
    assert event.triggered_by is None


@pytest.mark.parametrize("bad", ["Product Apply", "product apply", "123", "product/apply", "PRODUCT.APPLY"])
def test_action_must_be_stable_machine_token(bad: str) -> None:
    with pytest.raises(InvalidArgumentError):
        _event(action=bad)


def test_action_accepts_stable_machine_token_forms() -> None:
    for action in ("product.apply", "reallocation.step-2_decrease", "system.enable-writes"):
        assert _event(action=action).action == action


@pytest.mark.parametrize("bad", ["Product", "product type", "123", "product/variant"])
def test_object_type_must_be_stable_machine_token(bad: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(object_type=bad)
    assert exc_info.value.details == {"field": "object_type", "reason": "invalid_token"}


def test_object_id_is_clean_opaque_token() -> None:
    assert _event(object_id="cal-0001").object_id == "cal-0001"
    assert _event(object_id="rev-0a1b2c").object_id == "rev-0a1b2c"


def test_invalid_source_token_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(source="api")  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "source", "reason": "invalid_source"}
    with pytest.raises(InvalidArgumentError):
        _event(source=3)  # type: ignore[arg-type]


def test_source_normalizes_token_string() -> None:
    assert _event(source="cli").source is Source.CLI
    worker = _event(source="worker", actor="system:product.apply", triggered_by="bob")
    assert worker.source is Source.WORKER


def test_worker_event_requires_system_actor_shape() -> None:
    # worker 的 actor 必须以 system: 开头且带非空 job_type
    for bad_actor in ("alice", "system:", "system:job:extra"):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _event(source=Source.WORKER, actor=bad_actor, triggered_by="bob")
        assert exc_info.value.details == {
            "field": "actor",
            "reason": "invalid_worker_actor",
        }


def test_worker_event_requires_triggered_by() -> None:
    # actor 形状合法但缺 triggered_by
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(source=Source.WORKER, actor="system:publish")
    assert exc_info.value.details == {"field": "triggered_by", "reason": "missing"}


def test_worker_event_accepts_clean_job_types() -> None:
    for actor in ("system:publish", "system:channel.publish", "system:publish_worker-2"):
        event = _event(source=Source.WORKER, actor=actor, triggered_by="bob")
        assert event.source is Source.WORKER
        assert event.triggered_by == "bob"


def test_non_worker_event_may_omit_triggered_by() -> None:
    assert _event(source=Source.WEB).triggered_by is None
    assert _event(source=Source.CLI).triggered_by is None


def test_invalid_result_token_rejected() -> None:
    for bad in ("ok", "SUCCESS", "1", None):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _event(result=bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "result", "reason": "invalid_result"}


def test_result_normalizes_from_token_string() -> None:
    assert _event(result="success").result is AuditResult.SUCCESS
    assert _event(result="failure").result is AuditResult.FAILURE
    assert _event(result="denied").result is AuditResult.DENIED


def test_reason_must_be_non_blank_when_provided() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(reason="   ")
    assert exc_info.value.details == {"field": "reason", "reason": "empty"}
    assert _event(reason=None).reason is None


def test_reason_rejects_control_characters() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(reason="price\nchanged")
    assert exc_info.value.details == {"field": "reason", "reason": "control_characters"}


def test_naive_occurred_at_rejected() -> None:
    with pytest.raises(ValueError):
        _event(occurred_at=dt.datetime(2026, 1, 1))


def test_non_datetime_occurred_at_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(occurred_at="2026-01-01T00:00:00+00:00")  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "occurred_at", "reason": "not_a_datetime"}


# ------------------------------------------------------------ change_summary


@pytest.mark.parametrize(
    "unsafe",
    [
        {"nan": float("nan")},
        {"inf": float("inf")},
        {"ninf": float("-inf")},
        {"blob": b"bytes"},
        {"at": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)},
        {"path": Path("/tmp/x")},
        {"obj": object()},
        {"set": {1, 2}},
        {"tuple": (1, 2)},
        {"nested": {"bad": {"deep": {1: "x"}}}},
        {"nested_list": [1, {"bad": object()}]},
    ],
)
def test_change_summary_rejects_non_json_safe_values(unsafe: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(change_summary=unsafe)  # type: ignore[arg-type]
    error = exc_info.value
    assert error.details == {"field": "change_summary", "reason": "not_json_safe"}


def test_change_summary_accepts_json_safe_scalars_and_nesting() -> None:
    summary: dict[str, object] = {
        "count": 3,
        "ratio": 0.5,
        "flag": True,
        "none": None,
        "text": "ok",
        "nested": {"list": [1, 2, {"deep": "value"}]},
    }
    event = _event(change_summary=summary)
    assert event.change_summary == summary
    assert _event(change_summary=None).change_summary is None
    assert _event(change_summary={}).change_summary == {}
    assert _event(change_summary=[]).change_summary == []


def test_change_summary_is_deep_copied_on_construction() -> None:
    summary = {"items": ["a"], "inner": {"v": 1}}
    event = _event(change_summary=summary)
    summary["items"].append("b")
    summary["inner"]["v"] = 99
    summary["extra"] = True
    # 调用方输入的任何后续修改都不影响事件内部值
    assert event.change_summary == {"items": ["a"], "inner": {"v": 1}}
    assert event.to_public()["change_summary"] == {"items": ["a"], "inner": {"v": 1}}


def test_change_summary_read_returns_independent_mutable_copy() -> None:
    """事件属性读取返回独立可变副本；对副本修改（含嵌套）不影响内部值。"""
    event = _event(change_summary={"items": ["a"], "inner": {"v": 1}})
    first = event.change_summary
    first["items"].append("hacked")  # type: ignore[index]
    first["inner"]["v"] = 99  # type: ignore[index]
    first["extra"] = True  # type: ignore[index]
    # 再次读取/公开输出仍是原始内容（读取副本是隔离的）
    assert event.change_summary == {"items": ["a"], "inner": {"v": 1}}
    assert event.to_public()["change_summary"] == {"items": ["a"], "inner": {"v": 1}}


def test_change_summary_copies_do_not_share_nested_mutation() -> None:
    event = _event(change_summary={"nested": {"list": [1, 2]}})
    nested_list = event.change_summary["nested"]["list"]  # type: ignore[index]
    nested_list.append(3)
    assert event.change_summary == {"nested": {"list": [1, 2]}}
    assert event.to_public()["change_summary"] == {"nested": {"list": [1, 2]}}
    assert event == _event(change_summary={"nested": {"list": [1, 2]}})


# ------------------------------------------------------------ 敏感键递归拒绝


@pytest.mark.parametrize(
    "summary",
    [
        {"token": "t"},
        {"access_token": "t"},
        {"ACCESS-TOKEN": "t"},
        {"refreshToken": "t"},
        {"authorization": "Bearer x"},
        {"Authorization": "Bearer x"},
        {"authentication": "x"},
        {"cookie": "x"},
        {"set_cookie": "x"},
        {"Set-Cookie": "x"},
        {"secret": "x"},
        {"client_secret": "x"},
        {"api_key": "x"},
        {"API-KEY": "x"},
        {"password": "x"},
        {"credential": "x"},
        {"nested": {"user": {"password": "p"}}},
        {"items": [{"access-token": "t"}]},
    ],
)
def test_change_summary_rejects_sensitive_keys_at_any_depth(summary: dict[str, object]) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _event(change_summary=summary)
    error = exc_info.value
    assert error.details == {"field": "change_summary", "reason": "sensitive_key"}
    # 错误不得回显被拒的键名或键值
    import json

    blob = f"{error} | {error!r} | {json.dumps(error.to_public())}"
    for token in ("token", "password", "secret", "Bearer", "access"):
        assert token not in blob


def test_change_summary_allows_benign_keys_similar_to_sensitive_ones() -> None:
    summary = {
        "tokens": ["a"],
        "secret_notes": "内部备注",
        "notes": {"key": "v"},
        "credential_ref": "cred-1",
    }
    assert _event(change_summary=summary).change_summary == summary


# ------------------------------------------------------------ repr 安全


def test_repr_is_static_redacted_marker_without_any_dynamic_values() -> None:
    event = _event(
        event_id="evt-0001",
        reason="price correction 42",
        request_id="req-1",
        change_summary={"price": 100, "list": [1, 2]},
    )
    text = repr(event)
    # 只允许类名 + 静态 redacted 标记
    assert text == "AuditEvent(<redacted>)"
    assert "<redacted>" in text  # marker 证明采用了脱敏输出
    # 任何动态调用方值（event_id/actor/object_id/request_id/reason/occurred_at/
    # change_summary 内容与字段名）都不得出现
    for dynamic in (
        "evt-0001",
        "alice",
        "var-0001",
        "req-1",
        "price correction 42",
        "100",
        "product.apply",
        "variant",
        "web",
        "success",
        "2026-01-01",
        "change_summary",
        "event_id",
        "actor",
        "object_id",
        "request_id",
        "reason",
        "occurred_at",
    ):
        assert dynamic not in text


# ------------------------------------------------------------ from_context 门禁


def test_from_context_rejects_non_execution_context() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        AuditEvent.from_context(  # type: ignore[arg-type]
            "alice",
            event_id="evt-1",
            action="product.apply",
            object_type="variant",
            object_id="var-1",
            result=AuditResult.SUCCESS,
        )
    assert exc_info.value.details == {"field": "context", "reason": "invalid_type"}


# ------------------------------------------------------------ to_public


def test_to_public_is_json_safe_and_deterministic() -> None:
    event = _event(change_summary={"b": 1, "a": [2, 1]})
    payload = event.to_public()
    assert payload["event_id"] == "evt-0001"
    assert payload["actor"] == "alice"
    assert payload["source"] == "web"
    assert payload["request_id"] == "req-1"
    assert payload["action"] == "product.apply"
    assert payload["object_type"] == "variant"
    assert payload["object_id"] == "var-0001"
    assert payload["result"] == "success"
    assert payload["reason"] is None
    assert payload["triggered_by"] is None
    assert payload["occurred_at"] == "2026-01-01T00:00:10+00:00"
    assert json.loads(json.dumps(payload)) == payload
    assert event.to_public() == payload


def test_to_public_returns_deep_copy() -> None:
    event = _event(change_summary={"list": [1]})
    payload = event.to_public()
    payload["change_summary"]["list"].append(2)  # type: ignore[index]
    payload["actor"] = "mutated"
    assert event.to_public()["change_summary"] == {"list": [1]}
    assert event.actor == "alice"


# ------------------------------------------------------------ Port


class _FakeAuditEventRepository:
    """仅用于 isinstance 结构性检查的最小桩；不含任何存储语义。"""

    def append(self, event: AuditEvent) -> None: ...
    def get(self, event_id: str) -> AuditEvent | None: ...
    def list(self, *, limit: int) -> list[AuditEvent]:
        return []


def test_audit_repository_protocol_only_exposes_append_get_list() -> None:
    expected = {"append", "get", "list"}
    assert set(AuditEventRepository.__protocol_attrs__) == expected


def test_audit_repository_protocol_is_structural() -> None:
    assert isinstance(_FakeAuditEventRepository(), AuditEventRepository)


def test_audit_repository_protocol_documentation_declares_ordering_and_conflict() -> None:
    doc = AuditEventRepository.__doc__ or ""
    assert "occurred_at" in doc
    assert "ConflictError" in doc
    assert "append" in AuditEventRepository.append.__doc__ or ""
