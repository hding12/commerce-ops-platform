"""``commerce_ops.cli.backup`` —— S7-02 离线维护 CLI 叶：一致性备份 create / verify。

角色与接线（不注册 ``main.py``；由最终 registrar 接线）：

- 本模块提供统一 ``commerce-ops`` 的 ``backup`` 命令族（``create`` / ``verify``
  两个子动作）的**参数定义**（``configure``）与**分派**（``dispatch``）。registrar
  以 ``functools.partial(dispatch, create_service=<服务实例>)`` 绑定运行态服务后
  注册为 ``Command(name=NAME, help=HELP, handler=..., configure=configure)``。
- ``dispatch`` 的可选关键字 ``create_service`` 只用于 ``create`` 动作：对象须满足
  既有 ``BackupCreateService.create(context, *, backup_dir, backup_id, occurred_at,
  event_id)`` 调用面（真实对象由组合根/registrar 按既有 DataPaths/门禁/锁/审计装配）。
  ``verify`` 动作不需要任何注入依赖（纯只读调用既有 ``verify_backup``）。
- 本模块**不读取任何环境变量**（无 RuntimeConfig / ``COMMERCE_OPS_*``）；所有源/
  备份路径由调用方显式给出并经本模块做词法绝对路径校验；Admin ExecutionContext
  由本模块显式构造（``actor`` 可经 ``--actor`` 覆盖），不扩大维护 allowlist
  （``system.backup`` 等门禁语义由 Application 服务裁决）。

行为与输出合同（冻结；修改须 Codex 审核）：

- stdout 只输出**一行** UTF-8 canonical JSON（紧凑、键排序、ASCII 转义、尾随
  换行）；成功负载不含任何路径/正文/正文哈希对应内容。
  - ``create``：``{"schema_version":1,"kind":"commerce-ops-backup-create",
    "status":<created|idempotent_noop>,"backup_id":...,"manifest_sha256":...,
    "verify_report_sha256":...}``；
  - ``verify``：``{"schema_version":1,"kind":"commerce-ops-backup-verify",
    "status":"verified","backup_id":...,"manifest_sha256":...,"files":{...},
    "references":{...},"verify_report_sha256":...}``。
- 受控失败同样向 stdout 输出一行错误 JSON
  ``{"code":<稳定机器码>,"message":<安全公开消息>,"reason":<稳定 token>}``；
  message 只取异常公开面，绝不回显路径/正文/异常 repr/traceback。
- 退出码（与统一 CLI 冻结面一致，见 ``cli/_errors.py`` 的 ``ExitCode``）：
  ``0``=成功（含幂等 ``idempotent_noop``/已成功 verify）；``1``=受控业务/运行态
  错误（冲突、损坏、静止点前置等）；``2``=argparse 用法错误（由解析层处理）；
  ``3``=配置/参数语义错误（路径非绝对、occurred_at 非法、依赖未接线等）；
  ``130``/``143``=信号（不在此处理）。

依赖纪律：``occurred_at`` 解析要求带时区 ISO-8601（naive 拒绝）；``--event-id``
  /``--occurred-at`` 缺省时按本次尝试生成（审计为追加式，每次尝试须新 event id；
  幂等重放请显式传相同 ``--occurred-at``，event id 仍建议每次新值）。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import sys
from typing import Any, Final

# 只导入纯合同层（无基础设施/文件/网络副作用）。
from commerce_ops.application.contracts import (
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
)

#: 统一命令族名（registrar 注册的 Command.name）。
NAME: Final[str] = "backup"
HELP: Final[str] = "V2 一致备份（create / verify；显式路径，CLI Admin）"

_SCHEMA_VERSION: Final[int] = 1
_KIND_CREATE: Final[str] = "commerce-ops-backup-create"
_KIND_VERIFY: Final[str] = "commerce-ops-backup-verify"

ACTION_CREATE: Final[str] = "create"
ACTION_VERIFY: Final[str] = "verify"
_ACTION_DEST: Final[str] = "backup_action"

#: 冻结退出码（与 ``cli/_errors.ExitCode`` 同值；避免叶模块导入 cli 包造成
#: registrar 与叶之间的循环导入）。
EXIT_OK: Final[int] = 0
EXIT_ERROR: Final[int] = 1
EXIT_CONFIGURATION: Final[int] = 3

DEFAULT_ACTOR: Final[str] = "admin:cli"

_CODE_CONFIGURATION: Final[str] = "configuration_error"
_CODE_INTERNAL: Final[str] = "internal_error"

_MSG_INTERNAL: Final[str] = "发生未预期的内部错误。"
_REASON_TOKEN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")


def _is_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 64
        and all(ch in _REASON_TOKEN_CHARS for ch in value)
    )


# ---------------------------------------------------------------------------
# canonical 单行输出
# ---------------------------------------------------------------------------


def _emit_json(payload: object) -> None:
    text = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    sys.stdout.write(text)
    sys.stdout.write("\n")
    sys.stdout.flush()


def _error_payload(code: str, message: str, reason: str) -> dict[str, str]:
    return {"code": code, "message": message, "reason": reason}


def _reason_of(exc: BaseException, fallback: str) -> str:
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        reason = details.get("reason")
        if _is_token(reason):
            return str(reason)
    return fallback


def _public_code_of(exc: BaseException) -> str:
    code = getattr(exc, "public_code", None)
    if isinstance(code, str) and code:
        return code
    return _CODE_INTERNAL


def _exit_for(exc: BaseException) -> int:
    return EXIT_CONFIGURATION if _public_code_of(exc) == _CODE_CONFIGURATION else EXIT_ERROR


# ---------------------------------------------------------------------------
# 词法校验与上下文（零文件系统 IO）
# ---------------------------------------------------------------------------


def _require_absolute(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(
            "参数缺失或为空", details={"field": field, "reason": "invalid_value"}
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ConfigurationError(
            "参数含非法控制字符", details={"field": field, "reason": "invalid_value"}
        )
    if not os.path.isabs(value):
        raise ConfigurationError(
            "路径参数必须是绝对路径", details={"field": field, "reason": "not_absolute"}
        )
    return os.path.normpath(value)


def _parse_occurred_at(value: str | None) -> _dt.datetime:
    """带时区 ISO-8601 → UTC aware datetime；非法/naive 一律配置错误（3）。"""
    if value is None:
        return _dt.datetime.now(_dt.timezone.utc)
    try:
        parsed = _dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ConfigurationError(
            "occurred_at 必须是合法 ISO-8601 时间",
            details={"field": "occurred_at", "reason": "invalid_occurred_at"},
        ) from None
    if parsed.tzinfo is None:
        raise ConfigurationError(
            "occurred_at 必须带时区（不允许 naive 时间）",
            details={"field": "occurred_at", "reason": "naive_occurred_at"},
        ) from None
    return parsed.astimezone(_dt.timezone.utc)


def _event_id_default(prefix: str, occurred_at: _dt.datetime) -> str:
    """按本次尝试生成唯一审计 event id（无空白/控制字符）。"""
    stamp = occurred_at.strftime("%Y%m%dT%H%M%S%f") + "Z"
    return f"cli-{prefix}:{stamp}"


def _admin_context(actor: str) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
    )


# ---------------------------------------------------------------------------
# 参数定义（registrar 在 Command.configure 中调用）
# ---------------------------------------------------------------------------


def configure(subparser: Any) -> None:
    """为 ``backup`` 命令添加 create/verify 子动作与参数（argparse 嵌套）。"""
    actions = subparser.add_subparsers(
        dest=_ACTION_DEST, required=True, metavar="ACTION"
    )
    create_p = actions.add_parser(
        ACTION_CREATE,
        help="一致备份到显式备份根（写屏障内快照 + manifest + 自动 verify）",
    )
    create_p.add_argument("--backup-dir", required=True,
                          help="显式备份根（绝对路径；将创建 <backup-dir>/<backup-id>）")
    create_p.add_argument("--backup-id", required=True, help="本次备份标识（合法 token）")
    create_p.add_argument("--occurred-at", default=None,
                          help="ISO-8601 带时区时间（缺省=当前 UTC 时刻）")
    create_p.add_argument("--event-id", default=None,
                          help="审计 event id（每次尝试须新值；缺省自动生成）")
    create_p.add_argument("--actor", default=DEFAULT_ACTOR, help="执行身份（默认 admin:cli）")

    verify_p = actions.add_parser(
        ACTION_VERIFY, help="只读校验一份正式备份（纯只读、幂等、零写）"
    )
    verify_p.add_argument("--backup-root", required=True,
                          help="正式备份目录（绝对路径；目录名须等于 backup_id）")


# ---------------------------------------------------------------------------
# 各动作实现
# ---------------------------------------------------------------------------


def _handle_create(ns: Any, *, create_service: Any) -> int:
    if create_service is None:
        raise ConfigurationError(
            "备份创建服务未接线", details={"reason": "dependency_unavailable"}
        )
    backup_dir = _require_absolute(ns.backup_dir, field="backup_dir")
    backup_id = ns.backup_id
    if not isinstance(backup_id, str) or not backup_id.strip():
        raise ConfigurationError(
            "backup_id 缺失或为空", details={"field": "backup_id", "reason": "invalid_value"}
        )
    occurred_at = _parse_occurred_at(ns.occurred_at)
    event_id = ns.event_id if ns.event_id is not None else _event_id_default("backup-create", occurred_at)
    result = create_service.create(
        _admin_context(ns.actor),
        backup_dir=backup_dir,
        backup_id=backup_id,
        occurred_at=occurred_at,
        event_id=event_id,
    )
    _emit_json(
        {
            "schema_version": _SCHEMA_VERSION,
            "kind": _KIND_CREATE,
            "status": result.status,
            "backup_id": result.backup_id,
            "manifest_sha256": result.manifest_sha256,
            "verify_report_sha256": result.verify_report_sha256,
        }
    )
    return EXIT_OK


def _handle_verify(ns: Any) -> int:
    backup_root = _require_absolute(ns.backup_root, field="backup_root")
    # 惰性导入：verify 内核会带入 infrastructure 只读依赖，仅在实际校验时加载。
    from commerce_ops.application.backup import sha256_hex, verify_backup

    report = verify_backup(backup_root)
    _emit_json(
        {
            "schema_version": _SCHEMA_VERSION,
            "kind": _KIND_VERIFY,
            "status": "verified",
            "backup_id": report.backup_id,
            "manifest_sha256": report.manifest_sha256,
            "files": {
                "expected": report.files_expected,
                "checked": report.files_checked,
                "bytes": report.files_bytes,
            },
            "references": {
                "revisions": report.references_revisions,
                "blobs": report.references_blobs,
            },
            "verify_report_sha256": sha256_hex(report.canonical_bytes),
        }
    )
    return EXIT_OK


# ---------------------------------------------------------------------------
# 公开分派入口
# ---------------------------------------------------------------------------


def dispatch(ns: Any, *, create_service: Any = None) -> int:
    """``backup`` 命令分派：按 ``ns.backup_action`` 调用对应动作。

    ``create_service``（可选注入，见模块 docstring）只对 ``create`` 动作必需。
    任何受控错误输出单行错误 JSON（stdout）并返回冻结退出码，不外抛。
    """
    try:
        action = getattr(ns, _ACTION_DEST, None)
        if action == ACTION_CREATE:
            return _handle_create(ns, create_service=create_service)
        if action == ACTION_VERIFY:
            return _handle_verify(ns)
        raise ConfigurationError(
            "不支持的备份动作", details={"reason": "unsupported_action"}
        )
    except CommerceOpsError as exc:
        _emit_json(
            _error_payload(
                _public_code_of(exc),
                str(exc),
                _reason_of(exc, _CODE_INTERNAL),
            )
        )
        return _exit_for(exc)
    except Exception:  # noqa: BLE001 - 未预期内部错误：只输出固定安全文案
        _emit_json(_error_payload(_CODE_INTERNAL, _MSG_INTERNAL, _CODE_INTERNAL))
        return EXIT_ERROR
