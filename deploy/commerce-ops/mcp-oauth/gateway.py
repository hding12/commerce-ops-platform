"""独立 OAuth 适配器。业务请求只经既有回环机器入口，不导入业务仓储。"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import secrets
import stat
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet
from fastmcp.server.auth.oidc_proxy import OIDCProxy
from key_value.aio.stores.filetree import FileTreeStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

BACKEND = "http://127.0.0.1:8081"
MACHINE_PATH = "/machine/v1/mcp"
PREFIX = "/mcp-oauth"
TOKEN = re.compile(r"[ar]2\.mg_[a-z0-9]{32}\.[A-Za-z0-9_-]{43}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def private_read(path: Path, limit=65536) -> bytes:
    """仅供受控客户端使用；错误不含文件内容，拒绝链接和非私有文件。"""
    for ancestor in (path, *path.parents):
        if stat.S_ISLNK(os.lstat(ancestor).st_mode):
            raise ValueError("不允许凭证路径包含符号链接")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid not in (0, os.geteuid()):
            raise ValueError("配置文件权限不安全")
        value = os.read(fd, limit + 1)
        if len(value) > limit:
            raise ValueError("配置文件过大")
        return value
    finally:
        os.close(fd)


def atomic_private(path: Path, value: dict):
    temporary = path.with_name(path.name + "." + secrets.token_hex(8))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        if temporary.exists():
            temporary.unlink()


class Broker:
    """每个绑定独立续期；刷新前持久记录 pending，不确定结果不重试。"""
    def __init__(self, root: Path, http: httpx.AsyncClient, clock=time.time):
        self.root, self.http, self.clock = root, http, clock
        self.locks: dict[str, asyncio.Lock] = {}

    async def token(self, binding: str) -> str:
        if not isinstance(binding, str) or not NAME.fullmatch(binding):
            raise ValueError("无效身份绑定")
        lock = self.locks.setdefault(binding, asyncio.Lock())
        async with lock:
            path = self.root / (binding + ".json")
            record = json.loads(private_read(path))
            if record.get("pending"):
                raise ValueError("续期结果待核对，请管理员重新授权")
            if record.get("expires_at", 0) > self.clock() + 60:
                access = record.get("access_token", "")
                if TOKEN.fullmatch(access) and access.startswith("a2."):
                    return access
                raise ValueError("访问凭证格式错误")
            refresh = record.get("refresh_token", "")
            if not TOKEN.fullmatch(refresh) or not refresh.startswith("r2."):
                raise ValueError("持续授权格式错误")
            atomic_private(path, {"refresh_token": refresh, "pending": True})
            # 无自动重试；请求/响应不确定时保留 pending，阻止消费旧 refresh token。
            response = await self.http.post(BACKEND + "/machine/v1/identity/refresh",
                                           headers={"Authorization": "Bearer " + refresh}, content=b"")
            if response.status_code != 200:
                raise ValueError("持续授权续期失败")
            result = response.json()
            access, successor = result.get("access_token", ""), result.get("refresh_token", "")
            end = result.get("expires_at")
            if (not TOKEN.fullmatch(access) or not access.startswith("a2.")
                    or not TOKEN.fullmatch(successor) or not successor.startswith("r2.")
                    or access.split(".")[1] != refresh.split(".")[1]
                    or successor.split(".")[1] != refresh.split(".")[1]
                    or type(end) not in (float, int) or not self.clock() < end <= self.clock() + 901):
                raise ValueError("续期响应格式错误")
            atomic_private(path, {"access_token": access, "refresh_token": successor,
                                  "expires_at": end, "pending": False})
            return access


class Gateway:
    def __init__(self, provider, config, state: Path, http, broker):
        self.provider, self.config, self.state, self.http, self.broker = provider, config, state, http, broker
        self.slots = asyncio.Semaphore(4)

    def unauthorized(self):
        resource = self.config["public_origin"] + "/.well-known/oauth-protected-resource/mcp"
        return JSONResponse({"error": "invalid_token"}, status_code=401,
                            headers={"WWW-Authenticate": f'Bearer resource_metadata="{resource}"', "Cache-Control": "no-store"})

    async def identity(self, request):
        values = request.headers.getlist("authorization")
        if len(values) != 1 or not re.fullmatch(r"Bearer [A-Za-z0-9._~-]{32,16384}", values[0]):
            return None
        try:
            token = await self.provider.load_access_token(values[0][7:])
        except Exception:
            return None
        if not token or not token.claims or token.claims.get("iss") != self.config["issuer"]:
            return None
        subject = token.claims.get("sub")
        if not isinstance(subject, str) or not 1 <= len(subject) <= 256:
            return None
        return subject

    async def whoami(self, request):
        subject = await self.identity(request)
        if subject is None:
            return self.unauthorized()
        return JSONResponse({"issuer": self.config["issuer"], "subject": subject}, headers={"Cache-Control": "no-store"})

    async def mcp(self, request):
        if request.method not in ("POST", "GET", "DELETE"):
            return Response(status_code=405)
        if request.query_params or "cookie" in request.headers or "origin" in request.headers or "x-authenticated-user" in request.headers:
            return JSONResponse({"error": "ambient_identity_forbidden"}, status_code=403)
        if self.slots.locked():
            return Response(status_code=429)
        async with self.slots:
            subject = await self.identity(request)
            if subject is None:
                return self.unauthorized()
            try:
                bindings = json.loads(private_read(self.state / "bindings.json"))
                binding = bindings.get(subject)
            except Exception:
                return JSONResponse({"error": "authorization_unavailable"}, status_code=503)
            if binding is None:
                return JSONResponse({"error": "identity_not_authorized"}, status_code=403)
            if request.method != "POST":
                return Response(status_code=405, headers={"Allow": "POST"})
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 32768:
                    return Response(status_code=413)
            try:
                bearer = await self.broker.token(binding)
            except Exception:
                return JSONResponse({"error": "grant_unavailable", "next_action": "联系平台管理员核对持续授权；不要重发修改。"}, status_code=403)
            headers = {"Authorization": "Bearer " + bearer, "Content-Type": "application/json",
                       "Accept": "application/json, text/event-stream"}
            version = request.headers.get("mcp-protocol-version")
            if version:
                headers["MCP-Protocol-Version"] = version
            try:
                response = await self.http.post(BACKEND + MACHINE_PATH, headers=headers, content=bytes(body))
            except httpx.HTTPError:
                return JSONResponse({"error": "upstream_result_unknown", "next_action": "先查询确认执行结果，不要盲目重发。"}, status_code=502)
            # 不将机机 token 或内部 header 返回；协议正文和工具 schema 原样保留。
            return Response(response.content, status_code=response.status_code,
                            headers={"Content-Type": response.headers.get("content-type", "application/json"),
                                     "Cache-Control": "private, no-store"})



class Boundary:
    """限制公开授权入口的请求大小、并发和动态注册总量。"""
    def __init__(self, app, root):
        self.app, self.root = app, root
        self.slots = asyncio.Semaphore(16)
        self.registration_lock = asyncio.Lock()
        self.registrations = []

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if self.slots.locked():
            return await Response(status_code=503)(scope, receive, send)
        async with self.slots:
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body.extend(message.get("body", b""))
                if len(body) > 65536:
                    return await Response(status_code=413)(scope, receive, send)
                if not message.get("more_body"):
                    break
            sent = False
            async def replay():
                nonlocal sent
                if sent:
                    return await receive()
                sent = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            if scope["path"] == PREFIX + "/register" and scope["method"] == "POST":
                async with self.registration_lock:
                    now = time.monotonic()
                    self.registrations = [t for t in self.registrations if now-t < 60]
                    path = self.root / "registration-budget.json"
                    try:
                        count = json.loads(private_read(path))["issued"]
                    except FileNotFoundError:
                        count = 0
                    if count >= 100 or len(self.registrations) >= 10:
                        return await JSONResponse({"error":"registration_limit_reached"},status_code=429)(scope,replay,send)
                    # 先预留容量，失败不回收，避免崩溃绕过配额。管理员清理后才能重置预算。
                    atomic_private(path, {"issued": count+1})
                    self.registrations.append(now)
                    return await self.app(scope,replay,send)
            await self.app(scope, replay, send)


def make_app(provider, config, state, http, broker, lifespan=None):
    gateway = Gateway(provider, config, state, http, broker)
    routes = provider.get_routes("/mcp")
    resource = next(r for r in routes if r.path == "/.well-known/oauth-protected-resource/mcp")
    metadata = next(r for r in routes if r.path == "/.well-known/oauth-authorization-server")
    oauth = [r for r in routes if r is not resource and r is not metadata]
    # RFC 8414：带路径 issuer 的元数据路径在主机根目录。
    app = Starlette(lifespan=lifespan, routes=[
        Route("/mcp", gateway.mcp, methods=["GET", "POST", "DELETE"]),
        Route("/mcp-oauth/identity", gateway.whoami),
        Route("/.well-known/oauth-protected-resource/mcp", resource.endpoint, methods=list(resource.methods)),
        Route("/.well-known/oauth-authorization-server/mcp-oauth", metadata.endpoint, methods=list(metadata.methods)),
        Mount(PREFIX, app=Starlette(routes=oauth)),
    ])
    app.add_middleware(Boundary, root=state)
    return app


def create_app():
    """生产工厂。配置失败即拒绝启动；此进程不访问业务数据根。"""
    root = Path(os.environ["COMMERCE_MCP_OAUTH_ROOT"])
    info = os.lstat(root)
    if not root.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("OAuth 配置目录必须是绝对路径私有目录")
    config = json.loads(private_read(root / "config.json"))
    origin, issuer = config["public_origin"], config["issuer"]
    for value in (origin, issuer):
        url = urlsplit(value)
        if url.scheme != "https" or not url.netloc or url.username or url.password or url.query or url.fragment:
            raise ValueError("OAuth URL 必须使用 HTTPS")
    if urlsplit(origin).path or urlsplit(issuer).path != "/":
        raise ValueError("OAuth URL 路径无效")
    redirects = config["allowed_client_redirect_uris"]
    if not isinstance(redirects, list) or not redirects:
        raise ValueError("必须显式设置客户端回调允许清单")
    if any(not isinstance(x, str) or not (x in ("http://127.0.0.1:*/*", "http://localhost:*/*") or (x.startswith("https://") and "*" not in x)) for x in redirects):
        raise ValueError("客户端回调仅允许回环动态端口或明确 HTTPS URL")
    client_secret = private_read(root / "client-secret.txt", 2048).decode().strip()
    signing_key = private_read(root / "signing-key.txt", 2048).strip()
    encryption_key = private_read(root / "encryption-key.txt", 2048).strip()
    if not 16 <= len(client_secret) <= 1024 or len(signing_key) < 32:
        raise ValueError("OAuth 密钥配置无效")
    for name in ("oauth-state", "grants"):
        directory = root / name
        directory.mkdir(mode=0o700, exist_ok=True)
        st = os.lstat(directory)
        if not stat.S_ISDIR(st.st_mode) or st.st_mode & 0o077:
            raise ValueError("OAuth 状态目录权限不安全")
    lock = os.open(root / "gateway.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 一个进程拥有刷新状态；禁止多 worker。
    http = httpx.AsyncClient(timeout=35, follow_redirects=False, trust_env=False)
    store = FernetEncryptionWrapper(key_value=FileTreeStore(data_directory=root / "oauth-state"),
                                    fernet=Fernet(encryption_key), raise_on_decryption_error=False)
    provider = OIDCProxy(config_url=issuer + ".well-known/openid-configuration", client_id=config["client_id"],
        client_secret=client_secret, audience=config["audience"], algorithm="RS256",
        required_scopes=["openid", "offline_access", "mcp.access"], base_url=origin + PREFIX,
        resource_base_url=origin, client_storage=store, jwt_signing_key=signing_key,
        allowed_client_redirect_uris=redirects, token_endpoint_auth_method="client_secret_post",
        require_authorization_consent=True, forward_resource=False, enable_cimd=False,
        fastmcp_access_token_expiry_seconds=900)
    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await http.aclose()
            os.close(lock)
    return make_app(provider, config, root, http, Broker(root / "grants", http), lifespan)
