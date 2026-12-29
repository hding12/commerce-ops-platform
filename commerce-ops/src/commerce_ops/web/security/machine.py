"""显式机器入口；复用 Application 角色权限，不允许退回浏览器认证。"""
from __future__ import annotations

import re
import uuid
from typing import Any
from urllib.parse import parse_qsl

from commerce_ops.application.system.machine_grants import Session
from commerce_ops.application.contracts import Capability, ErrorCode, PermissionDeniedError
from commerce_ops.application.contracts.capabilities import capabilities_for_role
from commerce_ops.application.system.machine_operations import MachineOperation, match_machine_operation, PRODUCT_QUERY_OPERATIONS

from .gate import ErrorResult, GateState, _single_header, _IDEMPOTENCY_RE

PREFIX = "/machine/v1"
REFRESH = PREFIX + "/identity/refresh"
TRANSPORT_HEADER = "x-commerce-machine-transport"
TRANSPORT_VALUE = "loopback-proxy-v1"
MACHINE_HOST = "machine.internal"
MCP_PATH = PREFIX + "/mcp"
MCP_METADATA_PATH = "/.well-known/oauth-protected-resource" + MCP_PATH
PRODUCT_QUERIES = {(op.method, op.path): ("product.read", Capability.READ) for op in PRODUCT_QUERY_OPERATIONS}

OPERATIONS = {
    **PRODUCT_QUERIES,
    ("GET", PREFIX + "/capabilities"): (None, Capability.READ),
    ("GET", PREFIX + "/products"): ("catalog.read", Capability.READ),
    ("GET", PREFIX + "/catalog/classifications"): ("catalog.read", Capability.READ),
    ("GET", PREFIX + "/catalog/classification-suggestion"): ("catalog.read", Capability.READ),
    ("POST", PREFIX + "/catalog/classifications"): ("catalog.classify", Capability.PRODUCT_WRITE),
    ("POST", PREFIX + "/catalog/categories"): ("catalog.manage", Capability.ADMIN),
}


