"""S4-01b 主图版本纯 Application 领域状态机测试（application/media/hero.py）。

覆盖（全部为内存对象，零 IO；不读取正式 data root / workspace / state /
secrets / 日志 / 媒体）：

- 公共导出：``HeroVersion`` / ``HeroVersionStatus`` 从 ``application.media``
  公共面导出；导入纪律（AST）：hero.py 只允许标准库 +
  ``application.contracts`` + ``application.product.hero``；不导入
  infrastructure / adapters / cli / web / intake / sqlite / os / io / 网络。
- 状态机精确三值 ``DRAFT/READY/ARCHIVED``（机器值 draft/ready/archived，对齐
  SQLite ``hero_versions.status``）；不存在 active/current/default 状态，也没有
  激活/切换/设默认/取消归档/回退函数。
- 复用 Stage 3 权威规则：版本名 V2 10.3 校验与 ``name_key`` ``casefold()``
  派生直接来自 ``application.product.hero``（不复制）；绑定直接使用
  ``HeroVersionBinding``（``variant_id`` + 64 位小写 sha256）。
- 构造：默认 DRAFT、可不完整（空/部分 bindings）；identity token、时间
  （timezone-aware → UTC 规范化、updated_at>=created_at）、状态成员、绑定形状/
  唯一/确定性顺序（variant_id 升序）fail-closed；同 Product 名称大小写不同在纯
  领域内不构成冲突（唯一性属后续 Repository）。
- DRAFT 编辑：改名、每 Variant 单条绑定设置/替换/移除（移除缺省 = 幂等无操作）
  返回新实例；READY/ARCHIVED 原地改名/改绑定一律 ``InvalidStateError``。
- ``promote``：调用方显式提供活动 variant_id 集合且要求**恰好全量覆盖**；空集合
  （有效 Product 至少一个活动 Variant，空集合不能产生 READY）、缺失/多余绑定、
  重复项、非法集合全部 fail-closed；失败不改原 DRAFT。
- ``archive``：READY 唯一后继；归档保留绑定（整理状态非渠道禁用）；DRAFT/
  ARCHIVED 归档拒绝；无回退。
- ``clone``：READY/ARCHIVED 克隆为新 DRAFT（新 version_id/名称/创建者/时间；
  复用绑定不复制媒体 Blob）；DRAFT 克隆拒绝。
- 覆盖派生：``covers_variant`` / ``coverage_gap`` 只读派生；新增 Variant 后旧
  READY 的兼容性由缺口检查得出且不修改历史版本。
- 对象不可变（frozen；写入抛 FrozenInstanceError）；``repr`` 恒为
  ``<redacted>``；公开错误不回显版本名/actor/variant_id/SHA/身份/时间正文。
- 输入不变性：迁移与失败路径都不修改原快照与输入绑定对象。

本文件只用内存对象与模块源码 AST 静态检查，不做任何 IO。
"""

from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import json
from pathlib import Path

import pytest

