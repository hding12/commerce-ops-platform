from __future__ import annotations

import contextlib
import io
import importlib
import json
import os
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from commerce_ops.cli import ops_client
from commerce_ops.cli.main import Command


class _Server(ThreadingHTTPServer):
    requests: list[tuple[str, str, dict[str, str], object]]
    response_status = 200
    response_body: object = {"data": {"items": []}}
    response_bodies: list[object] | None = None
    binary_response: bytes | None = None
    binary_content_type = "image/png"
    redirect = False


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_: object) -> None:
        pass

    def _handle(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body = json.loads(raw) if raw else None
        self.server.requests.append((self.command, self.path, dict(self.headers.items()), body))  # type: ignore[attr-defined]
        if self.server.redirect:  # type: ignore[attr-defined]
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/steal")
            self.end_headers()
            return
        binary = self.server.binary_response  # type: ignore[attr-defined]
        bodies = self.server.response_bodies  # type: ignore[attr-defined]
        response_body = bodies.pop(0) if bodies else self.server.response_body  # type: ignore[attr-defined]
        encoded = binary if binary is not None else json.dumps(response_body).encode()
        self.send_response(self.server.response_status)  # type: ignore[attr-defined]
        content_type = self.server.binary_content_type if binary is not None else "application/json"  # type: ignore[attr-defined]
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded) + getattr(self.server, "length_extra", 0)))
        self.end_headers()
        self.wfile.write(encoded)

    do_GET = _handle
    do_POST = _handle
    do_PATCH = _handle


@pytest.fixture
def service():
    server = _Server(("127.0.0.1", 0), _Handler)
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text("synthetic-secret-token\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _run(service: _Server, token_file: Path, action: str, *args: str) -> tuple[int, str, str]:
    command = ops_client.ops_client_command()
    assert isinstance(command, Command)
    import argparse

    parser = argparse.ArgumentParser()
    command.configure(parser)
    namespace = parser.parse_args([
        "--base-url", f"http://127.0.0.1:{service.server_port}",
        "--token-file", str(token_file), action, *args,
    ])
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = command.handler(namespace)
    return code, stdout.getvalue(), stderr.getvalue()


def _install_registry(monkeypatch: pytest.MonkeyPatch, *operations: SimpleNamespace) -> None:
    package_name = "commerce_ops.application.system"
    package = types.ModuleType(package_name)
    package.__path__ = []  # type: ignore[attr-defined]
    module = types.ModuleType(package_name + ".machine_operations")
    module.MACHINE_OPERATIONS = operations  # type: ignore[attr-defined]
    module.PRODUCT_QUERY_OPERATIONS = ()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, package_name, package)
    monkeypatch.setitem(sys.modules, package_name + ".machine_operations", module)


def _operation(name: str, method: str, path: str, *, path_params: tuple[str, ...] = (),
               query_fields: tuple[str, ...] = (), schema: dict[str, object] | None = None,
               capability: str = "read") -> SimpleNamespace:
    return SimpleNamespace(
        name=name, method=method, path=path, path_params=path_params,
        allowed_query_fields=query_fields, input_schema=schema,
        required_capability=SimpleNamespace(value=capability),
        response_kind="json", content_types=(),
    )


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH"])
def test_incomplete_http_response_is_not_success(service: _Server, method: str) -> None:
    service.length_extra = 5
    client = ops_client._HttpClient(f"http://127.0.0.1:{service.server_port}", "synthetic-token")
    with pytest.raises(ops_client._ClientError) as caught:
        client.request(method, "/machine/v1/synthetic", body={} if method != "GET" else None,
                       idempotency_key="same-key" if method != "GET" else None)
    assert ("结果未知" in str(caught.value)) == (method != "GET")
    assert len(service.requests) == 1


def test_union_schema_is_not_mistaken_for_body_field_names() -> None:
    operation = _operation("inventory.actions", "POST", "/machine/v1/products/{product_key}/inventory/actions",
                           path_params=("product_key",), schema={"oneOf": [{"type": "object"}]})
    body = {"action": "receive", "quantity": 1}
    assert ops_client._operation_request(operation, {"product_key": "synthetic"}, {}, body)[3] == body


