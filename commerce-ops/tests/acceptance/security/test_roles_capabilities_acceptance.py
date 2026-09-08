"""S7-03A 角色/能力跨模块验收：四角色 → 冻结能力映射的入口无关不变量。

范围与定位：

- 本文件是**跨模块验收**而非复制某子模块的单测：把 ``application.contracts``
  （Capability/Role 冻结面 + ExecutionContext 规则）与 ``application.channel``
  （permissions 能力门禁）放在一起，用**真实 ExecutionContext + 权威能力映射**
  验证「同一角色的后端判定与入口来源（web/cli/worker）无关」，并覆盖
  Viewer 不写、Editor 不发布、Publisher/Admin 边界以及 AI 只读上下文无法越过
  价格/库存/发布门禁。
- 所有断言走公开合同面；只使用合成 actor / token；不触碰运行态。
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys as _sys

import pytest

from commerce_ops.application.channel.permissions import (
    require_admin,
    require_channel_read,
    require_channel_sync,
    require_listing_editor,
    require_price_editor,
    require_publisher,
)
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    PermissionDeniedError,
    Role,
    Source,
    capabilities_for_role,
    is_at_least,
    role_rank,
)
from commerce_ops.application.contracts.capabilities import (
    ROLE_CAPABILITIES,
    ROLE_ORDER,
)

_HELPERS_FILE = pathlib.Path(__file__).resolve().parent / "_helpers.py"
_SPEC = importlib.util.spec_from_file_location("security_acceptance_helpers", _HELPERS_FILE)
assert _SPEC is not None and _SPEC.loader is not None
helpers = importlib.util.module_from_spec(_SPEC)
_sys.modules["security_acceptance_helpers"] = helpers
assert _SPEC.loader is not None
_SPEC.loader.exec_module(helpers)

make_context = helpers.make_context
make_worker_context = helpers.make_worker_context
capability_names = helpers.capability_names

ALL_CAPABILITIES = frozenset(Capability)
FROZEN_CAPABILITY_VALUES = frozenset(
    {"read", "product.write", "pricing.write", "ai.invoke",
     "channel.sync", "channel.publish", "admin"}
)
FROZEN_ROLE_VALUES = ("viewer", "editor", "publisher", "admin")


# ---------------------------------------------------------------------------
# 角色/能力冻结面
# ---------------------------------------------------------------------------


def test_capability_and_role_surfaces_are_frozen() -> None:
    """7 个能力与 4 个角色字符串值是冻结的（稳定机器码）。"""
    assert {cap.value for cap in Capability} == FROZEN_CAPABILITY_VALUES
    assert tuple(role.value for role in Role) == FROZEN_ROLE_VALUES
    assert tuple(role.value for role in ROLE_ORDER) == FROZEN_ROLE_VALUES


def test_role_capability_sets_are_strictly_monotonic() -> None:
    """能力集合沿 viewer→editor→publisher→admin 严格单调递增。

    Editor 不得回退能力；publisher 只比 editor 多 channel.publish；admin 覆盖
    全部 7 项。该单调性是「Viewer 不可写、Editor 不可发布」的结构保证。
    """
    expected_growth = (
        {Capability.PRODUCT_WRITE, Capability.PRICING_WRITE, Capability.AI_INVOKE},
        {Capability.CHANNEL_PUBLISH},
        {Capability.ADMIN},
    )
    for index in range(len(ROLE_ORDER) - 1):
        lower = ROLE_CAPABILITIES[ROLE_ORDER[index]]
        upper = ROLE_CAPABILITIES[ROLE_ORDER[index + 1]]
        assert lower < upper, f"{ROLE_ORDER[index]} → {ROLE_ORDER[index + 1]} 应严格增长"
        assert upper - lower == expected_growth[index]
    viewer = ROLE_CAPABILITIES[Role.VIEWER]
    assert Capability.CHANNEL_PUBLISH not in viewer
    assert ROLE_CAPABILITIES[Role.ADMIN] == ALL_CAPABILITIES


def test_role_rank_and_is_at_least_boundaries() -> None:
    """role_rank/is_at_least 的边界：publisher 不是 admin，admin 覆盖全部。"""
    assert role_rank(Role.VIEWER) == 1
    assert role_rank(Role.ADMIN) == 4
    assert is_at_least(Role.EDITOR, Role.VIEWER)
    assert not is_at_least(Role.PUBLISHER, Role.ADMIN)
    assert is_at_least(Role.ADMIN, Role.PUBLISHER)
    with pytest.raises(InvalidArgumentError):
        role_rank("admin-evil")  # type: ignore[arg-type]


def test_execution_context_defaults_fail_closed_to_viewer() -> None:
    """未显式提供 capabilities → viewer 集；显式空集 = 无任何能力（fail-closed）。"""
    ctx_default = ExecutionContext(actor="alice", source=Source.WEB)
    assert ctx_default.capabilities == ROLE_CAPABILITIES[Role.VIEWER]
    ctx_empty = ExecutionContext(
        actor="ghost", source=Source.WEB, capabilities=frozenset()
    )
    assert ctx_empty.capabilities == frozenset()
    assert not ctx_empty.has_capability(Capability.READ)


def test_execution_context_source_and_worker_rules() -> None:
    """来源固定三值；worker 需要 system: actor 与 triggered_by，缺失 fail-closed。"""
    with pytest.raises(InvalidArgumentError):
        ExecutionContext(actor="alice", source="browser")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        ExecutionContext(actor="alice", source=Source.WORKER)  # 无 triggered_by
    with pytest.raises(InvalidArgumentError):
        ExecutionContext(
            actor="alice", source=Source.WORKER, triggered_by="dana"
        )  # actor 不以 system: 开头
    with pytest.raises(InvalidArgumentError):
        make_worker_context("bad job type", Role.ADMIN)  # job_type 含空白
    valid = make_worker_context("channel_publish", Role.ADMIN)
    assert valid.source is Source.WORKER
    assert valid.actor.startswith("system:")


# ---------------------------------------------------------------------------
# 入口无关性：同一角色在任何入口来源下能力判定一致
# ---------------------------------------------------------------------------


def test_same_role_decisions_are_entry_source_independent() -> None:
    """同一角色的后端授权判定不随 web/cli/worker 来源变化。"""
    role_ctx_factories = {
        Source.WEB: lambda role: make_context("alice", role),
        Source.CLI: lambda role: make_context("alice", role, source=Source.CLI),
        Source.WORKER: lambda role: make_worker_context("job_type", role),
    }
    for role in Role:
        role_caps = capabilities_for_role(role)
        for source, factory in role_ctx_factories.items():
            ctx = factory(role)
            assert ctx.source is source
            assert ctx.capabilities == role_caps, (
                f"role={role.value} source={source.value} 能力不一致"
            )
            # 能力映射与四角色等级边界一致（代表性判定）。
            assert ctx.has_capability(Capability.READ)
            assert ctx.has_capability(Capability.CHANNEL_PUBLISH) is (
                role in (Role.PUBLISHER, Role.ADMIN)
            )
            assert ctx.has_capability(Capability.ADMIN) is (role is Role.ADMIN)


# ---------------------------------------------------------------------------
# 代表性正反例矩阵：Viewer 不写 / Editor 不发布 / Publisher/Admin 边界
# ---------------------------------------------------------------------------


_GUARD_BY_CAPABILITY = (
    (require_channel_read, Capability.READ, "read"),
    (require_channel_sync, Capability.CHANNEL_SYNC, "channel.sync"),
    (require_listing_editor, Capability.PRODUCT_WRITE, "product.write"),
    (require_price_editor, Capability.PRICING_WRITE, "pricing.write"),
    (require_publisher, Capability.CHANNEL_PUBLISH, "channel.publish"),
    (require_admin, Capability.ADMIN, "admin"),
)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.EDITOR, Role.PUBLISHER, Role.ADMIN])
def test_role_guard_matrix_across_all_roles(role: Role) -> None:
    """每个角色 × 每个能力门禁：允许 ⇔ 角色映射含该能力（单一权威来源）。"""
    ctx = make_context("alice", role)
    for guard, capability, _label in _GUARD_BY_CAPABILITY:
        if ctx.has_capability(capability):
            guard(ctx)  # 允许：不抛
        else:
            with pytest.raises(PermissionDeniedError) as exc_info:
                guard(ctx)
            details = exc_info.value.details
            assert details["reason"] == "missing_capability"
            assert details["capability"] == capability.value


def test_viewer_cannot_write_but_can_read_and_sync() -> None:
    """Viewer：可读/只读同步；任何写与发布门禁一律拒绝（代表性反例）。"""
    viewer = make_context("alice.viewer", Role.VIEWER, idempotency_key="req-1")
    require_channel_read(viewer)
    require_channel_sync(viewer)  # 只读观测，V2 归属 Viewer
    for guard, capability, label in _GUARD_BY_CAPABILITY:
        if label in ("read", "channel.sync"):
            continue
        with pytest.raises(PermissionDeniedError):
            guard(viewer)
        assert not viewer.has_capability(capability)
    # ExecutionContext 本身同样拒绝（与门禁同源）。
    assert not viewer.has_capability(Capability.PRODUCT_WRITE)
    assert not viewer.has_capability(Capability.PRICING_WRITE)
    assert not viewer.has_capability(Capability.CHANNEL_PUBLISH)


def test_editor_can_edit_draft_and_price_but_cannot_publish() -> None:
    """Editor：product.write/pricing.write 通过；channel.publish 拒绝。"""
    editor = make_context("bob.editor", Role.EDITOR, idempotency_key="req-1")
    require_listing_editor(editor)
    require_price_editor(editor)
    assert editor.has_capability(Capability.AI_INVOKE)
    with pytest.raises(PermissionDeniedError):
        require_publisher(editor)
    with pytest.raises(PermissionDeniedError):
        require_admin(editor)


def test_publisher_can_publish_but_cannot_admin() -> None:
    """Publisher：channel.publish 通过；admin 拒绝（Publisher/Admin 边界）。"""
    publisher = make_context("peter.publisher", Role.PUBLISHER, idempotency_key="req-1")
    require_listing_editor(publisher)
    require_price_editor(publisher)
    require_publisher(publisher)
    with pytest.raises(PermissionDeniedError):
        require_admin(publisher)


def test_admin_covers_every_guard() -> None:
    """Admin：全部能力门禁通过（能力为全集的结构推论）。"""
    admin = make_context("dana.admin", Role.ADMIN, idempotency_key="req-1")
    for guard, _capability, _label in _GUARD_BY_CAPABILITY:
        guard(admin)


def test_ai_only_context_cannot_decide_price_stock_or_publish() -> None:
    """AI 只读上下文（仅 ai.invoke）结构上无法越过价格/库存/发布门禁。

    V2 18.2：AI 永不直接修改成本/售价/库存、不执行发布。ai.invoke 能力集与
    product.write/pricing.write/channel.publish 互斥，故 AI 编排上下文（只携带
    ai.invoke）连草稿编辑门禁都无法通过 —— 与「AI 决定权」验收同源。
    """
    ai_ctx = ExecutionContext(
        actor="system:ai_run",
        source=Source.WORKER,
        capabilities=frozenset({Capability.AI_INVOKE}),
        triggered_by="bob.editor",
    )
    assert ai_ctx.has_capability(Capability.AI_INVOKE)
    for capability in (
        Capability.READ,
        Capability.PRODUCT_WRITE,
        Capability.PRICING_WRITE,
        Capability.CHANNEL_PUBLISH,
        Capability.ADMIN,
    ):
        assert not ai_ctx.has_capability(capability)
    with pytest.raises(PermissionDeniedError):
        require_listing_editor(ai_ctx)  # 不能建/改草稿
    with pytest.raises(PermissionDeniedError):
        require_price_editor(ai_ctx)  # 不能决定售价
    with pytest.raises(PermissionDeniedError):
        require_publisher(ai_ctx)  # 不能发布


def test_capability_tokens_are_exactly_frozen_seven() -> None:
    """未知/越权能力 token 解析一律拒绝；能力集不可含 8 项外的值。"""
    from commerce_ops.application.contracts.capabilities import parse_capability

    with pytest.raises(InvalidArgumentError):
        parse_capability("superadmin")
    with pytest.raises(InvalidArgumentError):
        parse_capability("channel.publish.evil")


def test_public_context_payload_never_carries_role_beyond_capabilities() -> None:
    """ExecutionContext.to_public 只暴露能力（无角色等级/隐藏字段）。

    Web 层只向业务代码传 ExecutionContext，后端授权只看 capabilities —— 结构上
    没有「角色特权字段」可被误读。
    """
    public = make_context("alice", Role.ADMIN).to_public()
    assert set(public) == {"actor", "source", "capabilities", "request_id",
                           "idempotency_key", "triggered_by"}
    assert sorted(public["capabilities"]) == capability_names(
        make_context("alice", Role.ADMIN)
    )
