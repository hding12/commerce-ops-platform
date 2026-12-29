"""Auth0 原生授权适配：只验证 JWT 与显式身份绑定，不签发或转发令牌。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit

from fastmcp.server.auth import RemoteAuthProvider
from fastmcp.server.auth.providers.jwt import JWTVerifier
from starlette.applications import Starlette

from ..application.contracts.errors import ConfigurationError
from ..web.security.machine import MCP_PATH

METADATA_PATH = "/.well-known/oauth-protected-resource" + MCP_PATH


class NativeOAuth:
    def __init__(self, *, issuer: str, resource: str, bindings: dict[str, str], verifier=None, supplements=None):
        issuer_url, resource_url = urlsplit(issuer), urlsplit(resource)
        for url in (issuer_url, resource_url):
            if (url.scheme != "https" or not url.hostname or url.username or url.password
                    or url.query or url.fragment or url.port not in (None, 443)):
                raise ConfigurationError("OAuth 配置必须使用明确的 HTTPS 地址")
        if issuer_url.path != "/" or resource_url.path != MCP_PATH:
            raise ConfigurationError("OAuth issuer 或资源路径无效")
        if not isinstance(bindings, dict) or len(bindings) > 100:
            raise ConfigurationError("OAuth 身份绑定无效")
        if any(not isinstance(sub, str) or not 1 <= len(sub) <= 256
               or any(ord(c) < 32 for c in sub)
               or not isinstance(grant, str) or not re.fullmatch(r"mg_[a-f0-9]{32}", grant)
               for sub, grant in bindings.items()):
            raise ConfigurationError("OAuth 身份绑定无效")
        if supplements is None:
            supplements = {}
        if not isinstance(supplements, dict) or any(
            key not in bindings.values() or not isinstance(value, str) or
            not re.fullmatch(r"mg_[a-f0-9]{32}", value) or value in bindings.values()
            for key, value in supplements.items()
        ):
            raise ConfigurationError("OAuth 附加授权无效")
        self.supplements = dict(supplements)
        self.issuer, self.resource, self.bindings = issuer, resource, dict(bindings)
        self.origin = f"{resource_url.scheme}://{resource_url.netloc}"
        self.verifier = verifier or JWTVerifier(jwks_uri=issuer + ".well-known/jwks.json",
            issuer=issuer, audience=resource, algorithm="RS256", required_scopes=["mcp.access"])
        self.provider = RemoteAuthProvider(token_verifier=self.verifier,
            authorization_servers=[issuer], base_url=self.origin,
            scopes_supported=["mcp.access", "offline_access"], required_scopes=["mcp.access"])
        self.metadata = Starlette(routes=self.provider.get_routes(MCP_PATH))
        self.slots = asyncio.Semaphore(4)

    @property
    def challenge(self):
        return f'Bearer resource_metadata="{self.origin}{METADATA_PATH}"'

    async def grant_for(self, bearer: str) -> str | None:
        # None 表示无效认证；空字符串表示已认证但没有平台授权。
        if not isinstance(bearer, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", bearer) or len(bearer) > 16384:
            return None
        try:
            async with asyncio.timeout(10), self.slots:
                token = await self.verifier.verify_token(bearer)
        except Exception:
            return None
        if not token or not token.claims or token.claims.get("iss") != self.issuer or "mcp.access" not in token.scopes:
            return None
        subject = token.claims.get("sub")
        # Auth0 client_credentials 令牌不是用户登录身份，永不绑定后台用户。
        if not isinstance(subject, str) or subject.endswith("@clients"):
            return None
        return self.bindings.get(subject, "")


def _protected_json(source):
    for parent in (source, *source.parents):
        if stat.S_ISLNK(os.lstat(parent).st_mode):
            raise ValueError()
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) not in (0o600, 0o640)
                or info.st_uid not in (0, os.geteuid())):
            raise ValueError()
        raw = os.read(fd, 65537)
    finally:
        os.close(fd)
    if len(raw) > 65536:
        raise ValueError()
    data = json.loads(raw)
    return data


def load_native_oauth(path: str | None):
    if path is None:
        return None
    try:
        source = Path(path)
        if not source.is_absolute():
            raise ValueError()
        data = _protected_json(source)
        if not isinstance(data, dict) or set(data) != {"issuer", "resource", "bindings"}:
            raise ValueError()
        # 独立文件仅保存授权编号映射，撤销任一授权后下次请求立即生效。
        extra = source.with_name(source.name + ".supplements")
        try:
            supplements = _protected_json(extra)
        except FileNotFoundError:
            supplements = {}
        if not isinstance(supplements, dict):
            raise ValueError()
        return NativeOAuth(**data, supplements=supplements)
    except Exception:
        raise ConfigurationError("OAuth 配置无效或文件权限不安全") from None
