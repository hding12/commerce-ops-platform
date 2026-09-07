#!/usr/bin/env python3
"""Controlled pi-web / Git Session lifecycle CLI (stdlib only).

把最多 10 个任务的 dispatch / status / inspect / follow-up / merge / cleanup
收敛为固定安全命令。CLI 入口固定为 `scripts/agents/pi-web-task`，本模块为该入口
的 runner；实现只使用 Python 标准库（urllib / subprocess / argparse 等）。

安全与不变量
------------
- 正式入口锁死受控作用域，不存在改变 Git/删除作用域的 CLI 参数或环境覆盖：
  - 仓库根固定为本模块所在仓库根（模块父目录的父目录）；
  - 基准主分支固定为 ``main``；
  - 派生 worktree 根固定 ``/private/tmp/mercado-ops-worktrees``；
  - 状态映射固定 ``/private/tmp/mercado-ops-piweb-state``；
  - pi-web API 固定 ``http://localhost:8505/``（等价 ``127.0.0.1:8505``），
    不接受任意端口或其它主机。
  测试只能直接构造 ``Config`` 或经内部注入入口 ``_cli(config, argv)``；
  生产入口 ``main()`` 不读取任何环境变量。
- pi-web HTTP 契约（session daemon 的 web 代理前缀 `/api/machines/local`）：
  ``POST /api/machines/local/sessions``、
  ``POST /api/machines/local/sessions/{id}/model``、
  ``GET /api/machines/local/sessions/{id}/thinking-levels``、
  ``POST /api/machines/local/sessions/{id}/thinking-level``、
  ``POST /api/machines/local/sessions/{id}/prompt``、
  ``GET /api/machines/local/sessions/{id}/status``、
  ``GET /api/machines/local/sessions/{id}/messages``、
  ``POST /api/machines/local/sessions/{id}/archive``；
  会话引用均带 ``cwd``（派生 worktree 绝对路径）。响应解析尽量宽松
  （session id 兼容 ``id`` / ``sessionId``；thinking-levels 兼容数组与
  ``{"levels": [...]}``）。
- HTTP 客户端禁用重定向：回环服务若返回 3xx 不得把已批准的请求转向外网。
  非幂等 POST（create / prompt）不自动重试，避免不确定响应后重复建
  Session 或重复投递消息；model / thinking-level / archive 等确定性幂等操作
  保留有限重试（状态码白名单 + 短退避）。
- 状态映射落在固定 ``/private/tmp/mercado-ops-piweb-state``，只记录非敏感
  字段 + 合同快照 + prompt 摘要，永不落 prompt 明文。
- 所有 git 操作使用固定 argv 与 ``shell=False``；从不执行、不解析、不信任
  任务合同的 ``verification_commands``。仓库现有合同把验证命令写成字符串
  （list[str]），另有旧合同的 argv 形态；一律只规范化为**仅展示**的安全
  字符串列表（argv 形态 join 后展示），绝不还原成命令执行。
- 错误绝不输出 HTTP 响应正文、prompt 或动态敏感数据；任何本地 OSError /
  状态写失败都会转换成稳定非零退出码且不产生 traceback。
- merge 只是受控 cherry-pick 门禁，不等于 Codex 验收：正式树干净、Session
  worktree 干净、commit 为分支 HEAD 且为 base..HEAD 唯一 commit、变更文件严格
  位于合同 allowlist 时才执行；不自动宣称验收通过。merge 前先落盘
  ``merge_in_progress`` / ``merge_source_head`` 标记：一旦 cherry-pick 已成功而
  终态落盘失败，后续 merge 一律拒绝而非盲目重放（避免重复应用），交人工处理。
- cleanup 只归档**有合法 state 映射**的 Session、移除严格派生的 worktree、
  删除严格派生的分支，并且幂等；state 缺失但任一派生资源存在时拒绝删除
  （未映射资源不删）；绝不触碰配置 root 之外的路径。

退出码（稳定、非零表示失败；批量失败取各失败任务最高码）
---------------------------------------------------------
0  成功（含幂等 no-op）
1  意外内部失败（未知异常，已消毒、无 traceback）
2  用法错误（未知命令、任务数超限、参数非法）
3  任务合同无效（含合同文件位置越界）
4  本地 git / 资源冲突或前置条件失败（含状态 IO 失败、未映射资源拒绝）
5  pi-web HTTP / 连接失败
7  merge 拒绝（形状、allowlist、冲突、merge_in_progress 等，正式树已还原）
8  任务状态缺失（未派发 / 未知 task_id）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Constants (fixed production scope — no env/flags can change these)
# --------------------------------------------------------------------------- #

DEFAULT_API_BASE = "http://localhost:8505/"
DEFAULT_STATE_ROOT = Path("/private/tmp/mercado-ops-piweb-state")
DEFAULT_WORKTREES_ROOT = Path("/private/tmp/mercado-ops-worktrees")
DEFAULT_BASE_BRANCH = "main"
DEFAULT_HTTP_RETRIES = 4

# pi-web session daemon web-proxy prefix (see AGENTS.md / Codex acceptance).
API_PREFIX = "api/machines/local/sessions"

PROVIDER = "deepseek"
MODEL = "deepseek-v4-flash"
DEFAULT_THINKING = "high"
THINKING_LEVELS = frozenset({"off", "low", "high", "max"})

MAX_TASKS = 10
MAX_FOLLOW_UP_LENGTH = 4000
MAX_HTTP_BODY_BYTES = 1_000_000

# DeepSeek in pi-web only exposes off/low/high/max (AGENTS.md)。旧直连链路的
# medium 等档位一律拒绝。
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# 允许路径/禁止路径中永远不允许出现的目录成分（用于 allowlist 卫生与 merge 门禁）。
MANDATORY_FORBIDDEN_PARTS = (
    "workspace",
    "secrets",
    "state",
    "logs",
    "tmp",
    ".env",
    "node_modules",
    "backups",
)

WRITE_MODES = frozenset({"implementation", "write"})
READONLY_MODES = frozenset({"readonly"})
ALL_MODES = WRITE_MODES | READONLY_MODES

HTTP_RETRYABLE_STATUSES = frozenset({404, 408, 409, 429, 500, 502, 503, 504})
CREATE_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
ARCHIVE_OK_STATUSES = frozenset({200, 201, 202, 204, 404})

SCHEMA_VERSION = 1

# 退出码见模块 docstring。
EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 2
EXIT_CONTRACT = 3
EXIT_GIT = 4
EXIT_HTTP = 5
EXIT_MERGE_REFUSED = 7
EXIT_NOT_FOUND = 8


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

class PiWebCliError(Exception):
    """Base error carrying a stable exit code and a sanitized message."""

    code = EXIT_OK

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class UsageError(PiWebCliError):
    code = EXIT_USAGE


class ContractError(PiWebCliError):
    code = EXIT_CONTRACT


class GitError(PiWebCliError):
    code = EXIT_GIT


class ConflictError(PiWebCliError):
    """Local git / resource conflicts and preconditions (code 4)."""

    code = EXIT_GIT


class HttpError(PiWebCliError):
    code = EXIT_HTTP


class MergeRefusedError(PiWebCliError):
    code = EXIT_MERGE_REFUSED


class StateError(PiWebCliError):
    code = EXIT_NOT_FOUND


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Config:
    """Runtime wiring.

    Production entry (`main`) builds this only from the fixed constants below;
    tests may construct a Config directly (or use the internal `_cli` entry).
    """

    repo_root: Path
    state_root: Path
    worktrees_root: Path
    api_base: str
    base_branch: str
    retry_attempts: int = DEFAULT_HTTP_RETRIES
    connect_timeout: float = 3.0
    read_timeout: float = 15.0


def production_config() -> Config:
    """Fixed, locked configuration for the formal entry point.

    No environment variable or CLI flag can change the Git/delete scope or the
    pi-web endpoint: repo root is the runner's own repository, base branch is
    `main`, derived worktrees/state live under the fixed /private/tmp roots and
    the API is the fixed loopback 8505 base.
    """
    return Config(
        repo_root=Path(__file__).resolve().parents[1],
        state_root=DEFAULT_STATE_ROOT,
        worktrees_root=DEFAULT_WORKTREES_ROOT,
        api_base=DEFAULT_API_BASE,
        base_branch=DEFAULT_BASE_BRANCH,
        retry_attempts=DEFAULT_HTTP_RETRIES,
    )


# --------------------------------------------------------------------------- #
# Path / pattern helpers
# --------------------------------------------------------------------------- #

def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _safe_relative_pattern(value: Any, field: str, *, deny_hidden: bool = False) -> str:
    """Validate one relative path/pattern entry.

    ``deny_hidden=True`` (used for allowed_write_paths) rejects entries that
    point into mandatory-hidden areas (workspace/secrets/state/...). Forbidden
    patterns naturally name those areas, so they are exempt.
    """
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{field} entries must be non-empty strings")
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ContractError(f"{field} must be a relative path without '..': {value!r}")
    if deny_hidden:
        for part in path.parts:
            if part.lower() in MANDATORY_FORBIDDEN_PARTS:
                raise ContractError(f"{field} contains a forbidden path component: {value!r}")
    return path.as_posix()


def _pattern_base(pattern: str) -> str:
    return pattern.rstrip("/")


def _segments_match(pattern: str, rel: str) -> bool:
    """Segment-wise glob match: '*' never crosses '/', '**' matches any segments."""
    pats = pattern.split("/")
    rels = rel.split("/")
    cache: dict[tuple[int, int], bool] = {}

    def match(pi: int, ri: int) -> bool:
        key = (pi, ri)
        if key in cache:
            return cache[key]
        if pi == len(pats):
            result = ri == len(rels)
        elif pats[pi] == "**":
            result = any(match(pi + 1, skip) for skip in range(ri, len(rels) + 1))
        elif ri >= len(rels):
            result = False
        else:
            result = fnmatch(rels[ri], pats[pi]) and match(pi + 1, ri + 1)
        cache[key] = result
        return result

    return match(0, 0)


def _has_glob(pattern: str) -> bool:
    return any(char in pattern for char in "*?[")


def path_allowed(path: str, patterns: list[str]) -> bool:
    """Match an exact pattern, a segment glob, or a directory prefix."""
    for pattern in patterns:
        if path == pattern:
            return True
        base = _pattern_base(pattern)
        if base and not _has_glob(pattern) and path.startswith(f"{base}/"):
            return True
        if _has_glob(pattern) and _segments_match(pattern, path):
            return True
    return False


def _part_matches(part: str, entry: str) -> bool:
    lowered = part.lower()
    return lowered == entry.lower() or fnmatch(lowered, entry.lower())


def path_forbidden(path: str, patterns: list[str]) -> bool:
    """Match exact/glob/prefix entries plus bare-name component matches."""
    for pattern in patterns:
        if path == pattern:
            return True
        base = _pattern_base(pattern)
        if base and not _has_glob(pattern) and path.startswith(f"{base}/"):
            return True
        if _has_glob(pattern) and _segments_match(pattern, path):
            return True
        if "/" not in pattern and not _has_glob(pattern):
            if any(_part_matches(part, pattern) for part in Path(path).parts):
                return True
    return False


def changed_paths_within_policy(
    changed: list[str], allowed: list[str], forbidden: list[str]
) -> list[str]:
    return [
        path
        for path in changed
        if path_forbidden(path, forbidden) or not path_allowed(path, allowed)
    ]


# --------------------------------------------------------------------------- #
# Contract validation
# --------------------------------------------------------------------------- #

REQUIRED_CONTRACT_FIELDS = (
    "task_id",
    "project_dir",
    "objective",
    "mode",
    "allowed_write_paths",
    "forbidden_paths",
    "verification_commands",
    "acceptance_criteria",
)


def validate_contract(payload: Any, worktrees_root: Path) -> dict[str, Any]:
    """Validate and normalize one frozen pi-web lifecycle contract."""
    if not isinstance(payload, dict):
        raise ContractError("contract must be a JSON object")
    missing = sorted(set(REQUIRED_CONTRACT_FIELDS) - payload.keys())
    if missing:
        raise ContractError(f"contract missing required fields: {', '.join(missing)}")

    task_id = payload["task_id"]
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise ContractError("task_id must match [A-Za-z0-9][A-Za-z0-9._-]{2,79}")

    project_dir_raw = payload["project_dir"]
    if not isinstance(project_dir_raw, str) or not project_dir_raw.strip():
        raise ContractError("project_dir must be a non-empty absolute path")
    derived = (worktrees_root / task_id).resolve()
    try:
        project_dir = Path(project_dir_raw).resolve()
    except (OSError, ValueError) as exc:
        raise ContractError("project_dir is not a usable path") from exc
    if not project_dir.is_absolute() or project_dir != derived:
        raise ContractError(
            "project_dir must be the derived isolated worktree for this task_id "
            f"(expected {derived})"
        )

    objective = payload["objective"]
    if not isinstance(objective, str) or not objective.strip():
        raise ContractError("objective must be a non-empty string")

    mode = payload["mode"]
    if mode not in ALL_MODES:
        raise ContractError("mode must be one of 'implementation', 'write', 'readonly'")

    thinking = payload.get("thinking")
    if thinking is None:
        thinking = DEFAULT_THINKING
    if not isinstance(thinking, str) or thinking not in THINKING_LEVELS:
        raise ContractError("thinking must be one of 'off', 'low', 'high', 'max'")

    allowed_raw = payload["allowed_write_paths"]
    if not isinstance(allowed_raw, list):
        raise ContractError("allowed_write_paths must be a list")
    allowed = [
        _safe_relative_pattern(item, "allowed_write_paths", deny_hidden=True)
        for item in allowed_raw
    ]
    if mode in WRITE_MODES and not allowed:
        raise ContractError("write tasks require at least one allowed_write_paths entry")
    if mode in READONLY_MODES and allowed:
        raise ContractError("readonly tasks must not declare allowed_write_paths")

    forbidden_raw = payload["forbidden_paths"]
    if not isinstance(forbidden_raw, list):
        raise ContractError("forbidden_paths must be a list")
    forbidden = [_safe_relative_pattern(item, "forbidden_paths") for item in forbidden_raw]
    forbidden = list(
        dict.fromkeys([*MANDATORY_FORBIDDEN_PARTS, *forbidden])
    )

    commands = normalize_verification_commands(payload["verification_commands"], mode=mode)

    criteria = payload["acceptance_criteria"]
    if (
        not isinstance(criteria, list)
        or not criteria
        or not all(isinstance(item, str) and item.strip() for item in criteria)
    ):
        raise ContractError("acceptance_criteria must be a non-empty list of strings")

    return {
        "task_id": task_id,
        "project_dir": str(derived),
        "objective": objective,
        "mode": mode,
        "thinking": thinking,
        "allowed_write_paths": allowed,
        "forbidden_paths": forbidden,
        "verification_commands": commands,
        "acceptance_criteria": [str(item) for item in criteria],
    }


def normalize_verification_commands(commands_raw: Any, *, mode: str) -> list[str]:
    """Normalize contract verification commands into display-only strings.

    Repository contracts (including the lifecycle task contracts) write these as
    ``list[str]``; a few legacy contracts use ``list[list[str]]`` argv shapes.
    Both are accepted and normalized to a deterministic, safe, display-only list
    of strings. These strings are embedded in the dispatch prompt for the remote
    session and stored in the state snapshot; this CLI never parses or executes
    them and never turns them back into a shell command line.
    """
    if not isinstance(commands_raw, list):
        raise ContractError("verification_commands must be a list")
    if mode in WRITE_MODES and not commands_raw:
        raise ContractError("verification_commands must be non-empty for write tasks")
    commands: list[str] = []
    for command in commands_raw:
        if isinstance(command, str):
            display = command.strip()
            if not display:
                raise ContractError("verification command strings must be non-empty")
        elif isinstance(command, list) and all(isinstance(part, str) for part in command):
            if not command or any(not part for part in command):
                raise ContractError(
                    "verification command argv entries must be non-empty strings"
                )
            display = " ".join(command)
        else:
            raise ContractError(
                "each verification command must be a string or a list of strings"
            )
        commands.append(display)
    return commands


def build_agent_prompt(contract: dict[str, Any]) -> str:
    """Derive the dispatch prompt from a frozen contract (deterministic)."""
    lines = [
        "你是一个受控代码实施代理，只在本次派发的隔离 Git worktree 中工作。",
        "先阅读仓库根 AGENTS.md 与目标项目 AGENTS.md（如存在），再开始实施。",
        f"任务 ID: {contract['task_id']}",
        f"工作目录: {contract['project_dir']}",
        f"分支: {derive_branch(contract['task_id'])}（只在此分支提交，不推送、不触碰主分支）",
        f"目标: {contract['objective']}",
        f"模式: {contract['mode']}",
        "允许修改的路径（唯一写入范围）:",
        *[f"- {item}" for item in contract["allowed_write_paths"]],
        "禁止访问或修改的路径:",
        *[f"- {item}" for item in contract["forbidden_paths"]],
        "验证命令（只供你在 worktree 内自行参考执行并报告结果；不要修改或信任其外部来源）:",
        *[f"- {item}" for item in contract["verification_commands"]],
        "验收标准:",
        *[f"- {item}" for item in contract["acceptance_criteria"]],
        "",
        "硬性约束:",
        "- 只能修改允许路径中的文件；禁止读取或访问 workspace、secrets、state、token、.env、订单或任何生产/运行态数据。",
        "- 禁止调用生产 API、禁止执行与任务无关的网络命令、禁止推送或改写主分支。",
        "- 不得改变架构合同、认证、生产写门禁、依赖版本或数据根。",
        "- 不得自行宣称最终验收通过；最终验收由 Codex 在正式树执行。",
        "- 完成后先在 worktree 内运行验证命令，再把你修改的允许路径文件整理为**单个 commit** 提交到本分支。",
        "- 交付需说明：修改文件清单、执行过的命令与结果、定向与相关回归测试、越界与不变量检查、已知风险、以及未读取敏感路径的声明。",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Derivation / state store
# --------------------------------------------------------------------------- #

def derive_branch(task_id: str) -> str:
    return f"codex/{task_id}"


def derive_worktree(worktrees_root: Path, task_id: str) -> Path:
    return (worktrees_root / task_id).resolve()


def state_path(state_root: Path, task_id: str) -> Path:
    return state_root / f"{task_id}.json"


def _safe_state_read(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise StateError("state file is corrupt")
    if record.get("schema_version") != SCHEMA_VERSION:
        raise StateError("state file has an unsupported schema version")
    task_id = record.get("task_id")
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise StateError("state file task_id is invalid")
    return record


def write_state(config: Config, record: dict[str, Any]) -> None:
    config.state_root.mkdir(parents=True, exist_ok=True)
    try:
        config.state_root.chmod(0o700)
    except OSError:
        pass
    record = dict(record)
    record["schema_version"] = SCHEMA_VERSION
    record["updated_at"] = _now_iso()
    payload = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    path = state_path(config.state_root, record["task_id"])
    tmp_path = path.with_suffix(".tmp")
    with os.fdopen(
        os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8"
    ) as handle:
        handle.write(payload)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)


def read_state(config: Config, task_id: str) -> dict[str, Any]:
    path = state_path(config.state_root, task_id)
    if not path.is_file():
        raise StateError(f"no state mapping for task {task_id} (dispatch it first)")
    try:
        return _safe_state_read(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"state file for task {task_id} is unreadable") from exc


def state_exists(config: Config, task_id: str) -> bool:
    return state_path(config.state_root, task_id).is_file()


def remove_state(config: Config, task_id: str) -> bool:
    path = state_path(config.state_root, task_id)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _short_sha(value: str) -> str:
    return value[:12] if len(value) >= 12 else value


# --------------------------------------------------------------------------- #
# Git helpers (fixed argv, shell=False)
# --------------------------------------------------------------------------- #

def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def run_git(repo: Path, *argv: str, check: bool = True) -> subprocess.CompletedProcess:
    command = ["git", "-C", str(repo), *argv]
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise GitError(f"git {' '.join(argv[:3])} failed: {_clip(detail, 400)}")
    return completed


def _clip(value: str, limit: int) -> str:
    value = value.strip()
    return value if len(value) <= limit else value[:limit] + "…"


def git_sha(repo: Path, ref: str) -> str:
    completed = run_git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)
    if completed.returncode != 0:
        raise GitError(f"ref not found: {ref}")
    value = completed.stdout.strip()
    if not SHA_RE.fullmatch(value):
        raise GitError(f"unexpected sha for ref {ref}")
    return value


def ref_exists(repo: Path, ref: str) -> bool:
    completed = run_git(repo, "show-ref", "--verify", "--quiet", ref, check=False)
    return completed.returncode == 0


def current_branch(repo: Path) -> str:
    completed = run_git(repo, "symbolic-ref", "--short", "HEAD", check=False)
    if completed.returncode != 0:
        raise GitError("repo HEAD is detached; expected the base branch")
    return completed.stdout.strip()


def tree_clean(repo: Path) -> bool:
    completed = run_git(repo, "status", "--porcelain", check=False)
    return completed.returncode == 0 and completed.stdout.strip() == ""


def rev_list_count(repo: Path, base: str, head: str) -> int:
    completed = run_git(repo, "rev-list", "--count", f"{base}..{head}", check=False)
    if completed.returncode != 0:
        raise GitError("rev-list failed")
    try:
        return int(completed.stdout.strip())
    except ValueError as exc:
        raise GitError("rev-list returned an unexpected value") from exc


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    completed = run_git(
        repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False
    )
    return completed.returncode == 0


# --------------------------------------------------------------------------- #
# HTTP helpers (loopback pi-web only)
# --------------------------------------------------------------------------- #

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: a loopback-approved request must not be replayed
    against an arbitrary Location (e.g. an external host). The redirect URL is
    deliberately NOT included in the error to avoid leaking server data."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HttpError(f"pi-web redirect refused (HTTP {code})")


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler)


def _api_url(config: Config, relative: str) -> str:
    return f"{config.api_base.rstrip('/')}/{relative.lstrip('/')}"


def _session_url(config: Config, session_id: str, endpoint: str = "") -> str:
    quoted = urllib.parse.quote(session_id, safe="")
    if endpoint:
        return f"{API_PREFIX}/{quoted}/{endpoint}"
    return API_PREFIX


def _http_json(
    config: Config,
    method: str,
    relative: str,
    *,
    params: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    retryable: frozenset[int],
    attempts: int | None = None,
    accept_statuses: frozenset[int] = frozenset(),
) -> tuple[int, Any]:
    """Perform one bounded HTTP request; never surfaces response bodies.

    ``accept_statuses`` are returned as successful terminal outcomes (their
    bodies are never read), e.g. 404 when a session is already gone. Redirects
    are refused by the opener; retries only happen for statuses listed in
    ``retryable`` (callers pass an empty set for non-idempotent POSTs).
    """
    url = _api_url(config, relative)
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    attempt_limit = attempts if attempts is not None else config.retry_attempts
    data = None
    headers: dict[str, str] = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    last_status = 0
    for attempt in range(1, attempt_limit + 1):
        try:
            with _opener().open(
                request, timeout=max(config.connect_timeout, config.read_timeout)
            ) as response:
                raw = response.read(MAX_HTTP_BODY_BYTES + 1)
                if len(raw) > MAX_HTTP_BODY_BYTES:
                    raise HttpError(f"pi-web response too large for {method} {relative}")
                status = response.status
                if len(raw) == 0:
                    return status, None
                try:
                    return status, json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise HttpError(
                        f"pi-web returned a non-JSON body for {method} {relative}"
                    ) from exc
        except urllib.error.HTTPError as exc:
            last_status = exc.code
            # Drain a bounded amount so the connection can be reused, then drop it.
            try:
                exc.read(4096)
            except Exception:
                pass
            if exc.code in accept_statuses:
                return exc.code, None
            if exc.code in retryable and attempt < attempt_limit:
                time.sleep(0.15 * attempt)
                continue
            raise HttpError(
                f"pi-web {method} {relative} -> HTTP {exc.code} "
                f"(after {attempt} attempt(s))"
            )
        except urllib.error.URLError as exc:
            raise HttpError(
                f"cannot reach pi-web at {config.api_base} for {method} {relative}"
            ) from exc
        except (TimeoutError, OSError) as exc:
            raise HttpError(
                f"pi-web {method} {relative} timed out (after {attempt} attempt(s))"
            ) from exc
    raise HttpError(
        f"pi-web {method} {relative} -> HTTP {last_status} (after {attempt_limit} attempt(s))"
    )


def _session_id_from_create(data: Any) -> str:
    if not isinstance(data, dict):
        raise HttpError("session create response is not an object")
    sid = data.get("id") or data.get("sessionId")
    if not isinstance(sid, str) or not sid.strip():
        raise HttpError("session create response missing session id")
    return sid


def _levels_from_response(data: Any) -> list[str]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, str)]
    if isinstance(data, dict) and isinstance(data.get("levels"), list):
        return [item for item in data["levels"] if isinstance(item, str)]
    return []


# --------------------------------------------------------------------------- #
# pi-web session interactions
# --------------------------------------------------------------------------- #

def create_session(config: Config, cwd: str) -> str:
    # Non-idempotent: never auto-retry after an indeterminate response.
    status, data = _http_json(
        config,
        "POST",
        API_PREFIX,
        body={"cwd": cwd},
        retryable=frozenset(),
    )
    if status not in (200, 201, 202):
        raise HttpError(f"session create returned HTTP {status}")
    return _session_id_from_create(data)


def set_model(config: Config, session_id: str, cwd: str) -> None:
    # Deterministic/idempotent: bounded retry on transient statuses is allowed.
    _http_json(
        config,
        "POST",
        _session_url(config, session_id, "model"),
        body={"cwd": cwd, "provider": PROVIDER, "modelId": MODEL},
        retryable=HTTP_RETRYABLE_STATUSES,
    )


def available_levels(config: Config, session_id: str, cwd: str) -> list[str]:
    status, data = _http_json(
        config,
        "GET",
        _session_url(config, session_id, "thinking-levels"),
        params={"cwd": cwd},
        retryable=HTTP_RETRYABLE_STATUSES,
    )
    if status != 200:
        raise HttpError(f"thinking-levels returned HTTP {status}")
    return _levels_from_response(data)


def set_level(config: Config, session_id: str, cwd: str, level: str) -> None:
    # Deterministic/idempotent: bounded retry on transient statuses is allowed.
    _http_json(
        config,
        "POST",
        _session_url(config, session_id, "thinking-level"),
        body={"cwd": cwd, "level": level},
        retryable=HTTP_RETRYABLE_STATUSES,
    )


def send_prompt(config: Config, session_id: str, cwd: str, text: str) -> None:
    # Non-idempotent: never auto-retry after an indeterminate response.
    status, _ = _http_json(
        config,
        "POST",
        _session_url(config, session_id, "prompt"),
        body={"cwd": cwd, "text": text},
        retryable=frozenset(),
    )
    if status not in (200, 201, 202, 204):
        raise HttpError(f"prompt returned HTTP {status}")


def fetch_status(config: Config, session_id: str, cwd: str) -> dict[str, Any]:
    status, data = _http_json(
        config,
        "GET",
        _session_url(config, session_id, "status"),
        params={"cwd": cwd},
        retryable=frozenset(),
    )
    if status != 200:
        raise HttpError(f"session status returned HTTP {status}")
    if not isinstance(data, dict):
        raise HttpError("session status response is not an object")
    return data


def fetch_messages(config: Config, session_id: str, cwd: str, limit: int) -> list[Any]:
    status, data = _http_json(
        config,
        "GET",
        _session_url(config, session_id, "messages"),
        params={"cwd": cwd, "limit": str(limit)},
        retryable=frozenset(),
    )
    if status != 200:
        raise HttpError(f"session messages returned HTTP {status}")
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise HttpError("session messages response is malformed")
    return data["messages"]


def archive_session(config: Config, session_id: str, cwd: str) -> None:
    # Deterministic/idempotent: bounded retry allowed; 404 means already gone.
    status, _ = _http_json(
        config,
        "POST",
        _session_url(config, session_id, "archive"),
        body={"cwd": cwd},
        retryable=CREATE_RETRYABLE_STATUSES,
        accept_statuses=frozenset({404}),
    )
    if status not in ARCHIVE_OK_STATUSES:
        raise HttpError(f"session archive returned HTTP {status}")


# --------------------------------------------------------------------------- #
# Shared per-task plumbing
# --------------------------------------------------------------------------- #

class TaskResult:
    def __init__(self, task_id: str, ok: bool, code: int, message: str = ""):
        self.task_id = task_id
        self.ok = ok
        self.code = code
        self.message = message


def _new_state_record(
    config: Config,
    contract: dict[str, Any],
    session_id: str,
    prompt_text: str,
    base_sha: str,
    phase: str = "dispatched",
    failure_step: str | None = None,
) -> dict[str, Any]:
    worktree = derive_worktree(config.worktrees_root, contract["task_id"])
    return {
        "task_id": contract["task_id"],
        "worktree": str(worktree),
        "branch": derive_branch(contract["task_id"]),
        "base_branch": config.base_branch,
        "base_sha": base_sha,
        "session_id": session_id,
        "provider": PROVIDER,
        "model": MODEL,
        "thinking_level": contract["thinking"],
        "prompt_sha256": _sha256_text(prompt_text),
        "phase": phase,
        "failure_step": failure_step,
        "follow_ups": 0,
        "merged_sha": None,
        "contract": {
            "task_id": contract["task_id"],
            "project_dir": contract["project_dir"],
            "objective": contract["objective"],
            "mode": contract["mode"],
            "thinking": contract["thinking"],
            "allowed_write_paths": contract["allowed_write_paths"],
            "forbidden_paths": contract["forbidden_paths"],
            "acceptance_criteria": contract["acceptance_criteria"],
            "verification_commands": contract["verification_commands"],
        },
        "created_at": _now_iso(),
    }


def _load_contract_file(config: Config, contract_path: Path) -> tuple[dict[str, Any], str]:
    tasks_dir = (config.repo_root / "agent-control" / "tasks").resolve()
    resolved = contract_path.resolve()
    if not _is_within(resolved, tasks_dir) or resolved.suffix != ".json":
        raise ContractError("contract file must live under agent-control/tasks and be a .json")
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractError(f"contract file is unreadable: {resolved.name}") from exc
    contract = validate_contract(payload, worktrees_root=config.worktrees_root)
    try:
        rel = resolved.relative_to(config.repo_root.resolve()).as_posix()
    except ValueError:
        rel = resolved.name
    return contract, rel


def _assert_formal_preconditions(config: Config) -> None:
    if not (config.repo_root / ".git").exists() and not _is_git_repo(config.repo_root):
        raise ConflictError("repo root is not a git repository")
    if current_branch(config.repo_root) != config.base_branch:
        raise ConflictError(
            f"formal tree is on {current_branch(config.repo_root)!r}, expected {config.base_branch!r}"
        )
    if not tree_clean(config.repo_root):
        raise ConflictError("formal tree is not clean")
    ref = f"refs/heads/{config.base_branch}"
    if not ref_exists(config.repo_root, ref):
        raise ConflictError(f"base branch {config.base_branch!r} does not exist")


def _is_git_repo(repo: Path) -> bool:
    completed = run_git(repo, "rev-parse", "--is-inside-work-tree", check=False)
    return completed.returncode == 0 and completed.stdout.strip() == "true"


def _load_task_state(config: Config, task_id: str) -> dict[str, Any]:
    if not TASK_ID_RE.fullmatch(task_id):
        raise StateError("task_id is invalid")
    return read_state(config, task_id)


def _worktree_path_of(config: Config, state: dict[str, Any]) -> Path:
    derived = derive_worktree(config.worktrees_root, state["task_id"])
    recorded = state.get("worktree")
    if recorded is None or Path(recorded).resolve() != derived:
        raise ConflictError("mapped worktree path does not match the configured root")
    return derived


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #

def _rollback_worktree_and_branch(config: Config, task_id: str) -> dict[str, bool]:
    residual = {"worktree": False, "branch": False}
    worktree = derive_worktree(config.worktrees_root, task_id)
    branch = derive_branch(task_id)
    try:
        if worktree.is_dir():
            run_git(config.repo_root, "worktree", "remove", str(worktree), check=False)
    except GitError:
        residual["worktree"] = worktree.is_dir()
    try:
        if ref_exists(config.repo_root, f"refs/heads/{branch}"):
            run_git(config.repo_root, "branch", "-D", branch, check=False)
    except GitError:
        residual["branch"] = ref_exists(config.repo_root, f"refs/heads/{branch}")
    residual["worktree"] = residual["worktree"] or worktree.is_dir()
    residual["branch"] = residual["branch"] or ref_exists(
        config.repo_root, f"refs/heads/{branch}"
    )
    return residual


def dispatch_one(config: Config, contract_path: Path) -> TaskResult:
    """Dispatch one frozen contract. Returns a TaskResult (never raises)."""
    try:
        contract, contract_rel = _load_contract_file(config, contract_path)
        task_id = contract["task_id"]
    except PiWebCliError as exc:
        name = Path(contract_path).name
        return TaskResult(name, False, exc.code, str(exc.message))

    session_id: str | None = None
    try:
        _assert_formal_preconditions(config)

        if state_exists(config, task_id):
            return TaskResult(
                task_id,
                False,
                EXIT_GIT,
                f"already mapped (phase {read_state(config, task_id).get('phase')}); use status/follow-up/cleanup",
            )
        worktree = derive_worktree(config.worktrees_root, task_id)
        branch = derive_branch(task_id)
        if ref_exists(config.repo_root, f"refs/heads/{branch}"):
            return TaskResult(
                task_id, False, EXIT_GIT, "branch already exists; run cleanup or resolve"
            )
        if worktree.exists():
            return TaskResult(
                task_id, False, EXIT_GIT, "derived worktree path already exists; run cleanup or resolve"
            )


        base_sha = git_sha(config.repo_root, f"refs/heads/{config.base_branch}")
        run_git(
            config.repo_root,
            "worktree",
            "add",
            "-b",
            branch,
            str(worktree),
            config.base_branch,
        )
        worktree_head = git_sha(worktree, "HEAD")
        if worktree_head != base_sha:
            _rollback_worktree_and_branch(config, task_id)
            return TaskResult(
                task_id, False, EXIT_GIT, "worktree head does not match base branch"
            )

        prompt_text = build_agent_prompt(contract)
        try:
            session_id = create_session(config, str(worktree))
        except HttpError as exc:
            residual = _rollback_worktree_and_branch(config, task_id)
            message = f"session create failed ({exc.message}); rolled back"
            if residual["worktree"] or residual["branch"]:
                message += "; residual resources remain (run cleanup)"
            return TaskResult(task_id, False, EXIT_HTTP, message)

        try:
            try:
                set_model(config, session_id, str(worktree))
            except HttpError as exc:
                raise _SetupFailure("model", exc)
            try:
                levels = available_levels(config, session_id, str(worktree))
            except HttpError as exc:
                raise _SetupFailure("thinking-levels", exc)
            if contract["thinking"] not in levels:
                raise _SetupFailure(
                    "thinking-levels",
                    HttpError(
                        f"thinking level {contract['thinking']!r} is not offered "
                        f"by pi-web (offered: {sorted(levels)})"
                    ),
                )
            try:
                set_level(config, session_id, str(worktree), contract["thinking"])
            except HttpError as exc:
                raise _SetupFailure("thinking-level", exc)
        except _SetupFailure as failure:
            # 未到 prompt 阶段：优先回滚；归档失败则留下可恢复状态。
            try:
                archive_session(config, session_id, str(worktree))
                archived = True
            except HttpError:
                archived = False
            residual = _rollback_worktree_and_branch(config, task_id)
            if archived and not (residual["worktree"] or residual["branch"]):
                return TaskResult(
                    task_id,
                    False,
                    EXIT_HTTP,
                    f"setup step {failure.step} failed and was rolled back",
                )
            record = _new_state_record(
                config,
                contract,
                session_id,
                prompt_text,
                base_sha,
                phase="dispatch_failed",
                failure_step=failure.step,
            )
            record["contract_rel"] = contract_rel
            write_state(config, record)
            return TaskResult(
                task_id,
                False,
                EXIT_HTTP,
                f"setup step {failure.step} failed; recoverable state kept for cleanup",
            )

        try:
            send_prompt(config, session_id, str(worktree), prompt_text)
        except HttpError as exc:
            # prompt 未送达：保留 Session/worktree/分支，写入可恢复状态。
            record = _new_state_record(
                config,
                contract,
                session_id,
                prompt_text,
                base_sha,
                phase="dispatch_failed",
                failure_step="prompt",
            )
            record["contract_rel"] = contract_rel
            record["failure_detail"] = exc.message
            write_state(config, record)
            return TaskResult(
                task_id,
                False,
                EXIT_HTTP,
                "prompt delivery failed; recoverable state kept (status/follow-up/cleanup)",
            )

        record = _new_state_record(
            config, contract, session_id, prompt_text, base_sha, phase="dispatched"
        )
        record["contract_rel"] = contract_rel
        write_state(config, record)
        return TaskResult(task_id, True, EXIT_OK)
    except PiWebCliError as exc:
        _dispatch_emergency_cleanup(config, task_id, session_id)
        return TaskResult(task_id, False, exc.code, str(exc.message))
    except (OSError, ValueError) as exc:
        _dispatch_emergency_cleanup(config, task_id, session_id)
        return TaskResult(
            task_id, False, EXIT_GIT, f"local operation failed: {_clip(str(exc), 300)}"
        )
    except Exception as exc:
        _dispatch_emergency_cleanup(config, task_id, session_id)
        return TaskResult(task_id, False, EXIT_INTERNAL, type(exc).__name__)


def _dispatch_emergency_cleanup(
    config: Config, task_id: str, session_id: str | None
) -> None:
    """Best-effort recovery for unexpected dispatch failures.

    If a session was created but no state mapping was persisted, archive it so
    it never runs orphaned; then remove this invocation's worktree/branch.
    """
    if session_id is not None and not state_exists(config, task_id):
        try:
            worktree = derive_worktree(config.worktrees_root, task_id)
            archive_session(config, session_id, str(worktree))
        except PiWebCliError:
            pass
    _rollback_worktree_and_branch(config, task_id)


class _SetupFailure(Exception):
    def __init__(self, step: str, cause: Exception):
        super().__init__(str(cause))
        self.step = step
        self.cause = cause


def dispatch(config: Config, contract_paths: list[Path]) -> int:
    """Dispatch 1..10 frozen contracts. Prints per-task lines; returns exit code.

    Contract files are validated up front (a broken contract aborts the whole
    batch before any git/HTTP side effect); runtime failures stay per-task.
    """
    if not 1 <= len(contract_paths) <= MAX_TASKS:
        raise UsageError(f"dispatch accepts 1..{MAX_TASKS} contract files")
    for path in contract_paths:
        _load_contract_file(config, path)
    results = [dispatch_one(config, path) for path in contract_paths]
    return _report("dispatch", results)


# --------------------------------------------------------------------------- #
# status / inspect
# --------------------------------------------------------------------------- #

def _git_facts(config: Config, state: dict[str, Any]) -> dict[str, Any]:
    task_id = state["task_id"]
    worktree = derive_worktree(config.worktrees_root, task_id)
    branch = state["branch"]
    facts: dict[str, Any] = {"branch_exists": False, "worktree_exists": worktree.is_dir()}
    if ref_exists(config.repo_root, f"refs/heads/{branch}"):
        facts["branch_exists"] = True
        facts["head_sha"] = git_sha(config.repo_root, f"refs/heads/{branch}")
        base = state.get("base_sha")
        if base and SHA_RE.fullmatch(str(base)):
            facts["ahead"] = rev_list_count(config.repo_root, base, f"refs/heads/{branch}")
    if worktree.is_dir():
        facts["worktree_head"] = git_sha(worktree, "HEAD")
        facts["dirty"] = not tree_clean(worktree)
    return facts


def _print_status_block(config: Config, task_id: str, prefix: str = "") -> None:
    state = _load_task_state(config, task_id)
    print(f"TASK {task_id} phase={state.get('phase')} session={state.get('session_id')}")
    print(
        f"  model={state.get('provider')}/{state.get('model')} "
        f"level={state.get('thinking_level')} prompt_sha256={state.get('prompt_sha256')}"
    )
    if state.get("failure_step"):
        print(f"  failure_step={state.get('failure_step')} (recoverable via follow-up/cleanup)")
    if state.get("merge_in_progress"):
        print(
            "  merge_in_progress=true "
            f"merge_source_head={_short_sha(str(state.get('merge_source_head', '')))} "
            "(manual resolution required; merge refuses to re-apply)"
        )
    if state.get("merged_sha"):
        print(f"  merged_sha={state.get('merged_sha')}")
    facts = _git_facts(config, state)
    head = facts.get("head_sha")
    print(
        f"  branch={state.get('branch')} exists={facts['branch_exists']} "
        f"head={_short_sha(head) if head else '-'} ahead={facts.get('ahead', 0)}"
    )
    print(
        f"  worktree={state.get('worktree')} exists={facts['worktree_exists']} "
        f"dirty={facts.get('dirty', False)}"
    )
    try:
        session = fetch_status(
            config, state["session_id"], str(derive_worktree(config.worktrees_root, task_id))
        )
        model = session.get("model") or {}
        print(
            "  session status: streaming="
            f"{session.get('isStreaming', False)} compacting={session.get('isCompacting', False)} "
            f"pending={session.get('pendingMessageCount', 0)} messages={session.get('messageCount', 0)}"
        )
        if isinstance(model, dict) and model.get("id"):
            print(f"  session model={model.get('provider')}/{model.get('id')}")
        if session.get("thinkingLevel"):
            print(f"  session thinking_level={session.get('thinkingLevel')}")
    except HttpError as exc:
        print(f"  session status unavailable: {exc.message}")
        raise


def status_one(config: Config, task_id: str) -> TaskResult:
    try:
        _print_status_block(config, task_id)
        return TaskResult(task_id, True, EXIT_OK)
    except PiWebCliError as exc:
        return TaskResult(task_id, False, exc.code, str(exc.message))
    except (OSError, ValueError) as exc:
        return TaskResult(
            task_id, False, EXIT_GIT, f"local operation failed: {_clip(str(exc), 200)}"
        )
    except Exception as exc:
        return TaskResult(task_id, False, EXIT_INTERNAL, type(exc).__name__)


def cmd_status(config: Config, task_ids: list[str]) -> int:
    results = [status_one(config, task_id) for task_id in task_ids]
    return _report("status", results)


def _message_text(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    role = entry.get("role") or entry.get("type")
    if role not in {"assistant", "ai", "model"}:
        return None
    for key in ("text", "content", "message"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def inspect_one(config: Config, task_id: str) -> TaskResult:
    try:
        state = _load_task_state(config, task_id)
        _print_status_block(config, task_id)
        contract = state.get("contract") or {}
        criteria = contract.get("acceptance_criteria") or []
        print(f"  acceptance_criteria ({len(criteria)}):")
        for criterion in criteria:
            print(f"    - {criterion}")
        worktree = derive_worktree(config.worktrees_root, task_id)
        branch = state["branch"]
        if ref_exists(config.repo_root, f"refs/heads/{branch}") and state.get("base_sha"):
            log = run_git(
                config.repo_root,
                "log",
                "--format=%h %s",
                "-n",
                "8",
                f"{state['base_sha']}..{branch}",
                check=False,
            )
            commits = [line for line in log.stdout.splitlines() if line.strip()]
            print("  commits on branch:")
            for line in commits:
                print(f"    {line}")
        try:
            messages = fetch_messages(config, state["session_id"], str(worktree), limit=12)
            shown = 0
            for entry in reversed(messages):
                text = _message_text(entry)
                if text is None:
                    continue
                print(f"  assistant: {_clip(text, 1200)}")
                shown += 1
                if shown >= 6:
                    break
        except HttpError as exc:
            print(f"  messages unavailable: {exc.message}")
        return TaskResult(task_id, True, EXIT_OK)
    except PiWebCliError as exc:
        return TaskResult(task_id, False, exc.code, str(exc.message))
    except (OSError, ValueError) as exc:
        return TaskResult(
            task_id, False, EXIT_GIT, f"local operation failed: {_clip(str(exc), 200)}"
        )
    except Exception as exc:
        return TaskResult(task_id, False, EXIT_INTERNAL, type(exc).__name__)


def cmd_inspect(config: Config, task_ids: list[str]) -> int:
    results = [inspect_one(config, task_id) for task_id in task_ids]
    return _report("inspect", results)


# --------------------------------------------------------------------------- #
# follow-up
# --------------------------------------------------------------------------- #

def follow_up_one(config: Config, task_id: str, message: str) -> TaskResult:
    try:
        state = _load_task_state(config, task_id)
        phase = state.get("phase")
        if phase not in {"dispatched", "dispatch_failed"}:
            return TaskResult(
                task_id,
                False,
                EXIT_GIT,
                f"follow-up is not allowed in phase {phase!r}",
            )
        if not message or len(message) > MAX_FOLLOW_UP_LENGTH:
            raise UsageError(
                f"follow-up message must be 1..{MAX_FOLLOW_UP_LENGTH} characters"
            )
        worktree = _worktree_path_of(config, state)
        send_prompt(config, state["session_id"], str(worktree), message)
        state["follow_ups"] = int(state.get("follow_ups") or 0) + 1
        state["phase"] = "dispatched"
        state.pop("failure_step", None)
        write_state(config, state)
        return TaskResult(task_id, True, EXIT_OK)
    except PiWebCliError as exc:
        return TaskResult(task_id, False, exc.code, str(exc.message))
    except (OSError, ValueError) as exc:
        return TaskResult(
            task_id, False, EXIT_GIT, f"local operation failed: {_clip(str(exc), 200)}"
        )
    except Exception as exc:
        return TaskResult(task_id, False, EXIT_INTERNAL, type(exc).__name__)


def cmd_follow_up(config: Config, task_ids: list[str], messages: list[str]) -> int:
    if not 1 <= len(task_ids) <= MAX_TASKS:
        raise UsageError(f"follow-up accepts 1..{MAX_TASKS} task ids")
    if not messages or any(not m for m in messages):
        raise UsageError("follow-up requires a non-empty --message")
    if len(messages) not in (1, len(task_ids)):
        raise UsageError("--message must repeat once per task id (or be given once to broadcast)")
    results = [
        follow_up_one(config, task_id, messages[0] if len(messages) == 1 else messages[index])
        for index, task_id in enumerate(task_ids)
    ]
    return _report("follow-up", results)


# --------------------------------------------------------------------------- #
# merge
# --------------------------------------------------------------------------- #

def _changed_paths_for_range(config: Config, base: str, head: str) -> list[str]:
    """Return every path affected base..HEAD, including rename sources."""
    completed = run_git(
        config.repo_root,
        "diff",
        "--name-status",
        "-z",
        f"{base}..{head}",
        check=False,
    )
    if completed.returncode != 0:
        raise GitError("diff of the branch range failed")
    fields = completed.stdout.split("\0")
    changed: list[str] = []
    index = 0
    while index < len(fields):
        status = fields[index].strip()
        if not status:
            index += 1
            continue
        index += 1
        first = fields[index] if index < len(fields) else ""
        index += 1
        if first:
            changed.append(first)
        if status.startswith("R") or status.startswith("C"):
            second = fields[index] if index < len(fields) else ""
            index += 1
            if second:
                changed.append(second)
    return changed


def merge_one(config: Config, task_id: str) -> TaskResult:
    """Controlled cherry-pick gate (not Codex acceptance).

    Protocol: verify all preconditions and the allowlist first, then persist a
    ``merge_in_progress`` / ``merge_source_head`` marker, run the cherry-pick
    and only then flip the state to ``merged``. If the terminal state write
    fails after a successful cherry-pick, any later merge run sees the marker
    and refuses instead of blindly re-applying the commit (no duplicate
    application); the situation is left for manual/Codex resolution.
    """
    try:
        state = _load_task_state(config, task_id)
        phase = state.get("phase")
        contract = state.get("contract") or {}
        allowed = list(contract.get("allowed_write_paths") or [])
        forbidden = list(contract.get("forbidden_paths") or MANDATORY_FORBIDDEN_PARTS)
        branch = state["branch"]
        base_sha = state.get("base_sha")

        if state.get("merge_in_progress"):
            source = state.get("merge_source_head") or "?"
            raise MergeRefusedError(
                "merge already started "
                f"(merge_source_head={_short_sha(str(source))}); refusing to auto-retry "
                "to avoid duplicate application - resolve manually"
            )

        if state.get("merged_sha") and SHA_RE.fullmatch(str(state["merged_sha"])):
            if is_ancestor(config.repo_root, state["merged_sha"], "HEAD"):
                print(f"TASK {task_id} already merged ({_short_sha(state['merged_sha'])})")
                return TaskResult(task_id, True, EXIT_OK)
            raise MergeRefusedError("state says merged but the commit is missing from the base branch")

        if phase != "dispatched":
            raise MergeRefusedError(f"merge requires phase 'dispatched', got {phase!r}")
        if contract.get("mode") in READONLY_MODES:
            raise MergeRefusedError("readonly tasks have nothing to merge")
        if not allowed:
            raise MergeRefusedError("contract allowlist is empty")
        if not (isinstance(base_sha, str) and SHA_RE.fullmatch(base_sha)):
            raise MergeRefusedError("mapped base_sha is invalid")

        _assert_formal_preconditions(config)

        if not ref_exists(config.repo_root, f"refs/heads/{branch}"):
            raise MergeRefusedError("session branch does not exist")
        worktree = _worktree_path_of(config, state)
        if not worktree.is_dir():
            raise MergeRefusedError("session worktree is missing")

        head_sha = git_sha(config.repo_root, f"refs/heads/{branch}")
        worktree_head = git_sha(worktree, "HEAD")
        if worktree_head != head_sha:
            raise MergeRefusedError("worktree HEAD is not the session branch HEAD")
        if not tree_clean(worktree):
            raise MergeRefusedError("session worktree is not clean")
        if not is_ancestor(config.repo_root, base_sha, head_sha):
            raise MergeRefusedError("session branch is not a descendant of the mapped base")
        count = rev_list_count(config.repo_root, base_sha, head_sha)
        if count == 0:
            raise MergeRefusedError("session branch has no commits to merge")
        if count > 1:
            raise MergeRefusedError(
                "session branch has more than one commit since base; "
                "squash to a single commit or let Codex handle it"
            )

        changed = _changed_paths_for_range(config, base_sha, head_sha)
        violations = changed_paths_within_policy(changed, allowed, forbidden)
        if violations:
            raise MergeRefusedError(
                "changes outside the contract allowlist: " + ", ".join(sorted(violations)[:8])
            )

        # Pre-mark before the cherry-pick so a crash/finalize failure can never
        # lead to a blind re-application on a later run.
        state["merge_in_progress"] = True
        state["merge_source_head"] = head_sha
        try:
            write_state(config, state)
        except OSError as exc:
            raise GitError(
                f"merge marker state write failed; cherry-pick not started: "
                f"{_clip(str(exc), 200)}"
            ) from exc

        cherry_pick = run_git(config.repo_root, "cherry-pick", head_sha, check=False)
        if cherry_pick.returncode != 0:
            run_git(config.repo_root, "cherry-pick", "--abort", check=False)
            state.pop("merge_in_progress", None)
            state.pop("merge_source_head", None)
            try:
                write_state(config, state)
            except OSError:
                pass  # marker persists -> later merge refuses; manual resolution
            raise MergeRefusedError(
                "cherry-pick failed (conflict or error); formal tree restored via abort"
            )
        if not tree_clean(config.repo_root):
            run_git(config.repo_root, "cherry-pick", "--abort", check=False)
            raise MergeRefusedError("formal tree unclean after cherry-pick; aborted")
        merged_sha = git_sha(config.repo_root, "HEAD")
        state["phase"] = "merged"
        state["merged_sha"] = merged_sha
        state.pop("merge_in_progress", None)
        state.pop("merge_source_head", None)
        try:
            write_state(config, state)
        except OSError as exc:
            raise GitError(
                "cherry-pick was applied but the final state write failed; "
                "merge_in_progress/merge_source_head were recorded and later merge "
                "runs will refuse to re-apply - resolve manually: "
                + _clip(str(exc), 200)
            ) from exc
        print(
            f"TASK {task_id} merged {_short_sha(merged_sha)} onto {config.base_branch} "
            "(cherry-pick applied; Codex 验收与正式树回归仍须由 Codex 执行)"
        )
        return TaskResult(task_id, True, EXIT_OK)
    except ConflictError as exc:
        return TaskResult(task_id, False, EXIT_MERGE_REFUSED, str(exc.message))
    except PiWebCliError as exc:
        return TaskResult(task_id, False, exc.code, str(exc.message))
    except (OSError, ValueError) as exc:
        return TaskResult(
            task_id, False, EXIT_GIT, f"local operation failed: {_clip(str(exc), 200)}"
        )
    except Exception as exc:
        return TaskResult(task_id, False, EXIT_INTERNAL, type(exc).__name__)


def cmd_merge(config: Config, task_ids: list[str]) -> int:
    if not 1 <= len(task_ids) <= MAX_TASKS:
        raise UsageError(f"merge accepts 1..{MAX_TASKS} task ids")
    results = [merge_one(config, task_id) for task_id in task_ids]
    return _report("merge", results)


# --------------------------------------------------------------------------- #
# cleanup
# --------------------------------------------------------------------------- #

def cleanup_one(config: Config, task_id: str, force: bool) -> TaskResult:
    """Archive a mapped session and remove strictly derived resources.

    Idempotency rules: with no state mapping the command only succeeds as a
    no-op when neither the derived worktree nor the branch exists; if any
    derived resource exists without a mapping, cleanup refuses instead of
    deleting unmapped resources. ``--force`` is only honored for resources that
    have a legitimate state mapping.
    """
    try:
        if not TASK_ID_RE.fullmatch(task_id):
            raise UsageError("task_id is invalid")
        has_state = state_exists(config, task_id)
        state: dict[str, Any] | None = read_state(config, task_id) if has_state else None
        derived_worktree = derive_worktree(config.worktrees_root, task_id)
        branch = derive_branch(task_id)
        worktree_exists = derived_worktree.is_dir()
        branch_exists = ref_exists(config.repo_root, f"refs/heads/{branch}")

        if state is None:
            if worktree_exists or branch_exists:
                raise ConflictError(
                    "derived resources exist without a state mapping; refusing to "
                    "delete unmapped resources (review manually)"
                )
            print(f"TASK {task_id} cleaned (nothing mapped or derived)")
            return TaskResult(task_id, True, EXIT_OK)

        if state.get("merge_in_progress"):
            raise ConflictError(
                "merge is in progress for this task (merge_in_progress); manual "
                "resolution required before cleanup"
            )
        recorded = state.get("worktree")
        if recorded is None or Path(recorded).resolve() != derived_worktree:
            raise ConflictError(
                "mapped worktree path does not match the configured root; refusing cleanup"
            )
        residual: list[str] = []

        # 1) archive the mapped session (best-effort, 404 = already gone)
        if state.get("session_id"):
            try:
                archive_session(config, state["session_id"], str(derived_worktree))
            except HttpError as exc:
                # 连接/服务失败时不删除 worktree：Session 可能仍在运行。
                raise HttpError(
                    f"session archive failed ({exc.message}); worktree/branch/state kept"
                )

        # 2) remove the strictly derived worktree (only if it is a git worktree)
        worktree = derived_worktree
        registered = False
        try:
            listing = run_git(config.repo_root, "worktree", "list", "--porcelain", check=False)
            for line in listing.stdout.splitlines():
                if line.startswith("worktree ") and Path(
                    line.split(" ", 1)[1]
                ).resolve() == worktree:
                    registered = True
                    break
        except GitError:
            registered = worktree.is_dir()
        if worktree.is_dir():
            if not registered:
                raise ConflictError(
                    "derived worktree path exists but is not a git worktree of this repo; refusing to delete"
                )
            remove = run_git(
                config.repo_root,
                "worktree",
                "remove",
                *(["--force"] if force else []),
                str(worktree),
                check=False,
            )
            if remove.returncode != 0:
                if force:
                    residual.append("worktree")
                else:
                    detail = (remove.stderr or "").strip()
                    raise ConflictError(
                        f"worktree removal refused (not clean): {_clip(detail, 300)}; "
                        "re-run with --force to discard uncommitted changes"
                    )
        if worktree.is_dir():
            residual.append("worktree")

        # 3) delete the strictly derived branch
        if ref_exists(config.repo_root, f"refs/heads/{branch}"):
            remove = run_git(config.repo_root, "branch", "-D", branch, check=False)
            if remove.returncode != 0:
                residual.append("branch")
        if ref_exists(config.repo_root, f"refs/heads/{branch}"):
            residual.append("branch")

        # 4) drop the mapping last (best-effort: leftover state is idempotently
        #    removable on a later run once all resources are gone)
        if state_exists(config, task_id):
            try:
                remove_state(config, task_id)
            except OSError as exc:
                raise ConflictError(
                    f"resources removed but state file could not be deleted: "
                    f"{_clip(str(exc), 200)}"
                ) from exc
        if residual:
            raise ConflictError(
                f"cleanup incomplete; residual resources: {', '.join(residual)}"
            )
        print(f"TASK {task_id} cleaned (session archived, worktree/branch removed)")
        return TaskResult(task_id, True, EXIT_OK)
    except ConflictError as exc:
        return TaskResult(task_id, False, EXIT_GIT, str(exc.message))
    except PiWebCliError as exc:
        return TaskResult(task_id, False, exc.code, str(exc.message))
    except (OSError, ValueError) as exc:
        return TaskResult(
            task_id, False, EXIT_GIT, f"local operation failed: {_clip(str(exc), 200)}"
        )
    except Exception as exc:
        return TaskResult(task_id, False, EXIT_INTERNAL, type(exc).__name__)


def cmd_cleanup(config: Config, task_ids: list[str], force: bool) -> int:
    if not 1 <= len(task_ids) <= MAX_TASKS:
        raise UsageError(f"cleanup accepts 1..{MAX_TASKS} task ids")
    results = [cleanup_one(config, task_id, force) for task_id in task_ids]
    return _report("cleanup", results)


# --------------------------------------------------------------------------- #
# Reporting & CLI
# --------------------------------------------------------------------------- #

def _report(command: str, results: list[TaskResult]) -> int:
    failures = [result for result in results if not result.ok]
    for result in results:
        if result.ok:
            print(f"{command} {result.task_id} ok")
        else:
            print(f"{command} {result.task_id} failed code={result.code} {result.message}")
    if not failures:
        print(f"{command} complete: {len(results)} ok")
        return EXIT_OK
    worst = max(failures, key=lambda result: result.code)
    print(f"{command} complete: {len(results) - len(failures)} ok, {len(failures)} failed")
    return worst.code


def _ids_or_die(values: list[str]) -> list[str]:
    if not 1 <= len(values) <= MAX_TASKS:
        raise UsageError(f"this command accepts 1..{MAX_TASKS} task ids")
    for value in values:
        if not TASK_ID_RE.fullmatch(value):
            raise UsageError(f"invalid task id: {value!r}")
    return values


def build_parser() -> argparse.ArgumentParser:
    """Argument parser for the fixed lifecycle commands (no scope overrides).

    There are deliberately no flags or options that can change the Git/delete
    scope or the pi-web endpoint: repo root, base branch, worktree/state roots
    and the API base are fixed by `production_config()`.
    """
    parser = argparse.ArgumentParser(
        prog="pi-web-task",
        description="Controlled pi-web / Git Session lifecycle CLI (stdlib only).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    parser_dispatch = subparsers.add_parser(
        "dispatch", help="dispatch 1..10 frozen contracts to pi-web sessions"
    )
    parser_dispatch.add_argument(
        "contracts", nargs="+", type=Path, help="contract file under agent-control/tasks (1..10)"
    )

    parser_status = subparsers.add_parser(
        "status", help="show mapped session/git state for task ids"
    )
    parser_status.add_argument("task_ids", nargs="+", help="task ids (1..10)")

    parser_inspect = subparsers.add_parser(
        "inspect", help="detailed inspection (commits, assistant messages)"
    )
    parser_inspect.add_argument("task_ids", nargs="+", help="task ids (1..10)")

    parser_merge = subparsers.add_parser(
        "merge",
        help="cherry-pick a verified single allowlist commit (not Codex acceptance)",
    )
    parser_merge.add_argument("task_ids", nargs="+", help="task ids (1..10)")

    parser_cleanup = subparsers.add_parser(
        "cleanup", help="archive session and remove derived worktree/branch"
    )
    parser_cleanup.add_argument(
        "--force", action="store_true", help="discard uncommitted worktree changes"
    )
    parser_cleanup.add_argument("task_ids", nargs="+", help="task ids (1..10)")

    parser_follow_up = subparsers.add_parser(
        "follow-up", help="send a follow-up message to mapped sessions"
    )
    parser_follow_up.add_argument(
        "--message",
        action="append",
        required=True,
        help="follow-up text (repeat per task, or once to broadcast)",
    )
    parser_follow_up.add_argument("task_ids", nargs="+", help="task ids (1..10)")
    return parser


def _run_parsed(args: argparse.Namespace, config: Config) -> int:
    command = args.command
    if command == "dispatch":
        contracts = list(args.contracts)
        if not 1 <= len(contracts) <= MAX_TASKS:
            raise UsageError(f"dispatch accepts 1..{MAX_TASKS} contract files")
        return dispatch(config, contracts)
    if command == "follow-up":
        return cmd_follow_up(config, _ids_or_die(args.task_ids), list(args.message))
    task_ids = _ids_or_die(args.task_ids)
    if command == "status":
        return cmd_status(config, task_ids)
    if command == "inspect":
        return cmd_inspect(config, task_ids)
    if command == "merge":
        return cmd_merge(config, task_ids)
    if command == "cleanup":
        return cmd_cleanup(config, task_ids, force=args.force)
    raise UsageError(f"unknown command: {command}")


def _cli(config: Config, argv: list[str] | None = None) -> int:
    """Internal test-only entry with an injected Config.

    Production entry points (`main`, `scripts/agents/pi-web-task`) never reach
    this function; it exists so tests can exercise the full CLI parsing and
    per-command execution against throwaway repos and a fake loopback server
    without any production escape hatch.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _run_parsed(args, config)
    except PiWebCliError as exc:
        print(f"ERROR: {exc.message}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        print("ERROR: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"ERROR: unexpected {type(exc).__name__}", file=sys.stderr)
        return EXIT_INTERNAL


def main(argv: list[str] | None = None) -> int:
    """Formal entry: parses argv and runs against the fixed production Config."""
    return _cli(production_config(), argv)


if __name__ == "__main__":
    raise SystemExit(main())
