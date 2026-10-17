"""Channel Application 纯合同测试（S6-01，V2 §12/§13）。

覆盖（代表性正反例，不做 fuzz）：

- 不可变性：frozen DTO / 状态迁移返回新实例 / PriceHistory 与 Attempts 追加式。
- 严格 token/时区/CLP/bool：canonical payload 拒绝 float/datetime/bytes；CLP 正整数
  售价；naive datetime 拒绝；未知 token 拒绝。
- 单 Product 与 member 唯一；units_per_sale/发布数量正整数；payload hash 确定性。
- Submission/Plan/Job 状态迁移、取消、UNKNOWN、非法迁移 fail-closed。
- Observed Snapshot 成功/失败历史语义（stale 不得伪装实时；无历史为 None）。
- 错误分类 scope（局部 vs 全局；无法分类按全局风险）。
- ChannelAdapter / InventoryAvailabilityPort Protocol runtime check。
- 角色能力门禁与敏感字段缺席（Viewer 可 sync 不可 publish；Editor 不可 publish；
  secret 不进 repr/public 输出）。
- 不扩大既有公共导出（application/contracts 与 application 根不被 channel 污染）。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import FrozenInstanceError
from typing import Any

import pytest

import commerce_ops.application as application
import commerce_ops.application.contracts as contracts
import commerce_ops.application.channel as ch
from core.sales_packaging import BundleComponent
from core.sales_packaging import BundleComponent
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source
from commerce_ops.application.contracts.capabilities import capabilities_for_role
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.channel.services import _packaging_selection, _packaging_seller_sku


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def make_account(
    channel: ch.Channel = ch.Channel.MERCADO_LIBRE,
    key: str = "ml-main-01",
    **overrides: object,
) -> ch.ChannelAccount:
    defaults: dict[str, object] = {
        "channel": channel,
        "channel_account_key": key,
        "display_name": "Tienda Principal",
        "credential_ref": "cred-ref-001",
        "status": ch.ChannelAccountStatus.ENABLED,
        "config_profile": {"listing_type_id": "gold_pro"},
        "created_at": t(0),
    }
    defaults.update(overrides)
    return ch.ChannelAccount(**defaults)  # type: ignore[arg-type]


def make_payload(doc: object = None, schema: str = "mercado.publish.v1", sec: int = 1) -> ch.FrozenPayload:
    if doc is None:
        doc = {"title": "Polerón Azul", "price_clp": 10990, "publish": True}
    return ch.freeze_payload(doc, payload_schema_version=schema, frozen_at=t(sec))


def make_content(**overrides: object) -> ch.ListingContent:
    defaults: dict[str, object] = {
        "category_id": "MLU465187",
        "title": "Polerón Niño Azul",
        "description": "Polerón de algodón para niños",
        "attributes": {"color": "azul", "size": "10"},
        "catalog_snapshot_hash": None,
    }
    defaults.update(overrides)
    return ch.ListingContent(**defaults)  # type: ignore[arg-type]


def make_member(sku: str = "sku-1", **overrides: object) -> ch.PlanMember:
    defaults: dict[str, object] = {
        "internal_sku": sku,
        "variant_key": f"var-{sku}",
        "price_clp": 10990,
        "publish_quantity": 5,
        "units_per_sale": 1,
    }
    defaults.update(overrides)
    return ch.PlanMember(**defaults)  # type: ignore[arg-type]


def validated_plan(plan_id: str = "plan-1", **overrides: object) -> ch.ListingPlan:
    kwargs: dict[str, object] = {
        "plan_id": plan_id,
        "channel": ch.Channel.MERCADO_LIBRE,
        "channel_account_key": "ml-main-01",
        "product_key": "prod-1",
        "source_revision_id": "rev-9",
        "listing_mode": ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        "members": (make_member(),),
        "content": make_content(),
        "hero_version_refs": ("hero-v1",),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": "mercado.publish.v1",
        "created_by": "alice",
        "created_at": t(1),
    }
    kwargs.update(overrides)
    plan = ch.ListingPlan(**kwargs)  # type: ignore[arg-type]
    return plan.update_draft(
        validation=ch.PlanValidation()
        .append(ch.PlanCheck(check="category_schema", ok=True, checked_at=t(3)))
        .append(ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(3))),
        at=t(4),
    )


def make_submission(
    submission_id: str = "sub-1",
    listing_key: str = "lis-1",
    operation: ch.SubmissionOperation = ch.SubmissionOperation.PUBLISH,
    payload: ch.FrozenPayload | None = None,
    created_at: dt.datetime | None = None,
    **overrides: object,
) -> ch.Submission:
    defaults: dict[str, object] = {
        "submission_id": submission_id,
        "channel": ch.Channel.MERCADO_LIBRE,
        "channel_account_key": "ml-main-01",
        "operation": operation,
        "listing_key": listing_key,
        "payload": payload or make_payload(sec=1),
        "created_by": "alice",
        "created_at": created_at if created_at is not None else t(1),
    }
    defaults.update(overrides)
    return ch.Submission(**defaults)  # type: ignore[arg-type]


def make_exchange(sec: int = 6) -> ch.SanitizedExchange:
    return ch.SanitizedExchange(
        request_headers={"content-type": "application/json", "x-request-id": "req-1"},
        request_body=b'{"listing": 1}',
        response_headers={"content-type": "application/json", "x-request-id": "resp-1"},
        response_body=b'{"id": "EXT-1"}',
        occurred_at=t(sec),
        request_id="req-1",
    )


def make_attempt(submission: ch.Submission, **overrides: object) -> ch.SubmissionAttempt:
    defaults: dict[str, object] = {
        "attempt_id": f"att-{len(submission.attempts) + 1}",
        "submission_id": submission.submission_id,
        "sequence": len(submission.attempts) + 1,
        "kind": ch.AttemptKind.SEND,
        "outcome": ch.AttemptOutcome.SUCCEEDED,
        "started_at": t(6),
        "finished_at": t(7),
        "exchange": make_exchange(sec=7),
    }
    defaults.update(overrides)
    return ch.SubmissionAttempt(**defaults)  # type: ignore[arg-type]


def ctx_for(role: Role) -> ExecutionContext:
    return ExecutionContext(
        actor="actor-1",
        source=Source.WEB,
        capabilities=capabilities_for_role(role),
    )


def ctx_with_capabilities(*capabilities: Capability) -> ExecutionContext:
    return ExecutionContext(
        actor="actor-1",
        source=Source.WEB,
        capabilities=frozenset(capabilities),
    )


# ---------------------------------------------------------------------------
# 1. Channel Account
# ---------------------------------------------------------------------------


def test_channel_account_fields_and_only_two_channels() -> None:
    assert {c.value for c in ch.Channel} == {"mercado_libre", "paris"}
    for bad in ("walmart", "ripley", "falabella", ""):
        with pytest.raises(InvalidArgumentError):
            make_account(channel=bad)  # type: ignore[arg-type]
    account = make_account(channel=ch.Channel.PARIS, key="par-01")
    assert account.channel is ch.Channel.PARIS
    assert account.channel_account_key == "par-01"
    assert account.display_name == "Tienda Principal"
    assert account.status is ch.ChannelAccountStatus.ENABLED
    assert account.credential_ref == "cred-ref-001"
    assert account.config_profile["listing_type_id"] == "gold_pro"


def test_channel_account_has_no_tenant_concept() -> None:
    # V2 12.1：单一内部经营主体，禁止 tenant_id/tenant/organization。
    assert not hasattr(ch.ChannelAccount, "tenant_id")
    assert not hasattr(ch.ChannelAccount, "tenant")
    public = make_account().to_public()
    assert "tenant_id" not in public and "tenant" not in public
    with pytest.raises(TypeError):
        make_account(tenant_id="t1")  # type: ignore[arg-type]


def test_channel_account_rejects_sensitive_config_keys() -> None:
    # config_profile 是非敏感默认发布配置：敏感命名键结构拒绝（secret 不进合同）。
    for sensitive in ("access_token", "client_secret", "password", "credential_x", "private_key"):
        with pytest.raises(InvalidArgumentError) as exc:
            make_account(config_profile={sensitive: "value"})  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "sensitive_key"
    account = make_account(config_profile={"listing_type_id": "gold_pro"})
    public = account.to_public()
    assert "access_token" not in str(public)
    assert repr(account).find("gold_pro") >= 0  # 非敏感默认配置可见


def test_channel_account_repr_does_not_carry_secrets() -> None:
    # repr 只含安全字段与不透明引用；任意形如凭证的长文本带空白会被结构拒绝。
    account = make_account(credential_ref="cred-ref-001", config_profile={"warranty": "seller"})
    text = repr(account)
    assert "cred-ref-001" in text  # 不透明引用可显示
    assert "Bearer" not in text and "secret" not in text.lower()
    # 带空白/换行的任意长字符串（真凭证形态）无法作为 credential_ref 传入。
    for bad in ("Bearer abc123", "op://vault/one two", "a\tb"):
        with pytest.raises(InvalidArgumentError):
            make_account(credential_ref=bad)  # type: ignore[arg-type]


def test_channel_account_immutable_and_json_safe() -> None:
    import json

    account = make_account()
    with pytest.raises(FrozenInstanceError):
        account.status = ch.ChannelAccountStatus.DISABLED  # type: ignore[misc]
    assert json.loads(json.dumps(account.to_public())) == account.to_public()


# ---------------------------------------------------------------------------
# 2. Channel prices（CLP / 追加式）
# ---------------------------------------------------------------------------


def test_price_record_requires_positive_clp_integer() -> None:
    record = ch.ChannelPriceRecord(
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        internal_sku="sku-1",
        amount=10990,
        set_by="alice",
        occurred_at=t(2),
    )
    assert record.amount == 10990
    assert record.currency is ch.PriceCurrency.CLP
    for bad in (0, -1, 10.5, "10990", True):
        with pytest.raises(InvalidArgumentError):
            ch.ChannelPriceRecord(
                channel=ch.Channel.MERCADO_LIBRE,
                channel_account_key="ml-main-01",
                internal_sku="sku-1",
                amount=bad,  # type: ignore[arg-type]
                set_by="alice",
                occurred_at=t(2),
            )


def test_price_record_rejects_non_clp_currency() -> None:
    for currency in ("USD", "usd", "EUR", "CLF"):
        with pytest.raises(InvalidArgumentError):
            ch.ChannelPriceRecord(
                channel=ch.Channel.MERCADO_LIBRE,
                channel_account_key="ml-main-01",
                internal_sku="sku-1",
                amount=1000,
                currency=currency,  # type: ignore[arg-type]
                set_by="alice",
                occurred_at=t(2),
            )


def test_price_record_public_projection_carries_packaging_scope() -> None:
    record = ch.ChannelPriceRecord(
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        internal_sku="sku-1",
        packaging_id="pack-6",
        amount=65940,
        set_by="alice",
        occurred_at=t(2),
    )
    assert record.to_public()["packaging_id"] == "pack-6"
    single = ch.ChannelPriceRecord(
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        internal_sku="sku-1",
        amount=10990,
        set_by="alice",
        occurred_at=t(2),
    )
    assert single.to_public()["packaging_id"] is None


def test_price_history_rejects_mixed_packaging_scopes() -> None:
    single = ch.ChannelPriceRecord(
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01", internal_sku="sku-1", amount=10990,
        set_by="alice", occurred_at=t(2),
    )
    packaged = ch.ChannelPriceRecord(
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01", internal_sku="sku-1", packaging_id="pack-6",
        amount=65940, set_by="alice", occurred_at=t(3),
    )
    with pytest.raises(InvalidArgumentError) as excinfo:
        ch.append_price_history(ch.PriceHistory((single,)), packaged)
    assert excinfo.value.details == {"field": "packaging_id", "reason": "packaging_mismatch"}


def test_listing_plan_packaging_identity_is_frozen_and_validated() -> None:
    plan = validated_plan(
        members=(make_member("sku-1", units_per_sale=6),),
        packaging_id="pack-6", packaging_version=3,
    )
    public = plan.to_public()
    assert public["packaging_id"] == "pack-6"
    assert public["packaging_version"] == 3
    assert public["units_per_sale"] == 6
    confirmed = plan.confirm(make_payload(sec=4), by="alice", at=t(4))
    clone = confirmed.clone_as_draft(new_plan_id="plan-clone", by="bob", at=t(5))
    assert clone.packaging_id == "pack-6"
    assert clone.packaging_version == 3
    for bad_version in (True, 0, -1, 2**40):
        with pytest.raises(InvalidArgumentError):
            validated_plan(
                members=(make_member("sku-1", units_per_sale=6),),
                packaging_id="pack-6", packaging_version=bad_version,
            )
    with pytest.raises(InvalidArgumentError):
        validated_plan(
            members=(make_member("sku-1", units_per_sale=6), make_member("sku-2", units_per_sale=5)),
            packaging_id="pack-6", packaging_version=3,
        )


def test_packaging_selection_accepts_current_user_confirmation_but_blocks_conflict() -> None:
    class SalesPackaging:
        result: dict[str, object]

        def list(self, product_key: str, context: object) -> object:
            assert product_key == "prod-1"
            return self.result

    source = SalesPackaging()
    package = {
        "packaging_id": "pack-6", "product_key": "prod-1", "units_per_sale": 6,
        "internal_skus": ["sku-1"], "hero_version_id": "hero-v1", "active": True,
        "version": 3, "unit_basis_revision_id": "rev-9",
        "basis_evidence": {
            "basis": "one inventory unit represents one item", "source": "user_confirmation",
            "actor": "alice", "product_revision_id": "rev-9",
            "confirmed_at": "2026-10-10T10:00:00+00:00",
        },
    }
    source.result = {
        "items": [package], "current_product_revision_id": "rev-9",
        "unit_basis_blocked_reason": "unit_basis_unknown",
        "unit_basis_confirmation_required": True,
    }
    selected = _packaging_selection(
        source, product_key="prod-1", source_revision_id="rev-9", context=object(),
        packaging_id="pack-6", packaging_version=3,
        members=(make_member("sku-1", units_per_sale=6),), hero_version_refs=("hero-v1",),
    )
    assert selected["packaging_id"] == "pack-6"
    assert _packaging_seller_sku("sku-1", "pack-6") == _packaging_seller_sku("sku-1", "pack-6")

    source.result["unit_basis_blocked_reason"] = "conflicting_unit_basis"
    with pytest.raises(InvalidStateError):
        _packaging_selection(
            source, product_key="prod-1", source_revision_id="rev-9", context=object(),
            packaging_id="pack-6", packaging_version=3,
            members=(make_member("sku-1", units_per_sale=6),), hero_version_refs=("hero-v1",),
        )
    source.result["unit_basis_blocked_reason"] = "unit_basis_unknown"
    package["basis_evidence"] = {**package["basis_evidence"], "product_revision_id": "rev-8"}
    with pytest.raises(InvalidStateError):
        _packaging_selection(
            source, product_key="prod-1", source_revision_id="rev-9", context=object(),
            packaging_id="pack-6", packaging_version=3,
            members=(make_member("sku-1", units_per_sale=6),), hero_version_refs=("hero-v1",),
        )


def test_price_history_is_append_only() -> None:
    record = ch.ChannelPriceRecord(
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        internal_sku="sku-1",
        amount=10990,
        set_by="alice",
        occurred_at=t(2),
    )
    history = ch.PriceHistory()
    assert history.latest is None  # 无记录用 None，不用 0 表示缺失
    history1 = history.append(record)
    assert history1 is not history and len(history) == 0  # 原容器不变
    later = ch.ChannelPriceRecord(
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        internal_sku="sku-1",
        amount=9990,
        set_by="bob",
        occurred_at=t(3),
    )
    history2 = history1.append(later)
    assert history2.latest is later
    assert len(history2) == 2
    # 没有 update/delete/overwrite 方法面
    assert not hasattr(history2, "update")
    assert not hasattr(history2, "delete")
    assert not hasattr(history2, "overwrite")
    with pytest.raises(FrozenInstanceError):
        history2.records = ()  # type: ignore[misc]


# ---------------------------------------------------------------------------
# 3. payload canonical JSON + SHA-256
# ---------------------------------------------------------------------------


def test_canonical_payload_is_deterministic_and_strict() -> None:
    doc_a = {"price_clp": 10990, "title": "Polerón", "nested": {"z": 1, "a": 2}, "ok": True}
    doc_b = {"ok": True, "nested": {"a": 2, "z": 1}, "title": "Polerón", "price_clp": 10990}
    bytes_a = ch.canonical_json_bytes(doc_a)
    assert bytes_a == ch.canonical_json_bytes(doc_b)  # 与插入顺序无关
    frozen = ch.freeze_payload(doc_a, payload_schema_version="mercado.publish.v1", frozen_at=t(1))
    assert frozen.payload_bytes == bytes_a
    assert len(frozen.payload_sha256) == 64
    again = ch.freeze_payload(doc_b, payload_schema_version="mercado.publish.v1", frozen_at=t(1))
    assert again.payload_sha256 == frozen.payload_sha256


def test_canonical_payload_distinguishes_bool_and_int() -> None:
    assert ch.canonical_json_bytes({"v": True}) != ch.canonical_json_bytes({"v": 1})
    assert ch.canonical_json_bytes({"v": False}) == b'{"v":false}'


def test_canonical_payload_rejects_float_datetime_bytes_and_objects() -> None:
    for bad_doc in ({"p": 10.5}, {"p": float("nan")}, {"p": t(1)}, {"p": b"x"}, {"p": object()}):
        with pytest.raises(InvalidArgumentError):
            ch.canonical_json_bytes(bad_doc)
    with pytest.raises(InvalidArgumentError):
        ch.freeze_payload({"price_clp": 1.0}, payload_schema_version="v1", frozen_at=t(1))


def test_frozen_payload_hash_is_computed_not_accepted() -> None:
    # FrozenPayload 不接受调用方提供哈希：哈希只来自内容。
    with pytest.raises(TypeError):
        ch.FrozenPayload(  # type: ignore[call-arg]
            payload_bytes=b"{}", payload_schema_version="v1", payload_sha256="x" * 64
        )
    with pytest.raises(InvalidArgumentError):
        ch.FrozenPayload(payload_bytes=b'{"a": "non canonical"  }', payload_schema_version="v1", frozen_at=t(1))
    # 非有限常量 / 重复键 / 顶层非 object 的 bytes 一律拒绝（稳定 InvalidArgumentError）
    for bad_bytes in (
        b'{"a": NaN}',
        b'{"a": 1, "a": 2}',
        b'[1, 2]',
    ):
        with pytest.raises(InvalidArgumentError):
            ch.FrozenPayload(payload_bytes=bad_bytes, payload_schema_version="v1", frozen_at=t(1))


def test_frozen_payload_repr_and_public_do_not_expose_content() -> None:
    payload = make_payload({"secret_field": "do-not-leak"})
    assert "do-not-leak" not in repr(payload)
    public = payload.to_public()
    assert public["payload_sha256"] == payload.payload_sha256
    assert "secret_field" not in str(public)
    with pytest.raises(TypeError):
        contracts.as_public(payload)  # bytes 不进公开结构


# ---------------------------------------------------------------------------
# 4. Listing Plan（单 Product / member 唯一 / 冻结 / STALE）
# ---------------------------------------------------------------------------


def test_plan_requires_single_product_and_unique_members() -> None:
    with pytest.raises(InvalidArgumentError):
        ch.ListingPlan(
            plan_id="p",
            channel=ch.Channel.MERCADO_LIBRE,
            channel_account_key="ml-main-01",
            product_key="prod-1",
            source_revision_id="rev-9",
            listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
            members=(),  # 空 members 拒绝
            content=make_content(),
            hero_version_refs=("hero-v1",),
            account_config_snapshot={},
            adapter_version="a",
            rules_version="r",
            schema_version="mercado.publish.v1",
            created_by="alice",
            created_at=t(1),
        )
    with pytest.raises(InvalidArgumentError):
        validated_plan(members=(make_member("sku-1"), make_member("sku-1")))  # 重复 SKU


def test_plan_member_positive_ints_and_units_per_sale() -> None:
    for bad in (0, -2, 2.5, "5", True):
        with pytest.raises(InvalidArgumentError):
            make_member(price_clp=bad)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            make_member(publish_quantity=bad)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            make_member(units_per_sale=bad)  # type: ignore[arg-type]
    member = make_member(publish_quantity=3, units_per_sale=2)
    assert member.required_base_units == 6


def test_fixed_bundle_plan_member_identity_inventory_and_public_round_trip() -> None:
    hero_sha = "a" * 64
    detail_sha = "b" * 64
    member = ch.PlanMember(
        internal_sku=None,
        variant_key=None,
        price_clp=15990,
        publish_quantity=3,
        sale_identity="bundle-red-mixed-3",
        components=(BundleComponent("sku-a", 1), BundleComponent("sku-b", 2)),
        packaging_kind="fixed_bundle",
        packaging_name="Pack rojo surtido",
        hero_sha256=hero_sha,
        detail_sha256s=(detail_sha,),
    )
    assert member.packaging_kind == "fixed_bundle"
    assert member.sale_key == "bundle-red-mixed-3"
    assert member.units_per_sale == 3
    assert member.required_base_units == 9  # 汇总兼容值，不是每 SKU 扣库量
    assert member.required_inventory() == {"sku-a": 3, "sku-b": 6}
    assert ch.PlanMember.from_public(member.to_public()) == member

    plan = validated_plan(
        members=(member,), packaging_id="bundle-config-1", packaging_version=1
    )
    public_member = plan.to_public()["members"][0]
    assert public_member["sale_identity"] == "bundle-red-mixed-3"
    assert public_member["packaging_name"] == "Pack rojo surtido"
    assert public_member["components"] == [
        {"internal_sku": "sku-a", "quantity": 1},
        {"internal_sku": "sku-b", "quantity": 2},
    ]
    assert public_member["hero_sha256"] == hero_sha
    assert public_member["detail_sha256s"] == [detail_sha]


def test_plan_member_reads_legacy_public_document() -> None:
    assert set(make_member().to_public()) == {
        "internal_sku", "variant_key", "price_clp", "publish_quantity",
        "units_per_sale", "seller_sku",
    }
    member = ch.PlanMember.from_public({
        "internal_sku": "sku-a",
        "variant_key": "var-a",
        "price_clp": 15990,
        "publish_quantity": 2,
        "units_per_sale": 1,
        "seller_sku": "sku-a",
    })
    assert member.packaging_kind == "uniform"
    assert member.sale_identity is None
    assert member.components == ()
    assert member.sale_key == "sku-a"
    assert member.required_inventory() == {"sku-a": 2}


def test_fixed_bundle_plan_rejects_invalid_identity_components_and_mixing() -> None:
    components = (BundleComponent("sku-a", 1), BundleComponent("sku-b", 1))
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, components=components, packaging_name="Pack")
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, sale_identity="bundle", packaging_kind="fixed_bundle",
                      packaging_name="Pack")
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, sale_identity=" ", components=components,
                      packaging_name="Pack")
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, sale_identity="bundle", components=components)
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember("sku-a", "var-a", 15990, sale_identity="bundle", components=components,
                      packaging_name="Pack")
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, sale_identity="bundle", components=(
            BundleComponent("sku-a", 1), BundleComponent("sku-a", 1)),
            packaging_name="Pack")
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, sale_identity="bundle",
                      components=({"internal_sku": "sku-a", "quantity": 0},
                                  {"internal_sku": "sku-b", "quantity": 1}),
                      packaging_name="Pack")
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, sale_identity="bundle", components=components,
                      packaging_name="Pack", units_per_sale=4)
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, sale_identity="bundle", components=components,
                      packaging_kind="uniform", packaging_name="Pack")
    bundle = ch.PlanMember(None, None, 15990, sale_identity="bundle", components=components,
                           packaging_kind="fixed_bundle",
                           packaging_name="Pack")
    with pytest.raises(InvalidArgumentError):
        validated_plan(members=(bundle, make_member("sku-c")),
                       packaging_id="bundle-config-1", packaging_version=1)
    with pytest.raises(InvalidArgumentError):
        validated_plan(members=(bundle,))
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember.from_public({**bundle.to_public(), "units_per_sale": 1})
    invalid_kind_doc = bundle.to_public()
    invalid_kind_doc.pop("packaging_kind")
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember.from_public(invalid_kind_doc)
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(
            None, None, 15990, publish_quantity=1_073_741_824,
            sale_identity="bundle-overflow",
            components=(BundleComponent("sku-a", 2),),
            packaging_kind="fixed_bundle", packaging_name="Pack",
        )
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, sale_identity="bundle", components=components,
                      packaging_kind="fixed_bundle", packaging_name="Pack",
                      hero_sha256="not-a-sha")
    with pytest.raises(InvalidArgumentError):
        ch.PlanMember(None, None, 15990, sale_identity="bundle", components=components,
                      packaging_kind="fixed_bundle", packaging_name="Pack",
                      hero_sha256="a" * 64, detail_sha256s=("a" * 64,))


def test_plan_stale_blocks_confirm_and_reasons() -> None:
    plan = validated_plan()
    stale = plan.mark_stale(reason="source_revision_changed", at=t(5))
    assert stale.stale and stale.stale_reasons == ("source_revision_changed",)
    assert stale.status is ch.ListingPlanStatus.DRAFT
    with pytest.raises(InvalidStateError):
        stale.confirm(make_payload(sec=6), by="bob", at=t(6))
    # 重新校验后清除 stale 才可确认
    refreshed = stale.clear_stale(at=t(6))
    confirmed = refreshed.confirm(make_payload(sec=7), by="bob", at=t(7))
    assert confirmed.status is ch.ListingPlanStatus.CONFIRMED
    # 非 draft（confirmed）不允许标 stale
    with pytest.raises(InvalidStateError):
        confirmed.mark_stale(reason="x", at=t(8))


def test_plan_confirm_freezes_payload_immutably() -> None:
    plan = validated_plan()
    payload = make_payload(sec=6)
    confirmed = plan.confirm(payload, by="publisher", at=t(6))
    assert confirmed.frozen_payload is payload
    assert confirmed.confirmed_by == "publisher"
    # 确认后 payload/内容不可再改（update_draft 只允许 draft）
    with pytest.raises(InvalidStateError):
        confirmed.update_draft(content=make_content(title="changed"), at=t(7))
    # schema 版本必须一致
    with pytest.raises(InvalidArgumentError):
        validated_plan().confirm(
            ch.freeze_payload({"a": 1}, payload_schema_version="other.v1", frozen_at=t(6)),
            by="bob",
            at=t(6),
        )


def test_plan_confirm_requires_hero_and_passing_validation() -> None:
    plan = validated_plan(hero_version_refs=())
    with pytest.raises(InvalidArgumentError):
        plan.confirm(make_payload(sec=6), by="bob", at=t(6))
    failed = validated_plan().update_draft(
        validation=ch.PlanValidation().append(
            ch.PlanCheck(check="final_preflight", ok=False, checked_at=t(3))
        ),
        at=t(4),
    )
    with pytest.raises(InvalidStateError):
        failed.confirm(make_payload(sec=6), by="bob", at=t(6))


def test_plan_blocked_price_changed_and_clone() -> None:
    confirmed = validated_plan().confirm(make_payload(sec=6), by="bob", at=t(6))
    blocked = confirmed.mark_blocked_price_changed(at=t(8))
    assert blocked.status is ch.ListingPlanStatus.BLOCKED_PRICE_CHANGED
    assert blocked.frozen_payload is confirmed.frozen_payload  # 原 payload 保留
    clone = blocked.clone_as_draft(new_plan_id="plan-2", by="alice", at=t(9))
    assert clone.status is ch.ListingPlanStatus.DRAFT
    assert clone.frozen_payload is None
    assert clone.plan_id == "plan-2"
    with pytest.raises(InvalidArgumentError):
        blocked.clone_as_draft(new_plan_id="plan-1", by="alice", at=t(9))


def test_plan_cancel_and_partial_cancel() -> None:
    confirmed = validated_plan().confirm(make_payload(sec=6), by="bob", at=t(6))
    canceled = confirmed.cancel(reason="changed strategy", by="carol", at=t(7))
    assert canceled.status is ch.ListingPlanStatus.CANCELED
    assert canceled.is_terminal
    with pytest.raises(InvalidStateError):
        canceled.mark_blocked_price_changed(at=t(8))  # 终止后不可迁移
    partial = confirmed.cancel(reason="stop one listing", by="carol", at=t(7), partial=True)
    assert partial.status is ch.ListingPlanStatus.PARTIALLY_CANCELED


# ---------------------------------------------------------------------------
# 5. ListingContent variation_attributes 冻结（S7-01t）
# ---------------------------------------------------------------------------


def variation_content(
    mapping: object = None,
    skus: tuple[str, ...] = ("sku-1", "sku-2"),
    **overrides: object,
) -> ch.ListingContent:
    """带西语变体属性组合的 ListingContent（值含空格/重音，模拟官方值名）。"""
    if mapping is None:
        mapping = {
            "sku-1": {"COLOR": "Azul Marino", "SIZE": "Talle 10"},
            "sku-2": {"COLOR": "Negro", "SIZE": "Talle 12"},
        }
    return ch.ListingContent(
        **{
            "category_id": "MLU465187",
            "title": "Polerón Niño Azul",
            "description": "Polerón de algodón",
            "attributes": {"color": "azul"},
            "catalog_snapshot_hash": None,
            "variation_attributes": mapping,
            **overrides,
        }
    )


def test_content_variation_attributes_default_empty_and_backward_compatible() -> None:
    # 未传 / None / 显式空：全部归一为空规范映射（既有构造完全向后兼容）。
    assert make_content().variation_attributes == {}
    assert ch.ListingContent(
        category_id="MLU465187", title="T", description="",
        variation_attributes=None,
    ).variation_attributes == {}
    assert ch.ListingContent(
        category_id="MLU465187", title="T", description="",
        variation_attributes={},
    ).variation_attributes == {}


def test_content_variation_attributes_normalizes_immutable_canonical_mapping() -> None:
    from collections.abc import Mapping as _Mapping

    ordered_a = variation_content(
        {"sku-1": {"SIZE": "Talle 10", "COLOR": "Azul Marino"}, "sku-2": {}},
        skus=("sku-1", "sku-2"),
    )
    ordered_b = variation_content(
        {"sku-2": {}, "sku-1": {"COLOR": "Azul Marino", "SIZE": "Talle 10"}},
        skus=("sku-1", "sku-2"),
    )
    assert ordered_a == ordered_b  # 任意输入顺序 → 同一内容
    assert isinstance(ordered_a.variation_attributes, _Mapping)
    # 规范顺序：外层按 internal_sku 升序、内层按 attribute_id 升序。
    assert list(ordered_a.variation_attributes) == ["sku-1", "sku-2"]
    assert list(ordered_a.variation_attributes["sku-1"]) == ["COLOR", "SIZE"]
    # 值保留西语空格/重音；值清洗后仍相等。
    assert ordered_a.variation_attributes["sku-1"]["SIZE"] == "Talle 10"
    assert ordered_a.variation_attributes["sku-1"]["COLOR"] == "Azul Marino"
    # 不可变：内容 dataclass 冻结；映射本身只读。
    with pytest.raises(Exception):
        ordered_a.variation_attributes["sku-1"]["COLOR"] = "Rojo"  # type: ignore[index]
    with pytest.raises(Exception):
        ordered_a.variation_attributes["sku-3"] = {"COLOR": "Azul"}  # type: ignore[index]
    with pytest.raises(Exception):
        ordered_a.attributes = {"color": "rojo"}  # type: ignore[misc]


def test_content_variation_attributes_public_is_plain_json_object() -> None:
    import json

    content = variation_content(skus=("sku-1", "sku-2"))
    public = content.to_public()["variation_attributes"]
    assert public == {
        "sku-1": {"COLOR": "Azul Marino", "SIZE": "Talle 10"},
        "sku-2": {"COLOR": "Negro", "SIZE": "Talle 12"},
    }
    # 普通 dict（dict of dict of str）：JSON 往返一致，无 MappingProxy/枚举残留。
    assert json.loads(json.dumps(content.to_public())) == content.to_public()
    assert isinstance(public, dict) and all(isinstance(v, dict) for v in public.values())
    # Web 恢复草稿的 PATCH 内容模型尚未接受第六键：ListingPlan.to_public 的 content
    # 继续内联既有五键公开形状（不破坏 GET→PATCH 往返）；六键完整投影走
    # ListingContent.to_public（内容模型同步后由 Web 任务切换）。
    plan = validated_plan(members=(make_member("sku-1"), make_member("sku-2")),
                          content=content)
    assert set(plan.to_public()["content"]) == {
        "category_id", "title", "description", "attributes", "catalog_snapshot_hash"
    }
    assert json.loads(json.dumps(plan.to_public()))["content"] == {
        "category_id": "MLU465187",
        "title": "Polerón Niño Azul",
        "description": "Polerón de algodón",
        "attributes": {"color": "azul"},
        "catalog_snapshot_hash": None,
    }


def test_content_variation_attributes_rejects_non_mapping_and_bad_tokens() -> None:
    for bad in ("sku-1", ["sku-1"], 5, True):
        with pytest.raises(InvalidArgumentError):
            variation_content(bad)
    # 坏 SKU token（内部空白/非空白控制字符/空）与坏内层形状。
    for bad_mapping in (
        {"sku 1": {"COLOR": "Azul"}},
        {"sku\x00-1": {"COLOR": "Azul"}},
        {"": {"COLOR": "Azul"}},
        {"sku-1": "azul"},
        {"sku-1": ["azul"]},
        {"sku-1": 5},
    ):
        with pytest.raises(InvalidArgumentError):
            variation_content(bad_mapping)
    # 首尾空白按身份 token 既有语义归一（同 clean_identity_token），不单独拒绝。
    normalized = variation_content({"sku-1 \n": {"COLOR": "Azul"}})
    assert list(normalized.variation_attributes) == ["sku-1"]
    # 坏 attribute id token。
    for bad_mapping in (
        {"sku-1": {"COLOR 1": "Azul"}},
        {"sku-1": {"COLOR\x00": "Azul"}},
        {"sku-1": {"": "Azul"}},
        {"sku-1": {1: "Azul"}},
    ):
        with pytest.raises(InvalidArgumentError):
            variation_content(bad_mapping)


def test_content_variation_attributes_rejects_non_string_empty_control_values() -> None:
    for bad in (5, 5.5, True, None, ["Azul"], {"x": "y"}):
        with pytest.raises(InvalidArgumentError):
            variation_content({"sku-1": {"COLOR": bad}})
    for bad in ("", "   ", "\t", "\n"):
        with pytest.raises(InvalidArgumentError):
            variation_content({"sku-1": {"COLOR": bad}})
    # 控制字符值（自由文本允许的换行/制表在变体属性值里一律拒绝）。
    for bad in ("Azul\nMarino", "Azul\r", "Azul\t", "Azul\x00", "Azul\x7f"):
        with pytest.raises(InvalidArgumentError):
            variation_content({"sku-1": {"COLOR": bad}})


def test_content_variation_attributes_rejects_duplicate_normalized_identities() -> None:
    # 归一同构（首尾空白折叠）导致的内层/外层重复身份 → fail-closed，不静默覆盖。
    with pytest.raises(InvalidArgumentError) as exc:
        variation_content({"sku-1": {"COLOR": "Azul", " COLOR": "Negro"}})
    assert exc.value.details == {"field": "variation_attributes", "reason": "duplicate_attribute"}
    with pytest.raises(InvalidArgumentError) as exc:
        variation_content({"sku-1": {"COLOR": "Azul", "COLOR ": "Negro"}})
    assert exc.value.details["reason"] == "duplicate_attribute"
    with pytest.raises(InvalidArgumentError) as exc:
        variation_content({"sku-1": {"COLOR": "Azul"}, " sku-1": {"COLOR": "Negro"}})
    assert exc.value.details == {"field": "variation_attributes", "reason": "duplicate_sku"}


def test_content_variation_attributes_multi_sku_values_stay_isolated() -> None:
    content = variation_content(skus=("sku-1", "sku-2"))
    assert content.variation_attributes["sku-1"] != content.variation_attributes["sku-2"]
    # 同一 attribute id 在不同 SKU 可有不同值；替换一个 SKU 不动另一个。
    changed = variation_content(
        {"sku-1": {"COLOR": "Verde"}, "sku-2": {"COLOR": "Negro", "SIZE": "Talle 12"}},
        skus=("sku-1", "sku-2"),
    )
    assert changed.variation_attributes["sku-1"] == {"COLOR": "Verde"}
    assert changed.variation_attributes["sku-2"] == content.variation_attributes["sku-2"]


def test_plan_requires_variation_attributes_reference_own_members() -> None:
    # 引用非 member SKU → 构造即拒绝（未知 SKU/非法引用）。
    with pytest.raises(InvalidArgumentError) as exc:
        validated_plan(
            members=(make_member("sku-1"),),
            content=variation_content({"sku-1": {"COLOR": "Azul"}, "sku-9": {"SIZE": "M"}},
                                      skus=("sku-1",)),
        )
    assert exc.value.details == {
        "field": "variation_attributes", "reason": "unknown_internal_sku"
    }
    # 只引用自身 member → 通过；未选择变体属性（空）任意 members 均通过。
    plan = validated_plan(
        members=(make_member("sku-1"), make_member("sku-2")),
        content=variation_content(skus=("sku-1", "sku-2")),
    )
    assert plan.content.variation_attributes["sku-2"]["COLOR"] == "Negro"
    # 不强行要求每个渠道/模式都非空：空组合 + 单 SKU 也合法（完整性由渠道判断）。
    assert validated_plan().content.variation_attributes == {}
    with pytest.raises(InvalidArgumentError) as exc:
        validated_plan(members=(make_member("sku-1"), make_member("sku-1")))
    assert exc.value.details["reason"] == "duplicate_sku"


def test_fixed_bundle_variation_attributes_bind_to_sale_identity() -> None:
    bundle = ch.PlanMember(
        None, None, 15990, sale_identity="bundle-sale", components=(
            BundleComponent("sku-a", 1), BundleComponent("sku-b", 1),
        ), packaging_kind="fixed_bundle", packaging_name="Pack",
    )
    plan = validated_plan(
        members=(bundle,), packaging_id="bundle-config", packaging_version=1,
        content=variation_content({"bundle-sale": {"COLOR": "Rojo"}}, skus=("bundle-sale",)),
    )
    assert plan.content.variation_attributes["bundle-sale"]["COLOR"] == "Rojo"
    with pytest.raises(InvalidArgumentError) as exc:
        validated_plan(
            members=(bundle,), packaging_id="bundle-config", packaging_version=1,
            content=variation_content({"sku-a": {"COLOR": "Rojo"}}, skus=("sku-a",)),
        )
    assert exc.value.details == {
        "field": "variation_attributes", "reason": "unknown_sale_identity"
    }


def test_plan_variation_attributes_preserved_across_edits_clone_and_freeze() -> None:
    content = variation_content(skus=("sku-1", "sku-2"))
    plan = validated_plan(
        members=(make_member("sku-1"), make_member("sku-2")), content=content
    )
    # 草稿编辑：只换标题 → 变体组合原样保留。
    edited = plan.update_draft(content=make_content(title="Otro Título"), at=t(5))
    assert edited.content.variation_attributes == {}
    edited_va = plan.update_draft(
        content=variation_content(
            {"sku-1": {"COLOR": "Verde"}, "sku-2": {"COLOR": "Negro"}},
            skus=("sku-1", "sku-2"),
        ),
        at=t(5),
    )
    assert edited_va.content.variation_attributes == {
        "sku-1": {"COLOR": "Verde"}, "sku-2": {"COLOR": "Negro"}
    }
    # 确认即冻结：内容（含变体组合）不再可改。
    validated = plan.update_draft(validation=None, at=t(2))
    confirmed = validated.confirm(make_payload(sec=6), by="bob", at=t(6))
    assert confirmed.content.variation_attributes == content.variation_attributes
    with pytest.raises(InvalidStateError):
        confirmed.update_draft(
            content=variation_content({"sku-1": {"COLOR": "Rojo"}, "sku-2": {}},
                                      skus=("sku-1", "sku-2")),
            at=t(7),
        )
    # 克隆保留组合（新草稿内容一致）；blocked/cancel 原样保留。
    blocked = confirmed.mark_blocked_price_changed(at=t(8))
    clone = blocked.clone_as_draft(new_plan_id="plan-clone", by="alice", at=t(9))
    assert clone.content.variation_attributes == content.variation_attributes
    assert clone.status is ch.ListingPlanStatus.DRAFT
    canceled = confirmed.cancel(reason="cambio de estrategia", by="carol", at=t(9))
    assert canceled.content.variation_attributes == content.variation_attributes


# ---------------------------------------------------------------------------
# 6. Channel Listing / Member / supersede
# ---------------------------------------------------------------------------


def listing_member(member_key: str = "m1", sku: str = "sku-1") -> ch.ListingMember:
    return ch.ListingMember(
        member_key=member_key,
        product_key="prod-1",
        variant_key=f"var-{sku}",
        internal_sku=sku,
    )


def make_listing(
    listing_key: str = "lis-A",
    members: tuple[ch.ListingMember, ...] | None = None,
    listing_mode: str = "one_listing_per_sku",
) -> ch.ChannelListing:
    return ch.ChannelListing(
        listing_key=listing_key,
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        listing_mode=listing_mode,
        members=members or (listing_member(),),
        product_key="prod-1",
        source_revision_id="rev-9",
        created_from_plan_id="plan-1",
        created_by="bob",
        created_at=t(5),
    )


def test_listing_requires_unique_members_single_product() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        make_listing(members=(listing_member("m1"), listing_member("m2", sku="sku-1")))
    assert exc.value.details["reason"] == "duplicate_sku"
    other_product = ch.ListingMember(
        member_key="m3", product_key="prod-2", variant_key="v3", internal_sku="sku-3"
    )
    with pytest.raises(InvalidArgumentError):
        make_listing(members=(listing_member(), other_product))


def test_fixed_bundle_listing_member_public_round_trip_and_member_uniqueness() -> None:
    assert set(listing_member().to_public()) == {
        "member_key", "product_key", "variant_key", "internal_sku",
        "seller_sku", "external_variant_id",
    }
    bundle = ch.ListingMember(
        member_key="bundle-member",
        product_key="prod-1",
        variant_key=None,
        internal_sku=None,
        sale_identity="bundle-red-mixed-3",
        components=(BundleComponent("sku-a", 1), BundleComponent("sku-b", 2)),
        packaging_kind="fixed_bundle",
        packaging_name="Pack rojo surtido",
    )
    assert bundle.sale_key == "bundle-red-mixed-3"
    assert bundle.effective_seller_sku == "bundle-red-mixed-3"
    assert bundle.required_inventory(2) == {"sku-a": 2, "sku-b": 4}
    assert bundle.required_inventory(0) == {"sku-a": 0, "sku-b": 0}
    assert listing_member().required_inventory(0) == {"sku-1": 0}
    assert ch.ListingMember.from_public(bundle.to_public()) == bundle

    listing = make_listing(members=(bundle,))
    assert listing.member_skus == ("sku-a", "sku-b")
    assert listing.sale_keys == ("bundle-red-mixed-3",)
    assert listing.to_public()["members"][0]["components"] == [
        {"internal_sku": "sku-a", "quantity": 1},
        {"internal_sku": "sku-b", "quantity": 2},
    ]
    with pytest.raises(InvalidArgumentError):
        make_listing(members=(bundle, listing_member("regular", "sku-c")))
    legacy_member = ch.ListingMember.from_public({
        "member_key": "legacy",
        "product_key": "prod-1",
        "variant_key": "var-a",
        "internal_sku": "sku-a",
        "seller_sku": "sku-a",
    })
    assert legacy_member.packaging_kind == "uniform"
    assert legacy_member.components == ()
    assert legacy_member.sale_key == "sku-a"
    with pytest.raises(InvalidArgumentError):
        ch.ListingMember.from_public({
            **bundle.to_public(), "packaging_kind": "uniform"
        })


def test_external_ids_recorded_once_and_never_overwritten() -> None:
    listing = make_listing()
    recorded = listing.record_external_ids(
        external_listing_id="EXT-A", external_variant_ids={"m1": "VAR-A"}, recorded_at=t(7)
    )
    assert recorded.external_listing_id == "EXT-A"
    assert recorded.members[0].external_variant_id == "VAR-A"
    assert listing.external_listing_id is None  # 原对象不变
    with pytest.raises(InvalidArgumentError):
        recorded.record_external_ids(
            external_listing_id="EXT-B", external_variant_ids={"m1": "VAR-B"}, recorded_at=t(8)
        )
    with pytest.raises(InvalidArgumentError):
        listing.record_external_ids(
            external_listing_id="EXT-C", external_variant_ids={"unknown": "x"}, recorded_at=t(8)
        )


def test_supersede_creates_new_listing_key_keeping_old_identity() -> None:
    recorded = make_listing("lis-A").record_external_ids(
        external_listing_id="EXT-A", external_variant_ids={"m1": "VAR-A"}, recorded_at=t(7)
    )
    successor = recorded.supersede(new_listing_key="lis-B", by="bob", at=t(8))
    assert successor.listing_key == "lis-B"
    assert successor.supersedes_listing_key == "lis-A"
    assert successor.external_listing_id is None  # 新外部 ID 尚未回填
    assert recorded.external_listing_id == "EXT-A"  # 旧记录身份不覆盖
    assert successor is not recorded
    with pytest.raises(InvalidArgumentError):
        recorded.supersede(new_listing_key="lis-A", by="bob", at=t(9))  # 不能自我替代


# ---------------------------------------------------------------------------
# 7. Submission 状态机
# ---------------------------------------------------------------------------


def test_submission_status_set_frozen() -> None:
    assert {s.value for s in ch.SubmissionStatus} == {
        "draft",
        "confirmed",
        "queued",
        "blocked",
        "sending",
        "succeeded",
        "failed",
        "unknown",
        "reconciling",
        "needs_review",
        "canceled",
    }
    with pytest.raises(InvalidArgumentError):
        ch.parse_submission_status("pending")


def test_submission_happy_path_returns_new_dtos() -> None:
    submission = make_submission()
    queued = submission.queue(at=t(5))
    assert queued.status is ch.SubmissionStatus.QUEUED
    assert submission.status is ch.SubmissionStatus.DRAFT  # 原对象不变
    sending = queued.send_started(at=t(6))
    attempt = make_attempt(sending, outcome=ch.AttemptOutcome.SUCCEEDED)
    succeeded = sending.succeed(attempt)
    assert succeeded.status is ch.SubmissionStatus.SUCCEEDED
    assert succeeded.is_terminal
    assert len(succeeded.attempts) == 1
    assert succeeded.attempts[0] is attempt
    with pytest.raises(InvalidStateError):
        succeeded.cancel(reason="late", by="carol", at=t(8))  # succeeded 不可取消


def test_submission_unknown_requires_uncertain_reason_and_reconciles() -> None:
    submission = make_submission().queue(at=t(5)).send_started(at=t(6))
    unknown = submission.mark_unknown(
        make_attempt(
            submission,
            outcome=ch.AttemptOutcome.UNKNOWN,
            uncertain_reason=ch.UncertainReason.TIMEOUT,
        )
    )
    assert unknown.status is ch.SubmissionStatus.UNKNOWN
    assert not unknown.is_terminal
    # UNKNOWN 不可取消（须先对账）
    with pytest.raises(InvalidStateError):
        unknown.cancel(reason="cancel", by="carol", at=t(8))
    reconciling = unknown.reconcile_start(at=t(9))
    assert reconciling.status is ch.SubmissionStatus.RECONCILING
    # 对账仍无法确认 → NEEDS_REVIEW
    reviewed = reconciling.needs_review(
        reason="platform cannot confirm target state",
        at=t(10),
        attempt=ch.SubmissionAttempt(
            attempt_id="att-2",
            submission_id="sub-1",
            sequence=2,
            kind=ch.AttemptKind.RECONCILE,
            outcome=ch.AttemptOutcome.UNKNOWN,
            uncertain_reason=ch.UncertainReason.RECONCILE_UNRESOLVED,
            started_at=t(9),
            finished_at=t(10),
            exchange=make_exchange(sec=10),
        ),
    )
    assert reviewed.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert reviewed.needs_review_reason is not None
    assert len(reviewed.attempts) == 2  # 追加式
    with pytest.raises(InvalidStateError):
        reviewed.queue(at=t(11))  # NEEDS_REVIEW 吸收


def test_submission_failed_is_explicit_only_and_cancellable_states() -> None:
    submission = make_submission().queue(at=t(5))
    # failed 需要已分类错误
    with pytest.raises(InvalidArgumentError):
        submission.send_started(at=t(6)).fail(
            make_attempt(submission, outcome=ch.AttemptOutcome.FAILED)
        )  # outcome FAILED 但无 error → 构造即失败
    error = ch.ChannelError(kind=ch.ChannelFailureKind.LISTING, message="category rejected", occurred_at=t(7))
    failed = (
        submission.send_started(at=t(6)).fail(
            make_attempt(
                submission,
                outcome=ch.AttemptOutcome.FAILED,
                error=error,
            )
        )
    )
    assert failed.status is ch.SubmissionStatus.FAILED
    assert failed.attempts[0].error is error
    # 明确失败不自动重试：没有 SENDING→SENDING / FAILED→QUEUED 边
    assert not ch.can_transition(ch.SubmissionStatus.FAILED, ch.SubmissionStatus.QUEUED)
    public = failed.to_public()
    assert public["latest_attempt"] == {
        "sequence": 1,
        "kind": "send",
        "outcome": "failed",
        "started_at": t(6).isoformat(),
        "finished_at": t(7).isoformat(),
        "no_remote_side_effect": False,
        "error_code": None,
        "cause_codes": [],
    }
    assert "exchange" not in public["latest_attempt"]
    with pytest.raises(InvalidStateError):
        failed.queue(at=t(9))


def test_submission_public_latest_attempt_contains_only_safe_cause_summary() -> None:
    submission = make_submission().queue(at=t(5)).send_started(at=t(6))
    error = ch.ChannelError(
        kind=ch.ChannelFailureKind.LISTING,
        message="safe fixed message",
        code="validation_error",
        details={
            "cause_codes": ["invalid_title", "raw response text", "<script>", "X" * 161],
            "http_status": 422,
            "raw_response": "private response body",
        },
        no_remote_side_effect=True,
    )
    failed = submission.fail(make_attempt(submission, outcome=ch.AttemptOutcome.FAILED, error=error))
    latest = failed.to_public()["latest_attempt"]
    assert latest == {
        "sequence": 1,
        "kind": "send",
        "outcome": "failed",
        "started_at": t(6).isoformat(),
        "finished_at": t(7).isoformat(),
        "no_remote_side_effect": True,
        "error_code": "validation_error",
        "http_status": 422,
        "cause_codes": ["invalid_title"],
    }
    assert "exchange" not in latest and "payload" not in latest
    assert "raw_response" not in latest and "private response body" not in repr(latest)


def test_submission_public_projects_sanitized_validation_diagnostics() -> None:
    submission = make_submission().queue(at=t(5)).send_started(at=t(6))
    error = ch.ChannelError(
        kind=ch.ChannelFailureKind.SKU,
        message="safe fixed message",
        code="http_400",
        details={
            "http_status": 400,
            "validation_message": 'Fallo; "api_key":"short-secret"',
            "validation_fields": ["sellerSku", "invalid field", "attributes"],
            "validation_errors": [
                {"sku_seller": "SKU-1", "type": "ValidationError",
                 "message": 'Campo no válido; "password":"hidden"'},
                {"sku_seller": "bad sku", "type": "bad/type", "message": "omit"},
            ],
            "raw_response": "must not leak",
        },
    )
    failed = submission.fail(make_attempt(submission, outcome=ch.AttemptOutcome.FAILED, error=error))
    latest = failed.to_public()["latest_attempt"]
    assert latest["validation_message"] == 'Fallo; "api_key":"[redacted]"'
    assert latest["validation_fields"] == ["sellerSku", "attributes"]
    assert latest["validation_errors"] == [{
        "sku_seller": "SKU-1", "type": "ValidationError",
        "message": 'Campo no válido; "password":"[redacted]"',
    }]
    assert "short-secret" not in repr(latest) and "hidden" not in repr(latest)
    assert "must not leak" not in repr(latest)


@pytest.mark.parametrize("http_status", [True, False, 99, 600, 422.0, "422", None])
def test_submission_public_latest_attempt_omits_invalid_http_status(http_status: object) -> None:
    submission = make_submission().queue(at=t(5)).send_started(at=t(6))
    error = ch.ChannelError(
        kind=ch.ChannelFailureKind.LISTING,
        message="safe fixed message",
        details={"http_status": http_status},
    )
    failed = submission.fail(make_attempt(submission, outcome=ch.AttemptOutcome.FAILED, error=error))

    assert "http_status" not in failed.to_public()["latest_attempt"]


def test_submission_public_latest_attempt_exposes_uncertain_reason_only() -> None:
    submission = make_submission().queue(at=t(5)).send_started(at=t(6))
    unknown = submission.mark_unknown(
        make_attempt(
            submission,
            outcome=ch.AttemptOutcome.UNKNOWN,
            uncertain_reason=ch.UncertainReason.TIMEOUT,
        )
    )
    assert unknown.to_public()["latest_attempt"] == {
        "sequence": 1,
        "kind": "send",
        "outcome": "unknown",
        "started_at": t(6).isoformat(),
        "finished_at": t(7).isoformat(),
        "no_remote_side_effect": False,
        "uncertain_reason": "timeout",
    }


def test_submission_public_recovery_projection_matches_local_safety_gates() -> None:
    base = make_submission().queue(at=t(5)).send_started(at=t(6))

    ambiguous = base.fail(make_attempt(
        base,
        outcome=ch.AttemptOutcome.FAILED,
        error=ch.ChannelError(
            kind=ch.ChannelFailureKind.LISTING,
            message="request outcome is not confirmed",
            code="internal_error",
            details={"raw_response": "private platform body"},
            no_remote_side_effect=False,
        ),
    ))
    ambiguous_public = ambiguous.to_public()
    assert ambiguous_public["recovery"] == {"can_reconcile": True, "can_resubmit": False}
    # 对账失败（包括远端查询返回未找到）不会擦除原 SEND 的不确定证据。
    reconciling = ambiguous.reconcile_start(at=t(8))
    after_reconcile = reconciling.reconcile_failed(make_attempt(
        reconciling,
        kind=ch.AttemptKind.RECONCILE,
        outcome=ch.AttemptOutcome.FAILED,
        error=ch.ChannelError(
            kind=ch.ChannelFailureKind.LISTING,
            message="reconcile completed without a match",
            code="not_found",
        ),
    ))
    reconciled_public = after_reconcile.to_public()
    assert reconciled_public["recovery"]["can_resubmit"] is False
    assert reconciled_public["latest_send_attempt"] == ambiguous_public["latest_attempt"]
    assert "private platform body" not in repr(reconciled_public["latest_send_attempt"])
    assert "raw_response" not in reconciled_public["latest_send_attempt"]

    proven_no_side_effect = base.fail(make_attempt(
        base,
        outcome=ch.AttemptOutcome.FAILED,
        error=ch.ChannelError(
            kind=ch.ChannelFailureKind.LISTING,
            message="request rejected before execution",
            code="validation_error",
            no_remote_side_effect=True,
        ),
    ))
    assert proven_no_side_effect.to_public()["recovery"] == {
        "can_reconcile": False,
        "can_resubmit": True,
    }

    unknown = base.mark_unknown(make_attempt(
        base,
        outcome=ch.AttemptOutcome.UNKNOWN,
        uncertain_reason=ch.UncertainReason.TIMEOUT,
    ))
    unknown_public = unknown.to_public()
    assert unknown_public["recovery"] == {"can_reconcile": True, "can_resubmit": False}
    assert unknown_public["latest_send_attempt"] == unknown_public["latest_attempt"]


@pytest.mark.parametrize(
    "schema",
    ["mercado.forbidden-delete.v1", "paris.review_resubmit.v1"],
)
def test_submission_public_recovery_excludes_special_resubmit_payloads(schema: str) -> None:
    base = make_submission(payload=make_payload(schema=schema)).queue(at=t(5)).send_started(at=t(6))
    failed = base.fail(make_attempt(
        base,
        outcome=ch.AttemptOutcome.FAILED,
        error=ch.ChannelError(
            kind=ch.ChannelFailureKind.LISTING,
            message="request rejected before execution",
            code="validation_error",
            no_remote_side_effect=True,
        ),
    ))

    assert failed.to_public()["recovery"]["can_resubmit"] is False


def test_submission_cancel_rules() -> None:
    for state in (ch.SubmissionStatus.QUEUED, ch.SubmissionStatus.BLOCKED):
        submission = make_submission()
        if state is ch.SubmissionStatus.QUEUED:
            target = submission.queue(at=t(5))
        else:
            target = submission.queue(at=t(5)).block(reason="insufficient inventory", at=t(6))
        assert target.can_cancel
        canceled = target.cancel(reason="user decision", by="carol", at=t(7))
        assert canceled.status is ch.SubmissionStatus.CANCELED
        assert canceled.canceled_by == "carol"
    # DRAFT 不可取消（只可删）；SENDING/UNKNOWN 不可取消
    assert not make_submission().can_cancel
    with pytest.raises(InvalidStateError):
        make_submission().cancel(reason="x", by="carol", at=t(5))
    sending = make_submission().queue(at=t(5)).send_started(at=t(6))
    with pytest.raises(InvalidStateError):
        sending.cancel(reason="x", by="carol", at=t(7))
    # 取消必须填原因
    with pytest.raises(InvalidArgumentError):
        make_submission().queue(at=t(5)).cancel(reason="  ", by="carol", at=t(6))


def test_record_external_ids_preserves_fixed_bundle_member_identity() -> None:
    listing = ch.ChannelListing(
        listing_key="bundle-listing", channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(ch.ListingMember(
            member_key="bundle-member", product_key="product-a", variant_key=None,
            internal_sku=None, sale_identity="sale-pack", components=(
                BundleComponent("SKU-A", 2), BundleComponent("SKU-B", 1),
            ), packaging_kind="fixed_bundle", packaging_name="Pack",
        ),),
        product_key="product-a", source_revision_id="revision-a",
        created_from_plan_id="plan-a", created_by="alice", created_at=t(1),
    )

    recorded = listing.record_external_ids(
        external_listing_id="remote-bundle", external_variant_ids={}, recorded_at=t(2)
    )

    assert recorded.external_listing_id == "remote-bundle"
    assert recorded.members == listing.members
    assert listing.external_listing_id is None


def test_submission_blocked_and_requeue() -> None:
    blocked = make_submission().queue(at=t(5)).block(reason="inventory shortfall", at=t(6))
    assert blocked.status is ch.SubmissionStatus.BLOCKED
    requeued = blocked.requeue(at=t(7))
    assert requeued.status is ch.SubmissionStatus.QUEUED


def test_needs_review_only_from_reconciling_and_unresolved_attempt() -> None:
    # 只有 UNKNOWN → RECONCILING 后可进入 NEEDS_REVIEW
    with pytest.raises(InvalidStateError):
        make_submission().needs_review(reason="why", at=t(5))
    base = make_submission().queue(at=t(5)).send_started(at=t(6))
    unknown = base.mark_unknown(
        make_attempt(
            base,
            outcome=ch.AttemptOutcome.UNKNOWN,
            uncertain_reason=ch.UncertainReason.TIMEOUT,
        )
    )
    reconciled = unknown.reconcile_start(at=t(7))
    # 携带的对账 attempt 必须 outcome=UNKNOWN（未解决），否则拒绝
    with pytest.raises(InvalidArgumentError):
        reconciled.needs_review(
            reason="unresolved",
            at=t(8),
            attempt=ch.SubmissionAttempt(
                attempt_id="att-2",
                submission_id="sub-1",
                sequence=2,
                kind=ch.AttemptKind.RECONCILE,
                outcome=ch.AttemptOutcome.SUCCEEDED,
                started_at=t(7),
                finished_at=t(8),
                exchange=make_exchange(sec=8),
            ),
        )
    reviewed = reconciled.needs_review(
        reason="unresolved",
        at=t(8),
        attempt=make_attempt(
            reconciled,
            kind=ch.AttemptKind.RECONCILE,
            outcome=ch.AttemptOutcome.UNKNOWN,
            uncertain_reason=ch.UncertainReason.RECONCILE_UNRESOLVED,
        ),
    )
    assert reviewed.status is ch.SubmissionStatus.NEEDS_REVIEW


def test_submission_confirm_then_queue_path() -> None:
    # DRAFT → CONFIRMED（单独冻结步骤）→ QUEUED → SENDING 全程可用
    submission = make_submission()
    confirmed = submission.confirm(at=t(5))
    assert confirmed.status is ch.SubmissionStatus.CONFIRMED
    assert confirmed.confirmed_at == t(5)
    queued = confirmed.queue(at=t(6))
    assert queued.status is ch.SubmissionStatus.QUEUED
    sending = queued.send_started(at=t(7))
    assert sending.status is ch.SubmissionStatus.SENDING
    # confirmed 也可直接取消（V2 13.4）
    assert confirmed.can_cancel


def test_submission_rejects_unknown_transition_fail_closed() -> None:
    for source, target in (
        (ch.SubmissionStatus.DRAFT, ch.SubmissionStatus.SUCCEEDED),
        (ch.SubmissionStatus.DRAFT, ch.SubmissionStatus.SENDING),
        (ch.SubmissionStatus.SENDING, ch.SubmissionStatus.CANCELED),  # 发送中不可取消
        (ch.SubmissionStatus.UNKNOWN, ch.SubmissionStatus.SENDING),  # 禁止自动重发
        (ch.SubmissionStatus.SENDING, ch.SubmissionStatus.SENDING),
        (ch.SubmissionStatus.NEEDS_REVIEW, ch.SubmissionStatus.CANCELED),
        (ch.SubmissionStatus.FAILED, ch.SubmissionStatus.QUEUED),
        (ch.SubmissionStatus.DRAFT, ch.SubmissionStatus.CANCELED),
    ):
        assert not ch.can_transition(source, target)


def test_submission_attempts_are_append_only_and_validated() -> None:
    submission = make_submission()
    # 序号必须连续：succeed 时校验 sequence == len(attempts) + 1
    sending = submission.queue(at=t(5)).send_started(at=t(6))
    with pytest.raises(InvalidArgumentError):
        sending.succeed(make_attempt(sending, sequence=3))
    attempt = make_attempt(sending)
    succeeded = sending.succeed(attempt)
    # 追加只经终态迁移方法；attempts 元组不可直接改写
    with pytest.raises(FrozenInstanceError):
        succeeded.attempts = ()  # type: ignore[misc]
    # 终态（SUCCEEDED）不能再迁移/追加 attempt
    with pytest.raises(InvalidStateError):
        succeeded.succeed(make_attempt(succeeded))


def test_attempt_outcome_requires_consistent_error_or_reason() -> None:
    exchange = make_exchange()
    with pytest.raises(InvalidArgumentError):
        ch.SubmissionAttempt(
            attempt_id="a", submission_id="sub-1", sequence=1,
            kind=ch.AttemptKind.SEND, outcome=ch.AttemptOutcome.FAILED,
            started_at=t(6), finished_at=t(7), exchange=exchange,
        )  # FAILED 必须带 error
    with pytest.raises(InvalidArgumentError):
        ch.SubmissionAttempt(
            attempt_id="a", submission_id="sub-1", sequence=1,
            kind=ch.AttemptKind.SEND, outcome=ch.AttemptOutcome.UNKNOWN,
            started_at=t(6), finished_at=t(7), exchange=exchange,
        )  # UNKNOWN 必须带 uncertain_reason
    with pytest.raises(InvalidArgumentError):
        ch.SubmissionAttempt(
            attempt_id="a", submission_id="sub-1", sequence=1,
            kind=ch.AttemptKind.SEND, outcome=ch.AttemptOutcome.SUCCEEDED,
            started_at=t(7), finished_at=t(6), exchange=exchange,
        )  # 时间不可回退


# ---------------------------------------------------------------------------
# 8. Job 状态机
# ---------------------------------------------------------------------------


def make_job(job_id: str = "job-1") -> ch.Job:
    return ch.Job(
        job_id=job_id,
        job_type="channel.publish",
        submission_id="sub-1",
        created_by="alice",
        created_at=t(1),
    )


def test_job_state_machine() -> None:
    job = make_job()
    running = job.start(at=t(2))
    assert running.status is ch.JobStatus.RUNNING
    succeeded = running.succeed(at=t(3))
    assert succeeded.status is ch.JobStatus.SUCCEEDED
    assert succeeded.is_terminal
    with pytest.raises(InvalidStateError):
        succeeded.start(at=t(4))
    # pending 可取消；running 不可直接取消（fail-closed）
    assert make_job().cancel(by="carol", at=t(2)).status is ch.JobStatus.CANCELED
    with pytest.raises(InvalidStateError):
        running.cancel(by="carol", at=t(4))
    unknown = make_job().start(at=t(2)).mark_unknown(at=t(3))
    assert unknown.status is ch.JobStatus.UNKNOWN  # 不确定不自动重试


# ---------------------------------------------------------------------------
# 9. 错误分类与脱敏快照
# ---------------------------------------------------------------------------


def test_failure_scope_classification() -> None:
    # 局部：SKU / Listing；全局：账号/鉴权/限流/渠道不可用
    assert ch.classify_failure_scope(ch.ChannelFailureKind.SKU) is ch.ErrorScope.LOCAL
    assert ch.classify_failure_scope("listing") is ch.ErrorScope.LOCAL
    for kind in ("account", "authentication", "rate_limit", "channel_unavailable"):
        assert ch.classify_failure_scope(kind) is ch.ErrorScope.GLOBAL
    # 无法分类 → 全局风险（fail-closed，不抛错）
    assert ch.classify_failure_scope("mystery_kind") is ch.ErrorScope.GLOBAL
    assert ch.classify_failure_scope(12345) is ch.ErrorScope.GLOBAL
    with pytest.raises(InvalidArgumentError):
        ch.parse_failure_kind("mystery_kind")
    error = ch.ChannelError(kind=ch.ChannelFailureKind.SKU, message="bad size", occurred_at=t(1))
    assert error.scope is ch.ErrorScope.LOCAL
    assert not error.is_global


def test_channel_error_details_reject_sensitive_keys_recursively() -> None:
    # 任意层级（含 list 内嵌套 mapping）的敏感键都进不了 details
    for bad_details in (
        {"access_token": "x"},
        {"nested": {"client_secret": "x"}},
        {"list": [{"password": "x"}]},
        {"a": {"b": {"private_key": "x"}}},
        {"x-api-key": "x"},
        {"authorization": "x"},
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            ch.ChannelError(
                kind=ch.ChannelFailureKind.LISTING,
                message="stable message",
                details=bad_details,  # type: ignore[arg-type]
                occurred_at=t(1),
            )
        assert exc.value.details["reason"] == "sensitive_key"
    # 非敏感嵌套 details 正常工作，公开输出不出现敏感键名/值
    error = ch.ChannelError(
        kind=ch.ChannelFailureKind.SKU,
        message="sku attribute rejected",
        code="bad_attribute",
        details={"code": 400, "nested": {"sku_index": 1, "tags": ["a", "b"]}},
        occurred_at=t(1),
    )
    public = error.to_public()
    assert public["details"]["nested"]["tags"] == ["a", "b"]
    assert "secret" not in str(public).lower()
    assert "token" not in str(public).lower()
    # message 属 Adapter 提供的稳定安全文案：只出现在公开输出，不代表正文/凭证回显
    assert "sku attribute rejected" in public["message"]


def test_sanitized_exchange_only_allowlisted_headers() -> None:
    exchange = ch.SanitizedExchange(
        request_headers={
            "content-type": "application/json",
            "Authorization": "Bearer top-secret-token",
            "cookie": "session=abc",
            "x-request-id": "req-1",
        },
        request_body=b"payload",
        response_headers={"x-request-id": "resp-1"},
        response_body=b"{}",
        occurred_at=t(6),
    )
    assert set(exchange.request_headers) == {"content-type", "x-request-id"}
    assert "authorization" not in exchange.request_headers
    assert "cookie" not in exchange.request_headers
    public = exchange.to_public()
    assert "Bearer" not in str(public) and "top-secret" not in str(public)
    assert "top-secret" not in repr(exchange)


def test_sanitize_body_fail_closed_for_non_json_or_unsafe_body() -> None:
    # None/空 body → 无快照；非 str/bytes 类型输入属编程错误
    assert ch.sanitize_body(None) is None
    assert ch.sanitize_body(b"") is None
    assert ch.sanitize_body("") is None
    with pytest.raises(InvalidArgumentError):
        ch.sanitize_body(123)
    # 无法安全解析/键控脱敏的非空 body：正文**不保存**（kind=not_saved），
    # 只保留原始长度元数据；不伪造已保存长度/哈希。
    huge = b"x" * (ch.BODY_SNAPSHOT_LIMIT + 10)
    not_saved = ch.sanitize_body(huge)
    assert not_saved is not None
    assert not_saved.kind is ch.BodySnapshotKind.NOT_SAVED
    assert not_saved.original_byte_length == ch.BODY_SNAPSHOT_LIMIT + 10
    assert not_saved.stored_bytes is None
    assert not_saved.stored_byte_length is None
    assert not_saved.stored_sha256 is None
    assert not_saved.redacted is False
    # 非 UTF-8 / 顶层非 object / 顶层数组 / 顶层标量同样不保存正文
    for unsafe in (b"\xff\xfe invalid", "plain text secret 123", b"[1, 2]", "\"raw-token\""):
        body = ch.sanitize_body(unsafe)
        assert body is not None and body.kind is ch.BodySnapshotKind.NOT_SAVED
        assert body.stored_bytes is None
        assert "plain" not in str(body.to_public()) and "token" not in str(body.to_public())


def test_sanitize_body_redacts_json_sensitive_keys_recursively() -> None:
    import json as _json

    document = {
        "listing": {"id": "L1", "price_clp": 10990.5, "ok": True},
        "attributes": [{"name": "color", "value": "azul"}],
        "authorization": "Bearer top-secret",
        "nested": {
            "access_token": "t-1",
            "client_secret": "s3cr3t",
            "password": "pw",
        },
    }
    original = _json.dumps(document).encode("utf-8")
    body = ch.sanitize_body(original)
    assert body is not None
    assert body.kind is ch.BodySnapshotKind.JSON
    assert body.redacted is True
    assert body.original_byte_length == len(original)
    assert body.stored_bytes is not None
    stored = body.stored_bytes
    # 敏感键值被**固定占位**替换，原文（Bearer/token 值等）不进已保存字节
    for leaked in (b"Bearer", b"top-secret", b"t-1", b"s3cr3t", b"pw"):
        assert leaked not in stored
    assert b'"authorization":"[REDACTED]"' in stored
    parsed = _json.loads(stored.decode("utf-8"))
    assert parsed["authorization"] == ch.BODY_REDACTION_MARKER
    assert parsed["nested"] == {
        "access_token": ch.BODY_REDACTION_MARKER,
        "client_secret": ch.BODY_REDACTION_MARKER,
        "password": ch.BODY_REDACTION_MARKER,
    }
    # 非敏感内容原样保留（含有限 float 与布尔），canonical 输出确定性
    assert parsed["listing"]["id"] == "L1"
    assert parsed["listing"]["price_clp"] == 10990.5
    assert parsed["listing"]["ok"] is True
    assert parsed["attributes"] == [{"name": "color", "value": "azul"}]
    again = ch.sanitize_body(original)
    assert again is not None and again.stored_bytes == stored


def test_sanitize_body_oversized_json_truncates_after_redaction() -> None:
    import json as _json

    document = {
        "authorization": "Bearer xyz-oversized",
        "data": "y" * (ch.BODY_SNAPSHOT_LIMIT * 2),
    }
    original = _json.dumps(document).encode("utf-8")
    body = ch.sanitize_body(original)
    assert body is not None
    assert body.kind is ch.BodySnapshotKind.JSON
    assert body.redacted is True
    assert body.original_byte_length == len(original)
    assert body.stored_byte_length == ch.BODY_SNAPSHOT_LIMIT  # 先脱敏再按上限截断
    assert body.stored_bytes is not None and b"Bearer xyz-oversized" not in body.stored_bytes
    assert body.stored_sha256 is not None


def test_sanitized_exchange_public_and_repr_do_not_leak_json_body_secrets() -> None:
    exchange = ch.SanitizedExchange(
        request_headers={
            "content-type": "application/json",
            "Authorization": "Bearer header-secret",
            "x-api-key": "header-api-key",
            "x-request-id": "req-1",
        },
        request_body=(
            b'{"client_secret": "body-secret", "title": "Poler\xc3\xb3n", "nested": {"password": "p"}}'
        ),
        response_headers={"x-request-id": "resp-1"},
        response_body=b'{"id": "EXT-1"}',
        occurred_at=t(6),
        request_id="req-1",
    )
    assert set(exchange.request_headers) == {"content-type", "x-request-id"}
    assert exchange.request_body is not None
    assert exchange.request_body.redacted is True
    public = exchange.to_public()
    text = str(public)
    assert "Bearer header-secret" not in text
    assert "body-secret" not in text
    assert "header-api-key" not in text
    assert repr(exchange).find("body-secret") < 0
    assert public["request_body"]["stored_sha256"] == exchange.request_body.stored_sha256
    assert public["response_body"]["kind"] == "json"
    # 已保存/原始长度语义分开：请求正文原始长度比脱敏后的已保存长度更小（脱敏后
    # canonical 可能略增/略减），二者都明确标注、不混淆。
    assert "original_byte_length" in public["request_body"]
    assert "stored_byte_length" in public["request_body"]


# ---------------------------------------------------------------------------
# 10. Observed Snapshot 语义
# ---------------------------------------------------------------------------


def make_snapshot(sec: int = 10) -> ch.ObservedSnapshot:
    return ch.ObservedSnapshot(
        listing_key="lis-1",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        external_listing_id="EXT-1",
        observed_at=t(sec),
        values={"channel_status": "active", "price_clp": 10990, "available_units": 3},
    )


def test_query_result_separates_status_and_snapshot() -> None:
    snapshot = make_snapshot(sec=10)
    success = ch.ChannelQueryResult(
        query_status=ch.QueryStatus.SUCCEEDED, queried_at=t(11), snapshot=snapshot
    )
    assert success.is_current and not success.snapshot_is_stale
    # 本次失败携带旧快照：明确 stale、不是实时
    failure = ch.ChannelQueryResult(
        query_status=ch.QueryStatus.FAILED,
        queried_at=t(12),
        snapshot=snapshot,
        failure=ch.ChannelError(
            kind=ch.ChannelFailureKind.CHANNEL_UNAVAILABLE,
            message="request timed out",
            occurred_at=t(12),
        ),
    )
    assert failure.snapshot_is_stale and not failure.is_current
    # 从未成功查询：snapshot=None，只显示失败信息
    no_history = ch.ChannelQueryResult(
        query_status=ch.QueryStatus.FAILED,
        queried_at=t(13),
        failure=ch.ChannelError(
            kind=ch.ChannelFailureKind.AUTHENTICATION, message="401", occurred_at=t(13)
        ),
    )
    assert no_history.snapshot is None
    assert not no_history.snapshot_is_stale and not no_history.is_current
    # 非法组合 fail-closed：成功必须带快照且不带 failure
    with pytest.raises(InvalidArgumentError):
        ch.ChannelQueryResult(query_status=ch.QueryStatus.SUCCEEDED, queried_at=t(11))
    with pytest.raises(InvalidArgumentError):
        ch.ChannelQueryResult(
            query_status=ch.QueryStatus.SUCCEEDED, queried_at=t(11), snapshot=snapshot,
            failure=ch.ChannelError(kind=ch.ChannelFailureKind.ACCOUNT, message="x", occurred_at=t(11)),
        )


def test_observed_snapshot_is_cache_not_fact() -> None:
    snapshot = make_snapshot()
    with pytest.raises(FrozenInstanceError):
        snapshot.values = {}  # type: ignore[misc]
    # 观测值只允许 int/str（无 bool/嵌套对象），快照不参与本地计算
    with pytest.raises(InvalidArgumentError):
        ch.ObservedSnapshot(
            listing_key="l",
            channel=ch.Channel.PARIS,
            channel_account_key="p",
            observed_at=t(1),
            values={"ok": True},
        )
    with pytest.raises(InvalidArgumentError):
        ch.ObservedSnapshot(
            listing_key="l",
            channel=ch.Channel.PARIS,
            channel_account_key="p",
            observed_at=t(1),
            values={"nested": {"a": 1}},
        )
    public = snapshot.to_public()
    assert public["values"]["price_clp"] == 10990
    assert public["observed_at"].endswith("+00:00")


# ---------------------------------------------------------------------------
# 11. Port Protocol runtime check
# ---------------------------------------------------------------------------


class _PartialAdapter:
    def check_account(self, account: ch.ChannelAccount) -> ch.AccountCheckResult:
        return ch.AccountCheckResult(ok=True)


class _FullAdapter(_PartialAdapter):
    def search_categories(self, account: ch.ChannelAccount, search_term: str) -> ch.CategorySearchResult:
        return ch.CategorySearchResult(search_term=search_term, candidates=())

    def get_attribute_schema(self, account: ch.ChannelAccount, category_id: str) -> ch.AttributeSchemaResult:
        return ch.AttributeSchemaResult(category_id=category_id, attributes=())

    def preflight(self, account: ch.ChannelAccount, plan: ch.ListingPlan) -> ch.PreflightResult:
        return ch.PreflightResult(items=())

    def publish(
        self, account: ch.ChannelAccount, listing: ch.ChannelListing, payload: ch.FrozenPayload
    ) -> ch.ListingPublishResult:
        return ch.ListingPublishResult(external_listing_id="EXT", external_variant_ids={})

    def update(
        self, account: ch.ChannelAccount, listing: ch.ChannelListing, payload: ch.FrozenPayload
    ) -> ch.ListingUpdateResult:
        return ch.ListingUpdateResult(external_listing_id="EXT")

    def sync_status(self, account: ch.ChannelAccount, listing: ch.ChannelListing) -> ch.ListingStatusResult:
        return ch.ListingStatusResult(found=True, external_listing_id="EXT")

    def read_listing(self, account: ch.ChannelAccount, listing: ch.ChannelListing) -> ch.ListingStatusResult:
        return ch.ListingStatusResult(found=True, external_listing_id="EXT")


def test_channel_adapter_protocol_runtime_check() -> None:
    assert not isinstance(_PartialAdapter(), ch.ChannelAdapter)
    assert isinstance(_FullAdapter(), ch.ChannelAdapter)


class _AvailabilityReader:
    def check_available_units(self, internal_sku: str) -> ch.InventoryAvailability:
        return ch.InventoryAvailability(internal_sku=internal_sku, available_base_units=10)


def test_inventory_availability_port_runtime_check_and_helpers() -> None:
    assert isinstance(_AvailabilityReader(), ch.InventoryAvailabilityPort)
    assert not isinstance(object(), ch.InventoryAvailabilityPort)
    availability = ch.InventoryAvailability(internal_sku="sku-1", available_base_units=10)
    assert ch.base_units_required(3, 2) == 6
    assert ch.availability_has_enough(availability, 10)
    assert not ch.availability_has_enough(availability, 11)
    assert ch.check_plan_member_available(availability, publish_quantity=3, units_per_sale=2)
    with pytest.raises(InvalidArgumentError):
        ch.availability_has_enough(availability, -1)
    with pytest.raises(InvalidArgumentError):
        ch.InventoryAvailability(internal_sku="sku-1", available_base_units=-1)


# ---------------------------------------------------------------------------
# 12. 角色能力与动作门禁
# ---------------------------------------------------------------------------


def test_role_capability_matrix_for_channel_actions() -> None:
    viewer, editor, publisher, admin = (
        ctx_for(role) for role in (Role.VIEWER, Role.EDITOR, Role.PUBLISHER, Role.ADMIN)
    )
    # Viewer 可 read/sync，不可 publish
    ch.require_channel_read(viewer)
    ch.require_channel_sync(viewer)
    with pytest.raises(PermissionDeniedError):
        ch.require_publisher(viewer)
    with pytest.raises(PermissionDeniedError):
        ch.require_listing_editor(viewer)
    with pytest.raises(PermissionDeniedError):
        ch.require_price_editor(viewer)
    # Editor 可建/编辑草稿与价格，不可 publish
    ch.require_listing_editor(editor)
    ch.require_price_editor(editor)
    with pytest.raises(PermissionDeniedError):
        ch.require_publisher(editor)
    # Publisher/Admin 全部通过
    ch.require_publisher(publisher)
    ch.require_publisher(admin)
    ch.require_admin(admin)


def test_operations_are_gated_by_capability_not_ui() -> None:
    account = make_account()
    viewer = ctx_for(Role.VIEWER)
    editor = ctx_for(Role.EDITOR)
    # 售价：Editor 可、Viewer 不可
    ch.set_channel_price(editor, account=account, internal_sku="sku-1", amount=10990)
    with pytest.raises(PermissionDeniedError):
        ch.set_channel_price(viewer, account=account, internal_sku="sku-1", amount=10990)
    # AI-only 上下文（只有 ai.invoke）不能生成价格：AI 不得生成/修改价格
    ai_ctx = ctx_with_capabilities(Capability.AI_INVOKE)
    with pytest.raises(PermissionDeniedError):
        ch.set_channel_price(ai_ctx, account=account, internal_sku="sku-1", amount=10990)
    # 确认发布需要 channel.publish
    plan = validated_plan()
    with pytest.raises(PermissionDeniedError):
        ch.confirm_listing_plan(editor, plan, payload_document={"price_clp": 10990})
    confirmed = ch.confirm_listing_plan(
        ctx_for(Role.PUBLISHER), plan, payload_document={"price_clp": 10990}, at=t(6)
    )
    assert confirmed.status is ch.ListingPlanStatus.CONFIRMED
    # 草稿创建：Editor 可
    draft = ch.create_plan_draft(
        editor,
        plan_id="plan-x",
        account=account,
        product_key="prod-1",
        source_revision_id="rev-9",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),),
        content=make_content(),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="a1",
        rules_version="r1",
        schema_version="mercado.publish.v1",
        created_at=t(1),
    )
    assert draft.status is ch.ListingPlanStatus.DRAFT
    # 取消/排队/删除/重提门禁
    submission = make_submission()
    with pytest.raises(PermissionDeniedError):
        ch.queue_submission(editor, submission)
    queued = ch.queue_submission(ctx_for(Role.PUBLISHER), submission, at=t(5))
    assert queued.status is ch.SubmissionStatus.QUEUED
    with pytest.raises(PermissionDeniedError):
        ch.cancel_submission(viewer, queued, reason="x")
    canceled = ch.cancel_submission(ctx_for(Role.PUBLISHER), queued, reason="user cancel", at=t(6))
    assert canceled.status is ch.SubmissionStatus.CANCELED
    # 删除 draft：Editor 可；删除已取消记录不可
    ch.delete_draft_submission(editor, make_submission())
    with pytest.raises(InvalidStateError):
        ch.delete_draft_submission(editor, canceled)
    # 重提：仅 Publisher；且只允许 failed/needs_review 终态（草稿不可重提）
    with pytest.raises(InvalidArgumentError):
        ch.resubmit_submission(
            ctx_for(Role.PUBLISHER), make_submission(), new_submission_id="sub-2"
        )
    failed = (
        make_submission()
        .queue(at=t(5))
        .send_started(at=t(6))
        .fail(
            ch.SubmissionAttempt(
                attempt_id="att-1",
                submission_id="sub-1",
                sequence=1,
                kind=ch.AttemptKind.SEND,
                outcome=ch.AttemptOutcome.FAILED,
                error=ch.ChannelError(
                    kind=ch.ChannelFailureKind.ACCOUNT, message="account disabled", occurred_at=t(7)
                ),
                started_at=t(6),
                finished_at=t(7),
                exchange=make_exchange(sec=7),
            )
        )
    )
    resubmitted = ch.resubmit_submission(
        ctx_for(Role.PUBLISHER), failed, new_submission_id="sub-2", created_at=t(8)
    )
    assert resubmitted.resubmits_submission_id == "sub-1"
    assert failed.status is ch.SubmissionStatus.FAILED  # 旧记录终态保留
    with pytest.raises(PermissionDeniedError):
        ch.resubmit_submission(editor, failed, new_submission_id="sub-3")


# ---------------------------------------------------------------------------
# 13. 严格时间 / token / 不扩大既有公共面
# ---------------------------------------------------------------------------


def test_naive_datetimes_are_rejected_everywhere() -> None:
    naive = dt.datetime(2026, 1, 1)
    with pytest.raises(ValueError):
        make_submission(created_at=naive)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        make_account(created_at=naive)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ch.ChannelPriceRecord(
            channel=ch.Channel.PARIS, channel_account_key="p", internal_sku="s",
            amount=100, set_by="a", occurred_at=naive,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        validated_plan().update_draft(validation=None, at=naive)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 14. 机器 token parser 精确匹配 / domain 严格校验 / 方法签名语义
# ---------------------------------------------------------------------------


_PARSER_CASES = [
    (ch.parse_channel, "mercado_libre"),
    (ch.parse_channel_account_status, "enabled"),
    (ch.parse_listing_mode, "one_listing_per_sku"),
    (ch.parse_listing_plan_status, "confirmed"),
    (ch.parse_listing_lifecycle_status, "active"),
    (ch.parse_submission_status, "queued"),
    (ch.parse_submission_operation, "publish"),
    (ch.parse_uncertain_reason, "timeout"),
    (ch.parse_job_status, "running"),
    (ch.parse_query_status, "succeeded"),
    (ch.parse_failure_kind, "rate_limit"),
]


@pytest.mark.parametrize("parse,valid", _PARSER_CASES)
def test_machine_token_parsers_reject_whitespace_and_case_variants(parse: object, valid: str) -> None:
    # 精确匹配：原样值接受；首尾空白 / 大小写变体一律拒绝（不 strip/不归一）。
    assert parse(valid) is not None  # type: ignore[call-arg]
    for bad in (f" {valid}", f"{valid} ", f"\t{valid}\n", valid.upper()):
        with pytest.raises(InvalidArgumentError):
            parse(bad)  # type: ignore[call-arg]


def test_price_currency_accepts_only_exact_clp() -> None:
    assert ch.parse_price_currency("CLP") is ch.PriceCurrency.CLP
    assert ch.parse_price_currency(ch.PriceCurrency.CLP) is ch.PriceCurrency.CLP
    for bad in ("clp", "Clp", "CLP ", " CLP", "usd", "USD", "\ufeffCLP"):
        with pytest.raises(InvalidArgumentError):
            ch.parse_price_currency(bad)


def test_classify_failure_scope_is_exact_match() -> None:
    # 无法分类（含带空白/大小写变体）一律按全局风险；局部只认原样 sku/listing。
    assert ch.classify_failure_scope("sku") is ch.ErrorScope.LOCAL
    assert ch.classify_failure_scope(ch.ChannelFailureKind.SKU) is ch.ErrorScope.LOCAL
    for bad in (" sku", "SKU", " Listing ", "listing\n"):
        assert ch.classify_failure_scope(bad) is ch.ErrorScope.GLOBAL
    with pytest.raises(InvalidArgumentError):
        ch.parse_failure_kind(" sku")


def test_channel_listing_mode_matches_exactly() -> None:
    # ChannelListing.listing_mode 不接受带空白/大小写变体（StrEnum 成员或精确串）。
    good = make_listing()
    assert good.listing_mode == "one_listing_per_sku"
    for bad in (" one_listing_per_sku", "ONE_LISTING_PER_SKU", "mixed", ""):
        with pytest.raises(InvalidArgumentError):
            make_listing(listing_key="lis-x", listing_mode=bad)  # type: ignore[arg-type]


def test_category_attribute_domain_strict_validation() -> None:
    # 自由值域用 None；提供值域时逐项必须是原样非空字符串（不强制转换、不 trim）。
    attribute = ch.CategoryAttribute(
        attribute_id="COLOR", required=True, domain=("Nuevo", "Usado")
    )
    assert attribute.domain == ("Nuevo", "Usado")
    assert ch.CategoryAttribute(attribute_id="TITLE", required=False, domain=None).domain is None
    with pytest.raises(InvalidArgumentError):
        ch.CategoryAttribute(attribute_id="A", domain=())  # 空序列拒绝
    for bad_domain in (
        ("Nuevo", 1),  # int 项
        ("Nuevo", True),  # bool 项
        ("Nuevo", None),  # None 项
        ("",),  # 空串
        ("   ",),  # 纯空白
        (" Nuevo",),  # 带首尾空白
        ("A\nB",),  # 含控制字符
        ("Nuevo", "Nuevo"),  # 重复项
        "Nuevo",  # 非序列
    ):
        with pytest.raises(InvalidArgumentError):
            ch.CategoryAttribute(attribute_id="A", domain=bad_domain)  # type: ignore[arg-type]
    # 列表输入归一为 tuple；集合（非序列）拒绝
    assert ch.CategoryAttribute(attribute_id="A", domain=["x"]).domain == ("x",)
    with pytest.raises(InvalidArgumentError):
        ch.CategoryAttribute(attribute_id="A", domain={"x", "y"})  # type: ignore[arg-type]


def test_category_attribute_allow_variations_backward_compatible_bool() -> None:
    # allow_variations 向后兼容：既有未传调用保持 False；to_public 固定输出该字段。
    assert ch.CategoryAttribute(attribute_id="TITLE", required=True).allow_variations is False
    assert ch.CategoryAttribute(attribute_id="TITLE").allow_variations is False
    assert ch.CategoryAttribute(
        attribute_id="COLOR", required=False, domain=("Rojo", "Azul"), allow_variations=True
    ).allow_variations is True
    assert ch.CategoryAttribute(
        attribute_id="SIZE", allow_variations=False
    ).to_public() == {
        "attribute_id": "SIZE",
        "required": False,
        "conditional_required": False,
        "allow_variations": False,
        "read_only": False,
        "value_type": None,
        "allow_custom_value": False,
        "domain": None,
    }
    public_true = ch.CategoryAttribute(
        attribute_id="SIZE", required=True, domain=("M", "L"), allow_variations=True
    ).to_public()
    assert public_true["allow_variations"] is True
    assert public_true["required"] is True
    assert public_true["domain"] == ["M", "L"]
    # 构造严格拒绝非 bool（含 int/None/字符串/序列），不静默强制转换。
    for bad in (None, 0, 1, "yes", "true", [], ()):
        with pytest.raises(InvalidArgumentError):
            ch.CategoryAttribute(attribute_id="A", allow_variations=bad)  # type: ignore[arg-type]
    assert ch.CategoryAttribute(attribute_id="TITLE").read_only is False
    assert ch.CategoryAttribute(attribute_id="TITLE", read_only=True).to_public()["read_only"] is True
    for bad in (None, 0, 1, "yes", "true", [], ()):
        with pytest.raises(InvalidArgumentError):
            ch.CategoryAttribute(attribute_id="A", read_only=bad)  # type: ignore[arg-type]


def test_category_attribute_official_unit_metadata_is_optional_and_strict() -> None:
    assert ch.CategoryAttribute(attribute_id="A").allowed_units is None
    attribute = ch.CategoryAttribute(
        attribute_id="LENGTH", name="Largo", allowed_units=["cm", "mm"],
        default_unit="cm", value_max_length=24,
    )
    assert attribute.allowed_units == ("cm", "mm")
    assert attribute.to_public()["allowed_units"] == ["cm", "mm"]
    assert attribute.to_public()["default_unit"] == "cm"
    assert attribute.to_public()["value_max_length"] == 24
    for field, value in (("allowed_units", "cm"), ("allowed_units", ["cm", 1]),
                         ("default_unit", 1), ("value_max_length", True),
                         ("value_max_length", 0), ("value_max_length", "24")):
        with pytest.raises(InvalidArgumentError):
            ch.CategoryAttribute(attribute_id="A", **{field: value})


def test_submission_terminal_methods_do_not_take_unused_time_argument() -> None:
    # succeed/fail/mark_unknown 时间以 attempt 为准：不接受额外 at 参数（防静默忽略）。
    import inspect

    for name in ("succeed", "fail", "mark_unknown"):
        parameters = inspect.signature(getattr(ch.Submission, name)).parameters
        assert "at" not in parameters, name
    sending = make_submission().queue(at=t(5)).send_started(at=t(6))
    attempt = make_attempt(sending, outcome=ch.AttemptOutcome.SUCCEEDED)
    with pytest.raises(TypeError):
        sending.succeed(attempt, at=t(9))  # type: ignore[call-arg]


def test_channel_does_not_widen_existing_public_exports() -> None:
    # 既有 contracts/application 公共面不被新子包污染（符号不进入其中）。
    assert "ChannelAccount" not in dir(contracts)
    assert "Channel" not in dir(application)
    # channel 子包自身是显式窄公共面
    assert "SubmissionStatus" in ch.__all__
    assert "_common" not in ch.__all__


def test_channel_package_imports_only_stdlib_and_contracts() -> None:
    import sys

    before = set(sys.modules)
    import importlib

    for name in (
        "commerce_ops.application.channel",
        "commerce_ops.application.channel.accounts",
        "commerce_ops.application.channel.payload",
        "commerce_ops.application.channel.submissions",
        "commerce_ops.application.channel.adapter",
    ):
        importlib.import_module(name)
    newly_loaded = sorted(set(sys.modules) - before)
    third_party = [
        name
        for name in newly_loaded
        if not name.startswith("commerce_ops")
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    ]
    assert third_party == []


def test_category_candidate_path_is_optional_verified_and_leaf_bound() -> None:
    legacy = ch.CategoryCandidate(category_id="MLC123", name="Zapatos")
    assert legacy.path_from_root is None
    assert legacy.path_status == "unavailable"
    assert legacy.to_public() == {"category_id": "MLC123", "name": "Zapatos", "path_status": "unavailable"}

    verified = ch.CategoryCandidate(category_id="MLC123", name="Zapatos",
                                    path_from_root=(("MLC1", "Moda"), ("MLC123", "Zapatos")),
                                    path_status="verified")
    assert verified.to_public()["path_from_root"] == [
        {"id": "MLC1", "name": "Moda"}, {"id": "MLC123", "name": "Zapatos"}]
    with pytest.raises(InvalidArgumentError):
        ch.CategoryCandidate(category_id="MLC123", name="Zapatos",
                             path_from_root=(("MLC1", "Moda"), ("MLC123", "Different")),
                             path_status="verified")
    with pytest.raises(InvalidArgumentError):
        ch.CategoryCandidate(category_id="MLC123", name="Zapatos",
                             path_from_root=(("MLC1", "Moda"),), path_status="verified")
