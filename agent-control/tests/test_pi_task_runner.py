from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_control_import import load_runner


runner = load_runner()


def valid_contract() -> dict:
    return {
        "schema_version": "1",
        "task_id": "pilot-001",
        "project_dir": "project/tool-src",
        "objective": "Add one regression test.",
        "mode": "write",
        "allowed_write_paths": ["tests/test_cli.py"],
        "forbidden_paths": ["workspace", "secrets", "state"],
        "verification_commands": [["python3", "-m", "pytest", "tests/test_cli.py", "-q"]],
        "acceptance_criteria": ["targeted test passes"],
    }


def test_validate_contract_accepts_scoped_project(tmp_path: Path) -> None:
    (tmp_path / "project" / "tool-src").mkdir(parents=True)
    result = runner.validate_contract(valid_contract(), root=tmp_path)
    assert result["project_dir"] == "project/tool-src"
    assert "workspace" in result["forbidden_paths"]
    assert ".env*" in result["forbidden_paths"]


def test_build_agent_prompt_includes_allowlist_and_custom_forbidden_paths(tmp_path: Path) -> None:
    (tmp_path / "project" / "tool-src").mkdir(parents=True)
    payload = valid_contract()
    payload["forbidden_paths"] = ["docs/private", "secrets", "state"]
    contract = runner.validate_contract(payload, root=tmp_path)

    prompt = runner.build_agent_prompt(contract)

    assert "- tests/test_cli.py" in prompt
    assert "docs/private" in prompt


def test_build_agent_prompt_includes_task_id() -> None:
    prompt = runner.build_agent_prompt(valid_contract())

    assert "pilot-001" in prompt


def test_prompt_mentions_acceptance_criteria() -> None:
    prompt = runner.build_agent_prompt(valid_contract())

    for criterion in valid_contract()["acceptance_criteria"]:
        assert f"- {criterion}" in prompt


@pytest.mark.parametrize("project_dir", ["../outside", "/tmp/outside", "project/workspace"])
def test_validate_contract_rejects_unsafe_project_dir(tmp_path: Path, project_dir: str) -> None:
    payload = valid_contract()
    payload["project_dir"] = project_dir
    with pytest.raises(runner.TaskContractError):
        runner.validate_contract(payload, root=tmp_path)


def test_validate_contract_rejects_symlinked_project_dir(tmp_path: Path) -> None:
    target = tmp_path / "project" / "workspace" / "state"
    target.mkdir(parents=True)
    (tmp_path / "project" / "safe-link").symlink_to(target, target_is_directory=True)
    payload = valid_contract()
    payload["project_dir"] = "project/safe-link"

    with pytest.raises(runner.TaskContractError, match="must not contain symlinks"):
        runner.validate_contract(payload, root=tmp_path)


def test_readonly_contract_rejects_write_allowlist(tmp_path: Path) -> None:
    (tmp_path / "project" / "tool-src").mkdir(parents=True)
    payload = valid_contract()
    payload["mode"] = "readonly"
    with pytest.raises(runner.TaskContractError):
        runner.validate_contract(payload, root=tmp_path)


def test_copy_source_tree_excludes_runtime_secrets_and_symlinks(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "src").mkdir()
    (source / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "workspace" / "secrets").mkdir(parents=True)
    (source / "workspace" / "secrets" / "key.env").write_text("secret", encoding="utf-8")
    (source / "state").mkdir()
    (source / "state" / "runtime.json").write_text("{}", encoding="utf-8")
    (source / "external-link").symlink_to(source / "workspace" / "secrets" / "key.env")

    destination = tmp_path / "destination"
    runner.copy_source_tree(source, destination)

    assert (destination / "src" / "app.py").is_file()
    assert not (destination / "workspace").exists()
    assert not (destination / "state").exists()
    assert not (destination / "external-link").exists()


def test_policy_violations_detects_write_outside_allowlist() -> None:
    changes = ["tests/test_cli.py", "src/core.py"]
    assert runner.policy_violations(changes, "write", ["tests/test_cli.py"]) == ["src/core.py"]


def test_policy_violations_detects_forbidden_path_even_if_allowed() -> None:
    assert runner.policy_violations(
        ["workspace/output.json"],
        "write",
        ["workspace/*"],
        ["workspace"],
    ) == ["workspace/output.json"]


def test_path_patterns_do_not_cross_directories_and_nested_env_is_forbidden() -> None:
    assert not runner.path_allowed("tests/nested/escape.py", ["tests/*.py"])
    assert runner.path_allowed("tests/nested/escape.py", ["tests/**/*.py"])
    assert runner.path_forbidden("config/.env.local", list(runner.MANDATORY_FORBIDDEN_PATTERNS))


def test_policy_violations_rejects_all_readonly_changes() -> None:
    assert runner.policy_violations(["README.md"], "readonly", []) == ["README.md"]


