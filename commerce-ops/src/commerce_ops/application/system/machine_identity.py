"""受控机器身份合同与 Application 管理服务。"""

from __future__ import annotations

import hashlib
import math
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Role,
    parse_role,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    PermissionDeniedError,
)

from .product_access import MCP_EDITS, EXTRA, READ_V2, PRIVILEGED, shop_scope

MACHINE_SCOPES = frozenset({
    "channel.family_append.read", "channel.family_append.draft", "channel.family_append.execute",
    "product.read", "catalog.read", "catalog.classify", "catalog.manage",
    "channel.read", "channel.sync", "channel.ai", "channel.draft",
    "channel.price", "channel.publish", "inventory.read",
    "inventory.write",  "inventory.closed_release", "size_grid.read",
    "size_grid.draft", "size_grid.publish", "product.structure.read",
    "product.sizes.write",  "sales.read", "sales.export",
    "product.facts.read", "product.facts.write", "product.dimensions.write",
    "intake.read", "intake.write", "product.structure.write", "product.media.write",
    "product.source.read", "product.source.write", "product.text.write", "product.archive", "inventory.cost.write",
    "channel.link.read", "channel.link.write",
    "channel.content.read", "channel.content.draft", "channel.content.execute",
    "channel.hero.read", "channel.hero.draft", "channel.hero.execute",
    "channel.paris_content.read", "channel.paris_content.draft", "channel.paris_content.execute",
    "channel.stock.read", "channel.stock.draft", "channel.stock.execute",
    "product.packaging.read", "product.packaging.write",
})
MAX_CREDENTIAL_LIFETIME_SECONDS = 30 * 24 * 60 * 60
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_CREDENTIAL_ID_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")


def _invalid(reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"reason": reason})


def validate_name(value: object) -> str:
    if not isinstance(value, str) or _NAME_RE.fullmatch(value) is None:
        raise _invalid("invalid_name", "machine identity name is invalid")
    return value


def validate_reason(value: object) -> str:
    if not isinstance(value, str):
        raise _invalid("invalid_reason", "an audit reason is required")
    reason = value.strip()
    if not reason or len(reason) > 500 or any(ord(char) < 0x20 or ord(char) == 0x7f for char in reason):
        raise _invalid("invalid_reason", "an audit reason is required")
    return reason


# 兼容已签发且不可变的授权记录。只在反序列化时认可旧字段，认证结果剔除，不允许新签发。
RETIRED_SCOPES = frozenset({"inventory.allocate", "inventory.sync"})


def validate_scopes(values: object, role: Role, *, continuous=False, stored=False) -> frozenset[str]:
    if isinstance(values, (str, bytes)):
        raise _invalid("invalid_scopes", "machine scopes are invalid")
    try:
        scopes = frozenset(values)  # type: ignore[arg-type]
    except TypeError:
        raise _invalid("invalid_scopes", "machine scopes are invalid") from None
    extra = frozenset()
    if continuous:
        extra = EXTRA | {READ_V2} | {s for s in scopes if shop_scope(s)}
        if role is Role.ADMIN:
            from .product_access import LISTING_PREFIX, listing_accounts, operations_scopes
            extra |= operations_scopes(scopes)
            extra |= {LISTING_PREFIX + key for key in listing_accounts(scopes)}
            extra |= frozenset(MCP_EDITS) | {"product.mcp.media.read", "product.mcp.measurements", "market.trends.read"}
        if role is Role.VIEWER:
            extra -= PRIVILEGED
    if stored:
        extra |= RETIRED_SCOPES
    if not scopes or any(not isinstance(scope, str) for scope in scopes) or not scopes <= MACHINE_SCOPES | extra:
        raise _invalid("invalid_scopes", "machine scopes are invalid")
    allowed: dict[Role, frozenset[str]] = {
        Role.VIEWER: frozenset({
            "product.facts.read", "product.read", "catalog.read", "channel.read", "channel.sync", "inventory.read", "size_grid.read",
            "product.structure.read",
            "product.packaging.read",
            "channel.content.read", "channel.hero.read", "channel.stock.read",
        }),
        Role.EDITOR: frozenset({
            "product.facts.read", "product.read", "catalog.read", "catalog.classify", "channel.read", "channel.sync",
            "channel.ai", "channel.draft", "channel.price", "inventory.read",
            "inventory.write",  "size_grid.read", "size_grid.draft",
            "product.structure.read", "product.sizes.write", "sales.read", "sales.export",
            "product.packaging.read", "product.packaging.write",
            "channel.content.read", "channel.content.draft", "channel.hero.read",
            "channel.stock.read", "channel.stock.draft",
        }),
        Role.PUBLISHER: frozenset({
            "product.facts.read", "product.read", "catalog.read", "catalog.classify", "channel.read", "channel.sync",
            "channel.ai", "channel.draft", "channel.price", "channel.publish",
            "inventory.read", "inventory.write",  "size_grid.read",
            "size_grid.draft", "size_grid.publish",
            "product.structure.read", "product.sizes.write", "sales.read", "sales.export",
            "product.packaging.read", "product.packaging.write",
            "channel.content.read", "channel.content.draft", "channel.content.execute",
            "channel.hero.read", "channel.hero.draft", "channel.hero.execute",
            "channel.stock.read", "channel.stock.draft", "channel.stock.execute",
        }),
        Role.ADMIN: MACHINE_SCOPES,
    }
    if not scopes <= allowed[role] | extra:
        raise _invalid("role_scope_mismatch", "machine scopes exceed the role grant")
    return scopes


