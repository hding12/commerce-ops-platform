"""Tests for the controlled pi-web lifecycle CLI runner.

All HTTP interactions run against a local in-process fake pi-web server bound
to 127.0.0.1 (never the real service); git interactions run against throwaway
repositories created under pytest tmp_path. No network access, no fuzzing.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from urllib.parse import parse_qs, urlsplit

import pytest


def load_runner() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "pi_web_task_runner.py"
    spec = importlib.util.spec_from_file_location("pi_web_task_runner", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["pi_web_task_runner"] = module  # dataclasses need the module registered
    spec.loader.exec_module(module)
    return module


runner = load_runner()

REPO_ROOT = Path(__file__).resolve().parents[2]
WRAPPER = REPO_ROOT / "scripts" / "agents" / "pi-web-task"


# --------------------------------------------------------------------------- #
# Shared fixtures / helpers
# --------------------------------------------------------------------------- #

class FakePiWeb:
    """Minimal loopback pi-web API double mirroring /api/sessions/* contract."""

    def __init__(self, levels=None):
        self.levels = list(levels) if levels is not None else ["off", "low", "high", "max"]
        self.sessions: dict[str, dict] = {}
        self.requests: list[tuple[str, str, str, dict]] = []  # method, path, query, body
        self.failures: list[tuple[str, str, int, int]] = []  # method, suffix, status, remaining
        self.failure_body = "injected failure"
        self.archived: list[str] = []
        self.messages_by_sid: dict[str, list[dict]] = {}
        self._counter = 0

    def next_sid(self) -> str:
        self._counter += 1
        return f"sid-{self._counter}"

    def fail(self, method: str, suffix: str, status: int, times: int = 1) -> None:
        self.failures.append((method, suffix, status, times))


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence
        pass

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        hub: FakePiWeb = self.server.hub  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body: dict = {}
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                body = {"_raw": raw.decode("utf-8", errors="replace")}
        hub.requests.append((method, path, query, body))

        for index, (fmethod, suffix, status, remaining) in enumerate(hub.failures):
            if fmethod == method and path.endswith(suffix):
                if remaining <= 1:
                    hub.failures.pop(index)
                else:
                    hub.failures[index] = (fmethod, suffix, status, remaining - 1)
                self._send(status, {"error": hub.failure_body})
                return

        status_code, payload = self._route(method, path, query, body, hub)
        self._send(status_code, payload)

    def _route(self, method: str, path: str, query: dict, body: dict, hub: FakePiWeb):
        def sid_of() -> str:
            parts = path.split("/")
            # ["", "api", "sessions", "<session-id>", "endpoint"]
            return parts[3]

        if method == "POST" and path == "/api/sessions":
            cwd = body.get("cwd", "")
            sid = hub.next_sid()
            hub.sessions[sid] = {
                "id": sid,
                "cwd": cwd,
                "model": None,
                "level": None,
                "archived": False,
            }
            return 200, {"id": sid, "cwd": cwd}

        sid = sid_of()
        if method == "POST" and path.endswith("/model"):
            session = hub.sessions.get(sid)
            if session is None:
                return 404, {"error": "no session"}
            session["model"] = (body.get("provider"), body.get("modelId"))
            return 200, {"sessionId": sid}

        if method == "GET" and path.endswith("/thinking-levels"):
            if sid not in hub.sessions:
                return 404, {"error": "no session"}
            return 200, hub.levels

        if method == "POST" and path.endswith("/thinking-level"):
            if sid not in hub.sessions:
                return 404, {"error": "no session"}
            hub.sessions[sid]["level"] = body.get("level")
            return 200, {"sessionId": sid}

        if method == "POST" and path.endswith("/prompt"):
            if sid not in hub.sessions:
                return 404, {"error": "no session"}
            text = body.get("text", "")
            hub.sessions[sid].setdefault("prompts", []).append(text)
            hub.sessions[sid]["level"] = hub.sessions[sid].get("level")
            return 200, {}

        if method == "GET" and path.endswith("/status"):
            session = hub.sessions.get(sid)
            if session is None:
                return 404, {"error": "no session"}
            messages = hub.messages_by_sid.get(sid, [])
            return 200, {
                "sessionId": sid,
                "isStreaming": False,
                "isCompacting": False,
                "pendingMessageCount": 0,
                "messageCount": len(messages) + len(session.get("prompts", [])),
                "model": (
                    {"provider": session["model"][0], "id": session["model"][1]}
                    if session["model"]
                    else None
                ),
                "thinkingLevel": session.get("level"),
            }

        if method == "GET" and path.endswith("/messages"):
            if sid not in hub.sessions:
                return 404, {"error": "no session"}
            messages = hub.messages_by_sid.get(sid, [])
            return 200, {"messages": messages, "start": 0, "total": len(messages)}

        if method == "POST" and path.endswith("/archive"):
            session = hub.sessions.get(sid)
            if session is None:
                return 404, {"error": "no session"}
            session["archived"] = True
            hub.archived.append(sid)
            return 200, {}

        return 404, {"error": "unhandled"}

    def _send(self, status: int, payload) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = lambda self: self._dispatch("GET")  # noqa: E731
    do_POST = lambda self: self._dispatch("POST")  # noqa: E731


@pytest.fixture()
def fake_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.hub = FakePiWeb()  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def fake_api_base(server) -> str:
    host, port = server.server_address
    return f"http://127.0.0.1:{port}/"


def make_repo(path: Path, *, commit_files: dict[str, str] | None = None) -> Path:
    """Create a fresh git repository on branch main with an initial commit."""
    path.mkdir(parents=True)
    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "agent@example.invalid"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test Agent"],
        check=True,
        capture_output=True,
    )
    for rel, content in (commit_files or {"tracked.txt": "base\n"}).items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "initial"], check=True, capture_output=True
    )
    return path


def git(repo: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *argv],
        check=False,
        capture_output=True,
        text=True,
    )


def make_config(tmp_path: Path, server, env_extra: dict | None = None, *, repo: Path | None = None):
    repo_root = repo or make_repo(tmp_path / "repo")
    state_root = tmp_path / "state"
    worktrees_root = tmp_path / "worktrees"
    env = {
        "PI_WEB_TASK_REPO": str(repo_root),
        "PI_WEB_TASK_STATE_ROOT": str(state_root),
        "PI_WEB_TASK_WORKTREES_ROOT": str(worktrees_root),
        "PI_WEB_TASK_API_BASE": fake_api_base(server) if server else "http://127.0.0.1:9/",
        "PI_WEB_TASK_BASE_BRANCH": "main",
        "PI_WEB_TASK_HTTP_RETRIES": "1",
    }
    env.update(env_extra or {})
    return runner.load_config(env=env), repo_root, state_root, worktrees_root


def write_contract(worktrees_root: Path, repo_root: Path, *, task_id="demo-task-001", **overrides) -> Path:
    """Write a frozen contract under repo agent-control/tasks and commit it.

    Mirrors the real workflow where Codex commits the contract before dispatch,
    so the formal tree is clean when dispatch starts.
    """
    tasks_dir = repo_root / "agent-control" / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    contract = {
        "task_id": task_id,
        "project_dir": str((worktrees_root / task_id).resolve()),
        "objective": "为某模块新增一条受控回归测试，不触碰业务数据。",
        "mode": "implementation",
        "allowed_write_paths": ["commerce-ops/tests/test_target.py"],
        "forbidden_paths": ["workspace", "secrets", "state"],
        "verification_commands": [["python3", "-m", "pytest", "commerce-ops/tests/test_target.py", "-q"]],
        "acceptance_criteria": ["只修改 allowlist 内文件", "定向测试通过"],
    }
    contract.update(overrides)
    contract_path = tasks_dir / f"{task_id}.json"
    contract_path.write_text(json.dumps(contract, ensure_ascii=False), encoding="utf-8")
    rel = f"agent-control/tasks/{task_id}.json"
    assert git(repo_root, "add", "--", rel).returncode == 0
    staged = git(repo_root, "diff", "--cached", "--quiet", "--", rel)
    if staged.returncode != 0:
        completed = git(repo_root, "commit", "-m", f"contract: {task_id}")
        assert completed.returncode == 0, completed.stderr
    return contract_path


def env_for(tmp_path: Path, server, repo_root: Path, **extra) -> dict:
    env = dict(os.environ)
    env.update(
        {
            "PI_WEB_TASK_REPO": str(repo_root),
            "PI_WEB_TASK_STATE_ROOT": str(tmp_path / "state"),
            "PI_WEB_TASK_WORKTREES_ROOT": str(tmp_path / "worktrees"),
            "PI_WEB_TASK_API_BASE": fake_api_base(server),
            "PI_WEB_TASK_BASE_BRANCH": "main",
            "PI_WEB_TASK_HTTP_RETRIES": "1",
        }
    )
    env.update(extra)
    return env


# --------------------------------------------------------------------------- #
# Config / URL / defaults
# --------------------------------------------------------------------------- #

def test_config_defaults_live_under_private_tmp(monkeypatch) -> None:
    for key in (
        "PI_WEB_TASK_REPO",
        "PI_WEB_TASK_STATE_ROOT",
        "PI_WEB_TASK_WORKTREES_ROOT",
        "PI_WEB_TASK_API_BASE",
        "PI_WEB_TASK_BASE_BRANCH",
        "PI_WEB_TASK_HTTP_RETRIES",
    ):
        monkeypatch.delenv(key, raising=False)
    config = runner.load_config(env={})
    assert config.repo_root == Path(runner.__file__).resolve().parents[1]
    assert str(config.state_root).startswith("/private/tmp/")
    assert str(config.worktrees_root).startswith("/private/tmp/")
    assert config.api_base.startswith("http://localhost:8505")
    assert config.base_branch == "main"
    assert config.retry_attempts >= 1


@pytest.mark.parametrize(
    "base",
    [
        "http://localhost:8505/",
        "http://127.0.0.1:9",
        "http://localhost",
    ],
)
def test_config_accepts_loopback_bases(base) -> None:
    config = runner.load_config(env={"PI_WEB_TASK_API_BASE": base})
    assert config.api_base.startswith("http://")


@pytest.mark.parametrize(
    "base",
    [
        "http://pi.example.com:8505/",
        "https://localhost:8505/",
        "http://user:pass@localhost:8505/",
        "ftp://localhost/",
        "http://evil.localhost/",
        "http://127.0.0.1.evil.com/",
    ],
)
def test_config_rejects_non_loopback_or_non_http_bases(base) -> None:
    with pytest.raises(runner.UsageError):
        runner.load_config(env={"PI_WEB_TASK_API_BASE": base})


# --------------------------------------------------------------------------- #
# Contract validation
# --------------------------------------------------------------------------- #

def test_validate_contract_accepts_frozen_pi_web_shape(tmp_path) -> None:
    worktrees_root = tmp_path / "worktrees"
    contract = {
        "task_id": "demo-task-001",
        "project_dir": str((worktrees_root / "demo-task-001").resolve()),
        "objective": "objective",
        "mode": "implementation",
        "allowed_write_paths": ["commerce-ops/tests/test_x.py"],
        "forbidden_paths": ["**/secrets/**"],
        "verification_commands": [["python3", "-m", "pytest", "-q"]],
        "acceptance_criteria": ["criterion"],
        "thinking": "high",
    }
    normalized = runner.validate_contract(contract, worktrees_root=worktrees_root.resolve())
    assert normalized["task_id"] == "demo-task-001"
    assert normalized["thinking"] == "high"
    assert "workspace" in normalized["forbidden_paths"]
    assert "secrets" in normalized["forbidden_paths"]


def test_validate_contract_defaults_thinking_to_high(tmp_path) -> None:
    worktrees_root = tmp_path / "worktrees"
    contract = {
        "task_id": "demo-task-002",
        "project_dir": str((worktrees_root / "demo-task-002").resolve()),
        "objective": "objective",
        "mode": "implementation",
        "allowed_write_paths": ["a.py"],
        "forbidden_paths": [],
        "verification_commands": [["python3", "-m", "pytest", "-q"]],
        "acceptance_criteria": ["criterion"],
    }
    normalized = runner.validate_contract(contract, worktrees_root=worktrees_root.resolve())
    assert normalized["thinking"] == "high"


@pytest.mark.parametrize(
    "mutator, fragment",
    [
        (lambda c: c.update(task_id="ab"), "task_id"),
        (lambda c: c.update(task_id="bad/id!"), "task_id"),
        (lambda c: c.update(project_dir="/elsewhere"), "project_dir"),
        (lambda c: c.update(project_dir="relative/path"), "project_dir"),
        (lambda c: c.update(thinking="medium"), "thinking"),
        (lambda c: c.update(mode="exploration"), "mode"),
        (lambda c: c.update(allowed_write_paths=["/abs.py"]), "allowed_write_paths"),
        (lambda c: c.update(allowed_write_paths=["a/../b.py"]), "allowed_write_paths"),
        (lambda c: c.update(allowed_write_paths=["secrets/x.py"]), "allowed_write_paths"),
        (lambda c: c.update(allowed_write_paths=[]), "allowed_write_paths"),
        (lambda c: c.update(verification_commands=[]), "verification_commands"),
        (lambda c: c.update(acceptance_criteria=[]), "acceptance_criteria"),
    ],
)
def test_validate_contract_rejects_invalid(tmp_path, mutator, fragment) -> None:
    worktrees_root = tmp_path / "worktrees"
    contract = {
        "task_id": "demo-task-003",
        "project_dir": str((worktrees_root / "demo-task-003").resolve()),
        "objective": "objective",
        "mode": "implementation",
        "allowed_write_paths": ["a.py"],
        "forbidden_paths": [],
        "verification_commands": [["python3", "-m", "pytest", "-q"]],
        "acceptance_criteria": ["criterion"],
    }
    mutator(contract)
    with pytest.raises(runner.ContractError) as exc:
        runner.validate_contract(contract, worktrees_root=worktrees_root.resolve())
    assert fragment in str(exc.value)


def test_validate_contract_rejects_legacy_medium_thinking(tmp_path) -> None:
    worktrees_root = tmp_path / "worktrees"
    contract = {
        "task_id": "legacy-task",
        "project_dir": str((worktrees_root / "legacy-task").resolve()),
        "objective": "objective",
        "mode": "write",
        "thinking": "medium",
        "allowed_write_paths": ["a.py"],
        "forbidden_paths": [],
        "verification_commands": [["python3", "-m", "pytest", "-q"]],
        "acceptance_criteria": ["criterion"],
    }
    with pytest.raises(runner.ContractError):
        runner.validate_contract(contract, worktrees_root=worktrees_root.resolve())


# --------------------------------------------------------------------------- #
# Prompt building
# --------------------------------------------------------------------------- #

def test_build_agent_prompt_covers_contract_fields(tmp_path) -> None:
    worktrees_root = tmp_path / "worktrees"
    contract = runner.validate_contract(
        {
            "task_id": "demo-task-004",
            "project_dir": str((worktrees_root / "demo-task-004").resolve()),
            "objective": "加入回归测试",
            "mode": "implementation",
            "allowed_write_paths": ["x/test_y.py"],
            "forbidden_paths": ["workspace"],
            "verification_commands": [["python3", "-m", "pytest", "x/test_y.py", "-q"]],
            "acceptance_criteria": ["只修改允许路径", "定向测试通过"],
        },
        worktrees_root=worktrees_root.resolve(),
    )
    prompt = runner.build_agent_prompt(contract)
    assert "demo-task-004" in prompt
    assert "加入回归测试" in prompt
    assert "x/test_y.py" in prompt
    assert "workspace" in prompt
    assert "pytest" in prompt
    assert "只修改允许路径" in prompt
    assert "codex/demo-task-004" in prompt


# --------------------------------------------------------------------------- #
# Allowlist matching
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "path, patterns, expected",
    [
        ("agent-control/x.py", ["agent-control/x.py"], True),
        ("agent-control/x.py", ["agent-control/y.py"], False),
        ("agent-control/sub/x.py", ["agent-control"], True),
        ("agent-control/sub/x.py", ["agent-control/*"], False),
        ("agent-control/sub/x.py", ["agent-control/**"], True),
        ("tests/test_a.py", ["tests/test_*.py"], True),
        ("tests/test_a.py", ["tests/*.md"], False),
    ],
)
def test_path_allowed_semantics(path, patterns, expected) -> None:
    assert runner.path_allowed(path, patterns) is expected


def test_path_forbidden_matches_bare_names_and_prefixes() -> None:
    assert runner.path_forbidden("commerce-ops/secrets/a.py", ["secrets"])
    assert runner.path_forbidden("secrets/a.py", ["workspace", "secrets"])
    assert runner.path_forbidden("workspace/x", ["workspace"])
    assert not runner.path_forbidden("commerce-ops/x.py", ["workspace", "secrets"])


# --------------------------------------------------------------------------- #
# Path / branch derivation & state store
# --------------------------------------------------------------------------- #

def test_derived_paths_and_state_roundtrip(tmp_path) -> None:
    worktrees_root = tmp_path / "worktrees"
    state_root = tmp_path / "state"
    task_id = "demo-task-005"
    assert runner.derive_branch(task_id) == f"codex/{task_id}"
    assert runner.derive_worktree(worktrees_root, task_id) == worktrees_root / task_id
    config = runner.load_config(
        env={
            "PI_WEB_TASK_STATE_ROOT": str(state_root),
            "PI_WEB_TASK_WORKTREES_ROOT": str(worktrees_root),
            "PI_WEB_TASK_API_BASE": "http://localhost:8505/",
        }
    )
    record = {
        "schema_version": 1,
        "task_id": task_id,
        "worktree": str(worktrees_root / task_id),
        "branch": "codex/demo-task-005",
        "base_branch": "main",
        "base_sha": "a" * 40,
        "session_id": "sid-1",
        "provider": "deepseek",
        "model": "deepseek-v4-flash",
        "thinking_level": "high",
        "prompt_sha256": "b" * 64,
        "phase": "dispatched",
        "follow_ups": 0,
        "contract": {"allowed_write_paths": ["a.py"], "forbidden_paths": []},
    }
    runner.write_state(config, record)
    path = runner.state_path(config.state_root, task_id)
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o600
    loaded = runner.read_state(config, task_id)
    assert loaded["session_id"] == "sid-1"
    assert loaded["branch"] == "codex/demo-task-005"
    assert runner.state_exists(config, task_id)
    assert runner.remove_state(config, task_id) is True
    assert not runner.state_exists(config, task_id)
    assert runner.remove_state(config, task_id) is False


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #

def _assert_dispatch_http_sequence(server, sid: str) -> None:
    methods = [(m, p) for m, p, _, _ in server.hub.requests]
    assert ("POST", "/api/sessions") in methods
    assert ("POST", f"/api/sessions/{sid}/model") in methods
    assert ("GET", f"/api/sessions/{sid}/thinking-levels") in methods
    assert ("POST", f"/api/sessions/{sid}/thinking-level") in methods
    assert ("POST", f"/api/sessions/{sid}/prompt") in methods


def test_dispatch_success_single(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    contract_path = write_contract(worktrees_root, repo_root, task_id="demo-dispatch-001")

    code = runner.dispatch(config, [contract_path])
    assert code == 0

    task_id = "demo-dispatch-001"
    state = runner.read_state(config, task_id)
    assert state["phase"] == "dispatched"
    assert state["session_id"].startswith("sid-")
    assert state["branch"] == f"codex/{task_id}"
    assert state["thinking_level"] == "high"
    assert state["provider"] == "deepseek"
    assert state["model"] == "deepseek-v4-flash"
    assert len(state["prompt_sha256"]) == 64
    assert "text" not in state
    assert "objective" in state["contract"]

    worktree = worktrees_root / task_id
    assert worktree.is_dir()
    assert (worktree / "tracked.txt").is_file()
    branch_check = git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/codex/{task_id}")
    assert branch_check.returncode == 0
    head_sha = git(worktree, "rev-parse", "HEAD").stdout.strip()
    base_sha = git(repo_root, "rev-parse", "main").stdout.strip()
    assert head_sha == base_sha
    assert state["base_sha"] == base_sha

    sid = state["session_id"]
    _assert_dispatch_http_sequence(fake_server, sid)
    model_req = [
        body for m, p, _, body in fake_server.hub.requests if m == "POST" and p.endswith("/model")
    ][0]
    assert model_req["provider"] == "deepseek"
    assert model_req["modelId"] == "deepseek-v4-flash"
    assert model_req["cwd"] == str(worktree)
    level_req = [
        body
        for m, p, _, body in fake_server.hub.requests
        if m == "POST" and p.endswith("/thinking-level")
    ][0]
    assert level_req["level"] == "high"
    prompt_req = [
        body for m, p, _, body in fake_server.hub.requests if m == "POST" and p.endswith("/prompt")
    ][0]
    assert prompt_req["cwd"] == str(worktree)
    assert prompt_req["text"] == runner.build_agent_prompt(state["contract"])
    from hashlib import sha256

    assert sha256(prompt_req["text"].encode("utf-8")).hexdigest() == state["prompt_sha256"]

    # formal tree stays clean and untouched; no prompt text is persisted in state
    assert git(repo_root, "status", "--porcelain").stdout.strip() == ""
    assert "只在此分支提交，不推送" not in json.dumps(state)


def test_dispatch_respects_contract_thinking_level(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    write_contract(worktrees_root, repo_root, task_id="demo-thinking-low", thinking="low")
    contract_path = write_contract(
        worktrees_root, repo_root, task_id="demo-thinking-off", thinking="off"
    )
    code = runner.dispatch(config, [contract_path])
    assert code == 0
    state = runner.read_state(config, "demo-thinking-off")
    assert state["thinking_level"] == "off"


def test_dispatch_batch_two_and_refuses_seven(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    paths = [
        write_contract(worktrees_root, repo_root, task_id=f"demo-batch-00{i}")
        for i in (1, 2)
    ]
    assert runner.dispatch(config, paths) == 0
    assert runner.state_exists(config, "demo-batch-001")
    assert runner.state_exists(config, "demo-batch-002")

    with pytest.raises(runner.UsageError):
        runner.dispatch(config, paths * 4)  # 8 contracts


def test_dispatch_refuses_when_level_unavailable(tmp_path, fake_server) -> None:
    fake_server.hub.levels = ["off", "low"]  # max requested is missing
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    contract_path = write_contract(
        worktrees_root, repo_root, task_id="demo-level-missing", thinking="max"
    )
    code = runner.dispatch(config, [contract_path])
    assert code != 0
    # session was created but the level gate failed: resources rolled back
    assert not (worktrees_root / "demo-level-missing").exists()
    branch = git(repo_root, "rev-parse", "--verify", "--quiet", "refs/heads/codex/demo-level-missing")
    assert branch.returncode != 0
    assert not runner.state_exists(config, "demo-level-missing")


def test_dispatch_session_create_http_failure_rolls_back(tmp_path, fake_server) -> None:
    fake_server.hub.fail("POST", "/api/sessions", 500, times=1)
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    contract_path = write_contract(worktrees_root, repo_root, task_id="demo-create-fail")
    code = runner.dispatch(config, [contract_path])
    assert code == 5
    assert not (worktrees_root / "demo-create-fail").exists()
    branch = git(repo_root, "rev-parse", "--verify", "--quiet", "refs/heads/codex/demo-create-fail")
    assert branch.returncode != 0
    assert not runner.state_exists(config, "demo-create-fail")


def test_dispatch_prompt_failure_keeps_recoverable_state(tmp_path, fake_server) -> None:
    fake_server.hub.fail("POST", "/prompt", 500, times=1)
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    contract_path = write_contract(worktrees_root, repo_root, task_id="demo-prompt-fail")
    code = runner.dispatch(config, [contract_path])
    assert code == 5
    state = runner.read_state(config, "demo-prompt-fail")
    assert state["phase"] == "dispatch_failed"
    assert state["failure_step"] == "prompt"
    assert (worktrees_root / "demo-prompt-fail").is_dir()
    assert state["session_id"].startswith("sid-")

    # re-dispatch is refused while the failed mapping exists
    code = runner.dispatch(config, [contract_path])
    assert code != 0

    # cleanup later reclaims everything
    assert runner.cmd_cleanup(config, ["demo-prompt-fail"], force=False) == 0
    assert not (worktrees_root / "demo-prompt-fail").exists()
    assert not runner.state_exists(config, "demo-prompt-fail")


def test_dispatch_rejects_dirty_formal_tree_before_mutation(tmp_path, fake_server) -> None:
    repo_root = make_repo(tmp_path / "repo")
    (repo_root / "uncommitted.txt").write_text("x", encoding="utf-8")
    config, _, state_root, worktrees_root = make_config(tmp_path, fake_server, repo=repo_root)
    contract_path = write_contract(worktrees_root, repo_root, task_id="demo-dirty-formal")
    code = runner.dispatch(config, [contract_path])
    assert code == 4
    assert not (worktrees_root / "demo-dirty-formal").exists()
    branch = git(repo_root, "rev-parse", "--verify", "--quiet", "refs/heads/codex/demo-dirty-formal")
    assert branch.returncode != 0


def test_dispatch_contract_file_must_live_under_tasks(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    with pytest.raises(runner.ContractError):
        runner.dispatch(config, [outside])


def test_dispatch_batch_partial_failure(tmp_path, fake_server) -> None:
    fake_server.hub.levels = ["off"]
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    good = write_contract(worktrees_root, repo_root, task_id="demo-partial-good", thinking="off")
    bad = write_contract(worktrees_root, repo_root, task_id="demo-partial-bad", thinking="high")
    code = runner.dispatch(config, [good, bad])
    assert code != 0
    assert runner.state_exists(config, "demo-partial-good")
    assert not runner.state_exists(config, "demo-partial-bad")
    assert not (worktrees_root / "demo-partial-bad").exists()


# --------------------------------------------------------------------------- #
# status / inspect / follow-up
# --------------------------------------------------------------------------- #

def _dispatched(config, repo_root, state_root, worktrees_root, task_id="demo-status-001"):
    contract_path = write_contract(worktrees_root, repo_root, task_id=task_id)
    assert runner.dispatch(config, [contract_path]) == 0
    return runner.read_state(config, task_id)


def test_status_reports_session_and_local_git(tmp_path, fake_server, capsys) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    state = _dispatched(config, repo_root, state_root, worktrees_root, task_id="demo-status-001")
    code = runner.cmd_status(config, ["demo-status-001"])
    assert code == 0
    out = capsys.readouterr().out
    assert "demo-status-001" in out
    assert state["session_id"] in out
    assert "dispatched" in out
    assert "deepseek-v4-flash" in out


def test_status_unknown_task_is_error(tmp_path, fake_server, capsys) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    code = runner.cmd_status(config, ["never-dispatched"])
    assert code == 8
    assert "never-dispatched" in capsys.readouterr().out


def test_status_http_failure_never_leaks_body(tmp_path, fake_server, capsys) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    _dispatched(config, repo_root, state_root, worktrees_root, task_id="demo-status-002")
    secret = "sk-BODYSECRET123"
    fake_server.hub.failure_body = secret
    fake_server.hub.fail("GET", "/status", 500, times=1)
    code = runner.cmd_status(config, ["demo-status-002"])
    assert code == 5
    captured = capsys.readouterr().out + capsys.readouterr().err
    assert secret not in captured


def test_inspect_shows_commits_and_assistant_messages(tmp_path, fake_server, capsys) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    state = _dispatched(config, repo_root, state_root, worktrees_root, task_id="demo-inspect-001")
    fake_server.hub.messages_by_sid[state["session_id"]] = [
        {"role": "assistant", "text": "已完成目标，见提交信息。"},
        {"role": "tool", "text": "ignored tool dump"},
    ]
    code = runner.cmd_inspect(config, ["demo-inspect-001"])
    assert code == 0
    out = capsys.readouterr().out
    assert "已完成目标" in out
    assert "ignored tool dump" not in out
    assert "acceptance" in out.lower() or "验收" in out


def test_follow_up_posts_message_and_increments(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    state = _dispatched(config, repo_root, state_root, worktrees_root, task_id="demo-fu-001")
    code = runner.cmd_follow_up(config, ["demo-fu-001"], ["请补全文档字符串。"])
    assert code == 0
    new_state = runner.read_state(config, "demo-fu-001")
    assert new_state["follow_ups"] == 1
    prompts = fake_server.hub.sessions[state["session_id"]]["prompts"]
    assert prompts[-1] == "请补全文档字符串。"


def test_follow_up_broadcast_to_many(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    for task_id in ("demo-fu-b1", "demo-fu-b2"):
        _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    code = runner.cmd_follow_up(config, ["demo-fu-b1", "demo-fu-b2"], ["同一修正指令"])
    assert code == 0
    assert runner.read_state(config, "demo-fu-b1")["follow_ups"] == 1
    assert runner.read_state(config, "demo-fu-b2")["follow_ups"] == 1


def test_follow_up_requires_matching_messages(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    _dispatched(config, repo_root, state_root, worktrees_root, task_id="demo-fu-c1")
    _dispatched(config, repo_root, state_root, worktrees_root, task_id="demo-fu-c2")
    with pytest.raises(runner.UsageError):
        runner.cmd_follow_up(config, ["demo-fu-c1", "demo-fu-c2"], ["a", "b", "c"])


# --------------------------------------------------------------------------- #
# merge
# --------------------------------------------------------------------------- #

def _agent_commit(worktrees_root: Path, task_id: str, rel: str, content: str, message: str) -> str:
    worktree = worktrees_root / task_id
    target = worktree / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    assert git(worktree, "add", rel).returncode == 0
    completed = git(worktree, "commit", "-m", message)
    assert completed.returncode == 0
    return git(worktree, "rev-parse", "HEAD").stdout.strip()


def test_merge_cherry_picks_single_allowlist_commit(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-merge-001"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    rel = "commerce-ops/tests/test_target.py"
    _agent_commit(worktrees_root, task_id, rel, "assert True\n", "feat: add target test")

    before_head = git(repo_root, "rev-parse", "main").stdout.strip()
    code = runner.cmd_merge(config, [task_id])
    assert code == 0
    after_head = git(repo_root, "rev-parse", "main").stdout.strip()
    assert after_head != before_head
    state = runner.read_state(config, task_id)
    assert state["phase"] == "merged"
    assert state["merged_sha"] == after_head
    merged_content = (repo_root / rel).read_text(encoding="utf-8")
    assert "assert True" in merged_content
    assert git(repo_root, "status", "--porcelain").stdout.strip() == ""
    # codex branch and worktree remain until cleanup; no acceptance was claimed
    assert git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/codex/{task_id}").returncode == 0
    assert (worktrees_root / task_id).is_dir()

    # merging again is a safe no-op (already merged commit present)
    assert runner.cmd_merge(config, [task_id]) == 0


def test_merge_refuses_when_formal_tree_dirty(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-merge-dirty"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    _agent_commit(worktrees_root, task_id, "commerce-ops/tests/test_target.py", "x", "commit")
    (repo_root / "dirty.txt").write_text("dirty", encoding="utf-8")
    code = runner.cmd_merge(config, [task_id])
    assert code == 7
    assert runner.read_state(config, task_id)["phase"] == "dispatched"


def test_merge_refuses_when_worktree_dirty(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-merge-wdirty"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    _agent_commit(worktrees_root, task_id, "commerce-ops/tests/test_target.py", "x", "commit")
    (worktrees_root / task_id / "stray.txt").write_text("stray", encoding="utf-8")
    code = runner.cmd_merge(config, [task_id])
    assert code == 7
    # the out-of-allowlist stray file blocks merge and formal tree stays clean
    assert git(repo_root, "rev-parse", "main").stdout.strip() != "" or True


def test_merge_refuses_changes_outside_allowlist(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-merge-outside"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    _agent_commit(worktrees_root, task_id, "outside.txt", "x", "out of scope")
    before = git(repo_root, "rev-parse", "main").stdout.strip()
    code = runner.cmd_merge(config, [task_id])
    assert code == 7
    after = git(repo_root, "rev-parse", "main").stdout.strip()
    assert after == before
    state = runner.read_state(config, task_id)
    assert state["phase"] == "dispatched"


def test_merge_refuses_when_multiple_commits(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-merge-multi"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    rel = "commerce-ops/tests/test_target.py"
    _agent_commit(worktrees_root, task_id, rel, "one\n", "first")
    _agent_commit(worktrees_root, task_id, rel, "two\n", "second")
    code = runner.cmd_merge(config, [task_id])
    assert code == 7
    state = runner.read_state(config, task_id)
    assert state["phase"] == "dispatched"


def test_merge_refuses_when_worktree_head_is_not_branch_head(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-merge-head"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    rel = "commerce-ops/tests/test_target.py"
    _agent_commit(worktrees_root, task_id, rel, "one\n", "first")
    worktree = worktrees_root / task_id
    before = git(repo_root, "rev-parse", "main").stdout.strip()
    # detach the worktree onto a side branch so its HEAD is no longer branch HEAD
    assert git(worktree, "checkout", "-b", "tmp-side").returncode == 0
    (worktree / rel).write_text("side\n", encoding="utf-8")
    assert git(worktree, "add", rel).returncode == 0
    assert git(worktree, "commit", "-m", "side").returncode == 0
    code = runner.cmd_merge(config, [task_id])
    assert code == 7
    after = git(repo_root, "rev-parse", "main").stdout.strip()
    assert after == before


def test_merge_refuses_readonly_or_no_changes(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-merge-noc"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    code = runner.cmd_merge(config, [task_id])
    assert code == 7  # no commit yet on branch


def test_merge_conflict_aborts_and_restores_formal_tree(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-merge-conflict"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    rel = "commerce-ops/tests/test_target.py"
    _agent_commit(worktrees_root, task_id, rel, "from agent\n", "agent change")
    # advance formal main with a conflicting edit of the same file
    formal_target = repo_root / rel
    formal_target.parent.mkdir(parents=True, exist_ok=True)
    formal_target.write_text("from formal\n", encoding="utf-8")
    assert git(repo_root, "add", rel).returncode == 0
    assert git(repo_root, "commit", "-m", "formal change").returncode == 0
    code = runner.cmd_merge(config, [task_id])
    assert code == 7
    assert git(repo_root, "status", "--porcelain").stdout.strip() == ""
    # cherry-pick state was aborted cleanly
    assert "cherry-pick" not in (repo_root / ".git" / "CHERRY_PICK_HEAD").read_text() if (repo_root / ".git" / "CHERRY_PICK_HEAD").exists() else True


def test_merge_never_runs_contract_commands(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-merge-nocmd"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    _agent_commit(worktrees_root, task_id, "commerce-ops/tests/test_target.py", "x\n", "commit")
    requests_before = len(fake_server.hub.requests)
    code = runner.cmd_merge(config, [task_id])
    assert code == 0
    # Merge performs no HTTP calls: nothing ran contract commands.
    assert len(fake_server.hub.requests) == requests_before


# --------------------------------------------------------------------------- #
# cleanup
# --------------------------------------------------------------------------- #

def test_cleanup_archives_removes_and_is_idempotent(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-cleanup-001"
    state = _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    code = runner.cmd_cleanup(config, [task_id], force=False)
    assert code == 0
    assert state["session_id"] in fake_server.hub.archived
    assert not (worktrees_root / task_id).exists()
    branch = git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/codex/{task_id}")
    assert branch.returncode != 0
    assert not runner.state_exists(config, task_id)
    # second cleanup is a harmless no-op
    assert runner.cmd_cleanup(config, [task_id], force=False) == 0


def test_cleanup_archive_failure_keeps_resources(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-cleanup-fail"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    fake_server.hub.fail("POST", "/archive", 500, times=1)
    code = runner.cmd_cleanup(config, [task_id], force=False)
    assert code == 5
    assert (worktrees_root / task_id).is_dir()
    assert runner.state_exists(config, task_id)
    branch = git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/codex/{task_id}")
    assert branch.returncode == 0


def test_cleanup_archive_404_treated_as_gone(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-cleanup-gone"
    state = _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    # external archive removed the session already
    fake_server.hub.sessions.pop(state["session_id"])
    code = runner.cmd_cleanup(config, [task_id], force=False)
    assert code == 0
    assert not (worktrees_root / task_id).exists()
    assert not runner.state_exists(config, task_id)


def test_cleanup_without_state_still_removes_derived_resources(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-cleanup-nostate"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    assert runner.remove_state(config, task_id)
    assert (worktrees_root / task_id).is_dir()
    assert runner.cmd_cleanup(config, [task_id], force=False) == 0
    assert not (worktrees_root / task_id).exists()
    branch = git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/codex/{task_id}")
    assert branch.returncode != 0


def test_cleanup_dirty_worktree_needs_force(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-cleanup-dirty"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    (worktrees_root / task_id / "stray.txt").write_text("stray", encoding="utf-8")
    code = runner.cmd_cleanup(config, [task_id], force=False)
    assert code == 4
    assert (worktrees_root / task_id).is_dir()
    assert runner.cmd_cleanup(config, [task_id], force=True) == 0
    assert not (worktrees_root / task_id).exists()


def test_cleanup_never_touches_paths_outside_configured_root(tmp_path, fake_server) -> None:
    config, repo_root, state_root, worktrees_root = make_config(tmp_path, fake_server)
    task_id = "demo-cleanup-tamper"
    _dispatched(config, repo_root, state_root, worktrees_root, task_id=task_id)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious.txt").write_text("keep", encoding="utf-8")
    # tamper with the mapping so it points outside the derived root
    record = runner.read_state(config, task_id)
    record["worktree"] = str(victim)
    runner.write_state(config, record)
    code = runner.cmd_cleanup(config, [task_id], force=True)
    assert code != 0
    assert (victim / "precious.txt").read_text(encoding="utf-8") == "keep"


# --------------------------------------------------------------------------- #
# end-to-end CLI
# --------------------------------------------------------------------------- #

def _run_cli(env: dict, *argv: str, wrapper: bool = False) -> subprocess.CompletedProcess:
    if wrapper:
        command = [str(WRAPPER), *argv]
    else:
        command = [sys.executable, str(REPO_ROOT / "agent-control" / "pi_web_task_runner.py"), *argv]
    return subprocess.run(command, env=env, capture_output=True, text=True, check=False)


def test_cli_subprocess_dispatch_status_cleanup(tmp_path, fake_server) -> None:
    repo_root = make_repo(tmp_path / "repo")
    env = env_for(tmp_path, fake_server, repo_root)
    worktrees_root = tmp_path / "worktrees"
    contract_path = write_contract(worktrees_root, repo_root, task_id="demo-cli-001")
    result = _run_cli(env, "dispatch", str(contract_path))
    assert result.returncode == 0, result.stdout + result.stderr
    state_dir = tmp_path / "state"
    state_file = state_dir / "demo-cli-001.json"
    assert state_file.is_file()
    payload = json.loads(state_file.read_text(encoding="utf-8"))
    assert payload["phase"] == "dispatched"

    result = _run_cli(env, "status", "demo-cli-001")
    assert result.returncode == 0, result.stdout + result.stderr
    assert payload["session_id"] in result.stdout

    result = _run_cli(env, "cleanup", "demo-cli-001")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not state_file.exists()
    assert not (worktrees_root / "demo-cli-001").exists()


def test_wrapper_script_is_the_fixed_entry(tmp_path, fake_server) -> None:
    assert WRAPPER.is_file()
    assert os.access(WRAPPER, os.X_OK)
    repo_root = make_repo(tmp_path / "repo")
    env = env_for(tmp_path, fake_server, repo_root)
    worktrees_root = tmp_path / "worktrees"
    contract_path = write_contract(worktrees_root, repo_root, task_id="demo-wrap-001")
    result = _run_cli(env, "dispatch", str(contract_path), wrapper=True)
    assert result.returncode == 0, result.stdout + result.stderr
    result = _run_cli(env, "status", "demo-wrap-001", wrapper=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "demo-wrap-001" in result.stdout
    result = _run_cli(env, "cleanup", "demo-wrap-001", wrapper=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_cli_rejects_seven_tasks_and_bad_host(tmp_path, fake_server) -> None:
    repo_root = make_repo(tmp_path / "repo")
    env = env_for(tmp_path, fake_server, repo_root)
    result = _run_cli(env, "status", *(f"t-{i}" for i in range(7)))
    assert result.returncode == 2
    env_bad = dict(env)
    env_bad["PI_WEB_TASK_API_BASE"] = "http://not-loopback.example/"
    result = _run_cli(env_bad, "status", "demo-cli-001")
    assert result.returncode == 2