def test_fingerprints_detect_add_modify_and_delete(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    before = runner.file_fingerprints(tmp_path)
    (tmp_path / "a.txt").write_text("changed", encoding="utf-8")
    (tmp_path / "b.txt").unlink()
    (tmp_path / "c.txt").write_text("c", encoding="utf-8")
    after = runner.file_fingerprints(tmp_path)
    assert runner.changed_paths(before, after) == ["a.txt", "b.txt", "c.txt"]


def test_fingerprints_include_symlink_and_special_file(tmp_path: Path) -> None:
    (tmp_path / "target.txt").write_text("safe", encoding="utf-8")
    (tmp_path / "link").symlink_to(tmp_path / "target.txt")
    os.mkfifo(tmp_path / "pipe")

    fingerprints = runner.file_fingerprints(tmp_path)

    assert fingerprints["link"].startswith("symlink:")
    assert fingerprints["pipe"].startswith("special:")


def test_protected_metadata_ignores_current_run_dir_only(tmp_path: Path) -> None:
    formal_state = tmp_path / "project" / "workspace" / "state"
    run_state = tmp_path / "workspace" / "agent-runs" / "task" / "workspace" / "state"
    formal_state.mkdir(parents=True)
    run_state.mkdir(parents=True)
    (formal_state / "formal.db").write_text("formal", encoding="utf-8")
    (run_state / "fixture.db").write_text("fixture", encoding="utf-8")

    snapshot = runner.protected_metadata(
        tmp_path, ignored_roots=(tmp_path / "workspace" / "agent-runs" / "task",)
    )

    assert "project/workspace/state/formal.db" in snapshot
    assert not any("fixture.db" in path for path in snapshot)


def test_protected_metadata_ignores_whole_runs_root_across_concurrent_runs(
    tmp_path: Path,
) -> None:
    formal_state = tmp_path / "project" / "workspace" / "state"
    runs_root = tmp_path / "workspace" / "agent-runs"
    run_a = runs_root / "run-a" / "verification-tmp" / "workspace" / "state"
    run_b = runs_root / "run-b" / "verification-tmp" / "workspace" / "state"
    formal_state.mkdir(parents=True)
    run_a.mkdir(parents=True)
    run_b.mkdir(parents=True)
    (formal_state / "formal.db").write_text("formal", encoding="utf-8")
    (run_a / "fixture_a.db").write_text("a", encoding="utf-8")
    (run_b / "fixture_b.db").write_text("b", encoding="utf-8")

    snapshot = runner.protected_metadata(tmp_path, ignored_roots=(runs_root,))

    assert "project/workspace/state/formal.db" in snapshot
    assert not any("fixture_a.db" in path for path in snapshot)
    assert not any("fixture_b.db" in path for path in snapshot)


def test_write_diff_only_includes_fingerprinted_changes(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline"
    worktree = tmp_path / "worktree"
    baseline.mkdir()
    worktree.mkdir()
    (baseline / "source.py").write_text("VALUE = 1\n", encoding="utf-8")
    (worktree / "source.py").write_text("VALUE = 2\n", encoding="utf-8")
    (worktree / ".pytest_cache").mkdir()
    (worktree / ".pytest_cache" / "noise").write_text("cache", encoding="utf-8")
    output = tmp_path / "patch.diff"

    runner.write_diff(baseline, worktree, ["source.py"], output)

    patch = output.read_text(encoding="utf-8")
    assert "VALUE = 2" in patch
    assert ".pytest_cache" not in patch
    assert "a/source.py" in patch
    assert str(tmp_path) not in patch


def test_verification_command_rejects_shell_and_production_targets() -> None:
    with pytest.raises(runner.TaskContractError):
        runner.validate_verification_command(["bash", "-lc", "pytest"])
    with pytest.raises(runner.TaskContractError):
        runner.validate_verification_command(["python3", "tool.py", "--production"])
    with pytest.raises(runner.TaskContractError):
        runner.validate_verification_command(["python3", "-c", "print('unsafe')"])
    with pytest.raises(runner.TaskContractError):
        runner.validate_verification_command(["/usr/bin/python3", "-m", "pytest"])
    with pytest.raises(runner.TaskContractError):
        runner.validate_verification_command(
            ["python3", "-m", "pytest", "--environment", "production", "--confirm-live-write"]
        )


def test_sanitized_environment_drops_host_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_API_TOKEN", "do-not-inherit")
    monkeypatch.setenv("PYTHONPATH", "/sensitive/source")

    environment = runner.sanitized_environment()

    assert "SECRET_API_TOKEN" not in environment
    assert "PYTHONPATH" not in environment
    assert "DEEPSEEK_API_KEY" not in environment


def test_load_deepseek_api_key_from_auth_file(tmp_path: Path) -> None:
    auth_path = tmp_path / "auth.json"
    auth_path.write_text(
        json.dumps({"deepseek": {"type": "api_key", "key": "test-key-value"}}),
        encoding="utf-8",
    )

    assert runner.load_deepseek_api_key(auth_path) == "test-key-value"


def test_run_pi_uses_temporary_auth_file_and_cleans_up_on_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    stdout_path = output_dir / "stdout.jsonl"
    stderr_path = output_dir / "stderr.log"
    captured: dict[str, object] = {}

    class FakeProcess:
        pid = 4242

        def __init__(self, command, **kwargs):
            del command
            self.alive = True
            environment = kwargs["env"]
            captured["environment"] = environment
            auth_path = Path(environment["HOME"]) / ".pi" / "agent" / "auth.json"
            captured["auth_path"] = auth_path
            captured["auth_payload"] = json.loads(auth_path.read_text(encoding="utf-8"))

        def wait(self, timeout=None):
            del timeout
            raise KeyboardInterrupt

        def poll(self):
            return None if self.alive else 0

    terminated: list[object] = []

    def terminate(process) -> None:
        terminated.append(process)
        process.alive = False

    monkeypatch.setattr(runner, "build_pi_command", lambda *args: ["pi"])
    monkeypatch.setattr(runner, "load_deepseek_api_key", lambda: "test-key-value")
    monkeypatch.setattr(runner.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(runner, "_terminate_process_group", terminate)

    with pytest.raises(KeyboardInterrupt):
        runner.run_pi(
            {"mode": "write", "thinking": "low"},
            worktree,
            stdout_path,
            stderr_path,
            10,
        )

    environment = captured["environment"]
    assert isinstance(environment, dict)
    assert "DEEPSEEK_API_KEY" not in environment
    assert captured["auth_payload"] == {
        "deepseek": {"type": "api_key", "key": "test-key-value"}
    }
    auth_path = captured["auth_path"]
    assert isinstance(auth_path, Path)
    assert not auth_path.exists()
    assert len(terminated) == 1


def test_sandbox_profile_hides_home_and_can_disable_network(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    profile = runner.build_sandbox_profile(worktree, allow_network=False)

    assert f'(deny file-read-data file-read-xattr file-write* (subpath "{Path.home()}"))' in profile
    assert str(worktree) in profile
    assert "(deny network*)" in profile
    assert '(subpath "/private/tmp")' in profile
    assert str(Path.home() / ".pi" / "agent" / "auth.json") not in profile


def _write_contract(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / f"{payload['task_id']}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _fake_agent(changes: dict[str, str], returncode: int = 0):
    def run(contract, worktree, stdout_path, stderr_path, timeout_seconds):
        del contract, timeout_seconds
        stdout_path.write_text("{}\n", encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")
        for relative, content in changes.items():
            target = worktree / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return returncode

    return run


def _fake_verification(commands, worktree, output_dir):
    del output_dir
    content = (worktree / "tests" / "test_cli.py").read_text(encoding="utf-8")
    return [
        {
            "argv": command,
            "returncode": 1 if "assert False" in content else 0,
            "timed_out": False,
            "stdout": "verification.stdout.log",
            "stderr": "verification.stderr.log",
        }
        for command in commands
    ]


def _make_e2e_project(tmp_path: Path) -> None:
    project = tmp_path / "project" / "tool-src"
    (project / "tests").mkdir(parents=True)
    (project / "src").mkdir()
    (project / "tests" / "test_cli.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (project / "src" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "project" / "workspace" / "state").mkdir(parents=True)
    (tmp_path / "project" / "workspace" / "state" / "runtime.json").write_text(
        "{}\n", encoding="utf-8"
    )


def _execution_root(tmp_path: Path) -> Path:
    return tmp_path.parent / f"{tmp_path.name}-execution"


class _StepClock:
    """Deterministic stand-in for time.monotonic: each call advances by its step."""

    def __init__(self, *steps: float) -> None:
        self._steps = list(steps)
        self._index = 0
        self._now = 0.0

    def __call__(self) -> float:
        step = self._steps[self._index] if self._index < len(self._steps) else 1.0
        self._index += 1
        self._now += step
        return self._now


def test_execute_task_passes_in_isolated_copy_and_keeps_source_unchanged(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    contract_path = _write_contract(tmp_path, payload)
    source_test = tmp_path / "project" / "tool-src" / "tests" / "test_cli.py"
    original = source_test.read_text(encoding="utf-8")

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent(
            {"tests/test_cli.py": "def test_regression():\n    assert 2 + 2 == 4\n"}
        ),
        verification_runner=_fake_verification,
    )

    assert exit_code == 0
    assert report["status"] == "ready_for_codex_review"
    assert report["changed_paths"] == ["tests/test_cli.py"]
    assert source_test.read_text(encoding="utf-8") == original
    assert report["formal_source_changes"] == []
    assert report["protected_data_changes"] == []
    assert report["final_acceptance"] is False
    assert report["requires_codex_review"] is True
    assert report["provenance"]["runner_sha256"]
    assert report["provenance"]["contract_sha256"]
    assert report["provenance"]["baseline_manifest_sha256"]
    # old contracts without base fields keep full compatibility
    assert report["inherited_changed_paths"] == []
    assert "base_task_id" not in report["provenance"]
    assert "base_worktree_manifest_sha256" not in report["provenance"]


def test_execute_task_reports_policy_violation(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-policy"
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent({"src/core.py": "VALUE = 2\n"}),
        verification_runner=_fake_verification,
    )

    assert exit_code == 3
    assert report["status"] == "policy_violation"
    assert report["policy_violations"] == ["src/core.py"]


def test_execute_task_reports_agent_failure(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-agent-failure"
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent({}, returncode=7),
        verification_runner=_fake_verification,
    )

    assert exit_code == 4
    assert report["status"] == "pi_failed"
    assert report["verification_results"] == []
    assert report["machine_checks"]["verification_passed"] is False


def test_execute_task_reports_verification_failure(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-verification-failure"
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent({"tests/test_cli.py": "def test_failure():\n    assert False\n"}),
        verification_runner=_fake_verification,
    )

    assert exit_code == 5
    assert report["status"] == "verification_failed"
    assert report["verification_results"][0]["returncode"] != 0


def test_execute_task_rescans_after_verification(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-post-verification-write"
    contract_path = _write_contract(tmp_path, payload)

    def unsafe_verification(commands, worktree, output_dir):
        del output_dir
        (worktree / "src" / "core.py").write_text("VALUE = 99\n", encoding="utf-8")
        return [
            {
                "argv": commands[0],
                "returncode": 0,
                "timed_out": False,
                "stdout": "verification.stdout.log",
                "stderr": "verification.stderr.log",
            }
        ]

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent(
            {"tests/test_cli.py": "def test_rescan_after_verification():\n    assert 2 + 2 == 4\n"}
        ),
        verification_runner=unsafe_verification,
    )

    assert exit_code == 3
    assert report["status"] == "policy_violation"
    assert "src/core.py" in report["policy_violations"]


def test_execute_task_detects_cross_project_formal_write(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    other = tmp_path / "other-project"
    other.mkdir()
    formal_file = other / "README.md"
    formal_file.write_text("before\n", encoding="utf-8")
    payload = valid_contract()
    payload["task_id"] = "pilot-cross-project-write"
    contract_path = _write_contract(tmp_path, payload)

    def cross_project_agent(contract, worktree, stdout_path, stderr_path, timeout_seconds):
        del contract, timeout_seconds
        stdout_path.write_text("{}\n", encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")
        (worktree / "tests" / "test_cli.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )
        formal_file.write_text("after\n", encoding="utf-8")
        return 0

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=cross_project_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 6
    assert report["status"] == "formal_source_or_protected_data_changed"
    assert "other-project/README.md" in report["formal_workspace_changes"]


def test_execute_task_ignores_concurrent_run_verification_fixture(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-concurrent-fixture"
    contract_path = _write_contract(tmp_path, payload)
    runs_root = tmp_path / "workspace" / "agent-runs"
    concurrent_fixture = (
        runs_root
        / "other-concurrent-task"
        / "verification-tmp"
        / "workspace"
        / "state"
    )

    def concurrent_agent(
        contract, worktree, stdout_path, stderr_path, timeout_seconds
    ) -> None:
        del contract, timeout_seconds
        stdout_path.write_text("{}\n", encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")
        (worktree / "tests" / "test_cli.py").write_text(
            "def test_concurrent_fixture():\n    assert 2 + 2 == 4\n", encoding="utf-8"
        )
        concurrent_fixture.mkdir(parents=True, exist_ok=True)
        (concurrent_fixture / "runtime.db").write_text("{}", encoding="utf-8")
        return 0

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=_execution_root(tmp_path),
        agent_runner=concurrent_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 0
    assert report["status"] == "ready_for_codex_review"
    assert report["protected_data_changes"] == []


def test_execute_task_still_detects_formal_state_outside_runs_root(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    formal_state = tmp_path / "project" / "workspace" / "state"
    payload = valid_contract()
    payload["task_id"] = "pilot-formal-state-write"
    contract_path = _write_contract(tmp_path, payload)
    runs_root = tmp_path / "workspace" / "agent-runs"

    def state_agent(contract, worktree, stdout_path, stderr_path, timeout_seconds) -> None:
        del contract, timeout_seconds
        stdout_path.write_text("{}\n", encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")
        (worktree / "tests" / "test_cli.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )
        (formal_state / "added.db").write_text("{}", encoding="utf-8")
        return 0

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=_execution_root(tmp_path),
        agent_runner=state_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 6
    assert report["status"] == "formal_source_or_protected_data_changed"
    assert "project/workspace/state/added.db" in report["protected_data_changes"]


@pytest.mark.parametrize(
    "runs_root_rel",
    [
        ".",  # repo_root itself
        "workspace",  # workspace itself
        "workspace/state",  # formal state
        "workspace/agent-runs-evil",  # sibling of the legal agent-runs dir
        "somewhere-else",  # outside agent-runs entirely
    ],
)
def test_execute_task_rejects_runs_root_outside_agent_runs(
    tmp_path: Path, runs_root_rel: str
) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-bad-runs-root"
    contract_path = _write_contract(tmp_path, payload)
    runs_root = tmp_path / runs_root_rel

    with pytest.raises(runner.TaskContractError, match="runs_root"):
        runner.execute_task(
            contract_path,
            repo_root=tmp_path,
            runs_root=runs_root,
            execution_root=_execution_root(tmp_path),
            agent_runner=_fake_agent({}),
            verification_runner=_fake_verification,
        )

    # rejected runs_root fails before try/report: no run_dir or execution_dir
    assert not (_execution_root(tmp_path) / payload["task_id"]).exists()
    assert not (runs_root / payload["task_id"]).exists()


def test_execute_task_accepts_agent_runs_root_and_pi_subdir(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    runs_root = tmp_path / "workspace" / "agent-runs"

    payload = valid_contract()
    payload["task_id"] = "pilot-runs-root-ok"
    contract_path = _write_contract(tmp_path, payload)
    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent(
            {
                "tests/test_cli.py": (
                    "def test_ok():\n    assert True\n"
                    "def test_runs_ok():\n    assert 1 == 1\n"
                )
            }
        ),
        verification_runner=_fake_verification,
    )
    assert exit_code == 0
    assert report["status"] == "ready_for_codex_review"

    # a pi subdirectory of the agent-runs root is also legal
    payload_pi = valid_contract()
    payload_pi["task_id"] = "pilot-runs-root-pi"
    contract_path_pi = _write_contract(tmp_path, payload_pi)
    exit_code_pi, report_pi = runner.execute_task(
        contract_path_pi,
        repo_root=tmp_path,
        runs_root=runs_root / "pi",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent(
            {
                "tests/test_cli.py": (
                    "def test_ok():\n    assert True\n"
                    "def test_pi_ok():\n    assert 2 == 2\n"
                )
            }
        ),
        verification_runner=_fake_verification,
    )
    assert exit_code_pi == 0
    assert report_pi["status"] == "ready_for_codex_review"


def test_execute_task_rejects_symlinked_runs_root_pointing_outside(
    tmp_path: Path,
) -> None:
    _make_e2e_project(tmp_path)
    outside = tmp_path / "outside-runs"
    outside.mkdir()
    (tmp_path / "workspace" / "agent-runs").mkdir(parents=True)
    runs_link = tmp_path / "workspace" / "agent-runs" / "evil-link"
    runs_link.symlink_to(outside, target_is_directory=True)
    payload = valid_contract()
    payload["task_id"] = "pilot-symlink-runs-root"
    contract_path = _write_contract(tmp_path, payload)

    with pytest.raises(runner.TaskContractError, match="runs_root"):
        runner.execute_task(
            contract_path,
            repo_root=tmp_path,
            runs_root=runs_link,
            execution_root=_execution_root(tmp_path),
            agent_runner=_fake_agent({}),
            verification_runner=_fake_verification,
        )

    # the symlink resolves outside the allowed root and must not create artifacts
    assert not (runs_link / payload["task_id"]).exists()
    assert not (_execution_root(tmp_path) / payload["task_id"]).exists()


def test_execute_task_accepts_symlinked_runs_root_pointing_inside(
    tmp_path: Path,
) -> None:
    _make_e2e_project(tmp_path)
    (tmp_path / "workspace" / "agent-runs").mkdir(parents=True)
    runs_link = tmp_path / "workspace" / "agent-runs" / "pi-link"
    runs_link.symlink_to(
        tmp_path / "workspace" / "agent-runs", target_is_directory=True
    )
    payload = valid_contract()
    payload["task_id"] = "pilot-symlink-runs-root-inside"
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_link,
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent(
            {
                "tests/test_cli.py": (
                    "def test_ok():\n    assert True\n"
                    "def test_symlink_inside():\n    assert 3 == 3\n"
                )
            }
        ),
        verification_runner=_fake_verification,
    )

    assert exit_code == 0
    assert report["status"] == "ready_for_codex_review"


def test_execute_task_write_mode_without_changes_is_not_passed(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-no-changes"
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent({}),
        verification_runner=_fake_verification,
    )

    assert exit_code == 7
    assert report["status"] == "no_changes"


def test_execute_task_writes_terminal_report_on_runner_error(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-runner-error"
    contract_path = _write_contract(tmp_path, payload)

    def failing_agent(*args, **kwargs):
        del args, kwargs
        raise OSError("controlled failure")

    runs_root = tmp_path / "workspace" / "agent-runs"
    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=_execution_root(tmp_path),
        agent_runner=failing_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 8
    assert report["status"] == "runner_failed"
    persisted = json.loads(
        (runs_root / payload["task_id"] / "report.json").read_text(encoding="utf-8")
    )
    assert persisted["status"] == "runner_failed"


def test_validate_contract_thinking_defaults_to_high(tmp_path: Path) -> None:
    (tmp_path / "project" / "tool-src").mkdir(parents=True)
    contract = runner.validate_contract(valid_contract(), root=tmp_path)
    assert contract["thinking"] == "high"


@pytest.mark.parametrize("thinking", ["low", "medium", "high"])
def test_validate_contract_accepts_explicit_thinking_levels(
    tmp_path: Path, thinking: str
) -> None:
    (tmp_path / "project" / "tool-src").mkdir(parents=True)
    payload = valid_contract()
    payload["thinking"] = thinking
    contract = runner.validate_contract(payload, root=tmp_path)
    assert contract["thinking"] == thinking


@pytest.mark.parametrize(
    "thinking",
    ["turbo", "HIGH", "Low", "deep", "auto", "", 7, None, ["high"], {"level": "high"}],
)
def test_validate_contract_rejects_invalid_thinking_values(
    tmp_path: Path, thinking: object
) -> None:
    (tmp_path / "project" / "tool-src").mkdir(parents=True)
    payload = valid_contract()
    payload["thinking"] = thinking
    with pytest.raises(runner.TaskContractError, match="thinking"):
        runner.validate_contract(payload, root=tmp_path)


def test_build_pi_command_uses_contract_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        runner.shutil, "which", lambda name: "/usr/local/bin/pi" if name == "pi" else None
    )
    contract = valid_contract()
    contract["thinking"] = "low"

    command = runner.build_pi_command(contract, Path("/tmp/worktree"), Path("/tmp/profile.sb"))

    assert command[command.index("--thinking") + 1] == "low"
    assert command[command.index("--provider") + 1] == "deepseek"
    assert command[command.index("--model") + 1] == "deepseek-v4-flash"
    assert command[command.index("--mode") + 1] == "json"
    assert "/usr/local/bin/pi" in command


def test_execute_task_timing_success_with_deterministic_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-timing-success"
    payload["thinking"] = "medium"
    contract_path = _write_contract(tmp_path, payload)
    clock = _StepClock(1.0, 2.0, 3.0, 4.0, 5.0, 6.0)
    monkeypatch.setattr("time.monotonic", clock)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent(
            {"tests/test_cli.py": "def test_timing_success():\n    assert 1 + 1 == 2\n"}
        ),
        verification_runner=_fake_verification,
    )

    assert exit_code == 0
    assert report["status"] == "ready_for_codex_review"
    assert report["changed_paths"] == ["tests/test_cli.py"]
    assert report["durations"] == {"pi": 3.0, "verification": 5.0, "total": 20.0}
    assert report["provenance"]["provider"] == "deepseek"
    assert report["provenance"]["model"] == "deepseek-v4-flash"
    assert report["provenance"]["thinking"] == "medium"


def test_execute_task_timing_when_pi_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-timing-pi-failed"
    contract_path = _write_contract(tmp_path, payload)
    clock = _StepClock(1.0, 2.0, 3.0, 4.0)
    monkeypatch.setattr("time.monotonic", clock)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent({}, returncode=7),
        verification_runner=_fake_verification,
    )

    assert exit_code == 4
    assert report["status"] == "pi_failed"
    assert report["verification_results"] == []
    assert report["durations"] == {"pi": 3.0, "verification": 0.0, "total": 9.0}


def test_execute_task_timing_when_agent_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-timing-agent-error"
    contract_path = _write_contract(tmp_path, payload)
    clock = _StepClock(1.0, 2.0, 3.0, 4.0)
    monkeypatch.setattr("time.monotonic", clock)

    def failing_agent(*args, **kwargs):
        del args, kwargs
        raise OSError("controlled agent failure")

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=failing_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 8
    assert report["status"] == "runner_failed"
    assert report["durations"] == {"pi": 3.0, "verification": 0.0, "total": 9.0}


def test_execute_task_timing_when_verification_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = "pilot-timing-verification-error"
    contract_path = _write_contract(tmp_path, payload)
    clock = _StepClock(1.0, 2.0, 3.0, 4.0, 5.0, 6.0)
    monkeypatch.setattr("time.monotonic", clock)

    def failing_verification(commands, worktree, output_dir):
        del commands, worktree, output_dir
        raise OSError("controlled verification failure")

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=tmp_path / "workspace" / "agent-runs",
        execution_root=_execution_root(tmp_path),
        agent_runner=_fake_agent(
            {"tests/test_cli.py": "def test_timing_verification():\n    assert 2 + 2 == 4\n"}
        ),
        verification_runner=failing_verification,
    )

    assert exit_code == 8
    assert report["status"] == "runner_failed"
    assert report["durations"] == {"pi": 3.0, "verification": 5.0, "total": 20.0}


def _seed_base_dir(tmp_path: Path) -> None:
    (tmp_path / "project" / "tool-src").mkdir(parents=True, exist_ok=True)


def test_validate_contract_requires_base_fields_together(tmp_path: Path) -> None:
    _seed_base_dir(tmp_path)
    payload = valid_contract()
    payload["base_task_id"] = "pilot-002"
    with pytest.raises(runner.TaskContractError, match="provided together"):
        runner.validate_contract(payload, root=tmp_path)

    payload = valid_contract()
    payload["base_worktree_sha256"] = "0" * 64
    with pytest.raises(runner.TaskContractError, match="provided together"):
        runner.validate_contract(payload, root=tmp_path)


def test_validate_contract_rejects_base_fields_in_readonly(tmp_path: Path) -> None:
    _seed_base_dir(tmp_path)
    payload = valid_contract()
    payload["mode"] = "readonly"
    payload["allowed_write_paths"] = []
    payload["verification_commands"] = []
    payload["base_task_id"] = "pilot-002"
    payload["base_worktree_sha256"] = "0" * 64
    with pytest.raises(runner.TaskContractError, match="write mode"):
        runner.validate_contract(payload, root=tmp_path)


def test_validate_contract_rejects_self_base(tmp_path: Path) -> None:
    _seed_base_dir(tmp_path)
    payload = valid_contract()
    payload["base_task_id"] = payload["task_id"]
    payload["base_worktree_sha256"] = "0" * 64
    with pytest.raises(runner.TaskContractError, match="must not equal"):
        runner.validate_contract(payload, root=tmp_path)


@pytest.mark.parametrize(
    "base_task_id", ["bad id!", "", "../escape", "/abs", "..", "x" * 81]
)
def test_validate_contract_rejects_unsafe_base_task_id(
    tmp_path: Path, base_task_id: str
) -> None:
    _seed_base_dir(tmp_path)
    payload = valid_contract()
    payload["base_task_id"] = base_task_id
    payload["base_worktree_sha256"] = "0" * 64
    with pytest.raises(runner.TaskContractError, match="base_task_id"):
        runner.validate_contract(payload, root=tmp_path)


@pytest.mark.parametrize(
    "anchor", ["z" * 64, "0" * 63, "0" * 65, "ABCDEF" * 11, ""],
)
def test_validate_contract_rejects_bad_trust_anchor(tmp_path: Path, anchor: str) -> None:
    _seed_base_dir(tmp_path)
    payload = valid_contract()
    payload["base_task_id"] = "pilot-002"
    payload["base_worktree_sha256"] = anchor
    with pytest.raises(runner.TaskContractError, match="base_worktree_sha256"):
        runner.validate_contract(payload, root=tmp_path)


def test_validate_contract_accepts_seeded_base_fields(tmp_path: Path) -> None:
    _seed_base_dir(tmp_path)
    payload = valid_contract()
    payload["base_task_id"] = "pilot-002"
    payload["base_worktree_sha256"] = "a" * 64
    contract = runner.validate_contract(payload, root=tmp_path)
    assert contract["base_task_id"] == "pilot-002"
    assert contract["base_worktree_sha256"] == "a" * 64


def _run_seed_base(tmp_path: Path, task_id: str, *, agent_changes: dict | None = None):
    _make_e2e_project(tmp_path)
    payload = valid_contract()
    payload["task_id"] = task_id
    contract_path = _write_contract(tmp_path, payload)
    runs_root = tmp_path / "workspace" / "agent-runs"
    exec_root = _execution_root(tmp_path)
    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_fake_agent(agent_changes or {}),
        verification_runner=_fake_verification,
    )
    return exit_code, report, runs_root, exec_root


def _rejecting_agent(*args, **kwargs):
    raise AssertionError("Pi must not be invoked on a rejected seed")


def test_execute_task_seeded_revision_success(tmp_path: Path) -> None:
    base_exit, base_report, runs_root, exec_root = _run_seed_base(
        tmp_path, "base-task-success",
        agent_changes={"tests/test_cli.py": "def test_inherited():\n    assert False\n"},
    )
    assert base_exit == 5
    assert base_report["status"] == "verification_failed"
    anchor = base_report["provenance"]["worktree_manifest_sha256"]
    assert anchor

    payload = valid_contract()
    payload["task_id"] = "seeded-task-success"
    payload["base_task_id"] = "base-task-success"
    payload["base_worktree_sha256"] = anchor
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_fake_agent(
            {"tests/test_cli.py": "def test_fixed():\n    assert 1 == 1\n"}
        ),
        verification_runner=_fake_verification,
    )

    assert exit_code == 0
    assert report["status"] == "ready_for_codex_review"
    assert report["inherited_changed_paths"] == ["tests/test_cli.py"]
    assert report["agent_changed_paths"] == ["tests/test_cli.py"]
    assert report["changed_paths"] == ["tests/test_cli.py"]
    assert report["policy_violations"] == []
    assert report["provenance"]["base_task_id"] == "base-task-success"
    assert report["provenance"]["base_report_sha256"]
    assert report["provenance"]["base_worktree_manifest_sha256"] == anchor
    assert report["provenance"]["seed_manifest_sha256"]
    # patch is computed relative to the formal baseline
    patch = (runs_root / "seeded-task-success" / "patch.diff").read_text(
        encoding="utf-8"
    )
    assert "test_fixed" in patch
    assert "a/tests/test_cli.py" in patch


def test_execute_task_seeded_revision_rejects_hash_mismatch(tmp_path: Path) -> None:
    _, base_report, runs_root, exec_root = _run_seed_base(
        tmp_path, "base-task-hash",
        agent_changes={"tests/test_cli.py": "def test_inherited():\n    assert False\n"},
    )
    payload = valid_contract()
    payload["task_id"] = "seeded-task-hash"
    payload["base_task_id"] = "base-task-hash"
    payload["base_worktree_sha256"] = "0" * 64
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_rejecting_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 8
    assert report["status"] == "runner_failed"
    assert "trust anchor" in report["error"]


def test_execute_task_seeded_revision_rejects_formal_drift(tmp_path: Path) -> None:
    _, base_report, runs_root, exec_root = _run_seed_base(
        tmp_path, "base-task-drift",
        agent_changes={"tests/test_cli.py": "def test_inherited():\n    assert False\n"},
    )
    anchor = base_report["provenance"]["worktree_manifest_sha256"]
    (tmp_path / "project" / "tool-src" / "src" / "core.py").write_text(
        "VALUE = 99\n", encoding="utf-8"
    )
    payload = valid_contract()
    payload["task_id"] = "seeded-task-drift"
    payload["base_task_id"] = "base-task-drift"
    payload["base_worktree_sha256"] = anchor
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_rejecting_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 8
    assert report["status"] == "runner_failed"
    assert "drifted" in report["error"]


def test_execute_task_seeded_revision_rejects_out_of_bounds_inheritance(
    tmp_path: Path,
) -> None:
    _make_e2e_project(tmp_path)
    base_payload = valid_contract()
    base_payload["task_id"] = "base-task-oob"
    base_payload["allowed_write_paths"] = ["tests/test_cli.py", "src/core.py"]
    base_contract = _write_contract(tmp_path, base_payload)
    runs_root = tmp_path / "workspace" / "agent-runs"
    exec_root = _execution_root(tmp_path)
    base_exit, base_report = runner.execute_task(
        base_contract,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_fake_agent({"src/core.py": "VALUE = 2\n"}),
        verification_runner=_fake_verification,
    )
    assert base_exit == 0
    assert base_report["status"] == "ready_for_codex_review"
    anchor = base_report["provenance"]["worktree_manifest_sha256"]

    payload = valid_contract()
    payload["task_id"] = "seeded-task-oob"
    payload["base_task_id"] = "base-task-oob"
    payload["base_worktree_sha256"] = anchor
    # allowlist stays default ["tests/test_cli.py"] -> src/core.py is out of bounds
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_rejecting_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 8
    assert report["status"] == "runner_failed"
    assert "outside the new contract allowlist" in report["error"]


def test_execute_task_seeded_revision_rejects_base_status(tmp_path: Path) -> None:
    base_exit, base_report, runs_root, exec_root = _run_seed_base(
        tmp_path, "base-task-status", agent_changes={}
    )
    assert base_exit == 7
    assert base_report["status"] == "no_changes"
    anchor = base_report["provenance"]["worktree_manifest_sha256"]
    payload = valid_contract()
    payload["task_id"] = "seeded-task-status"
    payload["base_task_id"] = "base-task-status"
    payload["base_worktree_sha256"] = anchor
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_rejecting_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 8
    assert report["status"] == "runner_failed"
    assert "cannot seed" in report["error"]


def test_execute_task_seeded_revision_rejects_project_mismatch(tmp_path: Path) -> None:
    _make_e2e_project(tmp_path)
    other = tmp_path / "project" / "other-src"
    (other / "tests").mkdir(parents=True)
    (other / "tests" / "test_cli.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (other / "README.md").write_text("before\n", encoding="utf-8")
    base_payload = valid_contract()
    base_payload["task_id"] = "base-task-proj"
    base_payload["project_dir"] = "project/other-src"
    base_payload["allowed_write_paths"] = ["README.md"]
    base_contract = _write_contract(tmp_path, base_payload)
    runs_root = tmp_path / "workspace" / "agent-runs"
    exec_root = _execution_root(tmp_path)
    base_exit, base_report = runner.execute_task(
        base_contract,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_fake_agent({"README.md": "changed\n"}),
        verification_runner=_fake_verification,
    )
    assert base_exit == 0
    assert base_report["status"] == "ready_for_codex_review"
    anchor = base_report["provenance"]["worktree_manifest_sha256"]

    payload = valid_contract()
    payload["task_id"] = "seeded-task-proj"
    payload["base_task_id"] = "base-task-proj"
    payload["base_worktree_sha256"] = anchor
    # current project_dir stays default "project/tool-src" != base project_dir
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_rejecting_agent,
        verification_runner=_fake_verification,
    )

    assert exit_code == 8
    assert report["status"] == "runner_failed"
    assert "project_dir" in report["error"]


def test_execute_task_seeded_revision_no_agent_change_is_no_changes(tmp_path: Path) -> None:
    _, base_report, runs_root, exec_root = _run_seed_base(
        tmp_path, "base-task-pass",
        agent_changes={
            "tests/test_cli.py": (
                "def test_ok():\n    assert True\ndef test_added():\n    assert 2 + 2 == 4\n"
            )
        },
    )
    assert base_report["status"] == "ready_for_codex_review"
    anchor = base_report["provenance"]["worktree_manifest_sha256"]
    payload = valid_contract()
    payload["task_id"] = "seeded-task-pass"
    payload["base_task_id"] = "base-task-pass"
    payload["base_worktree_sha256"] = anchor
    contract_path = _write_contract(tmp_path, payload)

    exit_code, report = runner.execute_task(
        contract_path,
        repo_root=tmp_path,
        runs_root=runs_root,
        execution_root=exec_root,
        agent_runner=_fake_agent({}),
        verification_runner=_fake_verification,
    )

    assert exit_code == 7
    assert report["status"] == "no_changes"
    assert report["inherited_changed_paths"] == ["tests/test_cli.py"]
    assert report["agent_changed_paths"] == []
    # inherited patch is still non-empty relative to the formal baseline
    assert report["changed_paths"] == ["tests/test_cli.py"]
