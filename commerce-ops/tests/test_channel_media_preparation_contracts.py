"""渠道图片准备纯 Application 合同测试（S7-01g2，V2 §12.3 图片准备边界）。

覆盖（代表性正反例，不做 fuzz）：

- ``PlanMediaAssetRef``：严格不可变、sha256 归一、非负 ordinal、hero/detail role；
  同 (SKU, role) ordinal 不重复、每 SKU 恰好一张 hero、至少一张 detail。
- ``PlanMediaSelection``/``build_media_selection``：canonical 顺序、身份绑定、
  成员覆盖（不允许计划外 SKU、不允许漏 member）。
- ``ChannelMediaUploadRecord``：账号级身份、四值状态与跨字段不变量
  （READY 才可含 external_picture_id；PENDING/UNKNOWN 无结果；FAILED 固定分类）。
- 状态机：只允许 PENDING → READY/FAILED/UNKNOWN；终态不可改写；等内容重复落账
  幂等；任何内容漂移 fail-closed。
- Port：PlanMediaSelectionResolver / ChannelMediaUploadRepository（claim 原子
  CAS、settle CAS、find_ready 缓存、S7-01k 只读 ``find_content`` 任意状态读取）
  / ChannelMediaUploader 为 runtime_checkable；
  claim → 锁外上传一次 → settle 与 READY 缓存复用流程可表达；缺少任意方法的
  对象不通过 runtime check（fail-closed 的组合前提）。
- ``ChannelMediaPreparationStatus``（S7-01k 只读汇总 DTO）：身份清洗、total 与
  五类安全计数一致性、``overall_ready`` 与 ``mapping`` 相关性（全部 READY 必携带
  编译完整映射、否则必无映射、映射身份一致）；``to_public`` 只含固定键计数与
  布尔，不回显 media id / hash / 外部 id / 路径。
- ``compile_external_picture_mapping``：按 SKU（hero-first + detail ordinal）编译；
  缺失/PENDING/FAILED/UNKNOWN/账号/哈希/媒体漂移与 selection 漂移一律稳定
  ``CommerceOpsError`` 阻断，绝不返回部分可发布映射。
- 公开输出与 repr 不泄漏路径/凭证/渠道原始响应（结构上不可承载）；模块只导入
  stdlib + 既有纯合同，不导入 IO/SQLite/Web/CLI/渠道包。
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import FrozenInstanceError

import pytest

import commerce_ops.application.contracts as contracts
import commerce_ops.application.channel as ch
from commerce_ops.application.channel.fixed_bundle import BundleComponent
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaPreparationStatus,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)

ACCOUNT = "ml-main-01"
SOURCE_REVISION = "rev-9"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def sha_of(media_id: str) -> str:
    """由 media 标识派生稳定的 64 位小写 hex（测试合成，非真实内容哈希）。"""
    return hashlib.sha256(f"img:{media_id}".encode("utf-8")).hexdigest()


def make_content(**overrides: object) -> ch.ListingContent:
    defaults: dict[str, object] = {
        "category_id": "MLU465187",
        "title": "Polerón Niño Azul",
        "description": "Polerón de algodón para niños",
        "attributes": {"color": "azul", "size": "10"},
    }
    defaults.update(overrides)
    return ch.ListingContent(**defaults)  # type: ignore[arg-type]


def make_member(sku: str = "sku-a", **overrides: object) -> ch.PlanMember:
    defaults: dict[str, object] = {
        "internal_sku": sku,
        "variant_key": f"var-{sku}",
        "price_clp": 10990,
        "publish_quantity": 1,
        "units_per_sale": 1,
    }
    defaults.update(overrides)
    return ch.PlanMember(**defaults)  # type: ignore[arg-type]


def make_plan(
    *skus: str,
    plan_id: str = "plan-1",
    account: str = ACCOUNT,
    source_revision_id: str = SOURCE_REVISION,
    **overrides: object,
) -> ch.ListingPlan:
    """构造 DRAFT Listing Plan（默认 sku-a + sku-b 两个 member）。"""
    member_skus = skus or ("sku-a", "sku-b")
    defaults: dict[str, object] = {
        "plan_id": plan_id,
        "channel": ch.Channel.MERCADO_LIBRE,
        "channel_account_key": account,
        "product_key": "prod-1",
        "source_revision_id": source_revision_id,
        "listing_mode": ch.ListingMode.ONE_LISTING_PER_SKU,
        "members": tuple(make_member(sku) for sku in member_skus),
        "content": make_content(),
        "hero_version_refs": ("hero-v1",),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": "mercado.publish.v1",
        "created_by": "alice",
        "created_at": t(1),
    }
    defaults.update(overrides)
    return ch.ListingPlan(**defaults)  # type: ignore[arg-type]


def asset(
    sku: str = "sku-a",
    media_id: str | None = None,
    role: ch.MediaRole = ch.MediaRole.HERO,
    ordinal: int = 0,
    sha256: str | None = None,
    sale_key: str | None = None,
) -> ch.PlanMediaAssetRef:
    """单个素材引用（media/sha 未给时按 sku/role/ordinal 派生）。"""
    if media_id is None:
        role_token = role.value if isinstance(role, ch.MediaRole) else str(role)
        media_id = f"m-{sku}-{role_token}-{ordinal}"
    return ch.PlanMediaAssetRef(
        internal_sku=None if sale_key is not None else sku,
        media_id=media_id,
        sha256=sha256 or sha_of(media_id),
        role=role,
        ordinal=ordinal,
        sale_key=sale_key,
    )


def assets_for_skus(*skus: str, details: int = 2) -> list[ch.PlanMediaAssetRef]:
    """每个 SKU 一张 hero + ``details`` 张 detail（ordinal 0..n-1）。"""
    result: list[ch.PlanMediaAssetRef] = []
    for sku in skus:
        result.append(asset(sku, role=ch.MediaRole.HERO, ordinal=0))
        for index in range(details):
            result.append(asset(sku, role=ch.MediaRole.DETAIL, ordinal=index))
    return result


def record(
    media_id: str,
    upload_id: str = "upl-1",
    account: str = ACCOUNT,
    sha256: str | None = None,
    status: ch.UploadStatus = ch.UploadStatus.PENDING,
    external_picture_id: str | None = None,
    failure_kind: ch.UploadFailureKind | None = None,
    created_at: dt.datetime | None = None,
    updated_at: dt.datetime | None = None,
) -> ch.ChannelMediaUploadRecord:
    return ch.ChannelMediaUploadRecord(
        upload_id=upload_id,
        channel_account_key=account,
        media_id=media_id,
        sha256=sha256 or sha_of(media_id),
        status=status,
        external_picture_id=external_picture_id,
        failure_kind=failure_kind,
        created_at=created_at if created_at is not None else t(1),
        updated_at=updated_at if updated_at is not None else t(1),
    )


def ready_records_for(
    assets: list[ch.PlanMediaAssetRef],
    *,
    account: str = ACCOUNT,
) -> dict[str, ch.ChannelMediaUploadRecord]:
    """把素材编译为每 sha 一张 READY 记录（external id 由 media_id 派生）。"""
    records: dict[str, ch.ChannelMediaUploadRecord] = {}
    for index, item in enumerate(assets):
        records[item.sha256] = record(
            media_id=item.media_id,
            upload_id=f"upl-{index}",
            account=account,
            status=ch.UploadStatus.READY,
            external_picture_id=f"PIC-{item.media_id}",
            updated_at=t(2),
        )
    return records


# ---------------------------------------------------------------------------
# 1. 导出面与模块纯度
# ---------------------------------------------------------------------------


def test_media_preparation_exports_are_public() -> None:
    for name in (
        "MediaRole",
        "parse_media_role",
        "PlanMediaAssetRef",
        "PlanMediaSelection",
        "build_media_selection",
        "UploadStatus",
        "UploadFailureKind",
        "parse_upload_status",
        "parse_upload_failure_kind",
        "upload_can_transition",
        "ChannelMediaUploadRecord",
        "MediaUploadOutcome",
        "PlanMediaSelectionResolver",
        "ChannelMediaUploadRepository",
        "ChannelMediaUploader",
        "ExternalPictureMapping",
        "compile_external_picture_mapping",
    ):
        assert name in ch.__all__
        assert hasattr(ch, name)
    # 不污染更上层公共面。
    assert "PlanMediaAssetRef" not in dir(contracts)


def test_media_preparation_imports_only_stdlib_and_contracts() -> None:
    import importlib
    import sys

    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.channel.media_preparation")
    newly_loaded = sorted(set(sys.modules) - before)
    third_party = [
        name
        for name in newly_loaded
        if not name.startswith("commerce_ops")
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    ]
    assert third_party == []


# ---------------------------------------------------------------------------
# 2. MediaRole / UploadStatus / UploadFailureKind token 纪律
# ---------------------------------------------------------------------------


def test_media_role_strict_tokens() -> None:
    assert {role.value for role in ch.MediaRole} == {"hero", "detail"}
    assert ch.parse_media_role("hero") is ch.MediaRole.HERO
    assert ch.parse_media_role(ch.MediaRole.DETAIL) is ch.MediaRole.DETAIL
    for bad in ("main", "Hero", " hero", "", 1, None):
        with pytest.raises(InvalidArgumentError):
            ch.parse_media_role(bad)  # type: ignore[arg-type]


def test_upload_status_and_failure_kind_strict_tokens() -> None:
    assert {status.value for status in ch.UploadStatus} == {
        "pending", "ready", "failed", "unknown",
    }
    assert {kind.value for kind in ch.UploadFailureKind} == {
        "invalid_media", "rejected", "channel_error",
    }
    assert ch.parse_upload_status("unknown") is ch.UploadStatus.UNKNOWN
    assert ch.parse_upload_failure_kind("rejected") is ch.UploadFailureKind.REJECTED
    for bad in ("READY", "retrying", "", None, object()):
        with pytest.raises(InvalidArgumentError):
            ch.parse_upload_status(bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        ch.parse_upload_failure_kind("remote_rejected")


# ---------------------------------------------------------------------------
# 3. PlanMediaAssetRef
# ---------------------------------------------------------------------------


def test_plan_media_asset_ref_is_strictly_immutable_and_normalized() -> None:
    ref = asset(media_id="M-1", sha256=sha_of("M-1").upper(), ordinal=0)
    assert ref.sha256 == sha_of("M-1")  # 归一为小写
    assert ref.internal_sku == "sku-a" and ref.media_id == "M-1"
    assert ref.role is ch.MediaRole.HERO and ref.ordinal == 0
    with pytest.raises(FrozenInstanceError):
        ref.media_id = "other"  # type: ignore[misc]
    # 非负 ordinal：bool/float/负值一律拒绝。
    for bad_ordinal in (-1, 0.5, True, "0"):
        with pytest.raises(InvalidArgumentError):
            asset(ordinal=bad_ordinal)  # type: ignore[arg-type]
    # 身份字段清洗：空白/控制字符拒绝。
    for bad in ("", "  ", "sku with space", "sku\t1", None):
        with pytest.raises(InvalidArgumentError):
            asset(sku=bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        asset(media_id="media\n1")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        asset(sha256="not-a-hash")
    with pytest.raises(InvalidArgumentError):
        asset(sha256="ABCDEF")  # 长度不足
    with pytest.raises(InvalidArgumentError):
        asset(media_id="m-x", role="main")  # type: ignore[arg-type]


def test_plan_media_asset_ref_repr_has_no_path_or_credential_shape() -> None:
    ref = asset(media_id="m-1")
    text = repr(ref)
    assert "m-1" in text and ref.sha256[:8] in text
    # 含空白/换行/控制字符的真凭证形态无法作为 token 存入（结构上不承载）。
    with pytest.raises(InvalidArgumentError):
        asset(media_id="Bearer abc123def")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        asset(media_id="path/with\nnewline")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        asset(media_id="\x00-token")  # type: ignore[arg-type]
    # 斜杠分隔的外部 id 是合法不透明 token（本模块永不当路径解析）。
    slash_id = asset(media_id="catalog/img/123")
    assert slash_id.media_id == "catalog/img/123"


# ---------------------------------------------------------------------------
# 4. PlanMediaSelection / build_media_selection
# ---------------------------------------------------------------------------


def test_build_media_selection_covers_members_and_canonicalizes_order() -> None:
    plan_a = make_plan("sku-a", "sku-b")
    assets = [
        asset("sku-b", role=ch.MediaRole.DETAIL, ordinal=0),
        asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=1),
        asset("sku-a", role=ch.MediaRole.HERO, ordinal=0),
        asset("sku-b", role=ch.MediaRole.HERO, ordinal=0),
        asset("sku-b", role=ch.MediaRole.DETAIL, ordinal=1),
        asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=0),
    ]
    selection = ch.build_media_selection(plan=plan_a, assets=assets)
    assert selection.plan_id == "plan-1"
    assert selection.channel_account_key == ACCOUNT
    assert selection.source_revision_id == SOURCE_REVISION
    assert selection.skus == ("sku-a", "sku-b")
    # canonical：sku 升序；每 SKU hero 优先、detail 按 ordinal 升序。
    assert [(a.internal_sku, a.role, a.ordinal) for a in selection.assets] == [
        ("sku-a", ch.MediaRole.HERO, 0),
        ("sku-a", ch.MediaRole.DETAIL, 0),
        ("sku-a", ch.MediaRole.DETAIL, 1),
        ("sku-b", ch.MediaRole.HERO, 0),
        ("sku-b", ch.MediaRole.DETAIL, 0),
        ("sku-b", ch.MediaRole.DETAIL, 1),
    ]
    # 身份取自计划（防止调用方伪造）。
    other = ch.build_media_selection(plan=make_plan("sku-a", "sku-b", plan_id="plan-2"), assets=assets)
    assert other.plan_id == "plan-2"
    assert other != selection


def test_selection_rejects_duplicate_hero() -> None:
    assets = [
        asset("sku-a", role=ch.MediaRole.HERO, ordinal=0),
        asset("sku-a", role=ch.MediaRole.HERO, ordinal=1),  # 第二张 hero
        asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=0),
    ]
    with pytest.raises(InvalidArgumentError) as exc:
        ch.build_media_selection(plan=make_plan("sku-a"), assets=assets)
    assert exc.value.details["reason"] == "duplicate_hero"


def test_selection_requires_hero_and_detail_per_sku() -> None:
    # 只有 detail 没有 hero。
    with pytest.raises(InvalidArgumentError) as exc:
        ch.build_media_selection(
            plan=make_plan("sku-a"),
            assets=[asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=0)],
        )
    assert exc.value.details["reason"] == "missing_hero"
    # 只有 hero 没有 detail。
    with pytest.raises(InvalidArgumentError) as exc:
        ch.build_media_selection(
            plan=make_plan("sku-a"),
            assets=[asset("sku-a", role=ch.MediaRole.HERO, ordinal=0)],
        )
    assert exc.value.details["reason"] == "missing_detail"


def test_selection_rejects_duplicate_ordinal_within_sku_role() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        ch.build_media_selection(
            plan=make_plan("sku-a"),
            assets=[
                asset("sku-a", role=ch.MediaRole.HERO, ordinal=0),
                asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=0),
                asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=0),  # 重复
            ],
        )
    assert exc.value.details["reason"] == "duplicate_ordinal"
    # 同 SKU 不同 role 的 ordinal 可重复（不冲突）。
    selection = ch.build_media_selection(
        plan=make_plan("sku-a"),
        assets=[
            asset("sku-a", role=ch.MediaRole.HERO, ordinal=0),
            asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=0),
        ],
    )
    assert len(selection.assets) == 2


def test_selection_rejects_empty_and_non_asset_entries() -> None:
    plan_a = make_plan("sku-a")
    with pytest.raises(InvalidArgumentError) as exc:
        ch.build_media_selection(plan=plan_a, assets=[])
    assert exc.value.details["reason"] == "empty"
    with pytest.raises(InvalidArgumentError) as exc:
        ch.build_media_selection(plan=plan_a, assets=["m-1"])  # type: ignore[list-item]
    assert exc.value.details["reason"] == "invalid_asset"
    with pytest.raises(InvalidArgumentError) as exc:
        ch.build_media_selection(
            plan="not-a-plan", assets=assets_for_skus("sku-a")  # type: ignore[arg-type]
        )
    assert exc.value.details["reason"] == "invalid_plan"


def test_selection_rejects_unknown_sku_and_uncovered_member() -> None:
    # 引用计划外 SKU。
    with pytest.raises(InvalidArgumentError) as exc:
        ch.build_media_selection(
            plan=make_plan("sku-a"),
            assets=assets_for_skus("sku-a", "sku-zz"),
        )
    assert exc.value.details["reason"] == "unknown_sku"
    # 漏掉 member（sku-b）。
    with pytest.raises(InvalidArgumentError) as exc:
        ch.build_media_selection(
            plan=make_plan("sku-a", "sku-b"),
            assets=assets_for_skus("sku-a"),
        )
    assert exc.value.details["reason"] == "missing_sku_media"


def test_plan_media_selection_is_frozen() -> None:
    selection = ch.build_media_selection(plan=make_plan("sku-a"), assets=assets_for_skus("sku-a"))
    with pytest.raises(FrozenInstanceError):
        selection.assets = ()  # type: ignore[misc]
    # 直接构造也会清洗身份并归一顺序。
    raw = ch.PlanMediaSelection(
        plan_id=" plan-1 ",
        source_revision_id=SOURCE_REVISION,
        channel_account_key=ACCOUNT,
        assets=assets_for_skus("sku-a"),
    )
    assert raw.plan_id == "plan-1"


# ---------------------------------------------------------------------------
# 5. ChannelMediaUploadRecord 跨字段不变量
# ---------------------------------------------------------------------------


def test_upload_record_field_invariants() -> None:
    # PENDING 合法：无结果字段。
    pending = record("m-1")
    assert pending.status is ch.UploadStatus.PENDING
    assert pending.external_picture_id is None and pending.failure_kind is None
    assert pending.is_terminal is False
    # READY 必须携带外部 id；不得携带失败分类。
    ready = record(
        "m-1", status=ch.UploadStatus.READY, external_picture_id="PIC-m-1", updated_at=t(2)
    )
    assert ready.external_picture_id == "PIC-m-1"
    with pytest.raises(InvalidArgumentError) as exc:
        record("m-1", status=ch.UploadStatus.READY, updated_at=t(2))
    assert exc.value.details["reason"] == "ready_missing_external_id"
    with pytest.raises(InvalidArgumentError) as exc:
        record(
            "m-1",
            status=ch.UploadStatus.READY,
            external_picture_id="PIC-m-1",
            failure_kind=ch.UploadFailureKind.REJECTED,
            updated_at=t(2),
        )
    assert exc.value.details["reason"] == "ready_with_failure_kind"
    # FAILED 必须携带固定分类；不得携带外部 id。
    failed = record("m-1", status=ch.UploadStatus.FAILED, failure_kind=ch.UploadFailureKind.REJECTED)
    assert failed.failure_kind is ch.UploadFailureKind.REJECTED
    with pytest.raises(InvalidArgumentError) as exc:
        record("m-1", status=ch.UploadStatus.FAILED)
    assert exc.value.details["reason"] == "failed_without_kind"
    with pytest.raises(InvalidArgumentError) as exc:
        record(
            "m-1",
            status=ch.UploadStatus.FAILED,
            failure_kind=ch.UploadFailureKind.REJECTED,
            external_picture_id="PIC-m-1",
        )
    assert exc.value.details["reason"] == "failed_with_external_id"
    # UNKNOWN 无结果字段。
    unknown = record("m-1", status=ch.UploadStatus.UNKNOWN)
    assert unknown.external_picture_id is None and unknown.failure_kind is None
    with pytest.raises(InvalidArgumentError) as exc:
        record("m-1", status=ch.UploadStatus.UNKNOWN, external_picture_id="PIC-m-1")
    assert exc.value.details["reason"] == "result_without_ready"


def test_upload_record_identity_and_timestamps() -> None:
    with pytest.raises(InvalidArgumentError):
        record("m-1", upload_id="")
    with pytest.raises(InvalidArgumentError):
        record("m-1", account="acct with space")
    with pytest.raises(InvalidArgumentError):
        record("m-1", sha256="bad")
    with pytest.raises(InvalidArgumentError):
        record("m-1", status="uploading")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        record("m-1", failure_kind="bad_kind")  # type: ignore[arg-type]
    # 时间轴：updated_at 不得早于 created_at；naive datetime 属编程错误。
    with pytest.raises(InvalidArgumentError) as exc:
        record("m-1", created_at=t(5), updated_at=t(1))
    assert exc.value.details["reason"] == "timeline_reversed"
    with pytest.raises(ValueError):
        record("m-1", created_at=dt.datetime(2026, 1, 1))  # type: ignore[arg-type]


def test_upload_record_public_output_and_repr_are_safe() -> None:
    ready = record(
        "m-1", status=ch.UploadStatus.READY, external_picture_id="PIC-m-1", updated_at=t(2)
    )
    public = ready.to_public()
    assert public["status"] == "ready"
    assert public["external_picture_id"] == "PIC-m-1"
    assert public["sha256"] == sha_of("m-1")
    assert public["created_at"] == "2026-01-01T00:00:01+00:00"
    text = repr(ready)
    assert "secret" not in text.lower() and "Bearer" not in text
    assert "/var/" not in text and ".env" not in text


# ---------------------------------------------------------------------------
# 6. 状态机：PENDING → READY/FAILED/UNKNOWN；终态不可改写；等内容幂等
# ---------------------------------------------------------------------------


def test_upload_status_transition_truth_table() -> None:
    assert ch.upload_can_transition(ch.UploadStatus.PENDING, ch.UploadStatus.READY)
    assert ch.upload_can_transition(ch.UploadStatus.PENDING, ch.UploadStatus.FAILED)
    assert ch.upload_can_transition(ch.UploadStatus.PENDING, ch.UploadStatus.UNKNOWN)
    for source in ch.UploadStatus:
        for target in ch.UploadStatus:
            if source is ch.UploadStatus.PENDING and target is not ch.UploadStatus.PENDING:
                continue
            assert not ch.upload_can_transition(source, target)
    with pytest.raises(InvalidArgumentError):
        ch.upload_can_transition("pending", "retrying")


def test_mark_ready_failed_unknown_transitions() -> None:
    base = record("m-1")
    ready = base.mark_ready(external_picture_id="PIC-m-1", at=t(5))
    assert ready.status is ch.UploadStatus.READY
    assert ready.external_picture_id == "PIC-m-1"
    assert ready.updated_at == t(5)
    assert base.status is ch.UploadStatus.PENDING  # 原实例不变
    assert base.updated_at == t(1)

    failed = base.mark_failed(kind=ch.UploadFailureKind.REJECTED, at=t(5))
    assert failed.status is ch.UploadStatus.FAILED
    assert failed.failure_kind is ch.UploadFailureKind.REJECTED

    unknown = base.mark_unknown(at=t(5))
    assert unknown.status is ch.UploadStatus.UNKNOWN
    assert unknown.external_picture_id is None

    for settled in (ready, failed, unknown):
        assert settled.is_terminal


def test_terminal_records_cannot_be_rewritten() -> None:
    ready = record("m-1", status=ch.UploadStatus.READY, external_picture_id="PIC-m-1").mark_ready(
        external_picture_id="PIC-m-1", at=t(9)
    )
    # 终态改写（换状态或换内容）一律 fail-closed。
    with pytest.raises(ConflictError) as exc:
        ready.mark_failed(kind=ch.UploadFailureKind.REJECTED, at=t(9))
    assert exc.value.details["reason"] == "terminal_immutable"
    with pytest.raises(ConflictError):
        ready.mark_unknown(at=t(9))
    with pytest.raises(ConflictError) as exc:
        ready.mark_ready(external_picture_id="PIC-other", at=t(9))
    assert exc.value.details["reason"] == "content_drift"
    failed = record("m-1", status=ch.UploadStatus.FAILED, failure_kind=ch.UploadFailureKind.REJECTED)
    with pytest.raises(ConflictError) as exc:
        failed.mark_failed(kind=ch.UploadFailureKind.CHANNEL_ERROR, at=t(9))
    assert exc.value.details["reason"] == "content_drift"


def test_terminal_equal_content_repeat_is_idempotent() -> None:
    pending = record("m-1")
    ready_once = pending.mark_ready(external_picture_id="PIC-m-1", at=t(5))
    ready_again = ready_once.mark_ready(external_picture_id="PIC-m-1", at=t(9))
    assert ready_again is ready_once  # 等内容幂等：返回原实例、不改写
    assert ready_again.updated_at == t(5)
    failed_once = pending.mark_failed(kind=ch.UploadFailureKind.INVALID_MEDIA, at=t(5))
    assert failed_once.mark_failed(kind=ch.UploadFailureKind.INVALID_MEDIA, at=t(9)) is failed_once
    unknown_once = pending.mark_unknown(at=t(5))
    assert unknown_once.mark_unknown(at=t(9)) is unknown_once


def test_mark_ready_cleans_external_id() -> None:
    pending = record("m-1")
    assert pending.mark_ready(external_picture_id=" MLU-1 ").external_picture_id == "MLU-1"
    with pytest.raises(InvalidArgumentError):
        pending.mark_ready(external_picture_id="")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        pending.mark_ready(external_picture_id="bad id")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 7. MediaUploadOutcome
# ---------------------------------------------------------------------------


def test_media_upload_outcome_terminal_only() -> None:
    ready = ch.MediaUploadOutcome(status=ch.UploadStatus.READY, external_picture_id="PIC-m-1")
    assert ready.external_picture_id == "PIC-m-1"
    failed = ch.MediaUploadOutcome(
        status=ch.UploadStatus.FAILED, failure_kind=ch.UploadFailureKind.CHANNEL_ERROR
    )
    assert failed.failure_kind is ch.UploadFailureKind.CHANNEL_ERROR
    unknown = ch.MediaUploadOutcome(status=ch.UploadStatus.UNKNOWN)
    assert unknown.status is ch.UploadStatus.UNKNOWN
    with pytest.raises(InvalidArgumentError) as exc:
        ch.MediaUploadOutcome(status=ch.UploadStatus.PENDING)
    assert exc.value.details["reason"] == "outcome_not_terminal"
    with pytest.raises(InvalidArgumentError):
        ch.MediaUploadOutcome(status=ch.UploadStatus.READY)
    with pytest.raises(InvalidArgumentError):
        ch.MediaUploadOutcome(
            status=ch.UploadStatus.READY,
            external_picture_id="PIC-m-1",
            failure_kind=ch.UploadFailureKind.REJECTED,
        )
    with pytest.raises(InvalidArgumentError):
        ch.MediaUploadOutcome(
            status=ch.UploadStatus.UNKNOWN, external_picture_id="PIC-m-1"
        )


# ---------------------------------------------------------------------------
# 8. Port 面：claim CAS → 锁外上传一次 → settle CAS → READY 缓存复用
# ---------------------------------------------------------------------------


class _FakeSelectionResolver:
    def __init__(self, selection: ch.PlanMediaSelection) -> None:
        self._selection = selection

    def resolve_media_selection(self, plan: ch.ListingPlan) -> ch.PlanMediaSelection:
        return self._selection


class _FakeMediaUploader:
    def upload(
        self,
        *,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> ch.MediaUploadOutcome:
        return ch.MediaUploadOutcome(
            status=ch.UploadStatus.READY, external_picture_id=f"PIC-{media_id}"
        )


class _FakeUploadRepository:
    """按 Port docstring 语义的最小内存实现（测试专用；仅验证面可表达）。"""

    def __init__(self) -> None:
        self._by_upload: dict[str, ch.ChannelMediaUploadRecord] = {}
        self._by_content: dict[tuple[str, str], ch.ChannelMediaUploadRecord] = {}

    def _store(self, item: ch.ChannelMediaUploadRecord) -> ch.ChannelMediaUploadRecord:
        self._by_upload[item.upload_id] = item
        self._by_content[(item.channel_account_key, item.sha256)] = item
        return item

    def claim(
        self,
        *,
        upload_id: str,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> ch.ChannelMediaUploadRecord:
        existing = self._by_content.get((channel_account_key, sha256))
        if existing is None:
            return self._store(
                record(
                    media_id=media_id,
                    upload_id=upload_id,
                    account=channel_account_key,
                    sha256=sha256,
                )
            )
        if existing.media_id != media_id:
            raise ConflictError(
                "claim content drift",
                details={"field": "media_id", "reason": "claim_content_drift"},
            )
        if existing.is_terminal and existing.status is not ch.UploadStatus.READY:
            # FAILED/UNKNOWN：可能已尝试/已发送，禁止自动重试。
            raise ConflictError(
                "automatic retry is forbidden after a failed or unknown upload",
                details={"field": "status", "reason": "terminal_blocks_retry"},
            )
        return existing  # PENDING（幂等）或 READY（缓存复用）

    def settle(
        self,
        *,
        upload_id: str,
        status: ch.UploadStatus,
        external_picture_id: str | None = None,
        failure_kind: ch.UploadFailureKind | None = None,
    ) -> ch.ChannelMediaUploadRecord:
        current = self._by_upload[upload_id]
        if status is ch.UploadStatus.READY:
            updated = current.mark_ready(
                external_picture_id=external_picture_id, at=t(9)
            )  # type: ignore[arg-type]
        elif status is ch.UploadStatus.FAILED:
            updated = current.mark_failed(kind=failure_kind, at=t(9))  # type: ignore[arg-type]
        else:
            updated = current.mark_unknown(at=t(9))
        return self._store(updated)

    def find_ready(
        self,
        *,
        channel_account_key: str,
        sha256: str,
    ) -> ch.ChannelMediaUploadRecord | None:
        item = self._by_content.get((channel_account_key, sha256))
        if item is not None and item.status is ch.UploadStatus.READY:
            return item
        return None

    def find_content(
        self,
        *,
        channel_account_key: str,
        sha256: str,
    ) -> ch.ChannelMediaUploadRecord | None:
        """按内容键读取任意状态记录（S7-01k 只读；无记录 → None）。"""
        return self._by_content.get((channel_account_key, sha256))


def test_media_preparation_ports_are_runtime_checkable() -> None:
    plan_a = make_plan("sku-a")
    selection = ch.build_media_selection(plan=plan_a, assets=assets_for_skus("sku-a"))
    resolver = _FakeSelectionResolver(selection)
    uploader = _FakeMediaUploader()
    repo = _FakeUploadRepository()
    assert isinstance(resolver, ch.PlanMediaSelectionResolver)
    assert isinstance(uploader, ch.ChannelMediaUploader)
    assert isinstance(repo, ch.ChannelMediaUploadRepository)
    resolved = resolver.resolve_media_selection(plan_a)
    assert resolved == selection
    # 缺少方法的对象不通过 runtime check（fail-closed 的组合前提）。
    class _MissingSettle:  # noqa: D401 - 测试占位
        def claim(self, **_: object) -> object:  # type: ignore[empty-body]
            raise NotImplementedError

    assert not isinstance(_MissingSettle(), ch.ChannelMediaUploadRepository)

    class _MissingFindContent:  # noqa: D401 - S7-01k 只读查询为 Port 必带方法
        def claim(self, **_: object) -> object:  # type: ignore[empty-body]
            raise NotImplementedError

        def settle(self, **_: object) -> object:  # type: ignore[empty-body]
            raise NotImplementedError

        def find_ready(self, **_: object) -> object:  # type: ignore[empty-body]
            raise NotImplementedError

    assert not isinstance(_MissingFindContent(), ch.ChannelMediaUploadRepository)


def test_claim_settle_flow_upload_once_and_reuse_ready_cache() -> None:
    repo = _FakeUploadRepository()
    uploader = _FakeMediaUploader()
    media = "m-sku-a-hero"
    content_sha = sha_of(media)
    # 1) IO 前原子 claim → 唯一 PENDING。
    claimed = repo.claim(
        upload_id="upl-1", channel_account_key=ACCOUNT, media_id=media, sha256=content_sha
    )
    assert claimed.status is ch.UploadStatus.PENDING
    # 同内容并发再 claim → 幂等返回同一 PENDING（不会出现第二行）。
    second = repo.claim(
        upload_id="upl-1b", channel_account_key=ACCOUNT, media_id=media, sha256=content_sha
    )
    assert second is claimed
    # 2) 锁外上传一次。
    outcome = uploader.upload(channel_account_key=ACCOUNT, media_id=media, sha256=content_sha)
    assert outcome.status is ch.UploadStatus.READY
    # 3) CAS 落终态。
    ready = repo.settle(
        upload_id="upl-1",
        status=outcome.status,
        external_picture_id=outcome.external_picture_id,
    )
    assert ready.status is ch.UploadStatus.READY
    # 4) READY 缓存按 (channel_account_key, sha256) 复用：find_ready 命中、claim 返回 READY。
    assert repo.find_ready(channel_account_key=ACCOUNT, sha256=content_sha) is ready
    reused = repo.claim(
        upload_id="upl-2", channel_account_key=ACCOUNT, media_id=media, sha256=content_sha
    )
    assert reused is ready
    # 5) settle 重试（等内容）幂等；内容漂移 fail-closed。
    assert (
        repo.settle(
            upload_id="upl-1",
            status=ch.UploadStatus.READY,
            external_picture_id=outcome.external_picture_id,
        )
        is ready
    )
    with pytest.raises(ConflictError):
        repo.settle(
            upload_id="upl-1",
            status=ch.UploadStatus.READY,
            external_picture_id="PIC-drifted",
        )


# ---------------------------------------------------------------------------
# 9. compile_external_picture_mapping
# ---------------------------------------------------------------------------


def _mapping(
    plan: ch.ListingPlan,
    assets: list[ch.PlanMediaAssetRef],
    **records_over: object,
) -> tuple[ch.ExternalPictureMapping, ch.ListingPlan, dict[str, ch.ChannelMediaUploadRecord]]:
    selection = ch.build_media_selection(plan=plan, assets=assets)
    records = ready_records_for(assets)
    if records_over:
        records.update(records_over)  # type: ignore[arg-type]
    return (
        ch.compile_external_picture_mapping(plan=plan, selection=selection, upload_records=records),
        plan,
        records,
    )


def test_compile_hero_first_then_detail_ordinal_mapping() -> None:
    plan_a = make_plan("sku-a", "sku-b")
    mapping, _, _ = _mapping(plan_a, assets_for_skus("sku-a", "sku-b"))
    assert list(mapping.pictures_by_sku) == ["sku-a", "sku-b"]  # 计划 member 顺序
    assert mapping.pictures_for("sku-a") == (
        "PIC-m-sku-a-hero-0",
        "PIC-m-sku-a-detail-0",
        "PIC-m-sku-a-detail-1",
    )
    assert mapping.pictures_for("sku-b")[0] == "PIC-m-sku-b-hero-0"
    assert mapping.plan_id == "plan-1"
    assert mapping.channel_account_key == ACCOUNT
    assert mapping.source_revision_id == SOURCE_REVISION


def test_fixed_bundle_media_selection_and_mapping_use_sale_key_without_component_sku() -> None:
    member = ch.PlanMember(
        internal_sku=None, variant_key=None, price_clp=27990, publish_quantity=2,
        units_per_sale=3, sale_identity="bundle-7-v4",
        components=(BundleComponent("sku-blue-m", 2), BundleComponent("sku-red-s", 1)),
        packaging_kind="fixed_bundle", packaging_name="Pack mixto",
        hero_sha256="a" * 64, detail_sha256s=("b" * 64,),
    )
    plan = make_plan(
        members=(member,), listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        hero_version_refs=(), packaging_id="bundle-7", packaging_version=4,
    )
    assets = [
        asset(media_id="bundle-hero", role=ch.MediaRole.HERO, sale_key=member.sale_key),
        asset(media_id="bundle-detail", role=ch.MediaRole.DETAIL, sale_key=member.sale_key),
    ]

    selection = ch.build_media_selection(plan=plan, assets=assets)
    mapping = ch.compile_external_picture_mapping(
        plan=plan, selection=selection, upload_records=ready_records_for(assets),
    )

    assert selection.sale_keys == ("bundle-7-v4",)
    assert selection.skus == ()
    assert mapping.pictures_for_sale_key("bundle-7-v4") == (
        "PIC-bundle-hero", "PIC-bundle-detail",
    )
    assert all(asset.internal_sku is None for asset in selection.assets)


def test_compile_respects_detail_ordinal_order_even_when_given_shuffled() -> None:
    plan_a = make_plan("sku-a")
    assets = [
        asset("sku-a", role=ch.MediaRole.HERO, ordinal=0),
        asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=2),
        asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=0),
        asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=1),
    ]
    mapping, _, _ = _mapping(plan_a, assets)
    assert mapping.pictures_for("sku-a") == (
        "PIC-m-sku-a-hero-0",
        "PIC-m-sku-a-detail-0",
        "PIC-m-sku-a-detail-1",
        "PIC-m-sku-a-detail-2",
    )


def test_compile_blocks_on_plan_state() -> None:
    plan_a = make_plan("sku-a")
    assets = assets_for_skus("sku-a")
    stale = plan_a.mark_stale(reason="source_media_changed", at=t(2))
    with pytest.raises(InvalidStateError) as exc:
        _mapping(stale, assets)
    assert exc.value.details["reason"] == "plan_stale"
    # 取消的计划（终态）不可编译。
    payload = ch.freeze_payload(
        {"title": "x"}, payload_schema_version="mercado.publish.v1", frozen_at=t(2)
    )
    canceled = make_plan(
        "sku-a",
        status=ch.ListingPlanStatus.CANCELED,
        frozen_payload=payload,
        canceled_reason="duplicate",
        canceled_by="alice",
        canceled_at=t(2),
        updated_at=t(2),
    )
    with pytest.raises(InvalidStateError) as exc:
        _mapping(canceled, assets)
    assert exc.value.details["reason"] == "plan_not_ready"


def test_compile_blocks_on_selection_plan_drift() -> None:
    assets = assets_for_skus("sku-a", "sku-b")
    plan_a = make_plan("sku-a", "sku-b", plan_id="plan-1")
    selection = ch.build_media_selection(plan=plan_a, assets=assets)
    # 把 selection 换给另一个计划（身份漂移）。
    other_plan = make_plan("sku-a", "sku-b", plan_id="plan-9")
    with pytest.raises(InvalidStateError) as exc:
        ch.compile_external_picture_mapping(
            plan=other_plan,
            selection=selection,
            upload_records=ready_records_for(assets),
        )
    assert exc.value.details["reason"] == "selection_plan_mismatch"
    # 源 Revision 漂移。
    revision_drifted = make_plan("sku-a", "sku-b", source_revision_id="rev-other")
    with pytest.raises(InvalidStateError) as exc:
        ch.compile_external_picture_mapping(
            plan=revision_drifted,
            selection=selection,
            upload_records=ready_records_for(assets),
        )
    assert exc.value.details["reason"] == "selection_source_mismatch"
    # 账号漂移。
    account_drifted = make_plan("sku-a", "sku-b", account="ml-main-02")
    with pytest.raises(InvalidStateError) as exc:
        ch.compile_external_picture_mapping(
            plan=account_drifted,
            selection=selection,
            upload_records=ready_records_for(assets),
        )
    assert exc.value.details["reason"] == "selection_account_mismatch"


def test_compile_blocks_on_uncovered_selection() -> None:
    plan_a = make_plan("sku-a", "sku-b")
    # 直接构造只覆盖 sku-a 的 selection（绕过 build 覆盖校验也要被编译层拦截）。
    partial = ch.PlanMediaSelection(
        plan_id="plan-1",
        source_revision_id=SOURCE_REVISION,
        channel_account_key=ACCOUNT,
        assets=assets_for_skus("sku-a"),
    )
    with pytest.raises(InvalidStateError) as exc:
        ch.compile_external_picture_mapping(
            plan=plan_a, selection=partial, upload_records={}
        )
    assert exc.value.details["reason"] == "selection_missing_sku"
    extra = ch.PlanMediaSelection(
        plan_id="plan-1",
        source_revision_id=SOURCE_REVISION,
        channel_account_key=ACCOUNT,
        assets=assets_for_skus("sku-a", "sku-zz"),
    )
    with pytest.raises(InvalidStateError) as exc:
        ch.compile_external_picture_mapping(plan=plan_a, selection=extra, upload_records={})
    assert exc.value.details["reason"] == "selection_unknown_sku"


def test_compile_blocks_on_missing_upload_record() -> None:
    plan_a = make_plan("sku-a")
    assets = assets_for_skus("sku-a")
    selection = ch.build_media_selection(plan=plan_a, assets=assets)
    records = ready_records_for(assets)
    # 拿走其中一条 READY → 编译阻断（绝不返回部分映射）。
    del records[assets[-1].sha256]
    with pytest.raises(NotFoundError) as exc:
        ch.compile_external_picture_mapping(plan=plan_a, selection=selection, upload_records=records)
    assert exc.value.details["reason"] == "upload_record_not_found"
    # 映射值类型非法同样阻断。
    bad: dict[str, object] = dict(ready_records_for(assets))
    bad[assets[0].sha256] = "not-a-record"
    with pytest.raises(NotFoundError):
        ch.compile_external_picture_mapping(
            plan=plan_a, selection=selection, upload_records=bad
        )  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (ch.UploadStatus.PENDING, "upload_pending"),
        (ch.UploadStatus.FAILED, "upload_failed"),
        (ch.UploadStatus.UNKNOWN, "upload_unknown"),
    ],
)
def test_compile_blocks_on_non_ready_records(status: ch.UploadStatus, reason: str) -> None:
    plan_a = make_plan("sku-a")
    assets = assets_for_skus("sku-a")
    selection = ch.build_media_selection(plan=plan_a, assets=assets)
    records = ready_records_for(assets)
    target = assets[1]
    records[target.sha256] = record(
        media_id=target.media_id,
        upload_id="upl-pending",
        status=status,
        failure_kind=ch.UploadFailureKind.REJECTED if status is ch.UploadStatus.FAILED else None,
    )
    with pytest.raises(InvalidStateError) as exc:
        ch.compile_external_picture_mapping(plan=plan_a, selection=selection, upload_records=records)
    assert exc.value.details["reason"] == reason
    assert issubclass(InvalidStateError, CommerceOpsError)


def test_compile_blocks_on_record_drift() -> None:
    plan_a = make_plan("sku-a")
    assets = assets_for_skus("sku-a")
    selection = ch.build_media_selection(plan=plan_a, assets=assets)
    # 账号漂移：记录属于另一账号。
    records = ready_records_for(assets)
    drifted = record(
        media_id=assets[0].media_id,
        account="ml-main-02",
        status=ch.UploadStatus.READY,
        external_picture_id="PIC-x",
        updated_at=t(2),
    )
    records[assets[0].sha256] = drifted
    with pytest.raises(InvalidStateError) as exc:
        ch.compile_external_picture_mapping(plan=plan_a, selection=selection, upload_records=records)
    assert exc.value.details["reason"] == "account_drift"
    # 媒体漂移：同 sha 却指向另一 media_id 的记录。
    records = ready_records_for(assets)
    media_drifted = record(
        media_id="m-other",
        account=ACCOUNT,
        sha256=assets[0].sha256,
        status=ch.UploadStatus.READY,
        external_picture_id="PIC-x",
        updated_at=t(2),
    )
    records[assets[0].sha256] = media_drifted
    with pytest.raises(InvalidStateError) as exc:
        ch.compile_external_picture_mapping(plan=plan_a, selection=selection, upload_records=records)
    assert exc.value.details["reason"] == "media_drift"
    # 哈希漂移：记录内容哈希与素材不一致（同 media_id、异 sha）。
    records = ready_records_for(assets)
    hash_drifted = record(
        media_id=assets[0].media_id,
        account=ACCOUNT,
        sha256=sha_of("different-content"),
        status=ch.UploadStatus.READY,
        external_picture_id="PIC-x",
        updated_at=t(2),
    )
    records[assets[0].sha256] = hash_drifted
    with pytest.raises(InvalidStateError) as exc:
        ch.compile_external_picture_mapping(plan=plan_a, selection=selection, upload_records=records)
    assert exc.value.details["reason"] == "hash_drift"


def test_compile_never_returns_partial_publishable_mapping() -> None:
    # 一个 member 就绪、另一个 member 未就绪：整个编译失败，没有任何映射返回。
    plan_a = make_plan("sku-a", "sku-b")
    assets = assets_for_skus("sku-a", "sku-b")
    selection = ch.build_media_selection(plan=plan_a, assets=assets)
    records = ready_records_for(assets)
    records[assets_for_skus("sku-b")[0].sha256] = record(
        media_id="m-sku-b-hero", upload_id="upl-b-pending"
    )
    with pytest.raises(InvalidStateError):
        ch.compile_external_picture_mapping(plan=plan_a, selection=selection, upload_records=records)
    # 编译函数输入非法同样 fail-closed。
    with pytest.raises(InvalidArgumentError):
        ch.compile_external_picture_mapping(  # type: ignore[arg-type]
            plan="not-a-plan", selection=selection, upload_records={}
        )
    with pytest.raises(InvalidArgumentError):
        ch.compile_external_picture_mapping(
            plan=plan_a, selection="not-a-selection", upload_records={}  # type: ignore[arg-type]
        )
    with pytest.raises(InvalidArgumentError):
        ch.compile_external_picture_mapping(
            plan=plan_a, selection=selection, upload_records=[]
        )  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 10. ExternalPictureMapping 值对象
# ---------------------------------------------------------------------------


def test_external_picture_mapping_invariants() -> None:
    good = ch.ExternalPictureMapping(
        plan_id="plan-1",
        channel_account_key=ACCOUNT,
        source_revision_id=SOURCE_REVISION,
        pictures_by_sku={"sku-a": ("PIC-1", "PIC-2")},
    )
    assert dict(good.pictures_by_sku) == {"sku-a": ("PIC-1", "PIC-2")}
    assert good.pictures_for("sku-a") == ("PIC-1", "PIC-2")
    with pytest.raises(NotFoundError) as exc:
        good.pictures_for("sku-zz")
    assert exc.value.details["reason"] == "sku_not_covered"
    with pytest.raises(InvalidArgumentError):
        ch.ExternalPictureMapping(
            plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
            pictures_by_sku={},
        )
    with pytest.raises(InvalidArgumentError):
        ch.ExternalPictureMapping(
            plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
            pictures_by_sku={"sku-a": ()},
        )
    with pytest.raises(InvalidArgumentError):
        ch.ExternalPictureMapping(
            plan_id="plan-1", channel_account_key=ACCOUNT, source_revision_id=SOURCE_REVISION,
            pictures_by_sku={"sku a": ("PIC-1",)},
        )
    # 编译产物与手工构造值等价（可作为 composer 稳定输入）。
    plan_a = make_plan("sku-a")
    mapping, _, _ = _mapping(plan_a, assets_for_skus("sku-a"))
    assert dict(mapping.pictures_by_sku)["sku-a"][0] == "PIC-m-sku-a-hero-0"


# ---------------------------------------------------------------------------
# 11. ChannelMediaPreparationStatus（S7-01k 只读汇总 DTO）
# ---------------------------------------------------------------------------


def _status(
    plan: ch.ListingPlan,
    *,
    missing: int = 0,
    pending: int = 0,
    ready: int = 0,
    failed: int = 0,
    unknown: int = 0,
    mapping: ch.ExternalPictureMapping | None = None,
) -> ChannelMediaPreparationStatus:
    total = missing + pending + ready + failed + unknown
    return ChannelMediaPreparationStatus(
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        total=total,
        missing=missing,
        pending=pending,
        ready=ready,
        failed=failed,
        unknown=unknown,
        mapping=mapping,
    )


def test_preparation_status_all_ready_carries_full_mapping() -> None:
    plan = make_plan("sku-a", "sku-b")
    assets = assets_for_skus("sku-a", "sku-b")
    selection = ch.build_media_selection(plan=plan, assets=assets)
    mapping = ch.compile_external_picture_mapping(
        plan=plan, selection=selection, upload_records=ready_records_for(assets)
    )
    status = _status(plan, ready=len(assets), mapping=mapping)
    assert status.overall_ready is True
    assert status.mapping is mapping
    assert status.total == len(assets)
    assert dict(status.counts) == {
        "missing": 0,
        "pending": 0,
        "ready": len(assets),
        "failed": 0,
        "unknown": 0,
    }
    public = status.to_public()
    assert public["overall_ready"] is True
    # 公开输出只含固定计数键与身份/布尔：不回显 media/hash/外部 id/映射。
    assert set(public) == {
        "plan_id",
        "source_revision_id",
        "channel_account_key",
        "total",
        "missing",
        "pending",
        "ready",
        "failed",
        "unknown",
        "overall_ready",
        "retry_token",
        "retryable_failed",
    }
    assert all(isinstance(public[name], int) for name in ("total", "missing", "ready"))


def test_preparation_status_not_ready_has_no_mapping() -> None:
    plan = make_plan("sku-a")
    # 未全部就绪（缺一、一张在途）→ overall_ready False、mapping 恒 None。
    for status in (
        _status(plan, missing=1, ready=2),
        _status(plan, pending=1, ready=2),
        _status(plan, failed=1, ready=2),
        _status(plan, unknown=1, ready=2),
    ):
        assert status.overall_ready is False
        assert status.mapping is None
    # 全是进行中/失败/未知也绝不 READY。
    assert _status(plan, pending=3).overall_ready is False
    assert _status(plan, failed=3).overall_ready is False
    assert _status(plan, unknown=3).overall_ready is False
    assert _status(plan, missing=3).overall_ready is False


def test_preparation_status_counts_invariants() -> None:
    plan = make_plan("sku-a")
    # total 必须等于五类计数之和（防止漏计/重复计）。
    with pytest.raises(InvalidArgumentError) as exc:
        ChannelMediaPreparationStatus(
            plan_id=plan.plan_id,
            source_revision_id=plan.source_revision_id,
            channel_account_key=plan.channel_account_key,
            total=4,
            missing=1,
            pending=0,
            ready=2,
            failed=0,
            unknown=0,
        )
    assert exc.value.details["reason"] == "count_mismatch"
    # 计数必须是严格非负 int（bool/float/负数拒绝）。
    for overrides in (
        {"ready": -1},
        {"ready": 1.5},
        {"pending": True},
        {"missing": "1"},
    ):
        kwargs = {
            "plan_id": "plan-1",
            "source_revision_id": SOURCE_REVISION,
            "channel_account_key": ACCOUNT,
            "total": 1,
            "missing": 0,
            "pending": 0,
            "ready": 0,
            "failed": 0,
            "unknown": 0,
        }
        kwargs.update(overrides)
        with pytest.raises(InvalidArgumentError):
            ChannelMediaPreparationStatus(**kwargs)  # type: ignore[arg-type]


def test_preparation_status_mapping_correlation_fail_closed() -> None:
    plan = make_plan("sku-a")
    assets = assets_for_skus("sku-a")
    selection = ch.build_media_selection(plan=plan, assets=assets)
    mapping = ch.compile_external_picture_mapping(
        plan=plan, selection=selection, upload_records=ready_records_for(assets)
    )
    # 全部 READY 却未携带编译映射 → 结构不一致（门禁不可信），fail-closed。
    with pytest.raises(InvalidArgumentError) as exc:
        _status(plan, ready=len(assets))
    assert exc.value.details["reason"] == "ready_without_mapping"
    # 未全部 READY 却携带编译映射 → 绝不暴露部分映射。
    with pytest.raises(InvalidArgumentError) as exc:
        _status(plan, missing=1, ready=len(assets) - 1, mapping=mapping)
    assert exc.value.details["reason"] == "mapping_without_ready"
    # mapping 类型漂移。
    with pytest.raises(InvalidArgumentError) as exc:
        _status(plan, ready=len(assets), mapping="not-a-mapping")  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "invalid_type"


def test_preparation_status_rejects_foreign_mapping_identity() -> None:
    plan = make_plan("sku-a")
    assets = assets_for_skus("sku-a")
    selection = ch.build_media_selection(plan=plan, assets=assets)
    foreign_plan = make_plan("sku-a", plan_id="plan-9", account="ml-main-02")
    foreign = ch.compile_external_picture_mapping(
        plan=foreign_plan,
        selection=ch.build_media_selection(plan=foreign_plan, assets=assets),
        upload_records=ready_records_for(assets, account="ml-main-02"),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        _status(plan, ready=len(assets), mapping=foreign)
    assert exc.value.details["reason"] == "mapping_identity_mismatch"


def test_preparation_status_is_frozen_and_identity_cleaned() -> None:
    plan = make_plan("sku-a")
    status = _status(plan, missing=1, ready=2)
    with pytest.raises(FrozenInstanceError):
        status.missing = 0  # type: ignore[misc]
    # 身份字段清洗（与既有合同 DTO 一致）。
    raw = ChannelMediaPreparationStatus(
        plan_id=" plan-1 ",
        source_revision_id=SOURCE_REVISION,
        channel_account_key=ACCOUNT,
        total=0,
        missing=0,
        pending=0,
        ready=0,
        failed=0,
        unknown=0,
    )
    assert raw.plan_id == "plan-1"
    assert raw.overall_ready is False


def test_preparation_status_public_output_never_echoes_media_identity() -> None:
    plan = make_plan("sku-a")
    assets = assets_for_skus("sku-a")
    selection = ch.build_media_selection(plan=plan, assets=assets)
    mapping = ch.compile_external_picture_mapping(
        plan=plan, selection=selection, upload_records=ready_records_for(assets)
    )
    status = _status(plan, ready=len(assets), mapping=mapping)
    public = status.to_public()
    text = str(public)
    # 公开结构与 repr 不含 media_id/sha/外部 picture id/失败分类等业务身份回显。
    for asset in assets:
        assert asset.media_id not in text
        assert asset.sha256 not in text
        assert f"PIC-{asset.media_id}" not in text
    assert "m-sku-a-hero-0" not in text
    assert "external" not in text and "failure" not in text and "picture_id" not in text
    assert "mapping" not in text
