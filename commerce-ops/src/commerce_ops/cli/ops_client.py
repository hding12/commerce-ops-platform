"""Thin HTTP client for local, authenticated machine catalog operations."""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import math
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

_MAX_TOKEN_BYTES = 4096
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_CATEGORY_SCHEMA_BYTES = 16 * 1024 * 1024
_MAX_MEDIA_BYTES = 20 * 1024 * 1024
_MAX_INPUT_BYTES = 1024 * 1024
_TIMEOUT_SECONDS = 20
_AI_TIMEOUT_SECONDS = 180
_PATH_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z")


class _ClientError(Exception):
    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class _RefreshBlocked(_ClientError):
    """服务端明确拒绝本次轮换，未消费刷新凭证。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


@dataclass(frozen=True, slots=True)
class _BinaryResponse:
    content_type: str
    data: bytes = field(repr=False)


def _read_token(path: str) -> str:
    try:
        flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                 getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise _ClientError("token 文件必须是当前用户拥有、权限为 0600 的普通文件。", 3)
            if info.st_size <= 0 or info.st_size > _MAX_TOKEN_BYTES:
                raise _ClientError("token 文件大小无效。", 3)
            data = os.read(fd, _MAX_TOKEN_BYTES + 1)
            if len(data) > _MAX_TOKEN_BYTES:
                raise _ClientError("token 文件大小无效。", 3)
        finally:
            os.close(fd)
    except _ClientError:
        raise
    except OSError:
        raise _ClientError("无法安全读取 token 文件。", 3) from None
    try:
        token = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _ClientError("token 文件格式无效。", 3) from None
    if token.endswith("\r\n"):
        token = token[:-2]
    elif token.endswith(("\n", "\r")):
        token = token[:-1]
    if not token or any(ord(char) > 127 or char.isspace() for char in token) or not all(
        char.isascii() and (char.isalnum() or char in "._~-") for char in token
    ):
        raise _ClientError("token 文件格式无效。", 3)
    return token


def _validate_base_url(value: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError
        if (parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
                or "?" in value or "#" in value):
            raise ValueError
        address = ipaddress.ip_address(parsed.hostname)
        if not address.is_loopback:
            raise ValueError
        if parsed.port not in (None, 80 if parsed.scheme == "http" else 443):
            # Non-default ports are normal for local service instances.
            if not (1 <= parsed.port <= 65535):
                raise ValueError
        if parsed.path not in ("", "/"):
            raise ValueError
        host = f"[{address.compressed}]" if address.version == 6 else address.compressed
        netloc = host + (f":{parsed.port}" if parsed.port else "")
        return urllib.parse.urlunsplit((parsed.scheme, netloc, "", "", ""))
    except (ValueError, TypeError):
        raise _ClientError("base URL 必须使用 HTTP(S) 和字面回环 IP，且不能包含凭证、路径、查询或片段。", 3) from None


def _read_json_file(path: str) -> object:
    try:
        with open(path, "rb") as stream:
            raw = stream.read(_MAX_INPUT_BYTES + 1)
    except OSError:
        raise _ClientError("无法读取 JSON 输入文件。", 2) from None
    if len(raw) > _MAX_INPUT_BYTES:
        raise _ClientError("JSON 输入文件过大。", 2)

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_value: str) -> object:
        raise ValueError("non-finite JSON number")

    try:
        value = json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise _ClientError("JSON 输入文件格式无效。", 2) from None
    if not isinstance(value, dict):
        raise _ClientError("JSON 输入必须是对象。", 2)
    return value


def _load_operations() -> dict[str, Any]:
    """Load the shared explicit operation allowlist only when invoke/discover runs."""
    try:
        from commerce_ops.application.system.machine_operations import MACHINE_OPERATIONS, PRODUCT_QUERY_OPERATIONS
    except (ImportError, AttributeError):
        raise _ClientError("机器操作注册表不可用。", 3) from None
    return {operation.name: operation for operation in (*MACHINE_OPERATIONS, *PRODUCT_QUERY_OPERATIONS)}


def _read_optional_object(path: str | None, label: str) -> dict[str, object]:
    if path is None:
        return {}
    value = _read_json_file(path)
    if not isinstance(value, dict):  # Kept explicit for type narrowing and future loaders.
        raise _ClientError(f"{label} JSON 必须是对象。", 2)
    return value


def _operation_request(operation: Any, params: dict[str, object], query: dict[str, object],
                       body: dict[str, object] | None) -> tuple[str, str, dict[str, object], object | None, bool]:
    expected_params = set(operation.path_params)
    if set(params) != expected_params:
        raise _ClientError("path 参数必须与操作注册表要求完全一致。", 2)
    path = operation.path
    if (not isinstance(path, str) or not path.startswith("/machine/v1/")
            or "?" in path or "#" in path
            or tuple(re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", path)) != tuple(operation.path_params)):
        raise _ClientError("机器操作注册表 path 定义无效。", 3)
    for name in operation.path_params:
        value = params[name]
        external_association_listing = (
            operation.name == "channel.listing"
            and name == "listing_key"
            and isinstance(value, str)
            and re.fullmatch(r"external:[A-Za-z0-9][A-Za-z0-9._-]{0,199}", value) is not None
        )
        if not isinstance(value, str) or (not _PATH_TOKEN.fullmatch(value) and not external_association_listing):
            raise _ClientError("path 参数必须是单个 ASCII 标识符 token。", 2)
        path = path.replace("{" + name + "}", urllib.parse.quote(value, safe=":" if external_association_listing else ""))
    if "{" in path or "}" in path:
        raise _ClientError("操作注册表中的 path 参数定义无效。", 3)

    allowed_query = set(operation.allowed_query_fields)
    if set(query) - allowed_query:
        raise _ClientError("query 包含该操作未注册的字段。", 2)
    for key, value in query.items():
        if (not isinstance(key, str) or not key or not isinstance(value, (str, int, float, bool))
                or isinstance(value, float) and not math.isfinite(value)):
            raise _ClientError("query 值必须是单值字符串、数字或布尔值。", 2)
    method = operation.method.upper()
    if method in {"POST", "PATCH"}:
        if body is None:
            request_body: object | None = None
        else:
            schema = operation.input_schema
            if isinstance(schema, dict):
                fields = schema.get("properties")
                if (isinstance(fields, dict) and schema.get("additionalProperties") is False
                        and set(body) - set(fields)):
                    raise _ClientError("input 包含该操作 schema 未注册的字段。", 2)
            request_body = body
    else:
        if body is not None:
            raise _ClientError("只读操作不接受 --input。", 2)
        request_body = None
    response_kind = getattr(operation, "response_kind", "json")
    if response_kind not in {"json", "binary"}:
        raise _ClientError("机器操作注册表包含不支持的 response_kind。", 3)
    if response_kind == "binary" and method != "GET":
        raise _ClientError("只有 GET 操作可声明二进制响应。", 3)
    content_types = tuple(getattr(operation, "content_types", ()))
    allowed_media_types = {"image/jpeg", "image/png", "image/webp"}
    if response_kind == "binary" and (
        not content_types or not set(content_types) <= allowed_media_types
    ):
        raise _ClientError("媒体操作注册表的 Content-Type allowlist 无效。", 3)
    return method, path, query, request_body, response_kind == "binary"


def _write_media_exclusive(path: str, response: _BinaryResponse) -> int:
    try:
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_CLOEXEC", 0))
        fd = os.open(path, flags, 0o600)
    except (OSError, ValueError):
        raise _ClientError("无法安全创建媒体输出文件；目标必须不存在且不能是符号链接。", 2) from None
    size = 0
    created = os.fstat(fd)
    try:
        if not stat.S_ISREG(created.st_mode) or created.st_uid != os.getuid() or created.st_mode & 0o077:
            raise _ClientError("媒体输出文件权限或类型无效。", 2)
        view = memoryview(response.data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            size += written
            view = view[written:]
        os.fsync(fd)
    except _ClientError:
        os.close(fd)
        _remove_partial_media(path, created)
        raise
    except OSError:
        os.close(fd)
        _remove_partial_media(path, created)
        raise _ClientError("写入媒体输出文件失败。", 2) from None
    os.close(fd)
    return size


def _remove_partial_media(path: str, created: os.stat_result) -> None:
    try:
        current = os.lstat(path)
        if stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == (created.st_dev, created.st_ino):
            os.unlink(path)
    except OSError:
        pass


def _require_new_media_target(path: str) -> None:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        raise _ClientError("无法安全检查媒体输出路径。", 2) from None
    raise _ClientError("媒体输出目标必须不存在；不会覆盖现有文件。", 2)


@dataclass
class _HttpClient:
    base_url: str
    token: str = field(repr=False)

    def request(self, method: str, path: str, *, query: dict[str, object] | None = None,
                body: object | None = None, idempotency_key: str | None = None,
                timeout: float | None = None, expect_media: bool = False,
                allowed_content_types: tuple[str, ...] = ()) -> object:
        # Paris official attribute domains can exceed the ordinary JSON limit.
        # Keep the larger bound exclusive to this registered, read-only resource.
        schema_read = method == "GET" and re.fullmatch(
            r"/machine/v1/channel/categories/[A-Za-z0-9][A-Za-z0-9._-]{0,255}/attributes", path,
        ) is not None
        max_bytes = (_MAX_MEDIA_BYTES if expect_media else
                     _MAX_CATEGORY_SCHEMA_BYTES if schema_read else _MAX_RESPONSE_BYTES)
        url = self.base_url + path
        if query is not None:
            url += "?" + urllib.parse.urlencode(query)
        accept = ", ".join(allowed_content_types) if expect_media else "application/json"
        headers = {"Accept": accept, "Authorization": "Bearer " + self.token}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
        try:
            with opener.open(request, timeout=_TIMEOUT_SECONDS if timeout is None else timeout) as response:
                raw = response.read(max_bytes + 1)
                content_type = response.headers.get_content_type().lower()
                declared_length = response.headers.get("Content-Length")
                if declared_length is not None and len(raw) <= max_bytes:
                    if not declared_length.isdigit() or int(declared_length) != len(raw):
                        raise http.client.IncompleteRead(raw)
        except urllib.error.HTTPError as error:
            try:
                raw = error.read(_MAX_RESPONSE_BYTES + 1)
            except (OSError, http.client.HTTPException):
                raw = b""
            if path == "/machine/v1/identity/refresh":
                if error.code == 403:
                    raise _RefreshBlocked("续期被门禁阻止，请检查维护状态。", 3) from None
                raise _ClientError("续期被拒绝，请检查持续授权状态。", 3) from None
            self._emit_error(raw, error.code, self.token)
            message = "服务错误 envelope 已输出。"
            if method in {"POST", "PATCH"} and (error.code >= 500 or 300 <= error.code < 400):
                message += " 写入结果未知；请用相同幂等键核对，不会自动重发。"
            raise _ClientError(message) from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
            message = "无法连接本地服务或请求超时。"
            if method in {"POST", "PATCH"}:
                message += "写入结果未知；请用相同幂等键核对，不会自动重发。"
            raise _ClientError(message) from None
        if len(raw) > max_bytes:
            message = "服务响应超过大小限制。"
            if method in {"POST", "PATCH"}:
                message += " 写入结果未知；请用相同幂等键核对，不会自动重发。"
            raise _ClientError(message)
        if expect_media:
            if content_type not in set(allowed_content_types):
                raise _ClientError("媒体读取返回了不支持的 Content-Type。")
            if not raw:
                raise _ClientError("媒体读取返回了空文件。")
            return _BinaryResponse(content_type=content_type, data=raw)
        if method in {"POST", "PATCH"} and not raw:
            raise _ClientError(
                "服务返回了空响应。写入结果未知；请用相同幂等键核对，不会自动重发。"
            )
        try:
            return self._decode(raw)
        except _ClientError as error:
            if method in {"POST", "PATCH"}:
                raise _ClientError(
                    "服务返回了无效 JSON。写入结果未知；请用相同幂等键核对，不会自动重发。"
                ) from None
            raise error

    @staticmethod
    def _decode(raw: bytes) -> object:
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _ClientError("服务返回了无效 JSON。") from None

    @classmethod
    def _emit_error(cls, raw: bytes, status: int, token: str) -> None:
        if len(raw) > _MAX_RESPONSE_BYTES:
            print(json.dumps({"error": {"status": status, "message": "服务错误响应过大。"}}, ensure_ascii=False), file=sys.stderr)
            return
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            envelope = {"error": {"status": status, "message": "服务请求失败。"}}
        rendered = json.dumps(envelope, ensure_ascii=False, sort_keys=True)
        print(rendered.replace(token, "[redacted]"), file=sys.stderr)


def _configure(parser: argparse.ArgumentParser) -> None:
    parser.description = "仅允许 HTTP(S) 字面回环 IP；HTTPS 使用系统证书验证。"
    parser.add_argument(
        "--base-url", default="http://127.0.0.1:18081",
        help="本地回环服务地址（默认: http://127.0.0.1:18081；HTTPS 使用系统证书验证）",
    )
    parser.add_argument("--token-file", required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("discover", help="读取机器 API capabilities")
    listing = actions.add_parser("catalog-list", help="读取商品 catalog 页面；--all 只读遍历，最多 1000 页")
    listing.add_argument("--limit", type=int, default=100)
    listing.add_argument("--offset", type=int, default=0)
    listing.add_argument("--q", default="")
    listing.add_argument("--category-id")
    listing.add_argument("--all", action="store_true", help="只读遍历所有分页")
    actions.add_parser("classifications", help="读取分类树及商品分类")
    assign = actions.add_parser("assign", help="提交商品分类变更")
    upsert = actions.add_parser("category-upsert", help="创建或更新导航类目")
    for parser in (assign, upsert):
        parser.add_argument("--input", required=True)
        parser.add_argument("--idempotency-key", required=True)
    invoke = actions.add_parser("invoke", help="调用 registry 中明确注册的机器操作")
    invoke.add_argument("operation", help="机器操作名；不接受任意 HTTP path")
    invoke.add_argument("--params", help="path 参数 JSON 文件")
    invoke.add_argument("--query", help="query JSON 文件")
    invoke.add_argument("--input", help="JSON 请求体文件")
    invoke.add_argument("--output", help="仅限已注册媒体读取操作；新文件路径")
    invoke.add_argument("--idempotency-key")
    invoke.add_argument("--timeout", type=float, help="覆盖等待时间，限 1 到 600 秒")


def _session_token(base_url: str, path: str) -> str:
    """共享凭证文件的进程锁定同一目录，锁内重读并原子替换。"""
    import fcntl
    import tempfile
    import time

    initial = _read_token(path)
    if not initial.startswith("r2."):
        return initial
    parent = os.path.dirname(os.path.abspath(path))
    try:
        if os.path.realpath(parent) != parent:
            raise _ClientError("持续授权目录不允许符号链接。", 3)
        directory = os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise _ClientError("持续授权要求当前用户独占目录。", 3)
            fcntl.flock(directory, fcntl.LOCK_EX)
            value = _read_token(path)
            fields = value.split("~")
            refresh = fields[0]
            if fields[-1] == "pending":
                raise _ClientError("上次续期结果未知，请管理员核对并重新授权。", 3)
            if not re.fullmatch(r"r2\.mg_[a-f0-9]{32}\.[A-Za-z0-9_-]{43}", refresh):
                raise _ClientError("授权格式无效。", 3)
            key = refresh.split(".")[1]
            pattern = rf"a2\.{key}\.[A-Za-z0-9_-]{{43}}"
            if len(fields) == 3 and re.fullmatch(pattern, fields[1]) and fields[2].isdigit():
                if time.time() + 60 < int(fields[2]):
                    return fields[1]
            # 先持久化未决标记。断线或进程退出后不再次消费同一凭证。
            def persist(content):
                fd, temp = tempfile.mkstemp(dir=parent, prefix=".grant-")
                try:
                    with os.fdopen(fd, "w") as stream:
                        stream.write(content + "\n")
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temp, path)
                    os.fsync(directory)
                finally:
                    try:
                        os.unlink(temp)
                    except FileNotFoundError:
                        pass

            persist(refresh + "~pending")
            try:
                response = _HttpClient(base_url, refresh).request("POST", "/machine/v1/identity/refresh")
            except _RefreshBlocked:
                persist(value)
                raise
            if not isinstance(response, dict):
                raise _ClientError("续期响应无效。", 3)
            access = response.get("access_token")
            successor = response.get("refresh_token")
            expires = response.get("expires_at")
            if (not isinstance(access, str) or not re.fullmatch(pattern, access)
                    or not isinstance(successor, str) or successor == refresh
                    or not re.fullmatch(rf"r2\.{key}\.[A-Za-z0-9_-]{{43}}", successor)
                    or type(expires) not in (int, float) or not math.isfinite(expires)):
                raise _ClientError("续期响应无效，请核对授权。", 3)
            persist(f"{successor}~{access}~{int(expires)}")
            return access
        finally:
            os.close(directory)
    except (OSError, ValueError, OverflowError):
        raise _ClientError("持续授权文件不可用，请检查授权状态和目录权限。", 3) from None


def _handler(args: argparse.Namespace) -> int:
    try:
        base_url = _validate_base_url(args.base_url)
        token = _session_token(base_url, args.token_file)
        client = _HttpClient(base_url, token)
        action = args.action
        if action == "discover":
            result = client.request("GET", "/machine/v1/capabilities")
        elif action == "invoke":
            operations = _load_operations()
            operation = operations.get(args.operation)
            if operation is None:
                raise _ClientError("未知机器操作名。", 2)
            method = operation.method.upper()
            if method not in {"GET", "POST", "PATCH"}:
                raise _ClientError("机器操作注册表包含不支持的 method。", 3)
            params = _read_optional_object(args.params, "params")
            query = _read_optional_object(args.query, "query")
            body = _read_json_file(args.input) if args.input is not None else None
            if body is not None and not isinstance(body, dict):
                raise _ClientError("input JSON 必须是对象。", 2)
            request_method, path, request_query, request_body, expect_media = _operation_request(
                operation, params, query, body
            )
            if expect_media and args.output is None:
                raise _ClientError("媒体读取操作必须提供 --output 新文件路径。", 2)
            if not expect_media and args.output is not None:
                raise _ClientError("--output 仅适用于已注册的媒体读取操作。", 2)
            if expect_media:
                _require_new_media_target(args.output)
            is_write = request_method in {"POST", "PATCH"}
            key = args.idempotency_key
            if is_write:
                if key is None:
                    raise _ClientError("POST/PATCH 操作必须提供 --idempotency-key。", 2)
                if (not key or len(key) > 128 or not key[0].isascii() or not key[0].isalnum()
                        or not all(char.isascii() and (char.isalnum() or char in "._-") for char in key)):
                    raise _ClientError("幂等键格式无效。", 2)
            elif key is not None:
                raise _ClientError("只读操作不接受 --idempotency-key。", 2)
            if args.timeout is not None and not 1 <= args.timeout <= 600:
                raise _ClientError("timeout 必须在 1 到 600 秒之间。", 2)
            capability = getattr(operation, "required_capability", None)
            capability_value = getattr(capability, "value", capability)
            timeout = args.timeout
            if timeout is None:
                timeout = _AI_TIMEOUT_SECONDS if (
                    capability_value == "ai.invoke" or operation.name.startswith("channel.ai_")
                ) else _TIMEOUT_SECONDS
            result = client.request(
                request_method, path, query=request_query or None, body=request_body,
                idempotency_key=key, timeout=timeout, expect_media=expect_media,
                allowed_content_types=tuple(getattr(operation, "content_types", ())),
            )
            if expect_media:
                if not isinstance(result, _BinaryResponse):
                    raise _ClientError("媒体操作没有返回有效二进制响应。")
                bytes_written = _write_media_exclusive(args.output, result)
                result = {"content_type": result.content_type, "bytes_written": bytes_written,
                          "output": args.output}
        elif action == "classifications":
            result = client.request("GET", "/machine/v1/catalog/classifications")
        elif action == "catalog-list":
            if not 1 <= args.limit <= 100 or args.offset < 0:
                raise _ClientError("limit 必须为 1 到 100，offset 必须大于等于 0。", 2)
            query: dict[str, object] = {"limit": args.limit, "offset": args.offset, "q": args.q}
            if args.category_id is not None:
                query["category_id"] = args.category_id
            if not args.all:
                result = client.request("GET", "/machine/v1/products", query=query)
            else:
                items: list[object] = []
                pages = 0
                while True:
                    if pages >= 1000:
                        raise _ClientError("catalog 分页超过 1000 页上限。")
                    pages += 1
                    page = client.request("GET", "/machine/v1/products", query=query)
                    data = page.get("data") if isinstance(page, dict) else None
                    rows = data.get("items") if isinstance(data, dict) else None
                    next_offset = data.get("next_offset") if isinstance(data, dict) else "missing"
                    if not isinstance(rows, list) or next_offset == "missing":
                        raise _ClientError("catalog 分页响应缺少有效 items 或 next_offset。")
                    items.extend(rows)
                    if next_offset is None:
                        result = {"data": {"items": items, "count": len(items), "offset": args.offset}}
                        break
                    current_offset = int(query["offset"])
                    if (not isinstance(next_offset, int) or isinstance(next_offset, bool)
                            or not current_offset < next_offset <= current_offset + args.limit):
                        raise _ClientError("catalog next_offset 无效。")
                    query["offset"] = next_offset
        else:
            key = args.idempotency_key
            if (not key or len(key) > 128 or not key[0].isascii() or not key[0].isalnum()
                    or not all(char.isascii() and (char.isalnum() or char in "._-") for char in key)):
                raise _ClientError("幂等键格式无效。", 2)
            body = _read_json_file(args.input)
            endpoint = "/machine/v1/catalog/classifications" if action == "assign" else "/machine/v1/catalog/categories"
            result = client.request("POST", endpoint, body=body, idempotency_key=key)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True).replace(token, "[redacted]"))
        return 0
    except _ClientError as error:
        if error.exit_code == 1:
            # This hint is safe and essential when transport fails after a write.
            if str(error) == "服务错误 envelope 已输出。":
                pass
            else:
                print(str(error), file=sys.stderr)
        else:
            print(str(error), file=sys.stderr)
        return error.exit_code


def ops_client_command() -> "Command":
    from .main import Command

    return Command(name="ops", help="通过本地机器 API 操作商品 catalog", handler=_handler, configure=_configure)


__all__ = ["ops_client_command"]
