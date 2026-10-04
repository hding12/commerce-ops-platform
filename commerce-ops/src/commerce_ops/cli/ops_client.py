"""Thin HTTP client for local, authenticated machine catalog operations."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

_MAX_TOKEN_BYTES = 4096
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_INPUT_BYTES = 1024 * 1024
_TIMEOUT_SECONDS = 20


class _ClientError(Exception):
    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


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
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _ClientError("JSON 输入文件格式无效。", 2) from None
    if not isinstance(value, dict):
        raise _ClientError("JSON 输入必须是对象。", 2)
    return value


@dataclass
class _HttpClient:
    base_url: str
    token: str = field(repr=False)

    def request(self, method: str, path: str, *, query: dict[str, object] | None = None,
                body: object | None = None, idempotency_key: str | None = None) -> object:
        url = self.base_url + path
        if query is not None:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Accept": "application/json", "Authorization": "Bearer " + self.token}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
        try:
            with opener.open(request, timeout=_TIMEOUT_SECONDS) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            try:
                raw = error.read(_MAX_RESPONSE_BYTES + 1)
            except OSError:
                raw = b""
            self._emit_error(raw, error.code, self.token)
            raise _ClientError("服务错误 envelope 已输出。") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            message = "无法连接本地服务或请求超时。"
            if method == "POST":
                message += "写入结果未知；如需重试，请使用相同幂等键。"
            raise _ClientError(message) from None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise _ClientError("服务响应超过大小限制。")
        return self._decode(raw)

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


def _handler(args: argparse.Namespace) -> int:
    try:
        base_url = _validate_base_url(args.base_url)
        token = _read_token(args.token_file)
        client = _HttpClient(base_url, token)
        action = args.action
        if action == "discover":
            result = client.request("GET", "/machine/v1/capabilities")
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
