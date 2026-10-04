"""Live Caddy acceptance for the loopback-only machine proxy tunnel."""

from __future__ import annotations

import base64
import http.client
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from commerce_ops.cli import deploy_assets


FAKE_USERNAME = "machine-proxy-test-user"
FAKE_PASSWORD = "synthetic-machine-proxy-password"
MACHINE_MARKER = "X-Commerce-Machine-Transport"


class _Backend(ThreadingHTTPServer):
    last_request: dict[str, Any] | None = None


class _BackendHandler(BaseHTTPRequestHandler):
    def log_message(self, *_: object) -> None:
        pass

    def do_GET(self) -> None:
        self.server.last_request = {  # type: ignore[attr-defined]
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
        }
        payload = json.dumps(self.server.last_request).encode("utf-8")  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _free_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _port_available(port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _caddy_binary() -> str:
    requested = os.environ.get("MACHINE_TEST_CADDY")
    binary = requested or shutil.which("caddy")
    if not binary or not Path(binary).is_file() or not os.access(binary, os.X_OK):
        pytest.skip("Caddy 验收跳过：设置 MACHINE_TEST_CADDY 指向 Caddy 二进制后可执行。")
    return binary


def _repo_root() -> Path:
    explicit = os.environ.get("MACHINE_TEST_REPO")
    if explicit:
        return Path(explicit).resolve()
    # Normally this is the source tree that supplied deploy_assets at import time.
    return Path(deploy_assets.__file__).resolve().parents[4]


def _http(port: int, path: str, *, host: str | None = None,
          headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    request_headers = dict(headers or {})
    if host is not None:
        request_headers["Host"] = host
    try:
        connection.request("GET", path, headers=request_headers)
        response = connection.getresponse()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, response.read()
    finally:
        connection.close()


def test_rendered_caddy_machine_proxy_is_loopback_scoped_and_overwrites_identity(tmp_path: Path) -> None:
    binary = _caddy_binary()
    if not _port_available(8081):
        pytest.skip("Caddy 机器隧道验收跳过：127.0.0.1:8081 已被占用。")

    template_path = _repo_root() / "deploy" / "commerce-ops" / "caddy" / "Caddyfile.template"
    template = template_path.read_text(encoding="utf-8")
    backend = _Backend(("127.0.0.1", 0), _BackendHandler)
    backend_thread = threading.Thread(target=backend.serve_forever, daemon=True)
    backend_thread.start()
    caddy_process: subprocess.Popen[bytes] | None = None
    log_file = None
    try:
        with tempfile.TemporaryDirectory(prefix="machine-caddy-") as scratch:
            scratch_path = Path(scratch)
            public_port = _free_loopback_port()
            users_file = scratch_path / "users.caddy"
            hash_result = subprocess.run(
                [binary, "hash-password", "--algorithm", "bcrypt", "--plaintext", FAKE_PASSWORD],
                check=True, capture_output=True, text=True, timeout=10,
            )
            users_file.write_text(f"{FAKE_USERNAME} {hash_result.stdout.strip()}\n", encoding="utf-8")
            upstream = f"127.0.0.1:{backend.server_port}"
            rendered = deploy_assets.render_caddyfile(
                template,
                public_addr=f":{public_port}",
                upstream=upstream,
                users_file=str(users_file),
            )
            # Keep both site listeners loopback-only while exercising public-site behavior.
            rendered = rendered.replace("\tadmin 127.0.0.1:2020", "\tadmin off", 1)
            plain_public_site = f":{public_port} {{"
            assert rendered.count(plain_public_site) == 1
            rendered = rendered.replace(plain_public_site, plain_public_site + "\n\tbind 127.0.0.1", 1)
            config_file = scratch_path / "Caddyfile"
            config_file.write_text(rendered, encoding="utf-8")

            adapted = subprocess.run(
                [binary, "adapt", "--config", str(config_file), "--adapter", "caddyfile", "--pretty"],
                check=True, capture_output=True, text=True, timeout=10,
            )
            native = json.loads(adapted.stdout)
            servers = native["apps"]["http"]["servers"]
            listeners = [listener for server in servers.values() for listener in server.get("listen", [])]
            assert "127.0.0.1:8081" in listeners
            assert f"127.0.0.1:{public_port}" in listeners
            assert f":{public_port}" not in listeners
            assert all(not listener.startswith(("0.0.0.0:", "[::]:")) for listener in listeners)

            log_file = (scratch_path / "caddy.log").open("wb")
            child_env = dict(os.environ)
            for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
                child_env.pop(name, None)
            child_env["NO_PROXY"] = "127.0.0.1,localhost"
            child_env["no_proxy"] = child_env["NO_PROXY"]
            xdg_config_home = scratch_path / "xdg-config"
            xdg_data_home = scratch_path / "xdg-data"
            xdg_config_home.mkdir()
            xdg_data_home.mkdir()
            child_env["XDG_CONFIG_HOME"] = str(xdg_config_home)
            child_env["XDG_DATA_HOME"] = str(xdg_data_home)
            caddy_process = subprocess.Popen(
                [binary, "run", "--config", str(config_file), "--adapter", "caddyfile"],
                stdout=log_file, stderr=subprocess.STDOUT, env=child_env,
            )

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if caddy_process.poll() is not None:
                    log_file.flush()
                    diagnostic = (scratch_path / "caddy.log").read_text(errors="replace")
                    if "address already in use" in diagnostic.lower() and "8081" in diagnostic:
                        pytest.skip("Caddy 机器隧道验收跳过：启动时发现 127.0.0.1:8081 已被占用。")
                    pytest.fail("本地 Caddy 未能启动：" + diagnostic[-1200:])
                try:
                    status, _, _ = _http(public_port, "/health-probe")
                    if status == 401:
                        break
                except OSError:
                    pass
                time.sleep(0.05)
            else:
                pytest.fail("本地 Caddy 未在时限内监听 loopback 验收端口。")

            # Machine paths on the public site remain hidden, even from valid Basic Auth.
            machine_status, _, _ = _http(
                public_port, "/machine/v1/capabilities",
                headers={"Authorization": "Basic " + base64.b64encode(f"{FAKE_USERNAME}:{FAKE_PASSWORD}".encode()).decode()},
            )
            assert machine_status == 404

            # Unlisted paths on the fixed loopback tunnel are hidden.
            private_other_status, _, _ = _http(8081, "/not-machine", host="127.0.0.1:8081")
            assert private_other_status == 404

            # Machine requests route only to the local backend, with synthetic Host and marker,
            # and any caller-supplied authenticated identity is removed.
            private_status, _, private_body = _http(
                8081, "/machine/v1/capabilities", host="127.0.0.1:8081",
                headers={"X-Authenticated-User": "forged-user", MACHINE_MARKER: "forged-marker"},
            )
            assert private_status == 200
            private_request = json.loads(private_body)
            private_headers = private_request["headers"]
            assert private_headers.get("host") == "machine.internal"
            assert private_headers.get(MACHINE_MARKER.lower()) == "loopback-proxy-v1"
            assert "x-authenticated-user" not in private_headers

            # Public ordinary requests require fake Basic Auth and cannot preserve a forged
            # machine transport marker through reverse_proxy.
            public_unauth_status, _, _ = _http(public_port, "/ordinary")
            assert public_unauth_status == 401
            fake_auth = "Basic " + base64.b64encode(f"{FAKE_USERNAME}:{FAKE_PASSWORD}".encode()).decode()
            public_status, _, public_body = _http(
                public_port, "/ordinary", headers={"Authorization": fake_auth, MACHINE_MARKER: "forged-marker"},
            )
            assert public_status == 200
            public_headers = json.loads(public_body)["headers"]
            assert public_headers.get("x-authenticated-user") == FAKE_USERNAME
            assert MACHINE_MARKER.lower() not in public_headers
    finally:
        if caddy_process is not None:
            caddy_process.terminate()
            try:
                caddy_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                caddy_process.kill()
                caddy_process.wait(timeout=3)
        if log_file is not None:
            log_file.close()
        backend.shutdown()
        backend_thread.join(timeout=3)
        backend.server_close()
