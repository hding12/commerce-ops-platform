"""commerce_ops.cli.deploy —— ``commerce-ops deploy`` 生命周期命令模块（S7-01A7）。

定位与边界（本文件即本任务契约）：

- 在既有 **deploy_assets 纯静态内核**（渲染/preflight/原子写/权限声明表）之上实现
  ``install / apply / status / restart / logs / update / doctor / uninstall`` 八个
  生命周期动词与 ``--dry-run``。模板渲染、路径/env 校验、内容哈希、静态 preflight 的
  唯一实现仍在 ``deploy_assets``；本模块**不重复实现**任何静态逻辑，只负责编排、系统
  动作抽象与可恢复落盘。
- **不注册进 main.py**：本模块不修改、不导入根注册表接线；对外只提供
  ``make_deploy_command()`` / ``register_deploy()`` 供后续接线（Codex 合并）把
  ``deploy`` 作为一条冻结 ``Command`` 注册进统一 CLI。
- **系统动作仅经无 shell 的注入 runner**：本模块定义窄面 ``DeployRunner``
  Protocol；默认生产实现 ``CommandRunner`` 全部经 argv 列表子进程（无 ``shell``），
  且写动作自带 root 门禁；测试一律注入记录型替身，**任何测试路径都不调用真实
  systemctl / journalctl / caddy / useradd / groupadd**。
- **生产写门禁**：写动词（install/apply/update/uninstall/restart）在 roots 为生产
  默认且非 root 时 fail-closed（``configuration_error``/``root_required``）；
  ``--dry-run`` 不做任何写与系统动作、不要求 root。测试前缀
  （``COMMERCE_OPS_DEPLOY_PREFIX`` / ``DeployRoots.from_prefix``）整体平移全部目标
  目录（含 systemd 单元目录），只允许落在显式临时根。
- **数据/secret 纪律**：本模块可写范围仅限四个部署根（config/data/release）与注入
  runner 抽象出的系统面（systemd 单元目录、用户/所有权）；绝不读写 secrets 内容
  （只允许在 install 时创建空的 secrets 容器目录并应用矩阵权限）、绝不触碰 data 根
  业务内容（install 只经 ``bootstrap.initialize_runtime`` 做空根初始化/既有 CURRENT
  no-op，失败 fail-closed）。``uninstall`` 只移除程序与受管配置，**永远保留** data /
  secrets / backups。
- **安全不变量持续 fail-closed**：80/443 与非 loopback upstream 的拒绝由
  ``deploy_assets`` 解析/渲染/字面量断言保证；本模块任何写配置路径都先经过
  ``EnvConfig.parse`` + 渲染（含 preflight），不存在绕过校验的落盘分支。
- 导入本模块零环境变量/文件/网络副作用；环境变量只在 CLI 入口被调用时读取。
  本模块只用 Python 标准库 + 平台错误模型 + ``deploy_assets`` + 惰性 bootstrap。

冻结公共 API（新增须 Codex 审核）：
- 常量：``LIFECYCLE_VERBS``、``ROLE_ORDER``、``STATE_SCHEMA_VERSION``、
  ``ENV_PREFIX``/``ENV_SYSTEMCTL``；S7-01ag 新增稳定 reason token
  ``REASON_RELEASE_LEGACY_SHEBANG`` / ``REASON_RELEASE_VENV_INVALID`` /
  ``REASON_RELEASE_BASELINE_MISSING``。
- runner：``DeployRunner``（Protocol）、``CommandRunner``（生产实现）。
- 编排：``DeployContext``、``cmd_*``（八个动词引擎函数，测试直接注入 runner/roots）。
- CLI 接线：``make_deploy_command()``、``register_deploy()``、``deploy_command()``。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import stat as stat_module
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Protocol, TextIO

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidStateError,
)
from commerce_ops.cli import deploy_assets as da
from commerce_ops.cli.deploy_assets import (
    ASSET_CADDY_TEMPLATE,
    ASSET_CADDY_UNIT,
    ASSET_ENV_TEMPLATE,
    ASSET_LAYOUT,
    ASSET_WEB_UNIT,
    ASSET_WORKER_UNIT,
    DEFAULT_CONFIG_ROOT,
    DEFAULT_DATA_ROOT,
    DEFAULT_ENV_FILE,
    DEFAULT_RELEASE_ROOT,
    DEFAULT_SECRETS_ROOT,
    ENV_CONFIG_KEYS,
    REQUIRED_ASSETS,
    SERVICE_GROUP,
    SERVICE_USER,
    EnvConfig,
    PreflightReport,
    run_static_preflight,
)
from commerce_ops.cli.main import Command, Registrar

# ---------------------------------------------------------------------------
# 冻结常量
# ---------------------------------------------------------------------------

LIFECYCLE_VERBS: tuple[str, ...] = (
    "install",
    "apply",
    "status",
    "restart",
    "logs",
    "update",
    "doctor",
    "uninstall",
)
"""八个生命周期动词（稳定顺序；注册/帮助/测试共用）。"""

ROLE_ORDER: tuple[str, ...] = ("web", "worker", "caddy")
"""服务角色顺序：web → worker → caddy（apply/restart 一致顺序）。"""

ASSET_BY_ROLE: Mapping[str, str] = {
    "web": ASSET_WEB_UNIT,
    "worker": ASSET_WORKER_UNIT,
    "caddy": ASSET_CADDY_UNIT,
}

STATE_SCHEMA_VERSION = 1

# 受管配置相对 config_root 的名字（不直接引用真实路径打印；测试前缀经 roots 平移）
_ENV_FILE_NAME = os.path.basename(DEFAULT_ENV_FILE)  # commerce-ops.env
_CADDY_DIR = "caddy"
_CADDY_CONFIG_NAME = "Caddyfile"
_CANDIDATE_SUFFIX = ".candidate"
_UNITS_DIR = "units"
_STATE_FILE_NAME = "deployed-version.json"
_BACKUPS_DIR_NAME = "backups"
_RELEASE_SHARE_DEPLOY = ("share", "deploy")
_SYSTEMD_UNIT_DIR_DEFAULT = "/etc/systemd/system"
_RELEASE_STAGING_SUFFIX = ".staging"
_RELEASE_PREVIOUS_SUFFIX = ".previous"

# 可迁移 release 基线相对路径（S7-01ag；布局由 deploy/commerce-ops/build-release.sh
# 生成，部署入口据此受控拒绝旧式绝对 shebang / 缺基线的伪 release）。
_RELEASE_VENV_DIR = ("venv",)
_RELEASE_VENV_BIN = ("venv", "bin")
_RELEASE_REL_WRAPPER = ("venv", "bin", "commerce-ops")
_RELEASE_REL_VENV_PY = ("venv", "bin", "python")
_RELEASE_REL_HEAD = (".git", "HEAD")
_RELEASE_REL_LOCK = ("commerce-ops", "uv.lock")
# 基线文件读取上限（与 RuntimeBindingProbe 读取上限对齐）
_RELEASE_HEAD_MAX_BYTES = 8 * 1024 * 1024
_RELEASE_LOCK_MAX_BYTES = 64 * 1024 * 1024

# wrapper 首行 shebang 允许的**位置无关**启动器白名单；其它绝对解释器 shebang
# （pip/uv 生成的旧式 console script 形态，如 ``#!/<构建机绝对路径>/python``）
# 一律视为旧式绝对 shebang 受控拒绝。
_SAFE_SHEBANG_LAUNCHERS: frozenset[str] = frozenset(
    (
        "/usr/bin/env",
        "/usr/bin/sh",
        "/bin/sh",
        "/usr/bin/bash",
        "/bin/bash",
        "/usr/bin/dash",
        "/bin/dash",
    )
)
# .git/HEAD 内容形态：detached commit sha（40/64 位 hex）或 ``ref:`` 间接引用
_RELEASE_HEAD_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")
_RELEASE_HEAD_REF_RE = re.compile(r"^ref: refs/[A-Za-z0-9][A-Za-z0-9._/-]*$")

# 环境变量（只读，仅 CLI 入口解析；与部署 README 测试注入面一致）
ENV_PREFIX = "COMMERCE_OPS_DEPLOY_PREFIX"
ENV_SYSTEMCTL = "COMMERCE_OPS_SYSTEMCTL"
ENV_JOURNALCTL = "COMMERCE_OPS_JOURNALCTL"

# 稳定 reason token（冻结；新增须 Codex 审核）
REASON_ROOT_REQUIRED = "root_required"
REASON_NOT_INSTALLED = "not_installed"
REASON_PREFLIGHT_FAILED = "preflight_failed"
REASON_USERS_MISSING = "users_missing"
REASON_ASSET_ROOT_MISSING = "asset_root_missing"
REASON_RELEASE_MISSING = "release_missing"
REASON_RELEASE_INVALID = "release_invalid"
REASON_RELEASE_LEGACY_SHEBANG = "release_legacy_shebang"
REASON_RELEASE_VENV_INVALID = "release_venv_invalid"
REASON_RELEASE_BASELINE_MISSING = "release_baseline_missing"
REASON_ENV_MISSING = "env_missing"
REASON_ENV_INVALID = "env_invalid"
REASON_ENV_CONFLICT = "env_conflict"
REASON_STATE_INVALID = "state_invalid"
REASON_RELEASE_TOKENS_REQUIRED = "release_tokens_required"
REASON_BACKUP_FAILED = "backup_failed"
REASON_SYSTEM_ACTION_FAILED = "system_action_failed"
REASON_APPLY_FAILED = "apply_failed"
REASON_UPDATE_FAILED = "update_failed"
REASON_ROLLBACK_FAILED = "rollback_failed"
REASON_UNIT_MISSING = "unit_missing"
REASON_PENDING_CONFLICT = "pending_conflict"
REASON_UNSUPPORTED_VERB = "unsupported_verb"
REASON_INVALID_ARGUMENT = "invalid_argument"
REASON_POSTFLIGHT_FAILED = "postflight_failed"
REASON_STATE_IO = "state_io"

_PRODUCTION_ROOTS = (
    DEFAULT_CONFIG_ROOT,
    DEFAULT_DATA_ROOT,
    DEFAULT_SECRETS_ROOT,
    DEFAULT_RELEASE_ROOT,
)


def _cfg(message: str, *, reason: str) -> ConfigurationError:
    return ConfigurationError(message, details={"reason": reason})


def _state(message: str, *, reason: str, details_extra: str | None = None) -> InvalidStateError:
    details: dict[str, object] = {"reason": reason}
    if details_extra is not None:
        details["cause_reason"] = details_extra
    return InvalidStateError(message, details=details)


def _is_production_roots(roots: da.DeployRoots) -> bool:
    return (
        roots.config_root,
        roots.data_root,
        roots.secrets_root,
        roots.release_root,
    ) == _PRODUCTION_ROOTS


def _systemd_unit_dir_for(roots: da.DeployRoots) -> str:
    """systemd 单元目录：生产默认固定；前缀平移测试按 prefix 整体搬移。

    prefix = 四根公共祖先（``DeployRoots.from_prefix`` 不变式）；无前缀（公共祖先
    即 ``/``）时返回真实系统目录。本模块只经此函数取目标目录，测试从不触真实目录。
    """
    if _is_production_roots(roots):
        return _SYSTEMD_UNIT_DIR_DEFAULT
    prefix = os.path.commonpath(
        (roots.config_root, roots.data_root, roots.secrets_root, roots.release_root)
    )
    if prefix in ("", os.sep):
        return _SYSTEMD_UNIT_DIR_DEFAULT
    return os.path.join(prefix, _SYSTEMD_UNIT_DIR_DEFAULT.lstrip(os.sep))


# ---------------------------------------------------------------------------
# 严格 JSON / 状态文件（deployed-version.json；schema 冻结为 1）
# ---------------------------------------------------------------------------


def _load_json_strict(path: str) -> dict[str, Any]:
    """读 JSON 文件：普通文件、拒绝符号链接祖先；拒绝任意层级重复键与 NaN。"""
    data = da.read_regular_bytes(path)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _cfg("部署状态文件不是合法 UTF-8", reason=REASON_STATE_INVALID) from None

    def _constant(_token: str) -> "NoReturn":  # type: ignore[name-defined]
        raise _state("部署状态文件含非法数值", reason=REASON_STATE_INVALID)

    def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise _state("部署状态文件含重复键", reason=REASON_STATE_INVALID)
            result[key] = value
        return result

    try:
        document = json.loads(text, parse_constant=_constant, object_pairs_hook=_unique)
    except CommerceOpsError:
        raise
    except Exception:  # noqa: BLE001 —— JSON 语法错误归一为稳定受控错误
        raise _cfg("部署状态文件无法解析", reason=REASON_STATE_INVALID) from None
    if not isinstance(document, dict):
        raise _cfg("部署状态文件顶层必须为对象", reason=REASON_STATE_INVALID)
    return document


def _strict_int(value: Any) -> int:
    if type(value) is not int or isinstance(value, bool):
        raise _cfg("部署状态字段类型非法", reason=REASON_STATE_INVALID)
    return value


def _strict_str(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise _cfg("部署状态字段类型非法", reason=REASON_STATE_INVALID)
    stripped = value.strip()
    if not stripped or any(ord(ch) < 32 for ch in stripped):
        raise _cfg("部署状态字段值非法", reason=REASON_STATE_INVALID)
    return value


@dataclass(frozen=True, slots=True)
class DeployedState:
    """``deployed-version.json`` 状态（schema 1；不含任何路径/秘密）。"""

    release_id: str
    app_version: str
    status: str  # "installed" | "applied"
    pending_reload: bool
    asset_hashes: Mapping[str, str]
    config_hashes: Mapping[str, str]
    installed_at: str
    applied_at: str | None
    updated_from: str | None

    @classmethod
    def from_file(cls, path: str) -> "DeployedState":
        document = _load_json_strict(path)
        return cls.from_json(document)

    @classmethod
    def from_json(cls, document: Mapping[str, Any]) -> "DeployedState":
        unknown = set(document) - {
            "schema_version",
            "release_id",
            "app_version",
            "status",
            "pending_reload",
            "asset_hashes",
            "config_hashes",
            "installed_at",
            "applied_at",
            "updated_from",
        }
        if unknown:
            raise _cfg("部署状态文件含未知字段", reason=REASON_STATE_INVALID)
        version = _strict_int(document.get("schema_version"))
        if version != STATE_SCHEMA_VERSION:
            raise _cfg("部署状态 schema 版本不受支持", reason=REASON_STATE_INVALID)
        status = _strict_str(document.get("status"), label="status")
        if status not in ("installed", "applied"):
            raise _cfg("部署状态值非法", reason=REASON_STATE_INVALID)
        hashes = _strict_hex_mapping(document.get("asset_hashes"), label="asset_hashes")
        config_hashes = _strict_hex_mapping(
            document.get("config_hashes"), label="config_hashes"
        )
        pending = document.get("pending_reload")
        if type(pending) is not bool:
            raise _cfg("部署状态字段类型非法", reason=REASON_STATE_INVALID)
        applied_at = document.get("applied_at")
        updated_from = document.get("updated_from")
        if applied_at is not None:
            applied_at = _strict_str(applied_at, label="applied_at")
        if updated_from is not None:
            updated_from = _strict_str(updated_from, label="updated_from")
        return cls(
            release_id=_strict_str(document.get("release_id"), label="release_id"),
            app_version=_strict_str(document.get("app_version"), label="app_version"),
            status=status,
            pending_reload=pending,
            asset_hashes=hashes,
            config_hashes=config_hashes,
            installed_at=_strict_str(document.get("installed_at"), label="installed_at"),
            applied_at=applied_at,
            updated_from=updated_from,
        )

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": STATE_SCHEMA_VERSION,
            "release_id": self.release_id,
            "app_version": self.app_version,
            "status": self.status,
            "pending_reload": self.pending_reload,
            "asset_hashes": dict(self.asset_hashes),
            "config_hashes": dict(self.config_hashes),
            "installed_at": self.installed_at,
            "applied_at": self.applied_at,
            "updated_from": self.updated_from,
        }
        return payload

    def as_applied(
        self,
        *,
        applied_at: str,
        asset_hashes: Mapping[str, str],
        config_hashes: Mapping[str, str],
        updated_from: str | None,
    ) -> "DeployedState":
        return DeployedState(
            release_id=self.release_id,
            app_version=self.app_version,
            status="applied",
            pending_reload=False,
            asset_hashes=dict(asset_hashes),
            config_hashes=dict(config_hashes),
            installed_at=self.installed_at,
            applied_at=applied_at,
            updated_from=updated_from if updated_from else self.updated_from,
        )


def _strict_hex_mapping(value: Any, *, label: str) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise _cfg("部署状态字段类型非法", reason=REASON_STATE_INVALID)
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise _cfg("部署状态字段类型非法", reason=REASON_STATE_INVALID)
        if len(item) != 64 or any(ch not in "0123456789abcdef" for ch in item):
            raise _cfg("部署状态字段含非法哈希", reason=REASON_STATE_INVALID)
        result[key] = item
    return result


# ---------------------------------------------------------------------------
# 环境加载 / 渲染产物
# ---------------------------------------------------------------------------


def remap_env_mapping(mapping: Mapping[str, str], roots: da.DeployRoots) -> dict[str, str]:
    """把 env 文件中的值按部署根整体平移（值仍是绝对路径；其它值原样保留）。"""
    return {
        key: da.remap_default_path(value, roots) for key, value in mapping.items()
    }


def parse_env_config(
    text: str, roots: da.DeployRoots
) -> tuple[EnvConfig, dict[str, str]]:
    """解析 env 文件文本并按 roots 平移校验为 ``EnvConfig``。

    env 文件内容使用冻结默认路径（模板/管理员覆盖文件都可含默认形态），消费侧统一
    经 ``remap_default_path`` 平移到实际根；返回 (EnvConfig, 平移后映射)。
    """
    raw = da.parse_env_text(text)
    mapped = remap_env_mapping(raw, roots)
    cfg = EnvConfig.parse(mapped)
    return cfg, mapped


def canonical_env_text(cfg: EnvConfig) -> str:
    """按冻结键序序列化 env；旧配置未启用的可选 profile 键保持省略。"""
    mapping = cfg.as_env_mapping()
    unknown = sorted(set(mapping) - set(ENV_CONFIG_KEYS))
    if unknown:
        raise _cfg("env 映射含未冻结键", reason=REASON_ENV_INVALID)
    return "".join(
        f"{key}={mapping[key]}\n" for key in ENV_CONFIG_KEYS if key in mapping
    )


def render_env_text(
    template_text: str,
    *,
    release_id: str,
    app_version: str,
) -> str:
    return da.render_env_template(
        template_text, release_id=release_id, app_version=app_version
    )


@dataclass(frozen=True, slots=True)
class RenderedArtifacts:
    """一次 apply/update/install 渲染出的受管产物（确定性字节 + 哈希）。"""

    env_cfg: EnvConfig
    env_mapping: Mapping[str, str]
    caddy_text: str
    caddy_hash: str
    unit_texts: Mapping[str, str]  # role → 渲染文本
    unit_hashes: Mapping[str, str]  # role → sha256
    asset_hashes: Mapping[str, str]  # REQUIRED_ASSETS → sha256


def _config_id_for(role: str) -> str:
    return f"unit.{role}"


def render_artifacts(
    asset_root: str | os.PathLike[str],
    roots: da.DeployRoots,
    env_cfg: EnvConfig,
    env_mapping: Mapping[str, str],
) -> RenderedArtifacts:
    """从部署资产 + 已校验 env 渲染全部受管产物（纯函数；不落盘）。"""
    root_dir = os.path.abspath(os.fspath(asset_root))
    asset_hashes: dict[str, str] = {}
    for name in REQUIRED_ASSETS:
        rel = ASSET_LAYOUT[name]
        asset_hashes[name] = da.file_sha256(os.path.join(root_dir, *rel))
    caddy_template = da.load_asset_text(root_dir, ASSET_CADDY_TEMPLATE)
    caddy_text = da.render_caddyfile(
        caddy_template,
        public_addr=env_cfg.caddy_public_addr.text,
        upstream=env_cfg.caddy_upstream.text,
        users_file=env_cfg.caddy_users_file,
    )
    unit_values = da.unit_render_values(roots=roots, caddy_bin=env_cfg.caddy_bin)
    unit_texts: dict[str, str] = {}
    for role in ROLE_ORDER:
        template = da.load_asset_text(root_dir, ASSET_BY_ROLE[role])
        unit_texts[role] = da.render_unit_template(template, unit_values)
    return RenderedArtifacts(
        env_cfg=env_cfg,
        env_mapping=dict(env_mapping),
        caddy_text=caddy_text,
        caddy_hash=da.sha256_hex(caddy_text.encode("utf-8")),
        unit_texts=unit_texts,
        unit_hashes={
            role: da.sha256_hex(text.encode("utf-8"))
            for role, text in unit_texts.items()
        },
        asset_hashes=asset_hashes,
    )


def config_hashes_of(artifacts: RenderedArtifacts, env_file_bytes: bytes) -> dict[str, str]:
    """状态 config_hashes：env 按落盘字节哈希，caddy/units 按渲染字节哈希。"""
    hashes: dict[str, str] = {"env": da.sha256_hex(env_file_bytes)}
    hashes["caddy"] = artifacts.caddy_hash
    for role in ROLE_ORDER:
        hashes[_config_id_for(role)] = artifacts.unit_hashes[role]
    return hashes


# ---------------------------------------------------------------------------
# 受管路径视图（config_root 下；不含 data/secrets 内容路径）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DeployPaths:
    """config_root 受管文件路径（只由本模块写；uninstall 也只移除这些）。"""

    config_root: str
    env_file: str
    caddy_dir: str
    caddy_file: str
    caddy_candidate: str
    units_dir: str
    state_file: str
    backups_dir: str

    @classmethod
    def from_config_root(cls, config_root: str) -> "DeployPaths":
        return cls(
            config_root=config_root,
            env_file=os.path.join(config_root, _ENV_FILE_NAME),
            caddy_dir=os.path.join(config_root, _CADDY_DIR),
            caddy_file=os.path.join(config_root, _CADDY_DIR, _CADDY_CONFIG_NAME),
            caddy_candidate=os.path.join(
                config_root, _CADDY_DIR, _CADDY_CONFIG_NAME + _CANDIDATE_SUFFIX
            ),
            units_dir=os.path.join(config_root, _UNITS_DIR),
            state_file=os.path.join(config_root, _STATE_FILE_NAME),
            backups_dir=os.path.join(config_root, _BACKUPS_DIR_NAME),
        )

    def unit_store_file(self, role: str) -> str:
        return os.path.join(self.units_dir, unit_file_name(role))


def unit_file_name(role: str) -> str:
    """systemd 单元文件名（== 模板文件名，如 ``commerce-ops-web.service``）。"""
    if role not in ASSET_BY_ROLE:
        raise _cfg("未知服务角色", reason=REASON_INVALID_ARGUMENT)
    rel = ASSET_LAYOUT[ASSET_BY_ROLE[role]]
    return rel[-1]


# ---------------------------------------------------------------------------
# Runner：系统动作抽象（无 shell；生产 CommandRunner 自带 root 门禁）
# ---------------------------------------------------------------------------


class DeployRunner(Protocol):
    """系统动作窄面。实现不得使用 shell（无 ``shell=True``）；失败抛受控错误。

    方法语义：
    - ``user_exists`` / ``create_service_account``：专用系统账号。
    - ``apply_ownership``：对单一路径做 chown/chmod（root 语义由实现保证）。
    - ``chown_tree``：递归 chown（数据根初始化后移交服务用户）。
    - ``unit_exists`` / ``unit_enabled`` / ``unit_active``：只读查询。
    - ``daemon_reload`` / ``enable_unit`` / ``start_unit`` / ``stop_unit`` /
      ``disable_unit`` / ``restart_unit``：systemd 动作。
    - ``caddy_validate``：对候选 Caddy 配置执行 ``caddy validate``（无 shell）。
    - ``read_logs``：返回日志文本行（迭代器；follow 时阻塞到中断）。
    """

    def user_exists(self, user: str) -> bool: ...

    def create_service_account(self, user: str, group: str) -> None: ...

    def apply_ownership(
        self, path: str, *, owner: str, group: str, mode: int
    ) -> None: ...

    def chown_tree(self, path: str, *, owner: str, group: str) -> None: ...

    def unit_exists(self, name: str) -> bool: ...

    def unit_enabled(self, name: str) -> bool: ...

    def unit_active(self, name: str) -> bool: ...

    def daemon_reload(self) -> None: ...

    def enable_unit(self, name: str) -> None: ...

    def start_unit(self, name: str) -> None: ...

    def stop_unit(self, name: str) -> None: ...

    def disable_unit(self, name: str) -> None: ...

    def restart_unit(self, name: str) -> None: ...

    def caddy_validate(self, caddy_bin: str, config_path: str) -> None: ...

    def read_logs(
        self, unit_name: str, *, tail: int, follow: bool
    ) -> Iterable[str]: ...


def _tool_path(env_name: str, default: str) -> str:
    value = os.environ.get(env_name)
    if value and os.path.isabs(value):
        return value
    found = shutil.which(default)
    return found or default


class CommandRunner:
    """生产默认 runner：argv 列表子进程（无 shell）+ Python 系统调用。

    - 写动作先查 ``os.geteuid() == 0``，非 root 抛 ``configuration_error`` /
      ``root_required``（与 CLI 层门禁一致，双保险）。
    - 二进制解析只在该 runner 被构造时读取环境（``COMMERCE_OPS_SYSTEMCTL`` /
      ``COMMERCE_OPS_JOURNALCTL`` / PATH），导入本模块无副作用。
    - 本类在测试中从不构造；测试注入记录型替身。
    """

    def __init__(self) -> None:
        self._systemctl_bin = _tool_path(ENV_SYSTEMCTL, "systemctl")
        self._journalctl_bin = _tool_path(ENV_JOURNALCTL, "journalctl")

    # ---- 门禁 ------------------------------------------------------------

    def _require_root(self, action: str) -> None:
        if os.geteuid() != 0:
            raise _cfg(f"{action}需要 root 权限（部署写命令非 root 拒绝）", reason=REASON_ROOT_REQUIRED)

    # ---- 子进程（无 shell） ----------------------------------------------

    def _run(
        self,
        argv: Sequence[str],
        *,
        action_reason: str,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                list(argv),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=False,
                timeout=120,
            )
        except FileNotFoundError:
            raise _state("系统工具不可用", reason=action_reason) from None
        except subprocess.TimeoutExpired:
            raise _state("系统操作超时", reason=action_reason) from None
        if check and result.returncode != 0:
            raise _state("系统操作失败", reason=action_reason)
        return result

    # ---- 账号 / 所有权 ---------------------------------------------------

    def user_exists(self, user: str) -> bool:
        try:
            import pwd

            pwd.getpwnam(user)
            return True
        except KeyError:
            return False

    def create_service_account(self, user: str, group: str) -> None:
        self._require_root("创建服务账号")
        import grp
        import pwd

        try:
            pwd.getpwnam(user)
            return  # 已存在：幂等
        except KeyError:
            pass
        try:
            grp.getgrnam(group)
        except KeyError:
            self._run(
                ["groupadd", "--system", group],
                action_reason=REASON_SYSTEM_ACTION_FAILED,
            )
        self._run(
            [
                "useradd",
                "--system",
                "--no-create-home",
                "--shell",
                "/usr/sbin/nologin",
                "--user-group",
                user,
            ],
            action_reason=REASON_SYSTEM_ACTION_FAILED,
        )

    def apply_ownership(
        self, path: str, *, owner: str, group: str, mode: int
    ) -> None:
        self._require_root("设置所有权")
        import grp
        import pwd

        try:
            uid = pwd.getpwnam(owner).pw_uid
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            raise _state("系统账号不可用", reason=REASON_SYSTEM_ACTION_FAILED) from None
        try:
            os.chown(path, uid, gid)
            os.chmod(path, stat_module.S_IMODE(mode))
        except OSError:
            raise _state("所有权设置失败", reason=REASON_SYSTEM_ACTION_FAILED) from None

    def chown_tree(self, path: str, *, owner: str, group: str) -> None:
        self._require_root("移交数据根所有权")
        import grp
        import pwd

        try:
            uid = pwd.getpwnam(owner).pw_uid
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            raise _state("系统账号不可用", reason=REASON_SYSTEM_ACTION_FAILED) from None
        try:
            for root, dirs, files in os.walk(path):
                for name in dirs + files:
                    os.chown(os.path.join(root, name), uid, gid)
                os.chown(root, uid, gid)
        except OSError:
            raise _state("数据根所有权移交失败", reason=REASON_SYSTEM_ACTION_FAILED) from None

    # ---- systemd ---------------------------------------------------------

    def _run_systemctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self._run(
            [self._systemctl_bin, *args],
            action_reason=REASON_SYSTEM_ACTION_FAILED,
            check=False,
        )

    def unit_exists(self, name: str) -> bool:
        return self._run_systemctl("cat", name).returncode == 0

    def unit_enabled(self, name: str) -> bool:
        result = self._run_systemctl("is-enabled", name)
        return result.returncode == 0 and result.stdout.strip() != "disabled"

    def unit_active(self, name: str) -> bool:
        result = self._run_systemctl("is-active", name)
        return result.returncode == 0 and result.stdout.strip() == "active"

    def _require_root_mutation(self, verb: str) -> None:
        self._require_root(verb)

    def daemon_reload(self) -> None:
        self._require_root_mutation("daemon-reload")
        if self._run_systemctl("daemon-reload").returncode != 0:
            raise _state("daemon-reload 失败", reason=REASON_SYSTEM_ACTION_FAILED)

    def enable_unit(self, name: str) -> None:
        self._require_root_mutation("enable")
        if self._run_systemctl("enable", name).returncode != 0:
            raise _state("enable 失败", reason=REASON_SYSTEM_ACTION_FAILED)

    def start_unit(self, name: str) -> None:
        self._require_root_mutation("start")
        if self._run_systemctl("start", name).returncode != 0:
            raise _state("start 失败", reason=REASON_SYSTEM_ACTION_FAILED)

    def stop_unit(self, name: str) -> None:
        self._require_root_mutation("stop")
        self._run_systemctl("stop", name)

    def disable_unit(self, name: str) -> None:
        self._require_root_mutation("disable")
        self._run_systemctl("disable", name)

    def restart_unit(self, name: str) -> None:
        self._require_root_mutation("restart")
        if self._run_systemctl("restart", name).returncode != 0:
            raise _state("restart 失败", reason=REASON_SYSTEM_ACTION_FAILED)

    # ---- caddy / 日志 ----------------------------------------------------

    def caddy_validate(self, caddy_bin: str, config_path: str) -> None:
        self._require_root_mutation("caddy validate")
        result = self._run(
            # Caddy defaults to JSON; our managed asset is a Caddyfile.  Keep
            # the adapter explicit so validate matches the later systemd run.
            [caddy_bin, "validate", "--config", config_path, "--adapter", "caddyfile"],
            action_reason=REASON_SYSTEM_ACTION_FAILED,
            check=False,
        )
        if result.returncode != 0:
            raise _state("caddy validate 未通过", reason=REASON_SYSTEM_ACTION_FAILED)

    def read_logs(
        self, unit_name: str, *, tail: int, follow: bool
    ) -> Iterable[str]:
        argv = [
            self._journalctl_bin,
            "-u",
            unit_name,
            "-n",
            str(tail),
            "--no-pager",
        ]
        if follow:
            argv.append("-f")
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            shell=False,
        )

        def lines() -> Iterator[str]:
            try:
                if process.stdout is None:
                    return
                for line in process.stdout:
                    yield line.rstrip("\n")
            finally:
                try:
                    process.terminate()
                except OSError:
                    pass
                try:
                    process.wait(timeout=5)
                except Exception:  # noqa: BLE001 —— 清理尽力而为
                    process.kill()

        return lines()


# ---------------------------------------------------------------------------
# DeployContext / 读取辅助
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DeployContext:
    """一次 deploy 动词执行的上下文（roots / runner / 输出 / 时钟 全部显式注入）。"""

    roots: da.DeployRoots
    runner: DeployRunner
    out: TextIO = sys.stdout
    err: TextIO = sys.stderr
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    @property
    def paths(self) -> DeployPaths:
        return DeployPaths.from_config_root(self.roots.config_root)

    @property
    def systemd_unit_dir(self) -> str:
        return _systemd_unit_dir_for(self.roots)

    @property
    def release_store(self) -> str:
        return os.path.join(self.roots.release_root, *_RELEASE_SHARE_DEPLOY)

    @property
    def release_cli(self) -> str:
        return os.path.join(self.roots.release_root, "venv", "bin", "commerce-ops")

    def now_iso(self) -> str:
        return self.clock().astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def utc_seconds(self) -> int:
        return int(self.clock().timestamp())


def _line(ctx: DeployContext, text: str) -> None:
    ctx.out.write(text + "\n")


def _users_entry_count(users_file: str) -> int:
    """只读统计 Basic Auth snippet 条目数（>=1 即认为存在启用用户）。

    只统计非空、非 ``#`` 注释行；不输出/不回显任何用户行内容。
    目标文件必须是普通文件且无符号链接祖先（``deploy_assets`` 读面保证）。
    """
    try:
        data = da.read_regular_bytes(users_file)
    except CommerceOpsError:
        return 0
    count = 0
    for raw in data.decode("utf-8", errors="strict").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            count += 1
    return count


def _read_env_file(ctx: DeployContext) -> tuple[EnvConfig, dict[str, str], bytes]:
    """读取/校验 config_root env 文件（消费侧 remap）；缺失或非法 fail-closed。"""
    env_path = ctx.paths.env_file
    if not os.path.isfile(env_path):
        raise _cfg("未找到已部署 env 文件（请先运行 deploy install）", reason=REASON_ENV_MISSING)
    try:
        raw_bytes = da.read_regular_bytes(env_path)
        text = raw_bytes.decode("utf-8")
    except CommerceOpsError:
        raise _cfg("已部署 env 文件不可读", reason=REASON_ENV_INVALID) from None
    cfg, mapping = parse_env_config(text, ctx.roots)
    return cfg, mapping, raw_bytes


def _load_state(ctx: DeployContext) -> DeployedState | None:
    path = ctx.paths.state_file
    if not os.path.isfile(path):
        return None
    return DeployedState.from_file(path)


def _write_state(ctx: DeployContext, state: DeployedState) -> None:
    payload = json.dumps(
        state.to_json(),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    da.write_atomic_bytes(ctx.paths.state_file, (payload + "\n").encode("utf-8"), mode=0o644)


def _preflight_report(
    ctx: DeployContext,
    asset_root: str,
    env_mapping: Mapping[str, str],
    *,
    include_caddy_bin: bool,
) -> PreflightReport:
    """运行静态 preflight 并做动词级裁剪（install 不要求 caddy 已安装）。"""
    report = run_static_preflight(asset_root, env_mapping, ctx.roots)
    if include_caddy_bin:
        return report
    items = tuple(item for item in report.items if item.id != "caddy_bin")
    return PreflightReport(items=items)


_CAUSE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _cause_reason(exc: CommerceOpsError) -> str | None:
    """从异常 details 提取稳定 cause reason token（供包装错误溯源；拒绝非 token 内容）。"""
    details = exc.details
    value = details.get("reason") if isinstance(details, Mapping) else None
    if isinstance(value, str) and _CAUSE_TOKEN_RE.fullmatch(value):
        return value
    return None


def _raise_preflight(report: PreflightReport) -> None:
    failed_ids = "、".join(item.id for item in report.failed)
    raise _cfg(
        "静态预检未通过（失败项：" + failed_ids + "；未执行任何写操作）",
        reason=REASON_PREFLIGHT_FAILED,
    )


def _require_privileged(ctx: DeployContext, *, dry_run: bool) -> None:
    """生产目标（无前缀）写动作 root 门禁；dry-run 与测试前缀免检。"""
    if dry_run:
        return
    if _is_production_roots(ctx.roots) and os.geteuid() != 0:
        raise _cfg(
            "部署写命令需要 root 权限（如需预览请加 --dry-run）",
            reason=REASON_ROOT_REQUIRED,
        )


def _require_unit_names_installed(ctx: DeployContext) -> bool:
    """三个系统单元是否至少部分已安装（install 后 apply 前可能尚未集成）。"""
    names = [unit_file_name(role) for role in ROLE_ORDER]
    return any(ctx.runner.unit_exists(name) for name in names)


# ---------------------------------------------------------------------------
# 备份 / 回滚快照
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    """一次写动作前的 config_root 快照（字节或 None=不存在）。"""

    env: bytes | None
    caddy: bytes | None
    state: bytes | None
    units: Mapping[str, bytes | None]
    integration_units: Mapping[str, bytes | None]  # systemd 目录副本


def _read_optional_bytes(path: str) -> bytes | None:
    try:
        return da.read_regular_bytes(path)
    except CommerceOpsError:
        return None


def take_config_snapshot(ctx: DeployContext) -> ConfigSnapshot:
    """读当前 config_root 受管文件（env/caddy/state/units store/集成单元副本）。"""
    paths = ctx.paths
    unit_bytes: dict[str, bytes | None] = {}
    integration_bytes: dict[str, bytes | None] = {}
    for role in ROLE_ORDER:
        unit_bytes[role] = _read_optional_bytes(paths.unit_store_file(role))
        integration_bytes[role] = _read_optional_bytes(
            os.path.join(ctx.systemd_unit_dir, unit_file_name(role))
        )
    return ConfigSnapshot(
        env=_read_optional_bytes(paths.env_file),
        caddy=_read_optional_bytes(paths.caddy_file),
        state=_read_optional_bytes(paths.state_file),
        units=unit_bytes,
        integration_units=integration_bytes,
    )


def restore_config_snapshot(
    ctx: DeployContext, snapshot: ConfigSnapshot, *, remove_new: bool = True
) -> None:
    """把 config_root 受管文件恢复到快照（None=删除；remove_new 清走本次新增）。"""
    paths = ctx.paths
    targets: list[tuple[str | None, bytes | None]] = [
        (paths.env_file, snapshot.env),
        (paths.caddy_file, snapshot.caddy),
        (paths.state_file, snapshot.state),
    ]
    for role in ROLE_ORDER:
        targets.append((paths.unit_store_file(role), snapshot.units[role]))
    for path, content in targets:
        if content is None:
            if remove_new:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            continue
        da.write_atomic_bytes(path, content, mode=_mode_for_path(path))
    for role in ROLE_ORDER:
        integration_path = os.path.join(ctx.systemd_unit_dir, unit_file_name(role))
        content = snapshot.integration_units[role]
        if content is None:
            if remove_new:
                try:
                    os.unlink(integration_path)
                except FileNotFoundError:
                    pass
            continue
        da.write_atomic_bytes(integration_path, content, mode=0o644)


def _mode_for_path(path: str) -> int:
    name = os.path.basename(path)
    if name == _ENV_FILE_NAME:
        return 0o640
    if name == _CADDY_CONFIG_NAME or name.endswith(_CANDIDATE_SUFFIX):
        return 0o440
    return 0o644


def _backup_dir_for(ctx: DeployContext) -> str:
    """backups/<utc 时间戳>-<单调尾>（同秒多次写动作也唯一）。"""
    stamp = ctx.now_iso().replace(":", "").replace("-", "") + "-" + str(ctx.utc_seconds())[-6:]
    return os.path.join(ctx.paths.backups_dir, stamp)


def write_backup(
    ctx: DeployContext, snapshot: ConfigSnapshot, *, backup_dir: str
) -> None:
    """把快照写进 config_root/backups/<stamp>/（幂等；供回滚/审计留档）。"""
    da.ensure_directory(backup_dir, mode=0o750)
    entries: list[tuple[str, bytes | None]] = [
        (os.path.join(backup_dir, _ENV_FILE_NAME), snapshot.env),
        (os.path.join(backup_dir, _CADDY_CONFIG_NAME), snapshot.caddy),
        (os.path.join(backup_dir, _STATE_FILE_NAME), snapshot.state),
    ]
    for role in ROLE_ORDER:
        entries.append(
            (
                os.path.join(backup_dir, unit_file_name(role)),
                snapshot.units[role],
            )
        )
        entries.append(
            (
                os.path.join(backup_dir, "systemd-" + unit_file_name(role)),
                snapshot.integration_units[role],
            )
        )
    for path, content in entries:
        if content is None:
            continue
        da.write_atomic_bytes(path, content, mode=0o640)


# ---------------------------------------------------------------------------
# 状态读写与 no-op 判定
# ---------------------------------------------------------------------------


def _state_matches_artifacts(
    state: DeployedState, artifacts: RenderedArtifacts, env_file_bytes: bytes
) -> bool:
    expected = config_hashes_of(artifacts, env_file_bytes)
    return all(state.config_hashes.get(key) == expected[key] for key in expected)


def _files_match_artifacts(ctx: DeployContext, artifacts: RenderedArtifacts) -> bool:
    """config_root 落盘文件与渲染产物字节一致（含 systemd 集成单元副本）。"""
    paths = ctx.paths
    if _read_optional_bytes(paths.caddy_file) != artifacts.caddy_text.encode("utf-8"):
        return False
    for role in ROLE_ORDER:
        expected = artifacts.unit_texts[role].encode("utf-8")
        if _read_optional_bytes(paths.unit_store_file(role)) != expected:
            return False
        if (
            _read_optional_bytes(
                os.path.join(ctx.systemd_unit_dir, unit_file_name(role))
            )
            != expected
        ):
            return False
    return True


def _release_store_matches(
    ctx: DeployContext, state: DeployedState, artifacts: RenderedArtifacts
) -> bool:
    """当前 release 资产哈希与状态一致（install no-op / update no-op 判据之一）。"""
    return all(
        state.asset_hashes.get(name) == digest
        for name, digest in artifacts.asset_hashes.items()
    )


def _cli_hash(ctx: DeployContext, release_root: str) -> str | None:
    """release venv CLI 文件哈希（no-op 判定辅助；缺失返回 None）。"""
    path = os.path.join(release_root, "venv", "bin", "commerce-ops")
    if not os.path.isfile(path):
        return None
    try:
        return da.file_sha256(path)
    except CommerceOpsError:
        return None


def _release_baseline_fingerprint(release_root: str) -> tuple[str, str] | None:
    """返回 release 的源码基线指纹（HEAD + uv.lock）。

    ``venv/bin/commerce-ops`` 是可迁移 wrapper，所有 release 的 wrapper 字节
    本来就相同；仅比较它会把 site-packages 已变更的新包误判为 no-op。构建器
    随 release 携带的 ``.git/HEAD`` 与 ``commerce-ops/uv.lock`` 是受
    ``_check_release_baseline`` 保护的最小源码/依赖基线，二者一起作为 no-op
    指纹即可识别源码提交或锁文件变化，而不读取业务数据、凭证或媒体。
    """
    paths = (
        os.path.join(release_root, ".git", "HEAD"),
        os.path.join(release_root, *_RELEASE_REL_LOCK),
    )
    try:
        return (da.file_sha256(paths[0]), da.file_sha256(paths[1]))
    except CommerceOpsError:
        return None


# ---------------------------------------------------------------------------
# release 原子替换（install/update）
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# release 可迁移性预检（S7-01ag：位置无关 wrapper / venv python / share/deploy /
# 最小 .git/HEAD / commerce-ops/uv.lock）
# ---------------------------------------------------------------------------


def _release_abs(release_dir: str, *parts: str) -> str:
    return os.path.join(release_dir, *parts)


def _check_release_wrapper(release_dir: str) -> None:
    """校验 release venv wrapper（普通文件、可执行、位置无关 shebang）。

    - venv / venv/bin 必须是真实目录（拒绝符号链接祖先）；
    - wrapper 必须是普通文件（非符号链接）且可执行；
    - 首行必须为 ``#!`` shebang；若解释器为绝对路径则必须是位置无关启动器
      （``_SAFE_SHEBANG_LAUNCHERS``），否则视为旧式绝对 shebang 受控拒绝。
    """
    for label, rel in (("venv", _RELEASE_VENV_DIR), ("venv/bin", _RELEASE_VENV_BIN)):
        path = _release_abs(release_dir, *rel)
        try:
            info = os.lstat(path)
        except OSError:
            raise _cfg(
                f"release {label} 目录缺失", reason=REASON_RELEASE_INVALID
            ) from None
        if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISDIR(info.st_mode):
            raise _cfg(
                f"release {label} 必须是真实目录（拒绝符号链接）",
                reason=REASON_RELEASE_INVALID,
            )
    cli = _release_abs(release_dir, *_RELEASE_REL_WRAPPER)
    try:
        info = os.lstat(cli)
    except OSError:
        raise _cfg(
            "release 缺少可执行的 venv/bin/commerce-ops wrapper",
            reason=REASON_RELEASE_INVALID,
        ) from None
    if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(info.st_mode):
        raise _cfg(
            "release CLI wrapper 必须是普通文件（拒绝符号链接）",
            reason=REASON_RELEASE_INVALID,
        )
    if info.st_size == 0 or info.st_size > (1 << 20):
        raise _cfg(
            "release CLI wrapper 内容形态非法", reason=REASON_RELEASE_INVALID
        )
    if not os.access(cli, os.X_OK):
        raise _cfg(
            "release CLI wrapper 不可执行", reason=REASON_RELEASE_INVALID
        )
    try:
        data = da.read_regular_bytes(cli)
        first_line = data.decode("utf-8", errors="strict").splitlines()[0]
    except (CommerceOpsError, IndexError, UnicodeDecodeError):
        raise _cfg(
            "release CLI wrapper 首行不可读", reason=REASON_RELEASE_INVALID
        ) from None
    if not first_line.startswith("#!"):
        raise _cfg(
            "release CLI wrapper 缺少 shebang 首行",
            reason=REASON_RELEASE_INVALID,
        )
    launcher = first_line[2:].strip()
    if launcher.startswith("/"):
        program = launcher.split(None, 1)[0]
        if program not in _SAFE_SHEBANG_LAUNCHERS:
            raise _cfg(
                "release CLI wrapper 为旧式绝对解释器 shebang（拒绝不可迁移 release）",
                reason=REASON_RELEASE_LEGACY_SHEBANG,
            )


def _check_release_venv_python(release_dir: str) -> None:
    """校验 ``venv/bin/python`` 存在且可执行（uv venv 形态：可指向真实解释器的
    符号链接；拒绝缺失/目录/断链）。"""
    py = _release_abs(release_dir, *_RELEASE_REL_VENV_PY)
    try:
        info = os.lstat(py)
    except OSError:
        raise _cfg(
            "release 缺少 venv/bin/python", reason=REASON_RELEASE_VENV_INVALID
        ) from None
    target = py
    if stat_module.S_ISLNK(info.st_mode):
        target = os.path.realpath(py)
        try:
            info = os.lstat(target)
        except OSError:
            raise _cfg(
                "release venv python 符号链接目标缺失",
                reason=REASON_RELEASE_VENV_INVALID,
            ) from None
    if stat_module.S_ISDIR(info.st_mode) or not stat_module.S_ISREG(info.st_mode):
        raise _cfg(
            "release venv python 必须为普通文件（拒绝目录/非常规文件）",
            reason=REASON_RELEASE_VENV_INVALID,
        )
    if not os.access(target, os.X_OK):
        raise _cfg(
            "release venv python 不可执行", reason=REASON_RELEASE_VENV_INVALID
        )


def _check_release_baseline(release_dir: str) -> None:
    """校验最小可迁移基线：``.git/HEAD``（detached commit sha 或 ``ref:``）与
    ``commerce-ops/uv.lock`` 均存在且安全（普通文件、非符号链接、大小受限）。

    RuntimeBindingProbe 以 release 根为 repo_root 时据此复算
    source_commit / deps_lock_sha；缺任一来源即伪 release（fail-closed）。
    """
    git_dir = _release_abs(release_dir, ".git")
    try:
        info = os.lstat(git_dir)
    except OSError:
        raise _cfg(
            "release 缺少 .git 基线目录", reason=REASON_RELEASE_BASELINE_MISSING
        ) from None
    if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISDIR(info.st_mode):
        raise _cfg(
            "release .git 必须是真实目录（拒绝符号链接）",
            reason=REASON_RELEASE_BASELINE_MISSING,
        )
    head_path = _release_abs(git_dir, "HEAD")
    try:
        info = os.lstat(head_path)
    except OSError:
        raise _cfg(
            "release 缺少 .git/HEAD", reason=REASON_RELEASE_BASELINE_MISSING
        ) from None
    if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(info.st_mode):
        raise _cfg(
            "release .git/HEAD 必须是普通文件（拒绝符号链接）",
            reason=REASON_RELEASE_BASELINE_MISSING,
        )
    if info.st_size == 0 or info.st_size > _RELEASE_HEAD_MAX_BYTES:
        raise _cfg(
            "release .git/HEAD 内容形态非法",
            reason=REASON_RELEASE_BASELINE_MISSING,
        )
    try:
        raw = da.read_regular_bytes(head_path)
        text = raw.decode("utf-8").strip()
    except (CommerceOpsError, UnicodeDecodeError):
        raise _cfg(
            "release .git/HEAD 不可读", reason=REASON_RELEASE_BASELINE_MISSING
        ) from None
    if not (_RELEASE_HEAD_SHA_RE.fullmatch(text) or _RELEASE_HEAD_REF_RE.fullmatch(text)):
        raise _cfg(
            "release .git/HEAD 内容形态非法",
            reason=REASON_RELEASE_BASELINE_MISSING,
        )
    lock_path = _release_abs(release_dir, *_RELEASE_REL_LOCK)
    try:
        info = os.lstat(lock_path)
    except OSError:
        raise _cfg(
            "release 缺少 commerce-ops/uv.lock",
            reason=REASON_RELEASE_BASELINE_MISSING,
        ) from None
    if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(info.st_mode):
        raise _cfg(
            "release commerce-ops/uv.lock 必须是普通文件（拒绝符号链接）",
            reason=REASON_RELEASE_BASELINE_MISSING,
        )
    if info.st_size == 0 or info.st_size > _RELEASE_LOCK_MAX_BYTES:
        raise _cfg(
            "release commerce-ops/uv.lock 内容形态非法",
            reason=REASON_RELEASE_BASELINE_MISSING,
        )


def _check_release_layout(release_dir: str) -> None:
    """部署入口对 source release 的完整可迁移性预检（S7-01ag；只读、零写）。

    在任何复制/系统动作之前要求：wrapper（普通文件/可执行/位置无关 shebang）、
    venv python、share/deploy 必需资产、最小 .git/HEAD、commerce-ops/uv.lock
    均存在且安全；旧式绝对 shebang 与缺基线伪 release 受控拒绝。公开信息不含路径。
    """
    if os.path.islink(release_dir):
        raise _cfg("release 目录不得是符号链接", reason=REASON_RELEASE_INVALID)
    if not os.path.isdir(release_dir):
        raise _cfg("release 目录不存在", reason=REASON_RELEASE_INVALID)
    _check_release_wrapper(release_dir)
    _check_release_venv_python(release_dir)
    asset_root = _release_abs(release_dir, *_RELEASE_SHARE_DEPLOY)
    try:
        for name in REQUIRED_ASSETS:
            da.load_asset_bytes(asset_root, name)
    except CommerceOpsError:
        raise _cfg(
            "release 缺少随包部署资产（share/deploy）",
            reason=REASON_RELEASE_INVALID,
        ) from None
    _check_release_baseline(release_dir)


def _copy_release_to_staging(
    release_dir: str, roots: da.DeployRoots, staging: str
) -> None:
    """把源 release 复制到同父目录 staging（保留符号链接，不跟随）。

    复制前执行 ``_check_release_layout``（S7-01ag）：wrapper / venv python /
    share/deploy / .git/HEAD / commerce-ops/uv.lock 必须存在且安全；asset 读取经
    ``deploy_assets`` 读面拒绝符号链接目标。校验失败不产生任何 staging 写入。
    """
    _check_release_layout(release_dir)
    if os.path.exists(staging):
        shutil.rmtree(staging)
    parent = os.path.dirname(staging)
    da.ensure_directory(parent, mode=0o755)
    shutil.copytree(release_dir, staging, symlinks=True)
    # 明确落位关键模式（防源 umask 漂移）
    venv_dir = os.path.join(staging, "venv")
    deploy_dir = os.path.join(staging, *_RELEASE_SHARE_DEPLOY)
    os.chmod(venv_dir, 0o755)
    os.chmod(deploy_dir, 0o755)
    os.chmod(os.path.join(venv_dir, "bin", "commerce-ops"), 0o755)


def _swap_release(release_root: str, staging: str) -> str | None:
    """原子替换 release_root <- staging；返回旧 release 备份路径（无旧则 None）。

    同父目录两次 ``os.rename``：失败时把旧目录换回并清理 staging。
    """
    parent = os.path.dirname(release_root)
    previous = release_root + _RELEASE_PREVIOUS_SUFFIX + "-" + os.path.basename(staging)
    had_previous = os.path.exists(release_root)
    if had_previous:
        os.rename(release_root, previous)
    try:
        os.rename(staging, release_root)
    except OSError:
        if had_previous:
            try:
                os.rename(previous, release_root)
            except OSError:
                pass  # 极窄窗口：上层回滚会尝试恢复
        raise
    if not had_previous:
        return None
    return previous


def _discard_previous(previous: str | None) -> None:
    if previous is not None and os.path.exists(previous):
        shutil.rmtree(previous)


def _release_dir_from_source(source: str) -> str:
    return os.path.realpath(source)


# ---------------------------------------------------------------------------
# 落盘 + systemd 集成 + 失败回滚（apply/update 共用编排）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UnitPriorState:
    exists: bool
    enabled: bool
    active: bool


def _unit_prior_states(ctx: DeployContext) -> Mapping[str, UnitPriorState]:
    result: dict[str, UnitPriorState] = {}
    for role in ROLE_ORDER:
        name = unit_file_name(role)
        result[role] = UnitPriorState(
            exists=ctx.runner.unit_exists(name),
            enabled=ctx.runner.unit_enabled(name),
            active=ctx.runner.unit_active(name),
        )
    return result


def _restore_units(ctx: DeployContext, prior: Mapping[str, UnitPriorState]) -> None:
    """回滚：恢复三单元启用/运行状态到动作前（尽力而为；错误收集）。"""
    failures: list[str] = []
    for role in reversed(ROLE_ORDER):
        name = unit_file_name(role)
        before = prior[role]
        try:
            if before.active:
                ctx.runner.restart_unit(name)
            else:
                ctx.runner.stop_unit(name)
            if not before.enabled:
                ctx.runner.disable_unit(name)
        except CommerceOpsError:
            failures.append(name)
    if failures:
        raise _state(
            "回滚时恢复单元状态未完全成功",
            reason=REASON_ROLLBACK_FAILED,
        )


def _sync_integration_units(ctx: DeployContext, artifacts: RenderedArtifacts) -> None:
    """幂等把单元文件同步到 systemd 集成目录（内容未变时只保证副本存在）。"""
    da.ensure_directory(ctx.systemd_unit_dir, mode=0o755)
    for role in ROLE_ORDER:
        data = artifacts.unit_texts[role].encode("utf-8")
        da.write_atomic_bytes(
            os.path.join(ctx.systemd_unit_dir, unit_file_name(role)),
            data,
            mode=0o644,
        )


def _land_artifacts(
    ctx: DeployContext,
    artifacts: RenderedArtifacts,
) -> None:
    """原子落盘：caddy candidate validate → replace → units（store + systemd 目录）。

    caddy 先经 runner.caddy_validate（candidate 独立文件、同目录），validate 失败
    清理 candidate 并中止（旧配置不动）。
    """
    paths = ctx.paths
    da.ensure_directory(paths.caddy_dir, mode=0o750)
    da.ensure_directory(paths.units_dir, mode=0o750)
    # —— caddy：candidate → validate → 原子 replace ——
    candidate = paths.caddy_candidate
    da.write_atomic_bytes(candidate, artifacts.caddy_text.encode("utf-8"), mode=0o440)
    try:
        ctx.runner.caddy_validate(artifacts.env_cfg.caddy_bin, candidate)
    except CommerceOpsError:
        try:
            os.unlink(candidate)
        except FileNotFoundError:
            pass
        raise
    os.replace(candidate, paths.caddy_file)
    # —— units：config store + systemd 集成目录 ——
    da.ensure_directory(ctx.systemd_unit_dir, mode=0o755)
    for role in ROLE_ORDER:
        text = artifacts.unit_texts[role]
        data = text.encode("utf-8")
        da.write_atomic_bytes(paths.unit_store_file(role), data, mode=0o644)
        da.write_atomic_bytes(
            os.path.join(ctx.systemd_unit_dir, unit_file_name(role)),
            data,
            mode=0o644,
        )


def _integrate_and_record(
    ctx: DeployContext,
    *,
    env_file_bytes: bytes,
    artifacts: RenderedArtifacts,
    prior: Mapping[str, UnitPriorState],
    installed_state: DeployedState,
    updated_from: str | None,
) -> DeployedState:
    """daemon-reload → 逐角色 enable + (active? restart : start) → postflight。

    返回成功后的 applied 状态；任何系统动作失败/冒烟失败都抛受控错误（由调用方
    回滚）。首次未运行（未 active）的服务走 ``start``（不依赖 restart 语义）。
    """
    ctx.runner.daemon_reload()
    for role in ROLE_ORDER:
        name = unit_file_name(role)
        ctx.runner.enable_unit(name)
        if ctx.runner.unit_active(name):
            ctx.runner.restart_unit(name)
        else:
            ctx.runner.start_unit(name)
    # postflight 冒烟：三单元必须 active
    inactive = [
        unit_file_name(role)
        for role in ROLE_ORDER
        if not ctx.runner.unit_active(unit_file_name(role))
    ]
    if inactive:
        raise _state(
            "postflight 冒烟失败：存在未运行的服务单元",
            reason=REASON_POSTFLIGHT_FAILED,
        )
    hashes = config_hashes_of(artifacts, env_file_bytes)
    return installed_state.as_applied(
        applied_at=ctx.now_iso(),
        asset_hashes=artifacts.asset_hashes,
        config_hashes=hashes,
        updated_from=updated_from,
    )


def _rollback(
    ctx: DeployContext,
    snapshot: ConfigSnapshot,
    prior: Mapping[str, UnitPriorState],
    *,
    release_previous: str | None,
    staging: str | None,
    new_release_root_ok: bool,
) -> None:
    """写动作失败回滚：文件快照 →（update）release 换回 → 单元状态恢复。

    全部步骤尽力而为；任何一步失败都抛 ``rollback_failed``（公开信息不含路径）。
    """
    failures: list[str] = []
    try:
        restore_config_snapshot(ctx, snapshot)
        # 原子写入会以 root 创建快照文件；恢复后必须重新落位权限矩阵，
        # 否则 Caddyfile 会回到 root:root 0440，commerce-ops 服务用户无法
        # 读取，导致回滚后 caddy 持续重启并使 8080 入口中断。
        _apply_ownership_rules(ctx, ctx.paths)
    except CommerceOpsError:
        failures.append("config")
    try:
        if staging is not None and os.path.exists(staging):
            shutil.rmtree(staging)
    except OSError:
        failures.append("staging")
    if new_release_root_ok and release_previous is not None:
        try:
            if os.path.exists(ctx.roots.release_root):
                shutil.rmtree(ctx.roots.release_root)
            os.rename(release_previous, ctx.roots.release_root)
        except OSError:
            failures.append("release")
    elif release_previous is not None and os.path.exists(release_previous):
        try:
            shutil.rmtree(release_previous)
        except OSError:
            failures.append("release-cleanup")
    if not failures:
        try:
            ctx.runner.daemon_reload()
            _restore_units(ctx, prior)
        except CommerceOpsError:
            failures.append("units")
    if failures:
        raise _state(
            "回滚未完全成功，请人工核验部署状态",
            reason=REASON_ROLLBACK_FAILED,
        )


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------

def _install_plan_lines(
    ctx: DeployContext,
    *,
    release_source: str | None,
    env_action: str,
    data_action: str,
    no_op: bool,
) -> list[str]:
    lines = [
        "deploy install：",
        "  创建专用服务账号（commerce-ops，nologin）与部署目录/权限矩阵",
        "  原子安装 release（保留符号链接，同目录 staging + rename）",
    ]
    if release_source is not None:
        lines.append(f"  来源：--release-dir（{_describe_source(release_source)}）")
    else:
        lines.append("  来源：沿用已安装 release store")
    lines.append(f"  env 文件：{env_action}")
    lines.append("  CSRF secret：secrets 根受控文件幂等原子 ensure（缺失生成高熵值；已存在且安全不轮换）")
    lines.append(f"  数据根初始化（空根建库；既有 CURRENT no-op）：{data_action}")
    lines.append("  渲染并落盘候选配置（env/单元/Caddyfile；不 enable、不 start、不 reload）")
    lines.append("  记录 installed 版本状态（deployed-version.json）")
    if no_op:
        lines.insert(1, "  检测到同版本已安装且资产/env 一致 → 除幂等目录外跳过写入（no-op）")
    return lines


def _describe_source(release_source: str) -> str:
    base = os.path.basename(release_source)
    return base or "release"


def cmd_install(
    ctx: DeployContext,
    *,
    release_dir: str | None,
    env_file: str | None,
    release_id: str | None,
    app_version: str | None,
    dry_run: bool,
) -> int:
    """deploy install：账号/目录/权限 + release 原子安装 + env + 空根初始化。

    渲染并落盘候选配置与 installed 状态；**不** enable/start/reload（runbook 顺序
    中 user add 先于 apply）。幂等：同 release（资产哈希 + venv CLI + env 内容）
    再次 install → 除目录/账号幂等动作外无写入（no-op）。
    """
    ctx.roots.validate()
    _require_privileged(ctx, dry_run=dry_run)
    paths = ctx.paths
    env_exists = os.path.isfile(paths.env_file)
    state = _load_state(ctx)
    existing_store = os.path.isdir(ctx.release_store)
    if release_dir is not None:
        source = _release_dir_from_source(release_dir)
    elif existing_store:
        source = None  # 沿用已安装 release store，不做二次复制
    else:
        raise _cfg(
            "首次安装需要 --release-dir（含 venv 与 share/deploy 资产）",
            reason=REASON_RELEASE_MISSING,
        )
    source_asset_root = (
        os.path.join(source, *_RELEASE_SHARE_DEPLOY)
        if source is not None
        else ctx.release_store
    )
    # S7-01ag：release 可迁移性预检（只读）必须在任何复制 / 服务账号 / CSRF /
    # 目录等系统动作之前；旧式绝对 shebang / 缺基线伪 release 受控拒绝。
    if source is not None:
        _check_release_layout(source)

    # —— env 决定：既有文件 > --env-file > 模板（--env-file 只允许在文件不存在时）——
    if env_exists:
        current_bytes = da.read_regular_bytes(paths.env_file)
        env_text = current_bytes.decode("utf-8")
        cfg, mapping = parse_env_config(env_text, ctx.roots)
        if env_file is not None:
            provided_bytes = da.read_regular_bytes(env_file)
            if provided_bytes != current_bytes:
                raise _cfg(
                    "env 文件已存在且与 --env-file 不一致（保留既有 env；如需覆盖请先 uninstall）",
                    reason=REASON_ENV_CONFLICT,
                )
        env_action = "已存在，保留"
    elif env_file is not None:
        env_text = da.read_regular_bytes(env_file).decode("utf-8")
        cfg, mapping = parse_env_config(env_text, ctx.roots)
        if (release_id is not None and release_id != cfg.release_id) or (
            app_version is not None and app_version != cfg.app_version
        ):
            raise _cfg(
                "release 标识与 --env-file 内容冲突",
                reason=REASON_ENV_CONFLICT,
            )
        env_action = "写入 --env-file 内容"
    else:
        if release_id is None or app_version is None:
            raise _cfg(
                "首次安装无既有 env：请提供 --env-file 或 --release-id 与 --app-version",
                reason=REASON_RELEASE_TOKENS_REQUIRED,
            )
        template_text = da.load_asset_text(source_asset_root, ASSET_ENV_TEMPLATE)
        env_text = render_env_text(
            template_text, release_id=release_id, app_version=app_version
        )
        cfg, mapping = parse_env_config(env_text, ctx.roots)
        env_action = "由模板渲染占位符后写入"

    # —— 静态 preflight（来源资产 + env；install 不要求 caddy 已安装）——
    report = _preflight_report(ctx, source_asset_root, mapping, include_caddy_bin=False)
    if not report.ok:
        _raise_preflight(report)

    artifacts = render_artifacts(source_asset_root, ctx.roots, cfg, mapping)

    # —— no-op 判定：release store 资产 + venv CLI + env 内容全部一致 ——
    no_op = False
    if state is not None and env_exists and existing_store:
        try:
            current_cli_hash = _cli_hash(ctx, ctx.roots.release_root)
            incoming_root = (
                os.path.realpath(source) if source is not None else ctx.roots.release_root
            )
            incoming_cli_hash = _cli_hash(ctx, incoming_root)
        except CommerceOpsError:
            current_cli_hash = None
            incoming_cli_hash = None
        same_assets = _release_store_matches(ctx, state, artifacts)
        same_env = state.config_hashes.get("env") == da.sha256_hex(
            env_text.encode("utf-8")
        )
        if (
            same_assets
            and same_env
            and state.release_id == cfg.release_id
            and state.app_version == cfg.app_version
            and current_cli_hash is not None
            and incoming_cli_hash is not None
            and current_cli_hash == incoming_cli_hash
        ):
            no_op = True

    for line in _install_plan_lines(
        ctx,
        release_source=source,
        env_action=env_action,
        data_action="创建/复用受管布局并迁移（只读模式）",
        no_op=no_op,
    ):
        _line(ctx, line)
    if dry_run:
        _line(ctx, "-- 结束（dry-run，未执行任何写操作）--")
        return int(0)
    if no_op:
        _line(ctx, "install：同版本已安装且内容一致（no-op，无写入）")
        return int(0)

    # —— 写阶段 ——
    # 先确保专用服务账号/组存在（apply_ownership 需要 root:commerce-ops 中的组），
    # 再对 CSRF secret 做幂等原子 ensure：不安全/写入失败时 fail-closed（不轮换、
    # 不覆盖、不产生备份/系统动作），账号创建幂等无副作用。dry-run 不进入写阶段。
    if not ctx.runner.user_exists(SERVICE_USER):
        ctx.runner.create_service_account(SERVICE_USER, SERVICE_GROUP)
    _ensure_csrf_secret(ctx)
    _ensure_deploy_directories(ctx, create_secrets_container=True)
    staging: str | None = None
    previous: str | None = None
    if release_dir is not None:
        staging = ctx.roots.release_root + _RELEASE_STAGING_SUFFIX + "-" + str(time.time_ns())
        _copy_release_to_staging(source, ctx.roots, staging)
        try:
            previous = _swap_release(ctx.roots.release_root, staging)
        except OSError:
            if os.path.exists(staging):
                shutil.rmtree(staging)
            raise _cfg("release 安装失败", reason=REASON_RELEASE_MISSING) from None
    try:
        if not env_exists:
            da.write_atomic_bytes(paths.env_file, env_text.encode("utf-8"), mode=0o640)
        # —— 数据根初始化（空根建 schema；既有 CURRENT no-op；失败 fail-closed）——
        _initialize_data_root(ctx, cfg)
        # —— 渲染候选配置落盘（env 已落；caddy/units store；不集成 systemd）——
        da.ensure_directory(paths.caddy_dir, mode=0o750)
        da.ensure_directory(paths.units_dir, mode=0o750)
        da.write_atomic_bytes(paths.caddy_file, artifacts.caddy_text.encode("utf-8"), mode=0o440)
        for role in ROLE_ORDER:
            data = artifacts.unit_texts[role].encode("utf-8")
            da.write_atomic_bytes(paths.unit_store_file(role), data, mode=0o644)
        env_file_bytes = da.read_regular_bytes(paths.env_file)
        installed = DeployedState(
            release_id=cfg.release_id,
            app_version=cfg.app_version,
            status="installed",
            pending_reload=False,
            asset_hashes=dict(artifacts.asset_hashes),
            config_hashes=config_hashes_of(artifacts, env_file_bytes),
            installed_at=ctx.now_iso(),
            applied_at=None,
            updated_from=state.updated_from if state is not None else None,
        )
        _write_state(ctx, installed)
        _apply_ownership_rules(ctx, paths)
        _line(ctx, "install：完成（候选配置已落盘；未 enable/start；请继续 user add 与 deploy apply）")
        return int(0)
    except CommerceOpsError:
        # 写入中断：尽力清理半成品 release/文件并上报（无系统单元被改动）
        if previous is not None:
            try:
                if os.path.exists(ctx.roots.release_root):
                    shutil.rmtree(ctx.roots.release_root)
                os.rename(previous, ctx.roots.release_root)
            except OSError:
                pass
            try:
                if os.path.exists(previous):
                    shutil.rmtree(previous)
            except OSError:
                pass
        raise


def _ensure_deploy_directories(ctx: DeployContext, *, create_secrets_container: bool) -> None:
    """创建部署目录（config/caddy/units/backups/data/release 父级；secrets 容器）。"""
    paths = ctx.paths
    da.ensure_directory(paths.config_root, mode=0o750)
    da.ensure_directory(paths.caddy_dir, mode=0o750)
    da.ensure_directory(paths.units_dir, mode=0o750)
    da.ensure_directory(paths.backups_dir, mode=0o750)
    if create_secrets_container:
        secrets_root = ctx.roots.secrets_root
        if not os.path.exists(secrets_root):
            # 0750：root 管理写；组只读遍历（S7-01l 矩阵——专用服务用户必须能
            # 遍历到 secrets_root/credentials/ 才能经只读 Reader 解析凭证）。
            da.ensure_directory(secrets_root, mode=0o750)
    release_parent = os.path.dirname(ctx.roots.release_root)
    if release_parent:
        da.ensure_directory(release_parent, mode=0o755)


def _initialize_data_root(ctx: DeployContext, cfg: EnvConfig) -> None:
    """空数据根初始化（惰性导入 bootstrap；既有 CURRENT no-op；绝不迁移在用数据）。"""
    from commerce_ops.cli import bootstrap
    from commerce_ops.config import RuntimeConfig

    runtime_cfg = RuntimeConfig(data_root=cfg.data_root, secrets_root=cfg.secrets_root)
    bootstrap.initialize_runtime(runtime_cfg)
    ctx.runner.chown_tree(cfg.data_root, owner=SERVICE_USER, group=SERVICE_GROUP)


def _apply_ownership_rules(ctx: DeployContext, paths: DeployPaths) -> None:
    """按 OWNERSHIP_RULES 对本次触及/存在的受管路径做 chown/chmod（root 语义在 runner）。"""
    from commerce_ops.cli.deploy_assets import OWNERSHIP_RULES

    for rule in OWNERSHIP_RULES:
        actual = da.remap_default_path(rule.path, ctx.roots)
        try:
            info = os.stat(actual)
        except OSError:
            continue
        if stat_module.S_ISREG(info.st_mode) or stat_module.S_ISDIR(info.st_mode):
            ctx.runner.apply_ownership(
                actual, owner=rule.owner, group=rule.group, mode=rule.mode
            )


def _ensure_csrf_secret(ctx: DeployContext) -> None:
    """对 ``<secrets_root>/web/csrf.secret`` 执行幂等原子 ensure（S7-01v）。

    - 文件**不存在**：用 Python ``secrets.token_bytes`` 生成高熵值，经同目录
      临时文件 + fsync + rename（``deploy_assets.write_atomic_bytes``）落盘；
      父目录 ``web/`` 以 0750 创建；随后按矩阵校正归属/权限（文件
      root:commerce-ops 0640、目录 root:commerce-ops 0750，root 语义在 runner）。
    - 文件**已存在且安全**（``deploy_assets.check_csrf_secret_file``：非符号链接
      普通文件、长度 ≥ ``CSRF_SECRET_MIN_BYTES``、权限不允许组写/其它读写）：
      **绝不轮换或覆盖**，只做归属/权限矩阵校正。
    - 符号链接 / 目录 / 弱权限 / 过短 / 写入失败一律 fail-closed（稳定
      ``ConfigurationError``，reason 见 ``deploy_assets``；公开信息不回显路径或
      内容）。本函数**从不读取或输出文件内容**。
    """
    path = da.csrf_secret_path(ctx.roots.secrets_root)
    csrf_dir = os.path.dirname(path)
    try:
        da.check_csrf_secret_file(path)
    except ConfigurationError as exc:
        if exc.details.get("reason") != da.REASON_CSRF_SECRET_MISSING:
            raise  # 已存在但不安全：fail-closed，绝不轮换/覆盖
        da.ensure_directory(csrf_dir, mode=0o750)
        data = secrets.token_bytes(da.CSRF_SECRET_GENERATED_BYTES)
        da.write_atomic_bytes(path, data, mode=0o640)
    ctx.runner.apply_ownership(path, owner="root", group=SERVICE_GROUP, mode=0o640)
    ctx.runner.apply_ownership(csrf_dir, owner="root", group=SERVICE_GROUP, mode=0o750)


# ---------------------------------------------------------------------------
# apply / update 共享编排
# ---------------------------------------------------------------------------


def _resolve_apply_inputs(
    ctx: DeployContext,
) -> tuple[DeployedState, EnvConfig, dict[str, str], bytes, RenderedArtifacts]:
    """apply 输入：state + env 文件 + release store 资产渲染；缺失即 fail-closed。"""
    state = _load_state(ctx)
    if state is None:
        raise _cfg("尚未安装（缺少 deployed-version.json；请先 deploy install）", reason=REASON_NOT_INSTALLED)
    cfg, mapping, env_bytes = _read_env_file(ctx)
    if not os.path.isdir(ctx.release_store):
        raise _cfg(
            "release 部署资产缺失（请重新 deploy install/update）",
            reason=REASON_ASSET_ROOT_MISSING,
        )
    artifacts = render_artifacts(ctx.release_store, ctx.roots, cfg, mapping)
    return state, cfg, mapping, env_bytes, artifacts


def _users_gate(ctx: DeployContext, cfg: EnvConfig) -> None:
    """apply/update 前置：users.caddy 必须存在且含至少一条用户行（runbook 顺序）。"""
    if _users_entry_count(cfg.caddy_users_file) < 1:
        raise _cfg(
            "尚未创建启用用户（请先运行 commerce-ops user add 生成 users.caddy）",
            reason=REASON_USERS_MISSING,
        )


def _apply_plan_lines(ctx: DeployContext, *, state: DeployedState, needs_change: bool) -> list[str]:
    lines: list[str] = []
    if not needs_change:
        lines.append("deploy apply：")
        lines.append("  内容与已生效配置一致 → 重新执行 systemd 集成并刷新 applied 状态")
    else:
        lines.append("deploy apply：")
        lines.append("  静态 preflight → caddy validate 候选 → 原子落盘 Caddyfile/单元")
        lines.append("  daemon-reload → enable +（active? restart : start）三单元 → postflight 冒烟")
    lines.append("  记录 applied 版本状态")
    lines.append("  CSRF secret：secrets 根受控文件幂等原子 ensure（缺失生成高熵值；已存在且安全不轮换）")
    if state.pending_reload:
        lines.append("  检测到 pending_reload（外部变更待生效）→ 强制重新集成")
    return lines


def cmd_apply(ctx: DeployContext, *, dry_run: bool) -> int:
    """deploy apply：preflight → 落盘生效配置 → enable+start → postflight。

    相同内容 + 已 applied + 无 pending + 单元运行中 → no-op（无备份/无系统动作）。
    """
    ctx.roots.validate()
    _require_privileged(ctx, dry_run=dry_run)
    state, cfg, mapping, env_bytes, artifacts = _resolve_apply_inputs(ctx)
    report = _preflight_report(ctx, ctx.release_store, mapping, include_caddy_bin=True)
    if not report.ok:
        _raise_preflight(report)
    _users_gate(ctx, cfg)

    files_identical = _files_match_artifacts(ctx, artifacts)
    state_matches = _state_matches_artifacts(state, artifacts, env_bytes)
    needs_change = not (files_identical and state_matches)
    no_op = (
        not needs_change
        and state.status == "applied"
        and not state.pending_reload
        and all(
            ctx.runner.unit_exists(unit_file_name(role))
            and ctx.runner.unit_active(unit_file_name(role))
            for role in ROLE_ORDER
        )
    )

    if no_op:
        if not dry_run:
            # 契约要求：即使配置/运行状态一致（no-op），仍须先对 CSRF secret 做幂等
            # ensure——缺失则重建、不安全则 fail-closed；绝不产生备份/系统动作/配置
            # 写入，绝不轮换安全既有 secret（允许归属/权限矩阵校正）。
            if not ctx.runner.user_exists(SERVICE_USER):
                ctx.runner.create_service_account(SERVICE_USER, SERVICE_GROUP)
            _ensure_csrf_secret(ctx)
        _line(
            ctx,
            "deploy apply：配置与运行状态一致 → no-op"
            "（无配置写入、无系统动作；CSRF secret 已幂等 ensure）",
        )
        if not dry_run:
            return int(0)
        _line(ctx, "-- 结束（dry-run，未执行任何写操作）--")
        return int(0)

    for line in _apply_plan_lines(ctx, state=state, needs_change=needs_change):
        _line(ctx, line)
    if dry_run:
        _line(ctx, "-- 结束（dry-run，未执行任何写操作）--")
        return int(0)

    # CSRF secret 幂等 ensure 先于备份/落盘：失败 fail-closed（配置错误），不产生
    # 备份/回滚噪音。ensure 内 apply_ownership 需要 root:commerce-ops 组已存在，
    # 故先保证专用服务账号（幂等；install 已建时零动作）。
    if not ctx.runner.user_exists(SERVICE_USER):
        ctx.runner.create_service_account(SERVICE_USER, SERVICE_GROUP)
    _ensure_csrf_secret(ctx)
    snapshot = take_config_snapshot(ctx)
    backup_dir = _backup_dir_for(ctx)
    write_backup(ctx, snapshot, backup_dir=backup_dir)
    prior = _unit_prior_states(ctx)
    try:
        if needs_change:
            _land_artifacts(ctx, artifacts)
        else:
            # 内容未变：仍须保证 systemd 目录副本存在并对**当前生效** Caddyfile
            # （含最新 users.caddy import）做一次 caddy validate（README §4）。
            _sync_integration_units(ctx, artifacts)
            ctx.runner.caddy_validate(artifacts.env_cfg.caddy_bin, ctx.paths.caddy_file)
        applied = _integrate_and_record(
            ctx,
            env_file_bytes=env_bytes,
            artifacts=artifacts,
            prior=prior,
            installed_state=state,
            updated_from=None,
        )
        _write_state(ctx, applied)
        _line(ctx, "apply：完成（三单元已 enable 并运行，postflight 通过）")
        return int(0)
    except CommerceOpsError as exc:
        _rollback(ctx, snapshot, prior, release_previous=None, staging=None, new_release_root_ok=False)
        raise _state(
            "apply 失败，已回滚旧配置",
            reason=REASON_APPLY_FAILED,
            details_extra=_cause_reason(exc),
        ) from exc


def _update_plan_lines(ctx: DeployContext, *, release_source: str, env_action: str, no_op: bool) -> list[str]:
    lines: list[str] = []
    if no_op:
        lines.append("deploy update：")
        lines.append("  新 release 与当前 release 完全一致（部署资产 + release 基线 + env token）→ no-op")
    else:
        lines.append("deploy update：")
        lines.append(f"  原子替换 release（来源 {_describe_source(release_source)}；同目录 rename + 回滚指针）")
        lines.append(f"  env：{env_action}")
        lines.append("  渲染配置 → caddy validate → 原子落盘 → daemon-reload → 重启三单元 → postflight")
        lines.append("  失败自动回滚 release 与配置（保留 data/secrets/backups）")
    return lines


def cmd_update(
    ctx: DeployContext,
    *,
    release_dir: str | None,
    release_id: str | None,
    app_version: str | None,
    dry_run: bool,
) -> int:
    """deploy update：原子替换 release + （可选）改写 env token + 重新集成。

    与 apply 不同：update 强制做系统集成（新 release 二进制生效），相同 release 时
    no-op（部署资产 + release 基线 + env token 全部一致才跳过）。
    """
    ctx.roots.validate()
    _require_privileged(ctx, dry_run=dry_run)
    state, cfg, mapping, env_bytes, _ = _resolve_apply_inputs(ctx)
    if release_dir is None:
        raise _cfg("update 需要 --release-dir（新 release 目录）", reason=REASON_RELEASE_MISSING)
    source = _release_dir_from_source(release_dir)
    source_asset_root = os.path.join(source, *_RELEASE_SHARE_DEPLOY)
    # S7-01ag：release 可迁移性预检（只读）先行——任何复制/改写/系统动作之前，
    # 旧式绝对 shebang / 缺基线伪 release 受控拒绝（dry-run 同样拒绝）。
    _check_release_layout(source)

    # —— 新 env token（缺省沿用当前 env；显式值与 env 冲突 fail-closed）——
    new_release_id = release_id or cfg.release_id
    new_app_version = app_version or cfg.app_version
    env_unchanged = new_release_id == cfg.release_id and new_app_version == cfg.app_version
    new_env_text: str | None = None
    if env_unchanged:
        probe_mapping = mapping
        probe_cfg = cfg
    else:
        updated = dict(cfg.as_env_mapping())
        updated["RELEASE_ID"] = new_release_id
        updated["APP_VERSION"] = new_app_version
        probe_mapping = remap_env_mapping(updated, ctx.roots)
        probe_cfg = EnvConfig.parse(probe_mapping)
        new_env_text = canonical_env_text(probe_cfg)
    report = _preflight_report(ctx, source_asset_root, probe_mapping, include_caddy_bin=True)
    if not report.ok:
        _raise_preflight(report)
    _users_gate(ctx, probe_cfg)
    artifacts = render_artifacts(source_asset_root, ctx.roots, probe_cfg, probe_mapping)
    # update 后状态必须携带**新** release 标识（env token 可能已改写）
    update_base = replace(
        state,
        release_id=probe_cfg.release_id,
        app_version=probe_cfg.app_version,
    )

    # —— update no-op：部署资产 + release 基线一致 + env token 不变 ——
    no_op = False
    if env_unchanged and os.path.isdir(ctx.release_store):
        current_baseline = _release_baseline_fingerprint(ctx.roots.release_root)
        incoming_baseline = _release_baseline_fingerprint(os.path.realpath(source))
        same_assets = _release_store_matches(ctx, state, artifacts)
        same_env = state.config_hashes.get("env") == da.sha256_hex(env_bytes)
        if (
            same_assets
            and same_env
            and state.release_id == probe_cfg.release_id
            and state.app_version == probe_cfg.app_version
            and current_baseline is not None
            and incoming_baseline is not None
            and current_baseline == incoming_baseline
        ):
            no_op = True

    for line in _update_plan_lines(ctx, release_source=source, env_action=("保留" if env_unchanged else "改写 RELEASE_ID/APP_VERSION"), no_op=no_op):
        _line(ctx, line)
    if dry_run:
        _line(ctx, "-- 结束（dry-run，未执行任何写操作）--")
        return int(0)
    if no_op:
        _line(ctx, "update：新 release 与当前一致（no-op，无写入与重启）")
        return int(0)

    # —— 写阶段（带完整回滚）——
    snapshot = take_config_snapshot(ctx)
    backup_dir = _backup_dir_for(ctx)
    write_backup(ctx, snapshot, backup_dir=backup_dir)
    prior = _unit_prior_states(ctx)
    staging = ctx.roots.release_root + _RELEASE_STAGING_SUFFIX + "-" + str(time.time_ns())
    previous: str | None = None
    release_swapped = False
    try:
        _copy_release_to_staging(source, ctx.roots, staging)
        previous = _swap_release(ctx.roots.release_root, staging)
        release_swapped = True
        if not env_unchanged:
            assert new_env_text is not None
            da.write_atomic_bytes(ctx.paths.env_file, new_env_text.encode("utf-8"), mode=0o640)
        new_env_bytes = (
            new_env_text.encode("utf-8") if new_env_text is not None else env_bytes
        )
        _land_artifacts(
            ctx,
            artifacts,
        )
        # _land_artifacts 原子写入的文件由 root 创建；更新路径必须像 install
        # 一样重新落位受管所有权，否则 Caddy（commerce-ops 用户）会因
        # Caddyfile 仍为 root:root 0440 而无法读取，导致重启/postflight 失败。
        _apply_ownership_rules(ctx, ctx.paths)
        applied = _integrate_and_record(
            ctx,
            env_file_bytes=new_env_bytes,
            artifacts=artifacts,
            prior=prior,
            installed_state=update_base,
            updated_from=state.release_id,
        )
        _write_state(ctx, applied)
        _discard_previous(previous)
        previous = None
        _line(ctx, "update：完成（新 release 已生效，三单元重启，postflight 通过）")
        return int(0)
    except CommerceOpsError as exc:
        _rollback(
            ctx,
            snapshot,
            prior,
            release_previous=previous,
            staging=staging,
            new_release_root_ok=release_swapped,
        )
        raise _state(
            "update 失败，已回滚旧 release 与配置",
            reason=REASON_UPDATE_FAILED,
            details_extra=_cause_reason(exc),
        ) from exc


def cmd_status(ctx: DeployContext) -> int:
    """deploy status：只读输出版本/单元/配置状态；全部正常返回 0，否则 1。"""
    ctx.roots.validate()
    state = _load_state(ctx)
    if state is None:
        _line(ctx, "状态：未安装（缺少 deployed-version.json；请先 deploy install）")
        return int(1)
    try:
        cfg, _mapping, _bytes = _read_env_file(ctx)
    except CommerceOpsError:
        cfg = None
    release_store_ok = os.path.isdir(ctx.release_store)
    _line(
        ctx,
        f"状态：release_id={state.release_id} app_version={state.app_version}"
        f"（{state.status}）",
    )
    if state.pending_reload:
        _line(ctx, "状态：存在 pending_reload（外部变更待 deploy apply 生效）")
    units_ok = True
    for role in ROLE_ORDER:
        name = unit_file_name(role)
        exists = ctx.runner.unit_exists(name)
        active = ctx.runner.unit_active(name) if exists else False
        if not exists:
            units_ok = False
        if not active:
            units_ok = False
        state_text = "运行中" if active else ("未运行" if exists else "未安装")
        _line(ctx, f"状态：服务 {role}（{name}）：{state_text}")
    _line(ctx, f"状态：release 资产库：{'就绪' if release_store_ok else '缺失'}")
    _line(ctx, f"状态：env 文件：{'可解析' if cfg is not None else '缺失或非法'}")
    if cfg is not None:
        if _users_entry_count(cfg.caddy_users_file) < 1:
            _line(ctx, "状态：尚未创建启用用户（users.caddy 为空/缺失）")
            units_ok = False
    healthy = (
        state.status == "applied"
        and not state.pending_reload
        and units_ok
        and release_store_ok
        and cfg is not None
    )
    _line(ctx, "状态：整体健康" if healthy else "状态：存在异常（详见上）")
    return int(0 if healthy else 1)


def cmd_restart(ctx: DeployContext, *, dry_run: bool) -> int:
    """deploy restart：重启三个受管单元（未运行则 start；未安装报错）。"""
    ctx.roots.validate()
    _require_privileged(ctx, dry_run=dry_run)
    installed = _require_unit_names_installed(ctx)
    if not installed:
        raise _state(
            "未安装任何服务单元（请先 deploy install 与 deploy apply）",
            reason=REASON_UNIT_MISSING,
        )
    _line(ctx, "deploy restart：")
    for role in ROLE_ORDER:
        name = unit_file_name(role)
        if ctx.runner.unit_active(name):
            _line(ctx, f"  重启 {name}（运行中）")
        else:
            _line(ctx, f"  启动 {name}（未运行）")
    if dry_run:
        _line(ctx, "-- 结束（dry-run，未执行任何写操作）--")
        return int(0)
    for role in ROLE_ORDER:
        name = unit_file_name(role)
        if ctx.runner.unit_active(name):
            ctx.runner.restart_unit(name)
        else:
            ctx.runner.start_unit(name)
    inactive = [
        unit_file_name(role)
        for role in ROLE_ORDER
        if not ctx.runner.unit_active(unit_file_name(role))
    ]
    if inactive:
        raise _state("restart 后冒烟失败：存在未运行的服务单元", reason=REASON_POSTFLIGHT_FAILED)
    _line(ctx, "restart：完成（三单元运行中）")
    return int(0)


def cmd_logs(
    ctx: DeployContext, *, role: str, tail: int, follow: bool
) -> int:
    """deploy logs：输出指定服务单元的日志（tail 行 / --follow 流式）。"""
    if role not in ROLE_ORDER:
        raise _cfg("未知服务角色", reason=REASON_INVALID_ARGUMENT)
    name = unit_file_name(role)
    for line in ctx.runner.read_logs(name, tail=tail, follow=follow):
        ctx.out.write(line + "\n")
        ctx.out.flush()
    return int(0)


def cmd_doctor(ctx: DeployContext) -> int:
    """deploy doctor：只读全面健康检查；逐项输出 ``[ok]/[fail]``，异常返回 1。

    任何单项失败不抛异常（doctor 收集式语义）；只读，不要求 root。
    """
    ctx.roots.validate()
    items: list[tuple[str, bool, str]] = []

    def add(item_id: str, ok: bool, message: str) -> None:
        items.append((item_id, ok, message))

    state: DeployedState | None = None
    try:
        state = _load_state(ctx)
        add("state_valid", state is not None, "版本状态文件有效" if state is not None else "版本状态缺失（未 install）")
    except CommerceOpsError:
        add("state_valid", False, "版本状态文件缺失或非法")

    cfg: EnvConfig | None = None
    mapping: dict[str, str] = {}
    env_bytes: bytes | None = None
    try:
        if os.path.isfile(ctx.paths.env_file):
            cfg, mapping, env_bytes = _read_env_file(ctx)
            add("env_valid", True, "env 文件存在且可解析")
        else:
            add("env_valid", False, "env 文件缺失（未 install）")
    except CommerceOpsError:
        add("env_valid", False, "env 文件存在但非法")

    try:
        ctx.roots.validate()
        add("roots_valid", True, "部署根目录布局合法")
    except CommerceOpsError:
        add("roots_valid", False, "部署根目录布局非法（等值/嵌套/别名）")

    if os.path.isdir(ctx.release_store):
        if cfg is not None and mapping:
            report = _preflight_report(ctx, ctx.release_store, mapping, include_caddy_bin=True)
            if report.ok:
                add("assets_preflight", True, "部署资产/渲染/preflight 全绿")
            else:
                add(
                    "assets_preflight",
                    False,
                    "preflight 存在失败项：" + "、".join(item.id for item in report.failed),
                )
        else:
            add("assets_preflight", False, "env 非法，无法执行 preflight")
    else:
        add("assets_preflight", False, "release 资产库缺失")

    cli_path = ctx.release_cli
    if os.path.isfile(cli_path) and os.access(cli_path, os.X_OK):
        add("release_cli", True, "release venv CLI 存在且可执行")
    else:
        add("release_cli", False, "release venv CLI 缺失")

    # S7-01ag：已安装 release 的可迁移布局/基线（wrapper/venv python/资产/
    # .git/HEAD/uv.lock；旧式绝对 shebang 或缺基线伪 release 判 fail）
    if os.path.isdir(ctx.roots.release_root):
        try:
            _check_release_layout(ctx.roots.release_root)
            add(
                "release_layout",
                True,
                "release 可迁移布局与基线完整（wrapper/venv python/资产/.git/HEAD/uv.lock）",
            )
        except CommerceOpsError:
            add(
                "release_layout",
                False,
                "release 可迁移布局/基线不完整（旧式绝对 shebang 或缺基线伪 release）",
            )
    else:
        add("release_layout", False, "release 缺失")

    drift = False
    if state is not None and cfg is not None and os.path.isdir(ctx.release_store):
        artifacts = render_artifacts(ctx.release_store, ctx.roots, cfg, mapping)
        if not _files_match_artifacts(ctx, artifacts):
            drift = True
        if not _state_matches_artifacts(state, artifacts, env_bytes or b""):
            drift = True
        add("config_drift", not drift, "落盘配置与渲染一致" if not drift else "落盘配置与渲染存在漂移（待 apply）")
    else:
        add("config_drift", False, "缺少状态/env/资产，无法比对配置漂移")

    if cfg is not None:
        count = _users_entry_count(cfg.caddy_users_file)
        add("users_gate", count >= 1, "已存在启用用户" if count >= 1 else "缺少启用用户（先 user add）")
    else:
        add("users_gate", False, "env 非法，无法定位用户文件")

    all_installed = all(ctx.runner.unit_exists(unit_file_name(role)) for role in ROLE_ORDER)
    all_active = all(ctx.runner.unit_active(unit_file_name(role)) for role in ROLE_ORDER)
    add("units_present", all_installed, "三服务单元已安装" if all_installed else "存在未安装的服务单元")
    add("units_active", all_active, "三服务单元运行中" if all_active else "存在未运行的服务单元")

    for item_id, ok, message in items:
        _line(ctx, f"[{'ok' if ok else 'fail'}] {item_id}：{message}")
    failed = [item_id for item_id, ok, _message in items if not ok]
    if failed:
        _line(ctx, "doctor：发现 " + str(len(failed)) + " 项异常（exit 1）")
        return int(1)
    _line(ctx, "doctor：全部检查通过（exit 0）")
    return int(0)


def cmd_uninstall(ctx: DeployContext, *, dry_run: bool) -> int:
    """deploy uninstall：停止并移除受管服务与配置/release；**保留** data/secrets/backups。

    绝无 purge：只删除本模块受管文件（env/Caddyfile/单元/版本状态）与 release 根，
    并把 systemd 集成副本/启用状态一并撤除；data 根、secrets 根、backups 目录内容
    一律不触碰。
    """
    ctx.roots.validate()
    _require_privileged(ctx, dry_run=dry_run)
    paths = ctx.paths
    _line(ctx, "deploy uninstall：")
    for role in ROLE_ORDER:
        _line(ctx, f"  stop+disable {unit_file_name(role)}（如存在）")
    _line(ctx, "  移除受管配置（env/Caddyfile/单元 store/版本状态）与 systemd 集成副本")
    _line(ctx, "  移除 release 程序目录")
    _line(ctx, "  保留：data 根 / secrets 根 / backups 目录（绝无 purge）")
    if dry_run:
        _line(ctx, "-- 结束（dry-run，未执行任何写操作）--")
        return int(0)
    prior = _unit_prior_states(ctx)
    for role in ROLE_ORDER:
        name = unit_file_name(role)
        try:
            if ctx.runner.unit_active(name):
                ctx.runner.stop_unit(name)
            if ctx.runner.unit_enabled(name):
                ctx.runner.disable_unit(name)
        except CommerceOpsError:
            pass  # 单元状态清理尽力而为；文件移除继续
    try:
        ctx.runner.daemon_reload()
    except CommerceOpsError:
        pass
    _remove_managed_files(ctx)
    try:
        if os.path.exists(ctx.roots.release_root):
            shutil.rmtree(ctx.roots.release_root)
    except OSError:
        raise _cfg("移除 release 程序目录失败", reason=REASON_SYSTEM_ACTION_FAILED) from None
    _prune_empty_dirs(ctx)
    _line(ctx, "uninstall：完成（data/secrets/backups 已保留）")
    return int(0)


def _remove_managed_files(ctx: DeployContext) -> None:
    """删除受管文件（幂等）；拒绝经符号链接路径删除。"""
    paths = ctx.paths
    targets = [
        paths.env_file,
        paths.caddy_file,
        paths.caddy_candidate,
        paths.state_file,
    ]
    for role in ROLE_ORDER:
        targets.append(paths.unit_store_file(role))
        targets.append(os.path.join(ctx.systemd_unit_dir, unit_file_name(role)))
    for target in targets:
        try:
            da.read_regular_bytes(target)  # 只读面校验（拒绝符号链接/目录）
        except CommerceOpsError:
            continue
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass


def _prune_empty_dirs(ctx: DeployContext) -> None:
    """删除本模块创建、现已为空的受管子目录（caddy/units）；不触碰 backups/secrets。"""
    for directory in (ctx.paths.units_dir, ctx.paths.caddy_dir):
        try:
            entries = os.listdir(directory)
        except FileNotFoundError:
            continue
        if not entries:
            try:
                os.rmdir(directory)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# CLI 接线（不修改 main.py；经 Registrar 注册一条 deploy Command）
# ---------------------------------------------------------------------------


def _add_common_verb_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印计划动作，不执行任何写操作与系统命令、不要求 root",
    )


def _configure_deploy_parser(subparser: argparse.ArgumentParser) -> None:
    verbs = subparser.add_subparsers(dest="verb", metavar="VERB", title="生命周期动词")
    install = verbs.add_parser(
        "install",
        help="首次安装：账号/目录权限、release 原子安装、env 落盘、数据根初始化、候选配置",
    )
    install.add_argument("--release-dir", metavar="DIR", help="待安装 release 目录（含 venv 与 share/deploy）")
    install.add_argument("--env-file", metavar="FILE", help="管理员提供的完整 env 覆盖文件（仅 env 不存在时写入）")
    install.add_argument("--release-id", metavar="ID", help="发布标识（首次安装且无 env 时必填）")
    install.add_argument("--app-version", metavar="VERSION", help="应用版本（首次安装且无 env 时必填）")
    _add_common_verb_args(install)

    apply_ = verbs.add_parser("apply", help="preflight → 落盘生效配置 → enable+start → postflight（幂等 no-op）")
    _add_common_verb_args(apply_)

    status = verbs.add_parser("status", help="只读输出版本/服务单元/配置状态")
    verbs.add_parser("doctor", help="只读全面健康检查（[ok]/[fail] 逐项）")

    restart = verbs.add_parser("restart", help="重启三服务单元（未运行则启动）")
    _add_common_verb_args(restart)

    logs = verbs.add_parser("logs", help="查看服务单元日志")
    logs.add_argument("role", choices=list(ROLE_ORDER), help="服务角色（web/worker/caddy）")
    logs.add_argument("--tail", type=int, default=100, help="显示末尾行数（默认 100）")
    logs.add_argument("--follow", "-f", action="store_true", help="持续跟随日志输出")

    update = verbs.add_parser("update", help="原子替换 release 并重新集成（失败自动回滚）")
    update.add_argument("--release-dir", required=True, metavar="DIR", help="新 release 目录（含 venv 与 share/deploy）")
    update.add_argument("--release-id", metavar="ID", help="新发布标识（缺省沿用当前 env）")
    update.add_argument("--app-version", metavar="VERSION", help="新应用版本（缺省沿用当前 env）")
    _add_common_verb_args(update)

    uninstall = verbs.add_parser(
        "uninstall",
        help="移除程序与受管配置（保留 data/secrets/backups；绝无 purge）",
    )
    _add_common_verb_args(uninstall)


def _verb_handler(ctx_factory: Callable[[], DeployContext]) -> Callable[[argparse.Namespace], int]:
    def handle(namespace: argparse.Namespace) -> int:
        verb = getattr(namespace, "verb", None)
        ctx = ctx_factory()
        if verb is None:
            ctx.out.write("deploy：请指定生命周期动词（install/apply/status/restart/logs/update/doctor/uninstall）。\n")
            return int(2)
        dry_run = bool(getattr(namespace, "dry_run", False))
        if verb == "install":
            return cmd_install(
                ctx,
                release_dir=getattr(namespace, "release_dir", None),
                env_file=getattr(namespace, "env_file", None),
                release_id=getattr(namespace, "release_id", None),
                app_version=getattr(namespace, "app_version", None),
                dry_run=dry_run,
            )
        if verb == "apply":
            return cmd_apply(ctx, dry_run=dry_run)
        if verb == "status":
            return cmd_status(ctx)
        if verb == "restart":
            return cmd_restart(ctx, dry_run=dry_run)
        if verb == "logs":
            tail = int(getattr(namespace, "tail", 100))
            follow = bool(getattr(namespace, "follow", False))
            return cmd_logs(ctx, role=namespace.role, tail=tail, follow=follow)
        if verb == "update":
            return cmd_update(
                ctx,
                release_dir=getattr(namespace, "release_dir", None),
                release_id=getattr(namespace, "release_id", None),
                app_version=getattr(namespace, "app_version", None),
                dry_run=dry_run,
            )
        if verb == "doctor":
            return cmd_doctor(ctx)
        if verb == "uninstall":
            return cmd_uninstall(ctx, dry_run=dry_run)
        raise _cfg("未知 deploy 动词", reason=REASON_UNSUPPORTED_VERB)

    return handle


def _resolve_roots(prefix: str | None) -> da.DeployRoots:
    """roots 解析：显式 prefix 优先；否则读 ``COMMERCE_OPS_DEPLOY_PREFIX``；再回生产默认。"""
    effective = prefix
    if effective is None:
        effective = os.environ.get(ENV_PREFIX)
    if effective:
        return da.DeployRoots.from_prefix(effective)
    return da.DeployRoots.production()


def make_deploy_command(
    *,
    runner: DeployRunner | None = None,
    prefix: str | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    roots_factory: Callable[[str | None], da.DeployRoots] = _resolve_roots,
) -> Command:
    """构造可注册进统一 CLI 的 ``deploy`` Command。

    - ``runner=None`` 时在分派时构造生产 ``CommandRunner``（测试必须显式注入替身，
      生产 CommandRunner 的写动作自带 root 门禁）。
    - ``prefix`` 提供测试前缀（覆盖环境变量）；None 时按环境/生产默认解析。
    - 输出/错误通道可注入（缺省进程 stdout/stderr）。
    """

    def factory() -> DeployContext:
        effective_runner = runner if runner is not None else CommandRunner()
        roots = roots_factory(prefix)
        return DeployContext(
            roots=roots,
            runner=effective_runner,  # type: ignore[arg-type]
            out=out if out is not None else sys.stdout,
            err=err if err is not None else sys.stderr,
        )

    return Command(
        name="deploy",
        help="部署生命周期：install/apply/status/restart/logs/update/doctor/uninstall",
        description="部署生命周期命令族（S7-01A7）。写动词需 root 且仅操作部署根；--dry-run 只预览。",
        handler=_verb_handler(factory),
        configure=_configure_deploy_parser,
    )


def register_deploy(registrar: Registrar, **kwargs: Any) -> Registrar:
    """把 ``deploy`` Command 注册进给定 Registrar（``main.py`` 接线入口）。"""
    registrar.register(make_deploy_command(**kwargs))
    return registrar


deploy_command = make_deploy_command
"""便捷别名（幂等；每次构造新 Command，注册前调用）。"""


__all__ = [
    "LIFECYCLE_VERBS",
    "ROLE_ORDER",
    "STATE_SCHEMA_VERSION",
    "ENV_PREFIX",
    "ENV_SYSTEMCTL",
    "REASON_ROOT_REQUIRED",
    "REASON_RELEASE_LEGACY_SHEBANG",
    "REASON_RELEASE_VENV_INVALID",
    "REASON_RELEASE_BASELINE_MISSING",
    "DeployedState",
    "DeployContext",
    "DeployPaths",
    "DeployRunner",
    "CommandRunner",
    "RenderedArtifacts",
    "ConfigSnapshot",
    "cmd_install",
    "cmd_apply",
    "cmd_status",
    "cmd_restart",
    "cmd_logs",
    "cmd_update",
    "cmd_doctor",
    "cmd_uninstall",
    "make_deploy_command",
    "register_deploy",
    "deploy_command",
    "canonical_env_text",
    "render_env_text",
    "parse_env_config",
    "remap_env_mapping",
    "unit_file_name",
    "render_artifacts",
    "config_hashes_of",
    "take_config_snapshot",
    "restore_config_snapshot",
    "write_backup",
    "REASON_PREFLIGHT_FAILED",
]