class MachineSecurityGate:
    def __init__(self, service: Any, trusted_proxy_hosts: frozenset[str]) -> None:
        self.mcp = None
        self.native_oauth = None
        self.service = service
        self.trusted_proxy_hosts = trusted_proxy_hosts
        self.operations: tuple[MachineOperation, ...] = ()

    def register_operations(self, operations: tuple[MachineOperation, ...]) -> None:
        self.operations = operations

    def operation_for(self, scope: dict[str, Any]) -> MachineOperation | None:
        return match_machine_operation(scope.get("method", ""), scope.get("path", ""), self.operations)

    def requires_body(self, scope: dict[str, Any]) -> bool:
        operation = self.operation_for(scope)
        return bool(operation and operation.body_actions)

    def transport_error(self, scope):
        headers = scope.get("headers", [])
        peer = scope.get("client")
        if not peer or str(peer[0]).lower() not in self.trusted_proxy_hosts:
            return ErrorResult(401, ErrorCode.UNAUTHORIZED, "untrusted_source")
        if (_single_header(headers, "host") != MACHINE_HOST
                or _single_header(headers, TRANSPORT_HEADER) != TRANSPORT_VALUE):
            return ErrorResult(401, ErrorCode.UNAUTHORIZED, "machine_transport_required")
        if any(k.lower() in (b"origin", b"cookie", b"x-authenticated-user") for k, _ in headers):
            return ErrorResult(403, ErrorCode.FORBIDDEN, "machine_ambient_identity_forbidden")
        return None

    async def oauth_grant_for(self, scope):
        if (self.native_oauth is None or scope.get("path") != MCP_PATH
                or scope.get("raw_path", MCP_PATH.encode()) != MCP_PATH.encode()
                or scope.get("query_string") or scope.get("method") not in {"GET", "POST"}
                or self.transport_error(scope) is not None):
            return None
        auth = _single_header(scope.get("headers", []), "authorization")
        if not auth or not re.fullmatch(r"Bearer [A-Za-z0-9._~-]{32,16384}", auth):
            return None
        if auth[7:].startswith(("m1.", "a2.", "r2.")):
            return None
        return await self.native_oauth.grant_for(auth[7:])

    def inspect(self, scope: dict[str, Any], body: object = None, oauth_grant: str | None = None) -> tuple[GateState | Session | None, ErrorResult | None]:
        def reject(status: int, reason: str) -> tuple[None, ErrorResult]:
            code = {400: ErrorCode.INVALID_ARGUMENT, 401: ErrorCode.UNAUTHORIZED, 403: ErrorCode.FORBIDDEN}[status]
            return None, ErrorResult(status, code, reason)

        headers = scope.get("headers", [])
        error = self.transport_error(scope)
        if error is not None:
            return None, error
        auth = _single_header(headers, "authorization")
        maximum = 16384 if self.native_oauth is not None and scope.get("path") == MCP_PATH else 512
        if not auth or not re.fullmatch(r"Bearer [A-Za-z0-9._~-]{32," + str(maximum) + "}", auth):
            return reject(401, "machine_credential_invalid")
        if scope.get("path") == REFRESH:
            if (scope.get("method") != "POST" or scope.get("query_string")
                    or scope.get("raw_path", REFRESH.encode()) != REFRESH.encode()
                    or any(k.lower() == b"transfer-encoding" or
                           (k.lower() == b"content-length" and v != b"0") for k,v in headers)):
                return reject(400, "invalid_refresh_request")
            try:
                session = self.service.grants.refresh(auth[7:])
            except PermissionDeniedError:
                return reject(403, "machine_refresh_blocked")
            except Exception:
                return reject(401, "machine_refresh_unavailable")
            if session is None:
                return reject(401, "machine_grant_invalid")
            return session, None
        try:
            if oauth_grant is not None:
                if self.native_oauth is None or scope.get("path") != MCP_PATH:
                    return reject(403, "oauth_scope_denied")
                identity = self.service.grants.external_identity(oauth_grant)
                if identity is None:
                    return reject(403, "oauth_identity_not_authorized")
                link = getattr(self.native_oauth, "supplements", {}).get(oauth_grant)
                if link:
                    from ...application.system.product_access import supplement_identity
                    identity = supplement_identity(identity, self.service.grants.external_identity(link))
            else:
                identity = self.service.authenticate(auth[7:]) if self.service is not None else None
        except Exception:
            return reject(401, "machine_credential_invalid")
        if identity is None:
            return reject(401, "machine_credential_invalid")
        raw_path = scope.get("raw_path")
        if isinstance(raw_path, bytes) and b"%" in raw_path:
            return reject(400, "machine_path_invalid")
        operation = OPERATIONS.get((scope.get("method"), scope.get("path")))
        if scope.get("path") == MCP_PATH and self.mcp is not None:
            if scope["method"] not in {"GET", "POST"} or scope.get("query_string"):
                return reject(403, "machine_operation_not_allowed")
            operation = ("product.read", Capability.READ)
        if operation is None:
            machine_operation = self.operation_for(scope)
            if machine_operation is None:
                return reject(403, "machine_operation_not_allowed")
            try:
                query_string = scope.get("query_string", b"").decode("ascii", errors="strict")
                query_pairs = parse_qsl(query_string, keep_blank_values=True, strict_parsing=False)
            except (AttributeError, UnicodeDecodeError):
                return reject(400, "machine_query_invalid")
            query_names = [name for name, _ in query_pairs]
            if (set(query_names) - set(machine_operation.allowed_query_fields)
                    or len(query_names) != len(set(query_names))):
                return reject(400, "machine_query_invalid")
            body_authorization = machine_operation.scope_for_body(body)
            if body_authorization is None:
                return reject(400, "machine_action_not_allowed")
            required_scopes, required_capabilities = body_authorization
        else:
            required_scope, capability = operation
            required_scopes = frozenset({required_scope}) if required_scope else frozenset()
            required_capabilities = frozenset({capability})
        if (not required_scopes <= identity.scopes
                or not required_capabilities <= capabilities_for_role(identity.role)):
            return reject(403, "machine_scope_denied")
        idem = None
        if scope.get("path") != MCP_PATH and scope.get("method") in {"POST", "PUT", "PATCH"}:
            idem = _single_header(headers, "idempotency-key")
            if idem is None or _IDEMPOTENCY_RE.fullmatch(idem) is None:
                return reject(400, "invalid_idempotency_key")
        scope.setdefault("state", {})["machine_scopes"] = identity.scopes
        scope["state"]["grant_owner_admin"] = getattr(identity, "owner_admin", False)
        scope["state"]["grant_owner"] = getattr(identity, "owner", None)
        scope["state"]["machine_credential_id"] = getattr(identity, "credential_id", None)
        return GateState(identity.actor, identity.role, MACHINE_HOST, uuid.uuid4().hex, idem), None
