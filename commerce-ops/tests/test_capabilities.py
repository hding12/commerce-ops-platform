"""Capability/Role 映射合同测试（S1-01，V2 5.2）。"""

from __future__ import annotations

import pytest

from commerce_ops.application.contracts import (
    ROLE_CAPABILITIES,
    ROLE_RANK,
    Capability,
    Role,
    capabilities_for_role,
    is_at_least,
    parse_capabilities,
    parse_capability,
    parse_role,
    role_rank,
)
from commerce_ops.application.contracts.errors import InvalidArgumentError

FROZEN_CAPABILITY_TOKENS = {
    "read",
    "product.write",
    "pricing.write",
    "ai.invoke",
    "channel.sync",
    "channel.publish",
    "admin",
}

FROZEN_ROLE_TOKENS = {"viewer", "editor", "publisher", "admin"}


def test_capability_tokens_are_frozen_and_exact() -> None:
    assert {c.value for c in Capability} == FROZEN_CAPABILITY_TOKENS


def test_role_tokens_are_frozen_and_exact() -> None:
    assert {r.value for r in Role} == FROZEN_ROLE_TOKENS


def test_role_order_is_monotonic_rank() -> None:
    ranks = {Role.VIEWER: 1, Role.EDITOR: 2, Role.PUBLISHER: 3, Role.ADMIN: 4}
    assert {role: role_rank(role) for role in Role} == ranks


def test_role_capability_sets_are_strictly_monotonic() -> None:
    viewer = capabilities_for_role(Role.VIEWER)
    editor = capabilities_for_role(Role.EDITOR)
    publisher = capabilities_for_role(Role.PUBLISHER)
    admin = capabilities_for_role(Role.ADMIN)
    assert viewer < editor < publisher < admin
    assert admin == frozenset(Capability)


def test_viewer_cannot_publish() -> None:
    viewer = capabilities_for_role(Role.VIEWER)
    assert Capability.READ in viewer
    assert Capability.CHANNEL_PUBLISH not in viewer
    assert Capability.ADMIN not in viewer


def test_publisher_and_admin_can_publish() -> None:
    assert Capability.CHANNEL_PUBLISH in capabilities_for_role(Role.PUBLISHER)
    assert Capability.CHANNEL_PUBLISH in capabilities_for_role(Role.ADMIN)


def test_editor_has_writes_but_not_publish() -> None:
    editor = capabilities_for_role(Role.EDITOR)
    for capability in (Capability.PRODUCT_WRITE, Capability.PRICING_WRITE, Capability.AI_INVOKE):
        assert capability in editor
    assert Capability.CHANNEL_PUBLISH not in editor
    assert Capability.ADMIN not in editor


def test_admin_has_all_seven_capabilities() -> None:
    admin = capabilities_for_role(Role.ADMIN)
    assert admin == frozenset(Capability)
    assert len(admin) == 7


def test_capabilities_for_role_returns_immutable_frozenset() -> None:
    viewer = capabilities_for_role(Role.VIEWER)
    assert isinstance(viewer, frozenset)
    with pytest.raises(AttributeError):
        viewer.add(Capability.ADMIN)  # type: ignore[attr-defined]


def test_is_at_least() -> None:
    assert is_at_least(Role.VIEWER, Role.VIEWER)
    assert is_at_least(Role.ADMIN, Role.VIEWER)
    assert is_at_least(Role.PUBLISHER, Role.EDITOR)
    assert not is_at_least(Role.EDITOR, Role.PUBLISHER)


def test_parse_role() -> None:
    assert parse_role("publisher") is Role.PUBLISHER
    assert parse_role(" publisher ") is Role.PUBLISHER
    assert parse_role(Role.ADMIN) is Role.ADMIN


@pytest.mark.parametrize("bad", ["owner", "viewer2", "", 7, None])
def test_parse_role_rejects_invalid(bad: object) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        parse_role(bad)
    assert exc_info.value.code.value == "invalid_argument"
    assert exc_info.value.details["field"] == "role"


def test_parse_capability() -> None:
    assert parse_capability("channel.publish") is Capability.CHANNEL_PUBLISH
    assert parse_capability(Capability.READ) is Capability.READ


@pytest.mark.parametrize("bad", ["publish", "CHANNEL_PUBLISH", "channel.publish2", "", 5, None])
def test_parse_capability_rejects_invalid(bad: object) -> None:
    with pytest.raises(InvalidArgumentError):
        parse_capability(bad)


def test_parse_capabilities_normalizes_and_rejects_unknown() -> None:
    parsed = parse_capabilities(["read", Capability.PRODUCT_WRITE, "read"])
    assert parsed == frozenset({Capability.READ, Capability.PRODUCT_WRITE})
    with pytest.raises(InvalidArgumentError):
        parse_capabilities(["read", "sudo"])


def test_role_mappings_are_read_only() -> None:
    # 直接赋值/删除必须失败（MappingProxyType）
    with pytest.raises(TypeError):
        ROLE_CAPABILITIES[Role.VIEWER] = frozenset({Capability.READ})  # type: ignore[index]
    with pytest.raises(TypeError):
        del ROLE_CAPABILITIES[Role.ADMIN]  # type: ignore[misc]
    with pytest.raises(TypeError):
        ROLE_RANK[Role.ADMIN] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        del ROLE_RANK[Role.VIEWER]  # type: ignore[misc]


def test_role_mappings_cannot_change_viewer_capabilities_or_ranks() -> None:
    viewer_before = frozenset({Capability.READ, Capability.CHANNEL_SYNC})
    assert ROLE_CAPABILITIES[Role.VIEWER] == viewer_before
    assert Capability.CHANNEL_PUBLISH not in ROLE_CAPABILITIES[Role.VIEWER]
    assert ROLE_RANK[Role.VIEWER] == 1
    assert ROLE_RANK[Role.ADMIN] == 4
    # 查询行为与 role_rank/capabilities_for_role 一致
    assert capabilities_for_role(Role.VIEWER) == ROLE_CAPABILITIES[Role.VIEWER]
    assert role_rank(Role.ADMIN) == ROLE_RANK[Role.ADMIN]
    # 再次确认不可变（值层不变）
    assert capabilities_for_role(Role.VIEWER) == viewer_before


def test_role_mappings_are_mapping_views_not_plain_dict() -> None:
    from types import MappingProxyType

    assert isinstance(ROLE_CAPABILITIES, MappingProxyType)
    assert isinstance(ROLE_RANK, MappingProxyType)


def test_public_surface_has_all_role_and_capability_symbols() -> None:
    assert {member.value for member in Role} == FROZEN_ROLE_TOKENS
    assert {member.value for member in Capability} == FROZEN_CAPABILITY_TOKENS