@dataclass(frozen=True, slots=True)
class MachineIdentity:
    actor: str
    role: Role
    scopes: frozenset[str]
    credential_id: str
    owner: str | None = None
    owner_admin: bool = False


@dataclass(frozen=True, slots=True)
class MachineCredential:
    credential_id: str
    name: str
    role: Role
    scopes: frozenset[str]
    issued_at: float
    expires_at: float
    revoked_at: float | None

    def __post_init__(self) -> None:
        if not isinstance(self.credential_id, str) or _CREDENTIAL_ID_RE.fullmatch(self.credential_id) is None:
            raise _invalid("invalid_credential_id", "credential id is invalid")
        object.__setattr__(self, "name", validate_name(self.name))
        try:
            role = parse_role(self.role)
        except InvalidArgumentError:
            raise _invalid("invalid_role", "machine role is invalid") from None
        object.__setattr__(self, "role", role)
        scopes = validate_scopes(self.scopes, role, stored=True)
        object.__setattr__(self, "scopes", scopes)
        values = (self.issued_at, self.expires_at)
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in values):
            raise _invalid("invalid_expiry", "credential lifetime is invalid")
        if self.issued_at < 0 or self.expires_at <= self.issued_at or self.expires_at - self.issued_at > MAX_CREDENTIAL_LIFETIME_SECONDS:
            raise _invalid("invalid_expiry", "credential lifetime is invalid")
        if self.revoked_at is not None and (
            isinstance(self.revoked_at, bool)
            or not isinstance(self.revoked_at, (int, float))
            or not math.isfinite(self.revoked_at)
            or self.revoked_at < self.issued_at
        ):
            raise _invalid("invalid_revocation_time", "credential revocation time is invalid")

    def to_public(self) -> dict[str, object]:
        return {
            "credential_id": self.credential_id,
            "name": self.name,
            "role": self.role.value,
            "scopes": sorted(self.scopes),
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "revoked": self.revoked_at is not None,
        }


@dataclass(frozen=True, slots=True)
class IssuedMachineCredential:
    """内部一次性返回值；secret 仅交给受限 token-file 写入器。"""

    credential: MachineCredential
    token: str = field(repr=False)

    def to_public(self) -> dict[str, object]:
        return self.credential.to_public()

    def __repr__(self) -> str:
        return f"IssuedMachineCredential(credential={self.credential!r}, token=<redacted>)"


@runtime_checkable
class MachineIdentityStore(Protocol):
    def issue(self, credential: MachineCredential, token_digest: str, *, actor: str, reason: str) -> None: ...
    def revoke(self, credential_id: str, *, at: float, actor: str, reason: str) -> MachineCredential: ...
    def get(self, credential_id: str) -> MachineCredential | None: ...
    def list(self) -> tuple[MachineCredential, ...]: ...
    def authenticate_record(self, credential_id: str) -> tuple[MachineCredential, str] | None: ...


