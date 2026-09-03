"""统一数据根运行时配置（S1-01，V2 设计 4.2 / 16.2）。

规则：

- 数据根配置只有一个校验/规范化来源：``RuntimeConfig.__post_init__``。无论是
  ``RuntimeConfig(...)`` 直接构造还是 ``RuntimeConfig.from_env()`` 解析，都必须通过
  同一套**词法**校验（无文件系统副作用：不创建目录、不读取目录内容、不解析符号链接、
  不做存在性检查）。
- fail-closed：缺失 / 空值 / 非字符串 / 非绝对路径 / 含控制字符 / 两值相同 /
  两值相互嵌套（词法前缀关系）都抛 ``ConfigurationError``（``configuration_error``）。
- ``from_env`` **只解析** ``COMMERCE_OPS_DATA_ROOT`` 与 ``COMMERCE_OPS_SECRETS_ROOT``
  两个环境变量并负责"缺失"检查，其余校验全部委托给 ``__post_init__``，不产生两套
  漂移规则；其余环境变量一律忽略。
- 公开错误信息不含路径值（只含配置键名与稳定 reason token），避免泄漏路径/秘密。
- 运行时模式默认 ``MAINTENANCE_READ_ONLY``（新系统首启固定只读；V2 17.3）。
  ``RuntimeConfig`` **不解析任何模式环境变量**：``write_enabled`` 只能由 S1-05
  的 Admin 持久化门禁显式进入，服务重启不能绕过。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePath

from .application.contracts.errors import ConfigurationError

ENV_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
ENV_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

# 配置失败 details 的稳定 reason token（冻结；新增须 Codex 审核）。
REASON_MISSING = "missing"
REASON_EMPTY = "empty"
REASON_NOT_ABSOLUTE = "not_absolute"
REASON_INVALID = "invalid"
REASON_IDENTICAL = "identical"
REASON_NESTED = "nested"


class RuntimeMode(StrEnum):
    """进程运行时模式。

    ``MAINTENANCE_READ_ONLY`` 是唯一默认与首启模式；``WRITE_ENABLED`` 仅为 S1-05
    Admin 持久门禁预留，**不得**由环境变量或任意代码路径静默开启。
    """

    MAINTENANCE_READ_ONLY = "maintenance_read_only"
    WRITE_ENABLED = "write_enabled"


DEFAULT_RUNTIME_MODE = RuntimeMode.MAINTENANCE_READ_ONLY


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    """不可变数据根配置（路径以规范化绝对字符串保存，repr 隐藏路径）。

    任何构造路径（直接构造或 ``from_env``）都经 ``__post_init__`` 执行同一套
    词法校验与规范化；不触碰文件系统。
    """

    data_root: str = field(repr=False)
    secrets_root: str = field(repr=False)
    runtime_mode: RuntimeMode = DEFAULT_RUNTIME_MODE

    def __post_init__(self) -> None:
        if not isinstance(self.runtime_mode, RuntimeMode):
            raise ConfigurationError(
                "runtime_mode must be a RuntimeMode member",
                details={"field": "runtime_mode", "reason": "invalid"},
            )
        data_root = _parse_root(self.data_root, label=ENV_DATA_ROOT)
        secrets_root = _parse_root(self.secrets_root, label=ENV_SECRETS_ROOT)
        _reject_overlap(data_root, secrets_root)
        object.__setattr__(self, "data_root", data_root)
        object.__setattr__(self, "secrets_root", secrets_root)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "RuntimeConfig":
        """从环境变量解析数据根。

        只负责读取两个环境变量并检查"缺失"；值校验/规范化/相同与嵌套检查全部由
        ``__post_init__`` 统一完成，避免两套规则漂移。
        """
        env: Mapping[str, object] = os.environ if environ is None else environ
        missing = [
            var
            for var in (ENV_DATA_ROOT, ENV_SECRETS_ROOT)
            if var not in env or env.get(var) is None
        ]
        if missing:
            raise ConfigurationError(
                "required environment variables are missing: " + ", ".join(sorted(missing)),
                details={"variables": sorted(missing), "reason": REASON_MISSING},
            )
        return cls(
            data_root=env[ENV_DATA_ROOT],
            secrets_root=env[ENV_SECRETS_ROOT],
        )

    @property
    def data_root_path(self) -> PurePath:
        """纯词法路径视图（不触文件系统；真实 IO 由 S1-03 起负责）。"""
        return PurePath(self.data_root)

    @property
    def secrets_root_path(self) -> PurePath:
        return PurePath(self.secrets_root)


def _parse_root(raw: object, *, label: str) -> str:
    """词法校验并规范化单个根（不触碰文件系统）。失败信息不含路径值。"""
    if not isinstance(raw, str):
        raise ConfigurationError(
            f"{label} must be a string",
            details={"field": label, "reason": REASON_INVALID},
        )
    stripped = raw.strip()
    if not stripped:
        raise ConfigurationError(
            f"{label} must not be empty",
            details={"field": label, "reason": REASON_EMPTY},
        )
    if "\x00" in stripped or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        raise ConfigurationError(
            f"{label} must not contain control characters",
            details={"field": label, "reason": REASON_INVALID},
        )
    if not os.path.isabs(stripped):
        raise ConfigurationError(
            f"{label} must be an absolute path",
            details={"field": label, "reason": REASON_NOT_ABSOLUTE},
        )
    return os.path.normpath(stripped)


def _reject_overlap(data_root: str, secrets_root: str) -> None:
    if data_root == secrets_root:
        raise ConfigurationError(
            f"{ENV_DATA_ROOT} and {ENV_SECRETS_ROOT} must point to different directories",
            details={
                "fields": [ENV_DATA_ROOT, ENV_SECRETS_ROOT],
                "reason": REASON_IDENTICAL,
            },
        )
    common = os.path.commonpath([data_root, secrets_root])
    if common == data_root or common == secrets_root:
        raise ConfigurationError(
            f"{ENV_DATA_ROOT} and {ENV_SECRETS_ROOT} must not be nested inside each other",
            details={
                "fields": [ENV_DATA_ROOT, ENV_SECRETS_ROOT],
                "reason": REASON_NESTED,
            },
        )
