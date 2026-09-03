#!/usr/bin/env python3
"""Run Pi coding tasks in an isolated source copy.

The runner never applies Pi changes to the formal source tree. It validates a
task contract, copies one source component while excluding runtime data, runs
Pi in that copy, checks the write allowlist, executes verification commands,
and writes an auditable report under workspace/agent-runs/pi/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS_ROOT = REPO_ROOT / "workspace" / "agent-runs" / "pi"
EXECUTION_ROOT = Path("/private/tmp/mercado-ops-pi-work")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$")

EXCLUDED_NAMES = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "__pycache__",
    "backups",
    "logs",
    "media-archive",
    "media",
    "node_modules",
    "secrets",
    "state",
    "tmp",
    "venv",
    "workspace",
}

FORBIDDEN_PARTS = {
    ".git",
    ".venv",
    "backups",
    "logs",
    "node_modules",
    "secrets",
    "state",
    "tmp",
    "workspace",
}

MANDATORY_FORBIDDEN_PATTERNS = (
    ".env*",
    "*.env",
    "backups",
    "logs",
    "node_modules",
    "secrets",
    "state",
    "tmp",
    "workspace",
)

ALLOWED_VERIFICATION_EXECUTABLES = {"py.test", "pytest", "python", "python3", "ruff"}
ALLOWED_PYTHON_MODULES = {"pytest", "ruff"}
CONTROL_PROMPT_NAME = ".pi-control-system-prompt.md"
SENSITIVE_LOG_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret)\s*[=:]\s*)[^\s\"']+"),
)


class TaskContractError(ValueError):
    """Raised when a Pi task contract violates the control-plane contract."""


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _safe_relative_path(value: str, field: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise TaskContractError(f"{field} must be a non-empty relative path: {value!r}")
    if any(part in FORBIDDEN_PARTS for part in path.parts):
        raise TaskContractError(f"{field} contains a forbidden path component: {value!r}")
    return path


def _safe_relative_pattern(value: str, field: str) -> str:
    """Validate a relative glob without applying the sensitive-path denylist."""
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise TaskContractError(f"{field} must be a non-empty relative pattern: {value!r}")
    return path.as_posix()


def _reject_symlinked_project_path(root: Path, project_rel: Path) -> None:
    current = root.resolve()
    for part in project_rel.parts:
        current = current / part
        if current.is_symlink():
            raise TaskContractError(f"project_dir must not contain symlinks: {project_rel}")


def validate_contract(payload: dict[str, Any], root: Path = REPO_ROOT) -> dict[str, Any]:
    """Validate and normalize one task contract without changing the filesystem."""
    required = {
        "schema_version",
        "task_id",
        "project_dir",
        "objective",
        "mode",
        "allowed_write_paths",
        "forbidden_paths",
        "verification_commands",
        "acceptance_criteria",
    }
    missing = sorted(required - payload.keys())
    if missing:
        raise TaskContractError(f"missing required fields: {', '.join(missing)}")
    if payload["schema_version"] != "1":
        raise TaskContractError("schema_version must be '1'")

    task_id = payload["task_id"]
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise TaskContractError("task_id must match [A-Za-z0-9][A-Za-z0-9._-]{2,79}")

    project_rel = _safe_relative_path(str(payload["project_dir"]), "project_dir")
    _reject_symlinked_project_path(root, project_rel)
    project_dir = (root / project_rel).resolve()
    if not _is_within(project_dir, root.resolve()) or project_dir == root.resolve():
        raise TaskContractError("project_dir must resolve to a scoped directory inside the workspace")
    if not project_dir.is_dir():
        raise TaskContractError(f"project_dir does not exist: {project_rel}")
    resolved_rel = project_dir.relative_to(root.resolve())
    if any(part in FORBIDDEN_PARTS for part in resolved_rel.parts):
        raise TaskContractError("project_dir resolves into a forbidden workspace component")

    objective = payload["objective"]
    if not isinstance(objective, str) or not objective.strip():
        raise TaskContractError("objective must be a non-empty string")

    mode = payload["mode"]
    if mode not in {"readonly", "write"}:
        raise TaskContractError("mode must be 'readonly' or 'write'")

    base_task_id = payload.get("base_task_id")
    base_worktree_sha256 = payload.get("base_worktree_sha256")
    if (base_task_id is None) != (base_worktree_sha256 is None):
        raise TaskContractError(
            "base_task_id and base_worktree_sha256 must be provided together"
        )
    if base_task_id is not None:
        if mode != "write":
            raise TaskContractError("seeded revision is only supported in write mode")
        if not isinstance(base_task_id, str) or not TASK_ID_RE.fullmatch(base_task_id):
            raise TaskContractError(
                "base_task_id must match [A-Za-z0-9][A-Za-z0-9._-]{2,79}"
            )
        if base_task_id == task_id:
            raise TaskContractError("base_task_id must not equal the current task_id")
        if not isinstance(base_worktree_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", base_worktree_sha256
        ):
            raise TaskContractError(
                "base_worktree_sha256 must be a 64-character lowercase hex digest"
            )

    thinking = payload.get("thinking", "high")
    if not isinstance(thinking, str) or thinking not in {"low", "medium", "high"}:
        raise TaskContractError("thinking must be one of 'low', 'medium', 'high'")

    allowed = payload["allowed_write_paths"]
    if not isinstance(allowed, list) or not all(isinstance(item, str) for item in allowed):
        raise TaskContractError("allowed_write_paths must be a list of relative path patterns")
    allowed = [_safe_relative_pattern(pattern, "allowed_write_paths") for pattern in allowed]
    for pattern in allowed:
        if any(part in FORBIDDEN_PARTS for part in Path(pattern.replace("*", "x")).parts):
            raise TaskContractError(
                f"allowed_write_paths contains a forbidden path component: {pattern!r}"
            )
    if mode == "write" and not allowed:
        raise TaskContractError("write tasks require at least one allowed_write_paths entry")
    if mode == "readonly" and allowed:
        raise TaskContractError("readonly tasks must not declare allowed_write_paths")

    forbidden = payload["forbidden_paths"]
    if not isinstance(forbidden, list) or not all(isinstance(item, str) for item in forbidden):
        raise TaskContractError("forbidden_paths must be a list of relative path patterns")
    forbidden = [_safe_relative_pattern(pattern, "forbidden_paths") for pattern in forbidden]
    forbidden = list(dict.fromkeys([*MANDATORY_FORBIDDEN_PATTERNS, *forbidden]))

    commands = payload["verification_commands"]
    if not isinstance(commands, list):
        raise TaskContractError("verification_commands must be a list")
    if mode == "write" and not commands:
        raise TaskContractError("write tasks require at least one verification command")
    for command in commands:
        validate_verification_command(command)

    criteria = payload["acceptance_criteria"]
    if not isinstance(criteria, list) or not criteria or not all(
        isinstance(item, str) and item.strip() for item in criteria
    ):
        raise TaskContractError("acceptance_criteria must be a non-empty list of strings")

    normalized = dict(payload)
    normalized["project_dir"] = project_rel.as_posix()
    normalized["allowed_write_paths"] = allowed
    normalized["forbidden_paths"] = forbidden
    normalized["thinking"] = thinking
    normalized["base_task_id"] = base_task_id
    normalized["base_worktree_sha256"] = base_worktree_sha256
    return normalized


def validate_verification_command(command: Any) -> None:
    """Accept only bounded pytest/ruff command shapes inside the isolated copy."""
    if not isinstance(command, list) or not command or not all(
        isinstance(part, str) and part for part in command
    ):
        raise TaskContractError("each verification command must be a non-empty argv list")
    if Path(command[0]).name != command[0]:
        raise TaskContractError("verification executable must be a bare command name")
    executable = command[0]
    if executable not in ALLOWED_VERIFICATION_EXECUTABLES:
        raise TaskContractError(f"verification executable is not allowed: {executable}")
    args = command[1:]
    if executable in {"python", "python3"}:
        if len(args) < 2 or args[0] != "-m" or args[1] not in ALLOWED_PYTHON_MODULES:
            raise TaskContractError("python verification must use '-m pytest' or '-m ruff'")
    for arg in args:
        lowered = arg.lower()
        if Path(arg).is_absolute() or ".." in Path(arg).parts:
            raise TaskContractError(f"verification argument must stay relative: {arg!r}")
        if any(
            token in lowered
            for token in (
                "--production",
                "--confirm-live-write",
                "--environment",
                "http://",
                "https://",
                "file://",
                "workspace/secrets",
                "/secrets/",
            )
        ):
            raise TaskContractError(f"verification command references a forbidden target: {command!r}")


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    base = Path(directory)
    for name in names:
        candidate = base / name
        lower = name.lower()
        if (
            name in EXCLUDED_NAMES
            or lower.endswith(".env")
            or lower.startswith(".env.")
            or "credential" in lower
            or "token" in lower
            or candidate.is_symlink()
            or (candidate.exists() and not candidate.is_dir() and not candidate.is_file())
        ):
            ignored.add(name)
    return ignored


def copy_source_tree(source: Path, destination: Path) -> None:
    """Copy source code while excluding runtime data, secrets, caches, and symlinks."""
    shutil.copytree(source, destination, ignore=_copy_ignore)


def file_fingerprints(root: Path) -> dict[str, str]:
    """Fingerprint regular files, symlinks, and special entries without following links."""
    result: dict[str, str] = {}
    if not root.exists():
        return result
    for current, directory_names, file_names in os.walk(root, followlinks=False):
        current_path = Path(current)
        kept_directories: list[str] = []
        for name in sorted(directory_names):
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if name in EXCLUDED_NAMES:
                continue
            if path.is_symlink():
                result[relative] = f"symlink:{os.readlink(path)}"
                continue
            kept_directories.append(name)
        directory_names[:] = kept_directories
        for name in sorted(file_names):
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if name in EXCLUDED_NAMES:
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                result[relative] = f"symlink:{os.readlink(path)}"
            elif stat.S_ISREG(info.st_mode):
                digest = hashlib.sha256()
                with path.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                result[relative] = digest.hexdigest()
            else:
                result[relative] = f"special:{stat.S_IFMT(info.st_mode):o}"
    return result


def _file_fingerprints_excluding(root: Path, excluded: set[str]) -> dict[str, str]:
    """Fingerprint a tree, dropping entries by relative path (e.g. control prompt)."""
    return {
        relative: digest
        for relative, digest in file_fingerprints(root).items()
        if relative not in excluded
    }


def protected_metadata(
    root: Path, ignored_roots: tuple[Path, ...] = ()
) -> dict[str, tuple[int, int, int]]:
    """Snapshot all protected runtime entries by lstat metadata, never file contents."""
    result: dict[str, tuple[int, int, int]] = {}
    for current, directory_names, file_names in os.walk(root, followlinks=False):
        current_path = Path(current)
        if any(_is_within(current_path, ignored.resolve()) for ignored in ignored_roots):
            directory_names[:] = []
            continue
        relative_current = current_path.relative_to(root)
        parts = relative_current.parts
        in_protected_tree = "workspace" in parts and any(
            part in {"secrets", "state"} for part in parts
        )
        for name in sorted([*directory_names, *file_names]):
            path = current_path / name
            lower = name.lower()
            path_parts = (*parts, name)
            protected = in_protected_tree or (
                "workspace" in path_parts
                and any(part in {"secrets", "state"} for part in path_parts)
            )
            protected = protected or lower.endswith(".env") or lower.startswith(".env.")
            protected = protected or "credential" in lower or "token" in lower
            if not protected:
                continue
            info = path.lstat()
            result[path.relative_to(root).as_posix()] = (
                info.st_size,
                info.st_mtime_ns,
                info.st_mode,
            )
    return result


def changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    keys = set(before) | set(after)
    return sorted(path for path in keys if before.get(path) != after.get(path))


def path_allowed(path: str, patterns: list[str]) -> bool:
    candidate = PurePosixPath(path)
    return any(path == pattern or candidate.match(pattern) for pattern in patterns)


def path_forbidden(path: str, patterns: list[str]) -> bool:
    candidate = PurePosixPath(path)
    path_parts = Path(path).parts
    for pattern in patterns:
        if path == pattern or candidate.match(pattern):
            return True
        if "/" not in pattern and not any(char in pattern for char in "*?[]"):
            if pattern in path_parts:
                return True
        prefix = pattern.rstrip("/")
        if prefix and path.startswith(f"{prefix}/"):
            return True
    return False


def policy_violations(
    changes: list[str], mode: str, allowed: list[str], forbidden: list[str] | None = None
) -> list[str]:
    forbidden = forbidden or list(MANDATORY_FORBIDDEN_PATTERNS)
    if mode == "readonly":
        return list(changes)
    return [
        path
        for path in changes
        if path_forbidden(path, forbidden) or not path_allowed(path, allowed)
    ]


def build_agent_prompt(contract: dict[str, Any]) -> str:
    return "\n".join(
        [
            "执行一个已拆解的普通代码任务。你只在隔离副本中工作。",
            f"任务 ID: {contract['task_id']}",
            f"目标: {contract['objective']}",
            f"模式: {contract['mode']}",
            "允许修改路径:",
            *[f"- {item}" for item in contract["allowed_write_paths"]],
            "禁止访问或修改路径:",
            *[f"- {item}" for item in contract["forbidden_paths"]],
            "验收标准:",
            *[f"- {item}" for item in contract["acceptance_criteria"]],
            "严格禁止读取或访问任何原工作区、workspace、secrets、state、token、.env、订单或生产数据。",
            "严格禁止调用生产 API 或执行与任务无关的网络命令。",
            "不要修改允许路径以外的文件。完成后说明修改文件和执行过的测试。",
        ]
    )


def compose_control_instructions(source: Path, repo_root: Path) -> str:
    """Combine root and nearest project instructions before entering the sandbox."""
    instruction_files: list[Path] = []
    root_agents = repo_root / "AGENTS.md"
    if root_agents.is_file():
        instruction_files.append(root_agents)
    current = source
    while current != repo_root and _is_within(current, repo_root):
        candidate = current / "AGENTS.md"
        legacy = current / "Agent.md"
        if candidate.is_file():
            instruction_files.append(candidate)
            break
        if legacy.is_file():
            instruction_files.append(legacy)
            break
        current = current.parent
    sections = [
        f"# Instructions from {path.relative_to(repo_root).as_posix()}\n\n"
        f"{path.read_text(encoding='utf-8')}"
        for path in instruction_files
    ]
    return "\n\n".join(sections)


def _sbpl_path(path: Path) -> str:
    return str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"')


def build_sandbox_profile(
    worktree: Path,
    *,
    allow_network: bool,
    extra_read_paths: tuple[Path, ...] = (),
    extra_write_paths: tuple[Path, ...] = (),
) -> str:
    """Build a macOS sandbox profile that hides the user's home except explicit roots."""
    home = Path.home().resolve()
    pi_path = shutil.which("pi")
    if not pi_path:
        raise OSError("pi executable was not found on PATH")
    node_root = Path(pi_path).parent.parent.resolve()
    read_paths = [worktree, node_root, *extra_read_paths]
    write_paths = [worktree, *extra_write_paths]
    lines = [
        "(version 1)",
        "(allow default)",
        f'(deny file-read-data file-read-xattr file-write* (subpath "{_sbpl_path(home)}"))',
        '(deny file-read-data file-read-xattr file-write* (subpath "/private/tmp"))',
        '(deny file-read-data file-read-xattr file-write* (subpath "/private/var/folders"))',
    ]
    for path in read_paths:
        lines.append(
            f'(allow file-read-data file-read-metadata file-read-xattr '
            f'(subpath "{_sbpl_path(path)}"))'
        )
    for path in write_paths:
        lines.append(f'(allow file-write* (subpath "{_sbpl_path(path)}"))')
    if not allow_network:
        lines.append("(deny network*)")
    return "\n".join(lines) + "\n"