class MachineIdentityService:
    """机器身份签发、吊销和无缓存认证应用服务。"""

    def __init__(self, store: MachineIdentityStore, clock=time.time, *, gate=None) -> None:
        if not isinstance(store, MachineIdentityStore):
            raise TypeError("store must implement MachineIdentityStore")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._store = store
        self._clock = clock
        self.grants = None
        if hasattr(store, "grant_store"):
            from .machine_grants import GrantService
            self.grants = GrantService(store.grant_store, clock, gate, self._require_admin)

    @staticmethod
    def _require_admin(context: ExecutionContext, reason: object) -> tuple[str, str]:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError("ADMIN capability is required", details={"reason": "admin_required"})
        if context.source.value != "cli":
            raise PermissionDeniedError("CLI administrator context is required", details={"reason": "admin_required"})
        return context.actor, validate_reason(reason)

    def issue(
        self,
        *,
        context: ExecutionContext,
        name: object,
        role: object,
        scopes: object,
        expires_in_seconds: object,
        reason: object,
    ) -> IssuedMachineCredential:
        actor, clean_reason = self._require_admin(context, reason)
        clean_name = validate_name(name)
        try:
            parsed_role = parse_role(role)
        except InvalidArgumentError:
            raise _invalid("invalid_role", "machine role is invalid") from None
        clean_scopes = validate_scopes(scopes, parsed_role)
        if isinstance(expires_in_seconds, bool) or not isinstance(expires_in_seconds, int) or not 1 <= expires_in_seconds <= MAX_CREDENTIAL_LIFETIME_SECONDS:
            raise _invalid("invalid_expiry", "credential lifetime must be between 1 second and 30 days")
        now = float(self._clock())
        if not math.isfinite(now) or now < 0:
            raise ConfigurationError("machine identity clock is invalid", details={"reason": "invalid_clock"})
        # Fixed alphabetic prefix ensures the CLI value is safe after --credential-id,
        # even when the random token_urlsafe component begins with '-'.
        credential_id = f"mc_{secrets.token_urlsafe(18)}"
        secret = secrets.token_urlsafe(32)
        token = f"m1.{credential_id}.{secret}"
        credential = MachineCredential(credential_id, clean_name, parsed_role, clean_scopes, now, now + expires_in_seconds, None)
        self._store.issue(credential, hashlib.sha256(token.encode("ascii")).hexdigest(), actor=actor, reason=clean_reason)
        return IssuedMachineCredential(credential, token)

    def list(self, *, context: ExecutionContext) -> tuple[MachineCredential, ...]:
        self._require_admin(context, "list machine identities")
        return self._store.list()

    def revoke(self, *, context: ExecutionContext, credential_id: object, reason: object) -> MachineCredential:
        actor, clean_reason = self._require_admin(context, reason)
        if not isinstance(credential_id, str) or _CREDENTIAL_ID_RE.fullmatch(credential_id) is None:
            raise _invalid("invalid_credential_id", "credential id is invalid")
        now = float(self._clock())
        if not math.isfinite(now) or now < 0:
            raise ConfigurationError("machine identity clock is invalid", details={"reason": "invalid_clock"})
        return self._store.revoke(credential_id, at=now, actor=actor, reason=clean_reason)

    def authenticate(self, token: object) -> MachineIdentity | None:
        if not isinstance(token, str) or len(token) > 256:
            return None
        if token.startswith("a2.") and self.grants is not None:
            return self.grants.authenticate(token)
        pieces = token.split(".")
        if len(pieces) != 3 or pieces[0] != "m1" or _CREDENTIAL_ID_RE.fullmatch(pieces[1]) is None:
            return None
        if not pieces[2] or any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for char in pieces[2]):
            return None
        found = self._store.authenticate_record(pieces[1])
        if found is None:
            return None
        credential, expected_digest = found
        supplied_digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        import hmac

        if not hmac.compare_digest(supplied_digest, expected_digest):
            return None
        now = float(self._clock())
        if (
            credential.revoked_at is not None
            or not math.isfinite(now)
            or now < 0
            or now < credential.issued_at
            or now >= credential.expires_at
        ):
            return None
        return MachineIdentity(f"machine:{credential.name}", credential.role, credential.scopes - RETIRED_SCOPES, credential.credential_id)


__all__ = [
    "MACHINE_SCOPES", "MAX_CREDENTIAL_LIFETIME_SECONDS", "MachineIdentity",
    "MachineCredential", "IssuedMachineCredential", "MachineIdentityStore",
    "MachineIdentityService", "validate_name", "validate_reason", "validate_scopes",
]