def test_read_and_write_routes_headers_and_payload(service: _Server, token_file: Path, tmp_path: Path) -> None:
    code, output, _ = _run(service, token_file, "catalog-list", "--q", "seat mat", "--category-id", "__unclassified__")
    assert code == 0
    assert json.loads(output) == service.response_body
    method, path, headers, _ = service.requests[-1]
    assert method == "GET"
    assert path == "/machine/v1/products?limit=100&offset=0&q=seat+mat&category_id=__unclassified__"
    assert headers["Authorization"] == "Bearer synthetic-secret-token"

    payload = {"updates": [{"product_key": "p1", "category_id": "floor-mats", "expected_version": 2}], "change_reason": "review"}
    source = tmp_path / "payload.json"
    source.write_text(json.dumps(payload), encoding="utf-8")
    code, _, _ = _run(service, token_file, "assign", "--input", str(source), "--idempotency-key", "stable-key")
    assert code == 0
    method, path, headers, sent = service.requests[-1]
    assert (method, path, sent) == ("POST", "/machine/v1/catalog/classifications", payload)
    assert headers["Idempotency-Key"] == "stable-key"


def test_business_error_envelope_and_no_retry(service: _Server, token_file: Path, tmp_path: Path) -> None:
    service.response_status = 409
    service.response_body = {"error": {"code": "conflict", "message": "stale version"}}
    source = tmp_path / "payload.json"
    source.write_text("{}", encoding="utf-8")
    code, _, stderr = _run(service, token_file, "category-upsert", "--input", str(source), "--idempotency-key", "same-key")
    assert code == 1
    assert json.loads(stderr) == service.response_body
    assert len(service.requests) == 1
    assert "synthetic-secret-token" not in stderr


def test_redirect_is_rejected_without_following(service: _Server, token_file: Path) -> None:
    service.redirect = True
    code, _, stderr = _run(service, token_file, "discover")
    assert code == 1
    assert len(service.requests) == 1
    assert "synthetic-secret-token" not in stderr
    assert "127.0.0.1" not in stderr


@pytest.mark.parametrize("base_url", [
    "http://user:pass@127.0.0.1:8080", "http://127.0.0.1:8080/?x=1",
    "http://127.0.0.1:8080?", "http://127.0.0.1:8080#",
    "http://localhost:8080", "http://192.0.2.1:8080", "http://127.0.0.1:8080/#frag",
])
def test_base_url_rejects_nonliteral_or_secret_bearing_urls(base_url: str) -> None:
    with pytest.raises(ops_client._ClientError) as error:
        ops_client._validate_base_url(base_url)
    assert error.value.exit_code == 3