def sanitized_environment(
    *, home: Path | None = None, tmpdir: Path | None = None
) -> dict[str, str]:
    """Pass only process essentials; never inherit business credentials or PYTHONPATH."""
    result = {
        "HOME": str((home or Path.home()).resolve()),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "TMPDIR": str((tmpdir or Path("/private/tmp")).resolve()),
        "PI_SKIP_VERSION_CHECK": "1",
        "PI_TELEMETRY": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }
    return result


def load_deepseek_api_key(auth_path: Path | None = None) -> str:
    """Load the configured key for child-process injection without logging it."""
    path = auth_path or (Path.home() / ".pi" / "agent" / "auth.json")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        credential = payload["deepseek"]
        if credential.get("type") != "api_key":
            raise KeyError("type")
        key = credential["key"]
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise TaskContractError("DeepSeek credential is not configured in Pi auth.json") from exc
    if not isinstance(key, str) or not key.strip():
        raise TaskContractError("DeepSeek credential is empty in Pi auth.json")
    return key


def _terminate_process_group(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def redact_sensitive_text(value: str) -> str:
    redacted = value
    for pattern in SENSITIVE_LOG_PATTERNS:
        replacement = r"\1[REDACTED]" if pattern.groups else "[REDACTED]"
        redacted = pattern.sub(replacement, redacted)
    return redacted


def secure_write_text(path: Path, value: str) -> None:
    path.write_text(value, encoding="utf-8")
    path.chmod(0o600)


def write_isolated_pi_auth(pi_home: Path, api_key: str) -> Path:
    """Write credentials to Pi's temporary HOME instead of its environment."""
    auth_dir = pi_home / ".pi" / "agent"
    auth_dir.mkdir(parents=True, mode=0o700)
    auth_dir.chmod(0o700)
    auth_path = auth_dir / "auth.json"
    secure_write_text(
        auth_path,
        json.dumps({"deepseek": {"type": "api_key", "key": api_key}}),
    )
    return auth_path


def redact_log_file(path: Path) -> None:
    if not path.exists():
        return
    secure_write_text(path, redact_sensitive_text(path.read_text(encoding="utf-8", errors="replace")))


def build_pi_command(contract: dict[str, Any], worktree: Path, profile_path: Path) -> list[str]:
    """Assemble the sandboxed Pi argv from a validated contract."""
    pi_path = shutil.which("pi")
    if not pi_path:
        raise OSError("pi executable was not found on PATH")
    tools = (
        "read,grep,find,ls"
        if contract["mode"] == "readonly"
        else "read,edit,write,grep,find,ls"
    )
    return [
        "/usr/bin/sandbox-exec",
        "-f",
        str(profile_path),
        pi_path,
        "--provider",
        "deepseek",
        "--model",
        "deepseek-v4-flash",
        "--thinking",
        contract["thinking"],
        "--mode",
        "json",
        "--no-session",
        "--approve",
        "--tools",
        tools,
        "--append-system-prompt",
        str(worktree / CONTROL_PROMPT_NAME),
        "-p",
        build_agent_prompt(contract),
    ]


def run_pi(
    contract: dict[str, Any],
    worktree: Path,
    stdout_path: Path,
    stderr_path: Path,
    timeout_seconds: int,
) -> int:
    pi_home = stdout_path.parent / "pi-home"
    pi_tmp = stdout_path.parent / "pi-tmp"
    pi_home.mkdir(mode=0o700)
    pi_tmp.mkdir(mode=0o700)
    profile_path = stdout_path.parent / "pi-sandbox.sb"
    secure_write_text(
        profile_path,
        build_sandbox_profile(
            worktree,
            allow_network=True,
            extra_read_paths=(pi_home, pi_tmp),
            extra_write_paths=(pi_home, pi_tmp),
        ),
    )
    command = build_pi_command(contract, worktree, profile_path)
    environment = sanitized_environment(home=pi_home, tmpdir=pi_tmp)
    auth_root = pi_home / ".pi"
    process: subprocess.Popen[Any] | None = None
    try:
        write_isolated_pi_auth(pi_home, load_deepseek_api_key())
        with stdout_path.open("w", encoding="utf-8") as stdout_handle, stderr_path.open("w", encoding="utf-8") as stderr_handle:
            process = subprocess.Popen(
                command,
                cwd=worktree,
                env=environment,
                stdout=stdout_handle,
                stderr=stderr_handle,
                text=True,
                start_new_session=True,
            )
            try:
                returncode = process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                _terminate_process_group(process)
                returncode = 124
            except BaseException:
                _terminate_process_group(process)
                raise
    finally:
        if process is not None and process.poll() is None:
            _terminate_process_group(process)
        shutil.rmtree(auth_root, ignore_errors=True)
        if stdout_path.exists():
            stdout_path.chmod(0o600)
            redact_log_file(stdout_path)
        if stderr_path.exists():
            stderr_path.chmod(0o600)
            redact_log_file(stderr_path)
    return returncode


def run_verifications(commands: list[list[str]], worktree: Path, output_dir: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    verification_home = output_dir / "verification-home"
    verification_tmp = output_dir / "verification-tmp"
    verification_home.mkdir(mode=0o700)
    verification_tmp.mkdir(mode=0o700)
    profile_path = output_dir / "verification-sandbox.sb"
    secure_write_text(
        profile_path,
        build_sandbox_profile(
            worktree,
            allow_network=False,
            extra_read_paths=(verification_home, verification_tmp),
            extra_write_paths=(verification_home, verification_tmp),
        ),
    )
    for index, command in enumerate(commands, start=1):
        executable = shutil.which(command[0])
        if not executable:
            raise OSError(f"verification executable was not found: {command[0]}")
        sandboxed_command = [
            "/usr/bin/sandbox-exec",
            "-f",
            str(profile_path),
            executable,
            *command[1:],
        ]
        process = subprocess.Popen(
            sandboxed_command,
            cwd=worktree,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={
                **sanitized_environment(home=verification_home, tmpdir=verification_tmp),
            },
            start_new_session=True,
        )
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=1800)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_group(process)
            stdout, stderr = process.communicate()
        stdout_name = f"verification-{index}.stdout.log"
        stderr_name = f"verification-{index}.stderr.log"
        secure_write_text(output_dir / stdout_name, redact_sensitive_text(stdout))
        secure_write_text(output_dir / stderr_name, redact_sensitive_text(stderr))
        results.append(
            {
                "argv": command,
                "returncode": 124 if timed_out else process.returncode,
                "timed_out": timed_out,
                "stdout": stdout_name,
                "stderr": stderr_name,
            }
        )
    return results


def write_diff(
    baseline: Path, worktree: Path, changed_files: list[str], output_path: Path
) -> None:
    """Write a reviewable patch for fingerprinted source changes only."""
    sections: list[str] = []
    for relative in changed_files:
        before_path = baseline / relative
        after_path = worktree / relative
        regular_before = not before_path.exists() or (
            not before_path.is_symlink() and before_path.is_file()
        )
        regular_after = not after_path.exists() or (
            not after_path.is_symlink() and after_path.is_file()
        )
        if not regular_before or not regular_after:
            sections.append(f"# Non-regular entry changed: {relative}\n")
            continue
        completed = subprocess.run(
            [
                "diff",
                "-uN",
                "-L",
                f"a/{relative}",
                "-L",
                f"b/{relative}",
                str(before_path),
                str(after_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode not in {0, 1}:
            raise OSError(f"diff failed for {relative}: {completed.stderr.strip()}")
        if completed.stdout:
            sections.append(completed.stdout)
    secure_write_text(output_path, "".join(sections))


def write_json(path: Path, payload: Any) -> None:
    secure_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def json_fingerprint(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def file_fingerprint(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def display_path(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def load_seed_context(
    base_task_id: str,
    trust_anchor: str,
    project_dir: str,
    source: Path,
    *,
    runs_root: Path,
    execution_root: Path,
) -> dict[str, Any]:
    """Validate a base task as a seed source and return its auditable context.

    Enforces: base status is verification_failed/ready_for_codex_review, same
    project_dir, no policy/formal/protected changes in the base report, current
    formal source matching the base baseline (excluding the control prompt), and
    the base worktree manifest matching the contract trust anchor.
    """
    base_run_dir = runs_root / base_task_id
    base_execution_dir = execution_root / base_task_id
    base_report_path = base_run_dir / "report.json"
    base_contract_path = base_run_dir / "task-contract.json"
    base_baseline = base_execution_dir / "baseline"
    base_worktree = base_execution_dir / "worktree"
    if not base_report_path.is_file():
        raise TaskContractError(f"base task report not found: {base_task_id}")
    if not base_contract_path.is_file():
        raise TaskContractError(f"base task contract not found: {base_task_id}")
    if not base_baseline.is_dir():
        raise TaskContractError(f"base task baseline not found: {base_task_id}")
    if not base_worktree.is_dir():
        raise TaskContractError(f"base task worktree not found: {base_task_id}")

    base_report = json.loads(base_report_path.read_text(encoding="utf-8"))
    base_contract = json.loads(base_contract_path.read_text(encoding="utf-8"))
    base_status = base_report.get("status")
    if base_status not in {"verification_failed", "ready_for_codex_review"}:
        raise TaskContractError(
            f"base task {base_task_id} status {base_status!r} cannot seed a revision"
        )
    if base_contract.get("project_dir") != project_dir:
        raise TaskContractError(
            f"base task {base_task_id} project_dir does not match the current project_dir"
        )
    if (
        base_report.get("policy_violations")
        or base_report.get("formal_source_changes")
        or base_report.get("formal_workspace_changes")
        or base_report.get("protected_data_changes")
    ):
        raise TaskContractError(
            f"base task {base_task_id} report shows policy or formal/protected changes"
        )

    current_source_fp = _file_fingerprints_excluding(source, {CONTROL_PROMPT_NAME})
    base_baseline_fp = _file_fingerprints_excluding(base_baseline, {CONTROL_PROMPT_NAME})
    if changed_paths(current_source_fp, base_baseline_fp):
        raise TaskContractError("formal source drifted from the base task baseline")

    base_worktree_fp = file_fingerprints(base_worktree)
    base_worktree_manifest = json_fingerprint(base_worktree_fp)
    if base_worktree_manifest != trust_anchor:
        raise TaskContractError(
            "base task worktree manifest does not match the contract trust anchor"
        )

    return {
        "base_worktree": base_worktree,
        "base_report_sha256": file_fingerprint(base_report_path),
        "base_worktree_manifest_sha256": base_worktree_manifest,
    }


def execute_task(
    contract_path: Path,
    timeout_seconds: int = 1800,
    *,
    repo_root: Path = REPO_ROOT,
    runs_root: Path | None = None,
    execution_root: Path | None = None,
    agent_runner: Callable[[dict[str, Any], Path, Path, Path, int], int] = run_pi,
    verification_runner: Callable[
        [list[list[str]], Path, Path], list[dict[str, Any]]
    ] = run_verifications,
) -> tuple[int, dict[str, Any]]:
    raw = json.loads(contract_path.read_text(encoding="utf-8"))
    repo_root = repo_root.resolve()
    contract = validate_contract(raw, root=repo_root)
    source = (repo_root / contract["project_dir"]).resolve()
    effective_runs_root = (runs_root or RUNS_ROOT).resolve()
    allowed_runs_parent = (repo_root / "workspace" / "agent-runs").resolve()
    if not _is_within(effective_runs_root, allowed_runs_parent):
        raise TaskContractError(
            "runs_root must resolve inside the repo's workspace/agent-runs directory "
            "(itself or a subdirectory), got: " + str(effective_runs_root)
        )
    run_dir = effective_runs_root / contract["task_id"]
    execution_dir = (execution_root or EXECUTION_ROOT) / contract["task_id"]
    if run_dir.exists():
        raise TaskContractError(f"task_id already exists and will not be overwritten: {contract['task_id']}")
    if _is_within(execution_dir.resolve(), repo_root):
        raise TaskContractError("execution_root must be outside the formal workspace")
    if execution_dir.exists():
        raise TaskContractError(
            f"task execution directory already exists and will not be overwritten: {execution_dir}"
        )
    run_dir.mkdir(parents=True, mode=0o700)
    execution_dir.mkdir(parents=True, mode=0o700)
    baseline = execution_dir / "baseline"
    worktree = execution_dir / "worktree"
    write_json(run_dir / "task-contract.json", contract)
    provenance = {
        "runner_sha256": file_fingerprint(Path(__file__).resolve()),
        "contract_sha256": json_fingerprint(contract),
        "provider": "deepseek",
        "model": "deepseek-v4-flash",
        "thinking": contract["thinking"],
    }

    started_at = time.monotonic()
    pi_elapsed = 0.0
    verification_elapsed = 0.0

    try:
        source_before = file_fingerprints(source)
        formal_before = file_fingerprints(repo_root)
        protected_before = protected_metadata(
            repo_root, ignored_roots=(effective_runs_root,)
        )

        seed_context = None
        base_task_id = contract.get("base_task_id")
        if base_task_id is not None:
            seed_context = load_seed_context(
                base_task_id,
                contract["base_worktree_sha256"],
                contract["project_dir"],
                source,
                runs_root=effective_runs_root,
                execution_root=execution_root or EXECUTION_ROOT,
            )

        copy_source_tree(source, baseline)
        control_instructions = compose_control_instructions(source, repo_root)
        secure_write_text(baseline / CONTROL_PROMPT_NAME, control_instructions)
        baseline_fp = file_fingerprints(baseline)
        provenance["baseline_manifest_sha256"] = json_fingerprint(baseline_fp)

        if seed_context is not None:
            copy_source_tree(seed_context["base_worktree"], worktree)
            secure_write_text(worktree / CONTROL_PROMPT_NAME, control_instructions)
            provenance.update(
                {
                    "base_task_id": base_task_id,
                    "base_report_sha256": seed_context["base_report_sha256"],
                    "base_worktree_manifest_sha256": seed_context[
                        "base_worktree_manifest_sha256"
                    ],
                }
            )
        else:
            shutil.copytree(baseline, worktree)

        seed_worktree_fp = file_fingerprints(worktree)
        provenance["seed_manifest_sha256"] = json_fingerprint(seed_worktree_fp)
        inherited_changed_paths = (
            changed_paths(baseline_fp, seed_worktree_fp)
            if seed_context is not None
            else []
        )
        if seed_context is not None:
            inherited_violations = policy_violations(
                inherited_changed_paths,
                contract["mode"],
                contract["allowed_write_paths"],
                contract["forbidden_paths"],
            )
            if inherited_violations:
                raise TaskContractError(
                    "inherited changes are outside the new contract allowlist: "
                    + ", ".join(inherited_violations)
                )

        pi_started = time.monotonic()
        try:
            pi_returncode = agent_runner(
                contract,
                worktree,
                run_dir / "pi.stdout.jsonl",
                run_dir / "pi.stderr.log",
                timeout_seconds,
            )
        finally:
            pi_elapsed = time.monotonic() - pi_started

        agent_worktree_fp = file_fingerprints(worktree)
        agent_changes = changed_paths(
            seed_worktree_fp if seed_context is not None else baseline_fp,
            agent_worktree_fp,
        )
        initial_violations = policy_violations(
            agent_changes,
            contract["mode"],
            contract["allowed_write_paths"],
            contract["forbidden_paths"],
        )

        verification_results: list[dict[str, Any]] = []
        if pi_returncode == 0 and not initial_violations:
            verification_started = time.monotonic()
            try:
                verification_results = verification_runner(
                    contract["verification_commands"], worktree, run_dir
                )
            finally:
                verification_elapsed = time.monotonic() - verification_started

        final_worktree_fp = file_fingerprints(worktree)
        provenance["worktree_manifest_sha256"] = json_fingerprint(final_worktree_fp)
        changes = changed_paths(baseline_fp, final_worktree_fp)
        violations = policy_violations(
            changes,
            contract["mode"],
            contract["allowed_write_paths"],
            contract["forbidden_paths"],
        )
        write_diff(baseline, worktree, changes, run_dir / "patch.diff")

        source_after = file_fingerprints(source)
        formal_after = file_fingerprints(repo_root)
        protected_after = protected_metadata(
            repo_root, ignored_roots=(effective_runs_root,)
        )
        source_changed = changed_paths(source_before, source_after)
        formal_changed = changed_paths(formal_before, formal_after)
        protected_changed = sorted(
            key
            for key in set(protected_before) | set(protected_after)
            if protected_before.get(key) != protected_after.get(key)
        )

        if source_changed or formal_changed or protected_changed:
            status = "formal_source_or_protected_data_changed"
            exit_code = 6
        elif violations:
            status = "policy_violation"
            exit_code = 3
        elif pi_returncode != 0:
            status = "pi_failed"
            exit_code = 4
        elif any(result["returncode"] != 0 for result in verification_results):
            status = "verification_failed"
            exit_code = 5
        elif contract["mode"] == "write" and not (
            agent_changes if seed_context is not None else changes
        ):
            status = "no_changes"
            exit_code = 7
        else:
            status = "ready_for_codex_review"
            exit_code = 0

        provenance["pi_sandbox_profile_sha256"] = file_fingerprint(run_dir / "pi-sandbox.sb")
        provenance["verification_sandbox_profile_sha256"] = file_fingerprint(
            run_dir / "verification-sandbox.sb"
        )
        verification_passed = len(verification_results) == len(
            contract["verification_commands"]
        ) and all(result["returncode"] == 0 for result in verification_results)
        report = {
            "task_id": contract["task_id"],
            "status": status,
            "final_acceptance": False,
            "requires_codex_review": status == "ready_for_codex_review",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "project_dir": contract["project_dir"],
            "pi_returncode": pi_returncode,
            "inherited_changed_paths": inherited_changed_paths,
            "agent_changed_paths": agent_changes,
            "changed_paths": changes,
            "policy_violations": violations,
            "formal_source_changes": source_changed,
            "formal_workspace_changes": formal_changed,
            "protected_data_changes": protected_changed,
            "verification_results": verification_results,
            "acceptance_criteria": contract["acceptance_criteria"],
            "machine_checks": {
                "allowlist_clean": not violations,
                "formal_workspace_unchanged": not formal_changed,
                "protected_data_unchanged": not protected_changed,
                "verification_passed": verification_passed,
            },
            "provenance": provenance,
            "run_dir": display_path(run_dir, repo_root),
            "execution_dir": display_path(execution_dir, repo_root),
            "durations": {
                "pi": pi_elapsed,
                "verification": verification_elapsed,
                "total": time.monotonic() - started_at,
            },
        }
        write_json(run_dir / "report.json", report)
        return exit_code, report
    except Exception as exc:
        report = {
            "task_id": contract["task_id"],
            "status": "runner_failed",
            "final_acceptance": False,
            "requires_codex_review": False,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "project_dir": contract["project_dir"],
            "error_type": type(exc).__name__,
            "error": redact_sensitive_text(str(exc)),
            "provenance": provenance,
            "run_dir": display_path(run_dir, repo_root),
            "execution_dir": display_path(execution_dir, repo_root),
            "durations": {
                "pi": pi_elapsed,
                "verification": verification_elapsed,
                "total": time.monotonic() - started_at,
            },
        }
        write_json(run_dir / "report.json", report)
        return 8, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_contract", type=Path)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args(argv)
    try:
        exit_code, report = execute_task(args.task_contract, args.timeout)
    except (OSError, ValueError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
