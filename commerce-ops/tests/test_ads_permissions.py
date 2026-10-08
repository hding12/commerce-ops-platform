from __future__ import annotations

import pytest

from commerce_ops.application.ads.permissions import require_ads_access
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    PermissionDeniedError,
    Role,
    Source,
    capabilities_for_role,
)


class Grants:
    def __init__(self, allowed: set[tuple[str, str]]) -> None:
        self.allowed = allowed

    def can_access(self, actor: str, channel_account_key: str) -> bool:
        return (actor, channel_account_key) in self.allowed


def context(role: Role, *, source: Source = Source.WEB) -> ExecutionContext:
    return ExecutionContext(
        actor="system:ads" if source is Source.WORKER else "operator",
        source=source,
        capabilities=capabilities_for_role(role),
        triggered_by="operator" if source is Source.WORKER else None,
    )


@pytest.mark.parametrize("role", [Role.VIEWER, Role.EDITOR, Role.PUBLISHER])
def test_non_admin_roles_cannot_execute_ads_even_with_account_grant(role: Role) -> None:
    with pytest.raises(PermissionDeniedError):
        require_ads_access(
            context(role),
            "mercado-main",
            grants=Grants({("operator", "mercado-main")}),
            action="execute",
        )


def test_admin_can_execute_without_an_account_grant() -> None:
    require_ads_access(
        context(Role.ADMIN),
        "mercado-main",
        grants=Grants(set()),
        action="execute",
    )


def test_grant_is_scoped_to_exact_actor_and_account() -> None:
    grants = Grants({("operator", "mercado-other")})
    with pytest.raises(PermissionDeniedError):
        require_ads_access(context(Role.VIEWER), "mercado-main", grants=grants, action="read")


def test_viewer_can_read_granted_account() -> None:
    require_ads_access(
        context(Role.VIEWER),
        "mercado-main",
        grants=Grants({("operator", "mercado-main")}),
        action="read",
    )


@pytest.mark.parametrize("action", ["read", "draft"])
def test_non_admin_without_grant_cannot_access_account(action: str) -> None:
    with pytest.raises(PermissionDeniedError):
        require_ads_access(context(Role.EDITOR), "mercado-main", grants=Grants(set()), action=action)


def test_viewer_cannot_prepare_draft_even_with_account_grant() -> None:
    with pytest.raises(PermissionDeniedError):
        require_ads_access(
            context(Role.VIEWER),
            "mercado-main",
            grants=Grants({("operator", "mercado-main")}),
            action="draft",
        )


@pytest.mark.parametrize("source", [Source.WORKER])
def test_ads_user_operations_reject_non_web_and_non_cli_sources(source: Source) -> None:
    with pytest.raises(PermissionDeniedError):
        require_ads_access(
            context(Role.ADMIN, source=source),
            "mercado-main",
            grants=Grants(set()),
            action="execute",
        )


def test_machine_identity_is_rejected_even_when_source_is_web() -> None:
    machine_admin = ExecutionContext(
        actor="machine:automation",
        source=Source.WEB,
        capabilities=capabilities_for_role(Role.ADMIN),
    )
    with pytest.raises(PermissionDeniedError):
        require_ads_access(
            machine_admin,
            "mercado-main",
            grants=Grants(set()),
            action="execute",
        )


def test_publisher_cannot_manage_ads_account_access() -> None:
    with pytest.raises(PermissionDeniedError):
        require_ads_access(
            context(Role.PUBLISHER),
            "mercado-main",
            grants=Grants(set()),
            action="manage_access",
        )


@pytest.mark.parametrize("source", [Source.WEB, Source.CLI])
def test_admin_can_manage_ads_account_access(source: Source) -> None:
    require_ads_access(
        context(Role.ADMIN, source=source),
        "mercado-main",
        grants=Grants(set()),
        action="manage_access",
    )


def test_cli_admin_can_execute_ads() -> None:
    require_ads_access(
        context(Role.ADMIN, source=Source.CLI),
        "mercado-main",
        grants=Grants(set()),
        action="execute",
    )


def test_draft_requires_product_write_and_account_grant() -> None:
    read_only_admin_context = ExecutionContext(
        actor="operator",
        source=Source.WEB,
        capabilities=frozenset({Capability.ADMIN, Capability.READ}),
    )
    with pytest.raises(PermissionDeniedError):
        require_ads_access(
            read_only_admin_context,
            "mercado-main",
            grants=Grants(set()),
            action="draft",
        )


def test_editor_can_prepare_draft_for_granted_account() -> None:
    require_ads_access(
        context(Role.EDITOR),
        "mercado-main",
        grants=Grants({("operator", "mercado-main")}),
        action="draft",
    )