def test_token_file_rejects_symlink_and_permissive_mode(token_file: Path, tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(token_file)
    with pytest.raises(ops_client._ClientError):
        ops_client._read_token(str(link))
    token_file.chmod(0o644)
    with pytest.raises(ops_client._ClientError):
        ops_client._read_token(str(token_file))


def test_token_file_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "token-fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ops_client._ClientError):
        ops_client._read_token(str(fifo))


@pytest.mark.parametrize("token", ["token with space", " token", "token ", "nonascii-é", "bad=value", "line\nbreak"])
def test_token_rejects_whitespace_and_non_opaque_characters(token: str, tmp_path: Path) -> None:
    path = tmp_path / "token"
    path.write_text(token, encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(ops_client._ClientError):
        ops_client._read_token(str(path))


def test_http_client_repr_does_not_contain_token() -> None:
    client = ops_client._HttpClient("http://127.0.0.1:18081", "synthetic-secret-token")
    assert "synthetic-secret-token" not in repr(client)


def test_environment_proxy_never_receives_bearer(service: _Server, token_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = _Server(("127.0.0.1", 0), _Handler)
    proxy.requests = []
    thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    thread.start()
    try:
        for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.server_port}")
        code, _, _ = _run(service, token_file, "discover")
        assert code == 0
        assert len(service.requests) == 1
        assert proxy.requests == []
    finally:
        proxy.shutdown()
        thread.join()
        proxy.server_close()


def test_catalog_all_uses_validated_next_offset(service: _Server, token_file: Path) -> None:
    service.response_bodies = [
        {"data": {"items": [{"key": "a"}], "next_offset": 1}},
        {"data": {"items": [{"key": "b"}], "next_offset": None}},
    ]
    code, output, _ = _run(service, token_file, "catalog-list", "--all", "--limit", "1")
    assert code == 0
    assert json.loads(output)["data"]["items"] == [{"key": "a"}, {"key": "b"}]
    assert [entry[1] for entry in service.requests] == [
        "/machine/v1/products?limit=1&offset=0&q=",
        "/machine/v1/products?limit=1&offset=1&q=",
    ]


def test_catalog_all_rejects_invalid_page_without_partial_success(service: _Server, token_file: Path) -> None:
    service.response_body = {"data": {"items": [{"key": "a"}], "next_offset": 0}}
    code, output, stderr = _run(service, token_file, "catalog-list", "--all", "--limit", "1")
    assert code == 1
    assert output == ""
    assert "next_offset" in stderr
    assert len(service.requests) == 1


@pytest.mark.parametrize("key", ["bad key", "é", "_start", "a" * 129])
def test_write_rejects_invalid_idempotency_key_before_network(
    service: _Server, token_file: Path, tmp_path: Path, key: str,
) -> None:
    source = tmp_path / "payload.json"
    source.write_text("{}", encoding="utf-8")
    code, _, stderr = _run(service, token_file, "assign", "--input", str(source), "--idempotency-key", key)
    assert code == 2
    assert "幂等键" in stderr
    assert service.requests == []


def test_timeout_has_bounded_failure_without_secret(service: _Server, token_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Force a deterministic timeout using the fake server's request delay.
    original = _Handler._handle

    def slow(self: _Handler) -> None:
        import time
        time.sleep(0.05)
        original(self)

    _Handler.do_GET = slow
    monkeypatch.setattr(ops_client, "_TIMEOUT_SECONDS", 0.001)
    try:
        code, _, stderr = _run(service, token_file, "discover")
    finally:
        _Handler.do_GET = original
    assert code == 1
    assert "synthetic-secret-token" not in stderr
    assert "请求超时" in stderr


def test_invoke_uses_registered_operation_and_quotes_one_segment(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_registry(monkeypatch, _operation(
        "channel.account", "GET", "/machine/v1/channel/accounts/{channel_account_key}",
        path_params=("channel_account_key",), query_fields=("include",),
    ))
    params = tmp_path / "params.json"
    params.write_text('{"channel_account_key":"store-1"}', encoding="utf-8")
    query = tmp_path / "query.json"
    query.write_text('{"include":"status"}', encoding="utf-8")
    code, _, _ = _run(service, token_file, "invoke", "channel.account", "--params", str(params), "--query", str(query))
    assert code == 0
    assert service.requests[-1][0:2] == (
        "GET", "/machine/v1/channel/accounts/store-1?include=status"
    )


def test_channel_listing_client_allows_only_external_association_key(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_registry(monkeypatch, _operation(
        "channel.listing", "GET", "/machine/v1/channel/listings/{channel_account_key}/{listing_key}",
        path_params=("channel_account_key", "listing_key"),
    ))
    params = tmp_path / "params.json"
    params.write_text('{"channel_account_key":"store-1","listing_key":"external:assoc-123"}', encoding="utf-8")
    code, _, stderr = _run(service, token_file, "invoke", "channel.listing", "--params", str(params))
    assert code == 0, stderr
    assert service.requests[-1][0:2] == (
        "GET", "/machine/v1/channel/listings/store-1/external:assoc-123"
    )


def test_ops_client_does_not_allow_external_prefix_for_other_path_tokens(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_registry(monkeypatch, _operation(
        "channel.account", "GET", "/machine/v1/channel/accounts/{channel_account_key}",
        path_params=("channel_account_key",),
    ))
    params = tmp_path / "params.json"
    params.write_text('{"channel_account_key":"external:assoc-123"}', encoding="utf-8")
    code, _, stderr = _run(service, token_file, "invoke", "channel.account", "--params", str(params))
    assert code == 2
    assert "ASCII 标识符 token" in stderr
    assert service.requests == []


def test_real_registry_category_search_and_size_grids_allow_only_declared_queries(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        registry = importlib.import_module("commerce_ops.application.system.machine_operations")
    except ModuleNotFoundError:
        pytest.skip("共享机器操作 registry 尚未集成到此 worktree")
    operations = {operation.name: operation for operation in registry.MACHINE_OPERATIONS}
    _install_registry(monkeypatch, *registry.MACHINE_OPERATIONS)

    category = operations["channel.category_search"]
    assert set(category.allowed_query_fields) == {"channel_account_key", "q"}
    category_query = tmp_path / "category-query.json"
    category_query.write_text('{"channel_account_key":"store-1","q":"chairs"}', encoding="utf-8")
    code, _, _ = _run(service, token_file, "invoke", "channel.category_search", "--query", str(category_query))
    assert code == 0
    assert service.requests[-1][0:2] == (
        "GET", "/machine/v1/channel/categories/search?channel_account_key=store-1&q=chairs"
    )

    grids = operations["channel.size_grids"]
    assert set(grids.allowed_query_fields) == {"channel_account_key", "gender", "grid_id"}
    params = tmp_path / "grid-params.json"
    params.write_text('{"category_id":"MLC123"}', encoding="utf-8")
    grids_query = tmp_path / "grid-query.json"
    grids_query.write_text('{"channel_account_key":"store-1","gender":"female","grid_id":"grid-2"}', encoding="utf-8")
    code, _, _ = _run(service, token_file, "invoke", "channel.size_grids", "--params", str(params), "--query", str(grids_query))
    assert code == 0
    assert service.requests[-1][0:2] == (
        "GET", "/machine/v1/channel/categories/MLC123/size-grids?channel_account_key=store-1&gender=female&grid_id=grid-2"
    )

    grids_query.write_text('{"unknown":"x"}', encoding="utf-8")
    before = len(service.requests)
    code, _, _ = _run(service, token_file, "invoke", "channel.size_grids", "--params", str(params), "--query", str(grids_query))
    assert code == 2
    assert len(service.requests) == before


@pytest.mark.parametrize("bad_value", ["a/b", "..", "contains\\slash", "é"])
def test_invoke_rejects_unsafe_path_value_before_network(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_value: str,
) -> None:
    _install_registry(monkeypatch, _operation(
        "channel.account", "GET", "/machine/v1/channel/accounts/{channel_account_key}",
        path_params=("channel_account_key",),
    ))
    params = tmp_path / "params.json"
    params.write_text(json.dumps({"channel_account_key": bad_value}), encoding="utf-8")
    code, _, stderr = _run(service, token_file, "invoke", "channel.account", "--params", str(params))
    assert code == 2
    assert "单个" in stderr
    assert service.requests == []


def test_invoke_rejects_unknown_name_query_and_duplicate_json_before_network(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_registry(monkeypatch, _operation(
        "channel.account", "GET", "/machine/v1/channel/accounts/{channel_account_key}",
        path_params=("channel_account_key",), query_fields=("include",),
    ))
    code, _, _ = _run(service, token_file, "invoke", "channel.made_up")
    assert code == 2
    params = tmp_path / "params.json"
    params.write_text('{"channel_account_key":"store-1"}', encoding="utf-8")
    query = tmp_path / "query.json"
    query.write_text('{"include":"a","include":"b"}', encoding="utf-8")
    code, _, _ = _run(service, token_file, "invoke", "channel.account", "--params", str(params), "--query", str(query))
    assert code == 2
    query.write_text('{"extra":"x"}', encoding="utf-8")
    code, _, _ = _run(service, token_file, "invoke", "channel.account", "--params", str(params), "--query", str(query))
    assert code == 2
    assert service.requests == []


def test_invoke_patch_requires_idempotency_and_invalid_response_is_unknown(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_registry(monkeypatch, _operation(
        "channel.plan_patch", "PATCH", "/machine/v1/channel/plans/{plan_id}",
        path_params=("plan_id",), schema={"properties": {"expected_version": {}, "name": {}}, "additionalProperties": False},
    ))
    params = tmp_path / "params.json"
    params.write_text('{"plan_id":"plan-1"}', encoding="utf-8")
    body = tmp_path / "body.json"
    body.write_text('{"expected_version":1,"name":"draft"}', encoding="utf-8")
    code, _, stderr = _run(service, token_file, "invoke", "channel.plan_patch", "--params", str(params), "--input", str(body))
    assert code == 2
    assert service.requests == []

    service.response_body = "bad json on wire"
    # The fake service normally JSON-encodes its value; replace the handler payload
    # with intentionally malformed bytes to model a successful but unreadable response.
    original = _Handler._handle

    def malformed(self: _Handler) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body_value = json.loads(raw) if raw else None
        self.server.requests.append((self.command, self.path, dict(self.headers.items()), body_value))  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", "7")
        self.end_headers()
        self.wfile.write(b"notjson")

    _Handler.do_PATCH = malformed
    try:
        code, _, stderr = _run(service, token_file, "invoke", "channel.plan_patch", "--params", str(params),
                               "--input", str(body), "--idempotency-key", "stable-key")
    finally:
        _Handler.do_PATCH = original
    assert code == 1
    assert "结果未知" in stderr
    assert "不会自动重发" in stderr
    method, _, headers, sent = service.requests[-1]
    assert method == "PATCH"
    assert headers["Idempotency-Key"] == "stable-key"
    assert sent == {"expected_version": 1, "name": "draft"}


def test_ai_operation_defaults_to_long_bounded_wait(
    service: _Server, token_file: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_registry(monkeypatch, _operation(
        "channel.ai_suggestions", "POST", "/machine/v1/channel/ai/suggestions",
        capability="ai_invoke",
    ))
    observed: list[float] = []
    original = ops_client._HttpClient.request

    def capture(self: ops_client._HttpClient, method: str, path: str, **kwargs: object) -> object:
        observed.append(float(kwargs["timeout"]))
        return original(self, method, path, **kwargs)

    monkeypatch.setattr(ops_client._HttpClient, "request", capture)
    code, _, _ = _run(service, token_file, "invoke", "channel.ai_suggestions", "--idempotency-key", "ai-key")
    assert code == 0
    assert observed == [180.0]


def test_gallery_media_writes_bounded_image_to_new_private_file(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation = _operation(
        "media.gallery_read", "GET", "/machine/v1/products/{product_key}/gallery/{sha256}",
        path_params=("product_key", "sha256"),
    )
    operation.response_kind = "binary"
    operation.content_types = ("image/png", "image/jpeg", "image/webp")
    _install_registry(monkeypatch, operation)
    service.binary_response = b"\x89PNG\r\n\x1a\nsynthetic-image"
    params = tmp_path / "params.json"
    params.write_text('{"product_key":"product-1","sha256":"abc123"}', encoding="utf-8")
    output = tmp_path / "gallery.png"
    code, stdout, stderr = _run(
        service, token_file, "invoke", "media.gallery_read", "--params", str(params), "--output", str(output)
    )
    assert code == 0
    assert stderr == ""
    assert output.read_bytes() == service.binary_response
    assert output.stat().st_mode & 0o777 == 0o600
    result = json.loads(stdout)
    assert result == {"content_type": "image/png", "bytes_written": len(service.binary_response), "output": str(output)}
    assert "synthetic-image" not in stdout
    assert "synthetic-secret-token" not in stdout
    assert "synthetic-secret-token" not in stderr
    assert service.requests[-1][0:2] == (
        "GET", "/machine/v1/products/product-1/gallery/abc123"
    )

    code, _, stderr = _run(
        service, token_file, "invoke", "media.gallery_read", "--params", str(params), "--output", str(output)
    )
    assert code == 2
    assert "必须不存在" in stderr
    assert len(service.requests) == 1


def test_output_is_rejected_for_json_operations_and_media_errors_create_no_file(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    json_operation = _operation("channel.overview", "GET", "/machine/v1/channel/overview")
    media_operation = _operation(
        "media.gallery_read", "GET", "/machine/v1/products/{product_key}/gallery/{sha256}",
        path_params=("product_key", "sha256"),
    )
    media_operation.response_kind = "binary"
    media_operation.content_types = ("image/png",)
    _install_registry(monkeypatch, json_operation, media_operation)
    output = tmp_path / "should-not-exist.png"
    code, _, stderr = _run(service, token_file, "invoke", "channel.overview", "--output", str(output))
    assert code == 2
    assert "仅适用于" in stderr
    assert service.requests == []

    service.redirect = True
    params = tmp_path / "params.json"
    params.write_text('{"product_key":"product-1","sha256":"abc123"}', encoding="utf-8")
    code, _, _ = _run(service, token_file, "invoke", "media.gallery_read", "--params", str(params), "--output", str(output))
    assert code == 1
    assert not output.exists()
    assert len(service.requests) == 1


def test_patch_timeout_reports_unknown_and_is_not_retried(
    service: _Server, token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_registry(monkeypatch, _operation(
        "channel.plan_patch", "PATCH", "/machine/v1/channel/plans/{plan_id}",
        path_params=("plan_id",), schema={"properties": {"expected_version": {}}},
    ))
    params = tmp_path / "params.json"
    params.write_text('{"plan_id":"plan-1"}', encoding="utf-8")
    body = tmp_path / "body.json"
    body.write_text('{"expected_version":1}', encoding="utf-8")
    original = _Handler._handle

    def slow(self: _Handler) -> None:
        import time
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body_value = json.loads(raw) if raw else None
        self.server.requests.append((self.command, self.path, dict(self.headers.items()), body_value))  # type: ignore[attr-defined]
        time.sleep(0.05)
        encoded = json.dumps({"data": {"ok": True}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        try:
            self.wfile.write(encoded)
        except OSError:
            pass

    _Handler.do_PATCH = slow
    monkeypatch.setattr(ops_client, "_TIMEOUT_SECONDS", 0.03)
    try:
        code, _, stderr = _run(service, token_file, "invoke", "channel.plan_patch", "--params", str(params),
                               "--input", str(body), "--idempotency-key", "stable-key")
    finally:
        _Handler.do_PATCH = original
    assert code == 1
    assert "结果未知" in stderr
    assert "相同幂等键" in stderr
    assert len(service.requests) == 1


def test_category_schema_response_has_bounded_larger_read_limit(service, monkeypatch):
    monkeypatch.setattr(ops_client, "_MAX_RESPONSE_BYTES", 64)
    monkeypatch.setattr(ops_client, "_MAX_CATEGORY_SCHEMA_BYTES", 256, raising=False)
    service.response_body = {"data": "x" * 100}
    client = ops_client._HttpClient(f"http://127.0.0.1:{service.server_port}", "synthetic-token")
    path = "/machine/v1/channel/categories/synthetic-family/attributes"
    assert client.request("GET", path) == service.response_body
    service.response_body = {"data": "x" * 256}
    with pytest.raises(ops_client._ClientError, match="超过大小限制"):
        client.request("GET", path)


@pytest.mark.parametrize("method,path", [
    ("POST", "/machine/v1/channel/categories/synthetic-family/attributes"),
    ("GET", "/machine/v1/products"),
    ("GET", "/machine/v1/channel/categories/synthetic-family/attributes/extra"),
])
def test_larger_schema_limit_does_not_expand_other_operations(service, monkeypatch, method, path):
    monkeypatch.setattr(ops_client, "_MAX_RESPONSE_BYTES", 64)
    monkeypatch.setattr(ops_client, "_MAX_CATEGORY_SCHEMA_BYTES", 256, raising=False)
    service.response_body = {"data": "x" * 100}
    client = ops_client._HttpClient(f"http://127.0.0.1:{service.server_port}", "synthetic-token")
    with pytest.raises(ops_client._ClientError, match="超过大小限制"):
        client.request(method, path)


def test_product_query_operations_and_stdio(monkeypatch):
    from commerce_ops.cli import mcp_stdio
    ops = ops_client._load_operations()
    for name, query in (("search", {"q":"sample"}), ("details", {"keys":"sample","include":"cost"}),
                        ("preview", {"product_key":"sample","sha256":"a"*64})):
        method,path,_,_,binary = ops_client._operation_request(ops["products."+name], {}, query, None)
        assert method=="GET" and path=="/machine/v1/product-query/"+name
        assert binary == (name=="preview")
    monkeypatch.setattr(sys, "argv", ["mcp", "--base-url","http://127.0.0.1:8081","--token-file","synthetic"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b'{"id":1}\n{"id":2}\n')))
    def forward(base, path, line):
        if json.loads(line)["id"]==2:
            raise ValueError("sensitive")
        return {"id":1,"result":{}}
    monkeypatch.setattr(mcp_stdio,"forward",forward)
    with contextlib.redirect_stdout(io.StringIO()) as out:
        mcp_stdio.main()
    assert "sensitive" not in out.getvalue()
    assert [json.loads(s)["id"] for s in out.getvalue().splitlines()]==[1,2]
