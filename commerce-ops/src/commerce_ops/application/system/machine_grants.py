"""自营机器身份的持续授权，不转换旧凭证，不增加业务 scope。"""
from dataclasses import asdict, dataclass, field
from functools import partial
import hashlib
import math
import re
import secrets

from commerce_ops.application.contracts import ExecutionContext, Role, Source, parse_role
from commerce_ops.application.contracts.capabilities import capabilities_for_role
from commerce_ops.application.contracts.errors import ConfigurationError, InvalidArgumentError
from .machine_identity import RETIRED_SCOPES, MachineIdentity, validate_name, validate_scopes

from .product_access import MCP_EDITS, READ_V2, check_bundle

ACCESS_SECONDS = 900
MAX_GRANT_SECONDS = 365 * 86400
KEY = r"mg_[a-z0-9]{32}"


def _token(kind, key):
    return f"{kind}.{key}.{secrets.token_urlsafe(32)}"


def _hash(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _key(kind, value):
    if isinstance(value, str) and re.fullmatch(kind + rf"\.({KEY})\.[A-Za-z0-9_-]{{43}}", value):
        return value.split(".")[1]
    return None


@dataclass(frozen=True)
class Grant:
    grant_id: str
    name: str
    owner: str
    role: Role
    scopes: frozenset[str]
    issued: float
    expires: float
    revoked: float | None = None
    generation: int = 0
    owner_admin: bool = field(default=False, repr=False, compare=False)

    @property
    def actor(self):
        return "machine:grant:" + self.grant_id

    def allowed(self, owner_role):
        validate_scopes(self.scopes, self.role, continuous=True, stored=True)
        check_bundle(self.scopes)
        return capabilities_for_role(self.role) <= capabilities_for_role(owner_role)

    def to_public(self):
        data = asdict(self)
        data.pop("owner_admin")
        return {**data, "role": self.role.value, "scopes": sorted(self.scopes)}


@dataclass(frozen=True)
class IssuedGrant:
    credential: Grant
    token: str = field(repr=False)

    def to_public(self):
        return self.credential.to_public()


@dataclass(frozen=True)
class Session:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float


class GrantService:
    def __init__(self, store, clock, gate, require_admin):
        self.store, self.clock, self.gate = store, clock, gate
        self.require_admin = require_admin

    def _now(self):
        now = float(self.clock())
        if not math.isfinite(now) or now < 0:
            raise ConfigurationError("授权时钟异常")
        return now

    def _check(self, context, connection):
        if self.gate is None:
            raise ConfigurationError("缺少维护门禁")
        self.gate.require_write_allowed_in_transaction(context, "machine.grant", connection)

    def issue(self, *, context, name, owner, role, scopes, expires_in_seconds, reason):
        actor, reason = self.require_admin(context, reason)
        return self._issue(context=context, name=validate_name(name), owner=owner, role=role, scopes=scopes,
                           expires_in_seconds=expires_in_seconds, actor=actor, reason=reason)

    def _issue(self, *, context, name, owner, role, scopes, expires_in_seconds, actor, reason, web_key=None):
        if not isinstance(name, str) or not re.fullmatch(r"\w[\w .-]{0,63}", name.strip()):
            raise InvalidArgumentError("应用名称须为 1 至 64 个字，支持文字、数字、空格、点、横线和下划线")
        role = parse_role(role)
        scopes = validate_scopes(scopes, role, continuous=True)
        check_bundle(scopes)
        if scopes.intersection({"sales.read", "sales.export"}):
            raise InvalidArgumentError("销售需独立店铺授权，持续授权暂不支持")
        if type(expires_in_seconds) is not int or not 1 <= expires_in_seconds <= MAX_GRANT_SECONDS:
            raise InvalidArgumentError("授权期限须为 1 秒至 365 天")
        now = self._now()
        grant = Grant("mg_" + secrets.token_hex(16), name.strip(), validate_name(owner),
                      role, scopes, now, now + expires_in_seconds)
        token = _token("r2", grant.grant_id)
        self.store.create(grant, _hash(token), actor, reason, partial(self._check, context), web_key=web_key)
        return IssuedGrant(grant, token)

    def list(self, *, context):
        self.require_admin(context, "list grants")
        return self.store.grants()

    def revoke(self, *, context, credential_id, reason):
        actor, reason = self.require_admin(context, reason)
        if not isinstance(credential_id, str) or not re.fullmatch(KEY, credential_id):
            raise InvalidArgumentError("授权 ID 无效")
        return self.store.revoke(credential_id, actor, reason, self._now())

    def authenticate(self, token):
        key = _key("a2", token)
        grant = key and self.store.access(key, _hash(token), self._now)
        if grant:
            effective = grant.scopes | {"product.read"} if READ_V2 in grant.scopes or grant.scopes.intersection(MCP_EDITS) else grant.scopes
            return MachineIdentity(grant.actor, grant.role, effective - RETIRED_SCOPES, grant.grant_id, grant.owner, grant.owner_admin)
        return None

    def external_identity(self, grant_id):
        """仅供已验证外部身份的适配器使用；每次复查原授权与后台用户。"""
        if not isinstance(grant_id, str) or not re.fullmatch(KEY, grant_id):
            return None
        grant = self.store.current(grant_id, self._now())
        if grant is None:
            return None
        effective = grant.scopes | {"product.read"} if READ_V2 in grant.scopes or grant.scopes.intersection(MCP_EDITS) else grant.scopes
        return MachineIdentity(grant.actor, grant.role, effective - RETIRED_SCOPES, grant.grant_id, grant.owner, grant.owner_admin)

    def refresh(self, token):
        key = _key("r2", token)
        if not key:
            return None
        access, refresh = _token("a2", key), _token("r2", key)

        def guard(connection, grant):
            self._check(ExecutionContext(grant.actor, Source.WEB, capabilities_for_role(grant.role)), connection)

        end = self.store.rotate(key, _hash(token), _hash(refresh), _hash(access),
                                ACCESS_SECONDS, self._now, guard)
        return Session(access, refresh, end) if end else None
