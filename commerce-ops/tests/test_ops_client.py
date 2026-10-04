from __future__ import annotations

import contextlib
import io
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from commerce_ops.cli import ops_client
from commerce_ops.cli.main import Command


class _Server(ThreadingHTTPServer):
    requests: list[tuple[str, str, dict[str, str], object]]
    response_status = 200
    response_body: object = {"data": {"items": []}}
    response_bodies: list[object] | None = None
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
        bodies = self.server.response_bodies  # type: ignore[attr-defined]
        response_body = bodies.pop(0) if bodies else self.server.response_body  # type: ignore[attr-defined]
        encoded = json.dumps(response_body).encode()
        self.send_response(self.server.response_status)  # type: ignore[attr-defined]
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    do_GET = _handle
    do_POST = _handle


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