from commerce_ops.application.contracts import (
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.media import HeroVersion, HeroVersionStatus
from commerce_ops.application.media.hero import (
    _REASON_ARCHIVE_REQUIRES_READY,
    _REASON_CLONE_REQUIRES_TERMINAL,
    _REASON_DUPLICATE_VARIANT,
    _REASON_EDIT_REQUIRES_DRAFT,
    _REASON_EMPTY_ACTIVE_VARIANTS,
    _REASON_EXTRA_BINDING,
    _REASON_INVALID_DATETIME,
    _REASON_INVALID_TIMELINE,
    _REASON_MISSING_BINDING,
    _REASON_PROMOTE_REQUIRES_DRAFT,
    _REASON_RENAME_REQUIRES_DRAFT,
)
from commerce_ops.application.product import HeroVersionBinding
from commerce_ops.application.product.hero import (
    _REASON_HERO_VERSION_NAME_INVALID,
    derive_hero_version_name_key,
    require_hero_version_name,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_HERO_PATH = _SRC / "commerce_ops" / "application" / "media" / "hero.py"

UTC = dt.timezone.utc
PLUS8 = dt.timezone(dt.timedelta(hours=8))
MINUS5 = dt.timezone(dt.timedelta(hours=-5))
T0 = dt.datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)


def sha(tag: int) -> str:
    """唯一小写 sha256 标签（tag 0..9 → '0X' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def binding(variant_id: str = "v1", tag: int = 1) -> HeroVersionBinding:
    return HeroVersionBinding(variant_id=variant_id, sha256=sha(tag))


def _not_echoed(value: object, error: Exception) -> bool:
    """公开错误不回显给定输入值（非字符串/空串天然不可能被 echo）。"""
    if not isinstance(value, str) or not value:
        return True
    return value not in json.dumps(error.to_public(), ensure_ascii=False)


def draft(
    *,
    hero_version_id: str = "hero-9001",
    product_key: str = "calzas-rojas",
    version_name: str = "首版主图",
    bindings: tuple[HeroVersionBinding, ...] = (),
    created_by: str = "alice",
    created_at: dt.datetime = T0,
    status: HeroVersionStatus = HeroVersionStatus.DRAFT,
    updated_at: dt.datetime | None = None,
) -> HeroVersion:
    return HeroVersion(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,
        bindings=bindings,
        created_by=created_by,
        created_at=created_at,
        status=status,
        updated_at=updated_at,
    )


def ready_v12() -> HeroVersion:
    """覆盖 v1/v2 的 READY 版本（经 promote 的规范路径）。"""
    return draft(
        bindings=(binding("v1", 1), binding("v2", 2)),
        updated_at=T0,
    ).promote(active_variant_ids=["v1", "v2"], at=T0)


# ================================================================ 公共导出与纪律


def test_media_public_surface_exports_hero_domain() -> None:
    import commerce_ops.application.media as media_pkg

    expected = {"HeroVersion", "HeroVersionStatus"}
    assert expected == set(media_pkg.__all__)
    for name in expected:
        assert getattr(media_pkg, name) is getattr(
            __import__("commerce_ops.application.media.hero", fromlist=[name]),
            name,
        )


def test_hero_module_imports_only_stdlib_contracts_and_stage3_hero() -> None:
    """AST 导入审计：hero.py 只允许标准库、application.contracts 与
    application.product.hero（复用 Stage 3 规则）；不得导入 infrastructure /
    adapters / cli / web / intake / product.apply / product.sku / sqlite / os /
    io / pathlib / 网络库。"""
    tree = ast.parse(_HERO_PATH.read_text(encoding="utf-8"),
                     filename=str(_HERO_PATH))
    resolved: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                resolved.append(node.module or "")
    forbidden_prefixes = (
        "commerce_ops.infrastructure",
        "commerce_ops.adapters",
        "commerce_ops.cli",
        "commerce_ops.web",
        "commerce_ops.application.intake",
        "commerce_ops.application.product.apply",
        "commerce_ops.application.product.sku",
        "sqlite",
        "os",
        "pathlib",
        "io",
        "socket",
        "http",
        "urllib",
        "subprocess",
        "requests",
    )
    for name in resolved:
        lowered = name.lower()
        assert not lowered.startswith(forbidden_prefixes), \
            f"forbidden import: {name}"
    allowed_commerce_ops = {
        "commerce_ops.application.contracts",
        "commerce_ops.application.product.hero",
    }
    for name in resolved:
        if name.startswith("commerce_ops"):
            assert name in allowed_commerce_ops, f"unexpected import: {name}"
        elif "." in name:
            raise AssertionError(f"unexpected third-party import: {name}")
    assert any(name.startswith("commerce_ops") for name in resolved)


def test_hero_module_does_not_pull_heavy_packages() -> None:
    import importlib
    import sys

    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.media.hero")
    newly_loaded = sorted(set(sys.modules) - before)
    for name in newly_loaded:
        assert not name.startswith("commerce_ops.infrastructure"), name
        assert not name.startswith("commerce_ops.adapters"), name
        assert not name.startswith("commerce_ops.web"), name
        assert not name.startswith("commerce_ops.cli"), name
        assert not name.startswith("commerce_ops.application.intake"), name


# ================================================================ 状态枚举与机器边界


def test_status_exactly_three_members_with_stable_machine_values() -> None:
    assert list(HeroVersionStatus) == [
        HeroVersionStatus.DRAFT,
        HeroVersionStatus.READY,
        HeroVersionStatus.ARCHIVED,
    ]
    assert HeroVersionStatus.DRAFT.value == "draft"
    assert HeroVersionStatus.READY.value == "ready"
    assert HeroVersionStatus.ARCHIVED.value == "archived"
    # 不存在 active/current/default 状态成员。
    assert {member.name for member in HeroVersionStatus} == {
        "DRAFT", "READY", "ARCHIVED"}


def test_no_active_current_default_or_switch_api() -> None:
    """无激活/切换/设默认/回退函数；ARCHIVED 无取消归档路径。"""
    forbidden = {
        "activate", "switch", "make_current", "set_current", "set_default",
        "deactivate", "unarchive", "rollback", "demote", "reactivate",
    }
    for name in forbidden:
        assert not hasattr(HeroVersion, name), name
        assert not hasattr(HeroVersionStatus, name), name


# ================================================================ 构造校验


def test_draft_default_status_and_derived_name_key() -> None:
    item = draft(version_name="Primera-Versión-Hero",
                 bindings=(binding("v2", 2), binding("v1", 1)),
                 updated_at=T0)
    assert item.status is HeroVersionStatus.DRAFT
    assert item.hero_version_id == "hero-9001"
    assert item.product_key == "calzas-rojas"
    assert item.version_name == "Primera-Versión-Hero"
    # name_key 直接复用 application.product.hero 的派生，不复制算法。
    assert item.name_key == derive_hero_version_name_key("Primera-Versión-Hero")
    assert item.name_key == "primera-versión-hero"
    assert item.created_by == "alice"
    assert item.created_at == T0
    assert item.updated_at == T0  # 未提供时 = created_at
    text = repr(item)
    assert "Primera-Versión-Hero" not in text
    assert "hero-9001" not in text
    assert "alice" not in text
    assert "<redacted>" in text


def test_bindings_canonical_order_deterministic_and_unique() -> None:
    """绑定顺序确定（variant_id 升序）且 variant_id 唯一；输入顺序无关。"""
    unordered = (binding("v3", 3), binding("v1", 1), binding("v2", 2))
    first = draft(bindings=unordered, updated_at=T0)
    second = draft(bindings=tuple(reversed(unordered)), updated_at=T0)
    assert [(b.variant_id, b.sha256) for b in first.bindings] == [
        ("v1", sha(1)), ("v2", sha(2)), ("v3", sha(3))]
    assert first == second
    assert hash(first) == hash(second)
    # 重复 variant_id（不同 sha）fail-closed。
    with pytest.raises(InvalidArgumentError) as exc:
        draft(bindings=(binding("v1", 1), binding("v1", 2)), updated_at=T0)
    assert exc.value.details == {"field": "bindings",
                                 "reason": _REASON_DUPLICATE_VARIANT}


def test_identity_fields_rejected_stably() -> None:
    for field_name in ("hero_version_id", "product_key", "created_by"):
        for value, reason in [("", "empty"), ("   ", "empty"),
                              (None, "invalid_type"), (42, "invalid_type"),
                              ("x\n1", "control_characters"),
                              ("x\x00y", "control_characters")]:
            kwargs = {"bindings": (), "created_by": "alice",
                      "created_at": T0, "updated_at": T0}
            kwargs[field_name] = value
            with pytest.raises(InvalidArgumentError) as exc:
                draft(**kwargs)  # type: ignore[arg-type]
            assert exc.value.details["field"] == field_name
            assert exc.value.details["reason"] == reason
            assert _not_echoed(value, exc.value)


def test_version_name_rule_reused_from_stage3() -> None:
    """版本名 V2 10.3 规则直接复用 application.product.hero 公开校验。"""
    require_hero_version_name("A-1_b")
    valid_names = ["首版主图", "Primera-Versión-Hero", "Cóndor123",
                   "A", "1", "-", "_", "首版主图一二三四五六七八九十"]
    for name in valid_names:
        item = draft(version_name=name, updated_at=T0)
        assert item.name_key == name.casefold()

    invalid_names = ["", " 首版", "首版 ", "首 版", "首版\t主图", "首版\n主图",
                     "首版\u00a0主图", "主图！", "Hero-V1!", "😀", "AB CD",
                     "a" * 61]
    for name in invalid_names:
        with pytest.raises(InvalidArgumentError) as exc:
            draft(version_name=name)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "version_name"
        assert exc.value.details["reason"] == _REASON_HERO_VERSION_NAME_INVALID
        assert _not_echoed(name, exc.value)


def test_name_key_is_never_driftable_and_equals_casefold() -> None:
    item = draft(version_name="Héroe-V1", updated_at=T0)
    assert item.name_key == "Héroe-V1".casefold()
    assert item.name_key == derive_hero_version_name_key(item.version_name)


def test_same_product_case_insensitive_names_not_enforced_in_domain() -> None:
    """单 Product 内名称不区分大小写唯一属后续 Repository，纯领域不扫描冲突。"""
    first = draft(version_name="Hero-V1", product_key="calzas-rojas",
                  updated_at=T0)
    second = draft(version_name="hero-v1", product_key="calzas-rojas",
                   updated_at=T0)
    # casefold 后 name_key 相同，但纯领域不持有/不扫描外部集合，构造不报错。
    assert first.name_key == second.name_key
    assert derive_hero_version_name_key(first.version_name) \
        == derive_hero_version_name_key(second.version_name)


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        (T0, T0),
        (dt.datetime(2026, 9, 5, 16, 0, 0, tzinfo=PLUS8), T0),
        (dt.datetime(2026, 9, 5, 3, 0, 0, tzinfo=MINUS5), T0),
    ],
)
def test_created_at_normalized_to_utc(created_at: dt.datetime,
                                      expected: dt.datetime) -> None:
    item = draft(created_at=created_at, updated_at=created_at)
    assert item.created_at == expected
    assert item.created_at.tzinfo is UTC
    assert item.created_at.utcoffset() == dt.timedelta(0)


def test_times_must_be_aware_and_updated_not_before_created() -> None:
    naive = dt.datetime(2026, 9, 5, 8, 0, 0)
    for value in (naive, "2026-09-05T08:00:00+00:00", None):
        with pytest.raises(InvalidArgumentError) as exc:
            draft(created_at=value)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "created_at"
        assert exc.value.details["reason"] == _REASON_INVALID_DATETIME
        assert _not_echoed(value, exc.value)
    with pytest.raises(InvalidArgumentError) as exc:
        draft(updated_at=naive)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "updated_at"
    assert exc.value.details["reason"] == _REASON_INVALID_DATETIME
    with pytest.raises(InvalidArgumentError) as exc:
        draft(created_at=T0, updated_at=T0 - dt.timedelta(seconds=1))
    assert exc.value.details["field"] == "updated_at"
    assert exc.value.details["reason"] == _REASON_INVALID_TIMELINE


@pytest.mark.parametrize("value", ["draft", "ready", "READY", None, 7])
def test_status_must_be_enum_member(value: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        draft(status=value)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "status"
    assert exc.value.details["reason"] == "invalid_status"
    assert _not_echoed(value, exc.value)


def test_bindings_shape_fail_closed() -> None:
    for value in ("x", {"v1": sha(1)}, None, 7, {binding("v1", 1)},
                  (binding("v1", 1), 42, None)):
        with pytest.raises(InvalidArgumentError) as exc:
            draft(bindings=value, updated_at=T0)  # type: ignore[arg-type]
        assert exc.value.details["field"].startswith("bindings")
        assert exc.value.details["reason"] == "invalid_type"
    # DRAFT 可不完整：空绑定合法。
    assert draft().bindings == ()


def test_terminal_restore_construction_is_shape_validated() -> None:
    """终态直接构造仅用于存储恢复等价路径（覆盖校验在 promote/外部上下文）。

    与 S3 ``ReadyHeroVersion`` 同一纪律：DTO 不做 Product 上下文覆盖猜测，
    全量覆盖在迁移/UoW 层校验。"""
    item = draft(status=HeroVersionStatus.READY,
                 bindings=(binding("v1", 1), binding("v2", 2)),
                 updated_at=T0)
    assert item.status is HeroVersionStatus.READY
    assert item.is_terminal
    assert item.bound_variant_ids == frozenset({"v1", "v2"})


# ================================================================ 不可变性与输入不变性


def test_records_are_immutable() -> None:
    item = draft(updated_at=T0)
    for attr in ("version_name", "status", "bindings", "created_at",
                 "updated_at", "name_key"):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(item, attr, "changed")


def test_failed_and_successful_ops_leave_input_untouched() -> None:
    original = draft(bindings=(binding("v1", 1),), updated_at=T0)
    before = (original.version_name, original.status, original.bindings,
              original.created_by, original.created_at, original.updated_at)
    bindings_before = tuple(original.bindings)
    with pytest.raises(InvalidStateError):
        original.promote(active_variant_ids=["v1", "v2"], at=T0)
    renamed = original.rename("新版主图", at=T0)
    assert (original.version_name, original.status, original.bindings,
            original.created_by, original.created_at,
            original.updated_at) == before
    assert original.bindings == bindings_before
    assert renamed is not original


# ================================================================ DRAFT 编辑


def test_rename_draft_keeps_identity_and_bindings() -> None:
    item = draft(bindings=(binding("v1", 1), binding("v2", 2)),
                 updated_at=T0)
    later = T0 + dt.timedelta(minutes=1)
    renamed = item.rename("夏季主图", at=later)
    assert renamed.status is HeroVersionStatus.DRAFT
    assert renamed.version_name == "夏季主图"
    assert renamed.name_key == "夏季主图".casefold()
    assert renamed.hero_version_id == item.hero_version_id
    assert renamed.product_key == item.product_key
    assert renamed.created_by == item.created_by
    assert renamed.created_at == item.created_at
    assert renamed.bindings == item.bindings
    assert renamed.updated_at == later


def test_rename_rejects_bad_name_and_backwards_time() -> None:
    item = draft(updated_at=T0)
    with pytest.raises(InvalidArgumentError):
        item.rename("名字 带空格", at=T0)
    with pytest.raises(InvalidStateError) as exc:
        item.rename("合法名字", at=T0 - dt.timedelta(seconds=1))
    assert exc.value.details == {"field": "at",
                                 "reason": _REASON_INVALID_TIMELINE}


def test_terminal_records_cannot_be_renamed_or_edited() -> None:
    for terminal in (ready_v12(), ready_v12().archive(at=T0)):
        later = T0 + dt.timedelta(minutes=1)
        with pytest.raises(InvalidStateError) as exc:
            terminal.rename("新名字", at=later)
        assert exc.value.details["reason"] == _REASON_RENAME_REQUIRES_DRAFT
        with pytest.raises(InvalidStateError) as exc:
            terminal.set_binding(binding("v3", 3), at=later)
        assert exc.value.details["reason"] == _REASON_EDIT_REQUIRES_DRAFT
        with pytest.raises(InvalidStateError) as exc:
            terminal.remove_binding("v1", at=later)
        assert exc.value.details["reason"] == _REASON_EDIT_REQUIRES_DRAFT
        assert terminal.status is not HeroVersionStatus.DRAFT


def test_set_binding_upserts_single_binding_per_variant() -> None:
    item = draft(updated_at=T0)
    later = T0 + dt.timedelta(minutes=1)
    added = item.set_binding(binding("v1", 1), at=later)
    replaced = added.set_binding(binding("v1", 5), at=later)
    both = replaced.set_binding(binding("v2", 2), at=later)
    assert [(b.variant_id, b.sha256) for b in both.bindings] == [
        ("v1", sha(5)), ("v2", sha(2))]
    # 每 Variant 至多单条：替换不产生重复。
    assert len(both.bindings) == 2
    assert item.bindings == ()
    with pytest.raises(InvalidArgumentError) as exc:
        item.set_binding("not-a-binding", at=later)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "binding"


def test_remove_binding_is_idempotent_noop_when_absent() -> None:
    item = draft(bindings=(binding("v1", 1), binding("v2", 2)),
                 updated_at=T0)
    later = T0 + dt.timedelta(minutes=1)
    removed = item.remove_binding("v1", at=later)
    assert [b.variant_id for b in removed.bindings] == ["v2"]
    assert removed.updated_at == later
    # 未绑定 Variant：无操作（幂等），返回自身。
    assert removed.remove_binding("v9", at=later) is removed


def test_remove_binding_rejects_invalid_variant_id() -> None:
    item = draft(bindings=(binding("v1", 1),), updated_at=T0)
    with pytest.raises(InvalidArgumentError) as exc:
        item.remove_binding("v\x00bad", at=T0)
    assert exc.value.details["field"] == "variant_id"
    assert exc.value.details["reason"] == "control_characters"


# ================================================================ promote（恰好全量覆盖）


def test_promote_requires_exact_full_coverage() -> None:
    base = draft(bindings=(binding("v1", 1), binding("v2", 2)),
                 updated_at=T0)
    later = T0 + dt.timedelta(minutes=1)
    ready = base.promote(active_variant_ids=["v2", "v1"], at=later)
    assert ready.status is HeroVersionStatus.READY
    assert ready.updated_at == later
    assert ready.bindings == base.bindings  # 内容与顺序不变
    assert ready.version_name == base.version_name
    assert ready.name_key == base.name_key

    # 覆盖不足：活动 Variant 缺绑定。
    with pytest.raises(InvalidStateError) as exc:
        base.promote(active_variant_ids=["v1", "v2", "v3"], at=later)
    assert exc.value.details["field"] == "active_variants"
    assert exc.value.details["reason"] == _REASON_MISSING_BINDING

    # 多余绑定：版本含活动集合之外的 Variant。
    with pytest.raises(InvalidStateError) as exc:
        base.promote(active_variant_ids=["v1"], at=later)
    assert exc.value.details["field"] == "active_variants"
    assert exc.value.details["reason"] == _REASON_EXTRA_BINDING


def test_promote_rejects_empty_active_variants() -> None:
    """空活动集不能产生 READY：有效 Product V2 至少有一个有效活动 Variant。

    无论 DRAFT 是否已有绑定，空集合（list/tuple/set/frozenset）一律以稳定
    ``empty_active_variants`` 拒绝；失败不改原 DRAFT（仍 DRAFT、时间不变）。
    """
    for version in (draft(updated_at=T0),
                    draft(bindings=(binding("v1", 1),), updated_at=T0)):
        for empty in ([], (), set(), frozenset()):
            with pytest.raises(InvalidArgumentError) as exc:
                version.promote(active_variant_ids=empty,  # type: ignore[arg-type]
                                at=T0)
            assert exc.value.details == {
                "field": "active_variants",
                "reason": _REASON_EMPTY_ACTIVE_VARIANTS}
            assert version.status is HeroVersionStatus.DRAFT
            assert version.updated_at == T0


def test_promote_rejects_duplicate_or_invalid_active_sets() -> None:
    item = draft(bindings=(binding("v1", 1), binding("v2", 2)),
                 updated_at=T0)
    with pytest.raises(InvalidArgumentError) as exc:
        item.promote(active_variant_ids=["v1", "v2", "v1"], at=T0)
    assert exc.value.details["reason"] == _REASON_DUPLICATE_VARIANT
    for bad in ("v1v2", None, 7, {"v1": 1}, [b"v1", "v2"], ["", "v2"],
                ["v\n2"]):
        with pytest.raises(InvalidArgumentError) as exc:
            item.promote(active_variant_ids=bad, at=T0)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "active_variants"
        assert exc.value.details["reason"] in ("invalid_type", "empty",
                                               "control_characters")
        assert _not_echoed(bad, exc.value)


def test_promote_only_from_draft_and_without_backwards_time() -> None:
    ready = ready_v12()
    with pytest.raises(InvalidStateError) as exc:
        ready.promote(active_variant_ids=["v1", "v2"], at=T0)
    assert exc.value.details["reason"] == _REASON_PROMOTE_REQUIRES_DRAFT
    archived = ready.archive(at=T0)
    with pytest.raises(InvalidStateError) as exc:
        archived.promote(active_variant_ids=["v1", "v2"], at=T0)
    assert exc.value.details["reason"] == _REASON_PROMOTE_REQUIRES_DRAFT
    with pytest.raises(InvalidStateError) as exc:
        draft(bindings=(binding("v1", 1),), updated_at=T0).promote(
            active_variant_ids=["v1"], at=T0 - dt.timedelta(seconds=1))
    assert exc.value.details == {"field": "at",
                                 "reason": _REASON_INVALID_TIMELINE}


# ================================================================ archive


def test_archive_keeps_bindings_and_is_organizational_only() -> None:
    ready = ready_v12()
    later = T0 + dt.timedelta(minutes=2)
    archived = ready.archive(at=later)
    assert archived.status is HeroVersionStatus.ARCHIVED
    assert archived.updated_at == later
    # 归档保留绑定（不删除、不表示渠道禁用）。
    assert archived.bindings == ready.bindings
    assert archived.bound_variant_ids == frozenset({"v1", "v2"})
    assert archived.version_name == ready.version_name
    assert archived.created_at == ready.created_at
    # DRAFT 与已 ARCHIVED 都不能再归档。
    with pytest.raises(InvalidStateError) as exc:
        draft(bindings=(binding("v1", 1),), updated_at=T0).archive(at=T0)
    assert exc.value.details["reason"] == _REASON_ARCHIVE_REQUIRES_READY
    with pytest.raises(InvalidStateError) as exc:
        archived.archive(at=later)
    assert exc.value.details["reason"] == _REASON_ARCHIVE_REQUIRES_READY


# ================================================================ clone（改动 = 克隆新版本）


def test_clone_ready_into_new_draft_reusing_bindings() -> None:
    ready = ready_v12()
    new_at = dt.datetime(2026, 9, 6, 9, 30, 0, tzinfo=UTC)
    clone = ready.clone(
        new_hero_version_id="hero-9002",
        new_version_name="夏季主图",
        new_created_by="bob",
        new_created_at=new_at,
    )
    assert clone.status is HeroVersionStatus.DRAFT
    assert clone.hero_version_id == "hero-9002"
    assert clone.product_key == ready.product_key
    assert clone.version_name == "夏季主图"
    assert clone.name_key == "夏季主图".casefold()
    assert clone.created_by == "bob"
    assert clone.created_at == new_at
    assert clone.updated_at == new_at
    # 复用绑定（同一不可变引用 = 内容寻址复用，不复制媒体 Blob）。
    assert clone.bindings == ready.bindings
    assert all(a is b for a, b in zip(clone.bindings, ready.bindings))
    # 源快照不变（仍 READY，历史字段未动）。
    assert ready.status is HeroVersionStatus.READY
    assert ready.hero_version_id == "hero-9001"
    assert ready.created_by == "alice"
    assert ready.created_at == T0


def test_clone_from_archived_and_editable_afterwards() -> None:
    archived = ready_v12().archive(at=T0)
    later = dt.datetime(2026, 9, 6, 10, 0, 0, tzinfo=UTC)
    clone = archived.clone(
        new_hero_version_id="hero-9003",
        new_version_name="秋冬主图",
        new_created_by="carol",
        new_created_at=later,
    )
    assert clone.status is HeroVersionStatus.DRAFT
    assert clone.product_key == archived.product_key
    # 克隆出的 DRAFT 可编辑并重新 promote（完整生命周期）。
    edited = clone.set_binding(binding("v1", 9), at=later)
    promoted = edited.promote(active_variant_ids=["v1", "v2"], at=later)
    assert promoted.status is HeroVersionStatus.READY
    assert dict((b.variant_id, b.sha256) for b in promoted.bindings) == {
        "v1": sha(9), "v2": sha(2)}
    # 克隆互相独立：编辑 clone 不影响另一克隆/源。
    assert clone.bindings == archived.bindings


def test_clone_requires_terminal_and_valid_new_inputs() -> None:
    ready = ready_v12()
    with pytest.raises(InvalidStateError) as exc:
        draft(bindings=(binding("v1", 1),), updated_at=T0).clone(
            new_hero_version_id="hero-x",
            new_version_name="X",
            new_created_by="alice",
            new_created_at=T0,
        )
    assert exc.value.details["reason"] == _REASON_CLONE_REQUIRES_TERMINAL
    # 非法新身份/名称/创建者/时间稳定拒绝且源不变。
    bad_calls = [
        {"new_hero_version_id": "", "new_version_name": "X",
         "new_created_by": "alice", "new_created_at": T0},
        {"new_hero_version_id": "hero-x", "new_version_name": "带 空格",
         "new_created_by": "alice", "new_created_at": T0},
        {"new_hero_version_id": "hero-x", "new_version_name": "X",
         "new_created_by": None, "new_created_at": T0},
        {"new_hero_version_id": "hero-x", "new_version_name": "X",
         "new_created_by": "alice",
         "new_created_at": dt.datetime(2026, 9, 5, 8, 0, 0)},
    ]
    for kwargs in bad_calls:
        with pytest.raises((InvalidArgumentError,)):
            ready.clone(**kwargs)  # type: ignore[arg-type]
    assert ready.status is HeroVersionStatus.READY
    assert ready.version_name == "首版主图"


# ================================================================ 覆盖派生（不改历史）


def test_covers_variant_and_new_variant_gap_on_ready() -> None:
    ready = ready_v12()
    assert ready.covers_variant("v1") is True
    assert ready.covers_variant("v3") is False
    with pytest.raises(InvalidArgumentError):
        ready.covers_variant("")  # type: ignore[arg-type]
    # 新增 Variant v3 后：旧 READY 保留历史，兼容性由显式覆盖检查派生。
    gap = ready.coverage_gap(active_variant_ids=["v1", "v2", "v3"])
    assert gap == ("v3",)
    assert ready.coverage_gap(active_variant_ids=["v1", "v2"]) == ()
    # 覆盖检查是只读派生：历史版本不被修改。
    assert ready.status is HeroVersionStatus.READY
    assert ready.updated_at == T0
    assert [b.variant_id for b in ready.bindings] == ["v1", "v2"]


def test_coverage_gap_preserves_empty_active_query() -> None:
    """只读覆盖派生不做空集语义限制（不产生 READY）：空活动集 = 空缺口；
    promote 的空集拒绝只在状态迁移处生效（见 promote 测试）。"""
    ready = ready_v12()
    assert ready.coverage_gap(active_variant_ids=[]) == ()
    assert ready.status is HeroVersionStatus.READY


def test_coverage_gap_reports_missing_and_ignores_inactive_retained() -> None:
    archived = ready_v12().archive(at=T0)
    # 非活动 Variant 的保留绑定不参与缺口（归档不删除绑定）。
    assert archived.coverage_gap(active_variant_ids=["v1"]) == ()
    assert archived.bound_variant_ids == frozenset({"v1", "v2"})
    # 输入校验与 promote 同一规则。
    with pytest.raises(InvalidArgumentError):
        archived.coverage_gap(active_variant_ids=["v1", "v1"])
    with pytest.raises(InvalidArgumentError):
        archived.coverage_gap(active_variant_ids="v1")
    assert archived.coverage_gap(active_variant_ids=["v3", "v1"]) == ("v3",)


# ================================================================ 错误安全与输入不变性


def test_errors_never_echo_values() -> None:
    """details 只含固定 field/reason；message 静态；名称/actor/variant_id/SHA/
    身份/时间正文一律不回显。"""
    bad_name = "SECRÉT 名称"          # 含空格：违反 V2 10.3 名称规则
    bad_id = "hero-\x07x"            # 含控制字符：非法身份 token
    token = "VERY-SECRET-v1"          # 合法 token（用于绑定/覆盖场景）
    captured: list[tuple[Exception, str]] = []

    try:
        draft(version_name=bad_name)  # type: ignore[arg-type]
    except InvalidArgumentError as exc:
        captured.append((exc, bad_name))
    try:
        draft(hero_version_id="hero-01", product_key=bad_id)  # type: ignore[arg-type]
    except InvalidArgumentError as exc:
        captured.append((exc, bad_id))
    try:
        draft(bindings=(binding(token, 1), binding(token, 9)), updated_at=T0)
    except InvalidArgumentError as exc:
        captured.append((exc, token))
    item = draft(bindings=(binding(token, 1),), updated_at=T0)
    try:
        item.promote(active_variant_ids=[token, "v2"], at=T0)
    except InvalidStateError as exc:
        captured.append((exc, token))
    try:
        item.promote(active_variant_ids=["v2"], at=T0)
    except InvalidStateError as exc:
        captured.append((exc, token))
    ready = item.promote(active_variant_ids=[token], at=T0)
    try:
        ready.rename(bad_name, at=T0)  # type: ignore[arg-type]
    except InvalidStateError as exc:
        captured.append((exc, bad_name))
    try:
        ready.set_binding(binding("v3", 3), at=T0)
    except InvalidStateError as exc:
        captured.append((exc, token))

    assert captured, "expected at least one captured failure"
    public = json.dumps([exc.to_public() for exc, _ in captured],
                        ensure_ascii=False)
    for value in (bad_name, bad_id, token):
        assert value not in public
    assert sha(1) not in public
    for exc, _ in captured:
        assert set(exc.details) == {"field", "reason"}


def test_repr_is_redacted_for_all_record_values() -> None:
    item = ready_v12()
    text = repr(item)
    assert "<redacted>" in text
    for secret in ("首版主图", "hero-9001", "calzas-rojas", "alice",
                   "v1", sha(1)):
        assert secret not in text


def test_input_binding_objects_never_mutated_by_ops() -> None:
    original_binding = binding("v1", 1)
    item = draft(bindings=(original_binding,), updated_at=T0)
    later = T0 + dt.timedelta(minutes=5)
    updated = item.set_binding(binding("v2", 2), at=later)
    updated.promote(active_variant_ids=["v1", "v2"], at=later)
    assert original_binding.variant_id == "v1"
    assert original_binding.sha256 == sha(1)
