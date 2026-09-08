"""``commerce_ops.cli.restore`` —— S7-02 离线维护 CLI 叶：根级原子恢复。

角色与接线（不注册 ``main.py``；由最终 registrar 接线）：

- 本模块提供统一 ``commerce-ops`` 的 ``restore`` 命令的**参数定义**
  （``configure``）与**分派**（``dispatch``）。registrar 以
  ``functools.partial(dispatch, restore_service=<服务实例>)`` 绑定服务后注册为
  ``Command(name=NAME, help=HELP, handler=..., configure=configure)``。
- ``dispatch`` 的可选关键字 ``restore_service``：对象须满足既有
  ``RestoreService.restore(context, *, backup_root, target_data_root, secrets_root,
  evidence_dir, occurred_at, event_id)`` 调用面（真实对象由组合根/registrar 装配：
  短时互斥锁 + 管理审计端口；**不消费 MaintenanceWriteGate**，不扩展维护
  allowlist——见 S7-02 restore 内核合同）。
- 本模块**不读取任何环境变量**（无 RuntimeConfig / ``COMMERCE_OPS_*``）；恢复只
  到**显式给定**的新/空目标根（既存非空/漂移目标由内核 ``target_not_empty`` /
  ``activation_conflict`` 语义 fail-closed）；Admin ExecutionContext 由本模块显式
  构造（``--actor`` 可覆盖），CLI Admin 授权与重叠/符号链接防护由内核裁决。

行为与输出合同（冻结；修改须 Codex 审核）：

- stdout 只输出**一行** UTF-8 canonical JSON（紧凑、键排序、ASCII 转义、尾随
  换行）；成功负载不含任何路径/正文：
  ``{"schema_version":1,"kind":"commerce-ops-restore","status":<restored|
  already_restored>,"backup_id":...,"manifest_sha256":...,
  "restore_report_sha256":...,"files":{expected/checked/bytes},
  "references":{revisions/blobs}}``。
- 受控失败同样向 stdout 输出一行错误 JSON
  ``{"code":...,"message":<安全公开消息>,"reason":<稳定 token>}``；绝不回显
  路径/正文/异常 repr/traceback。恢复全程零写备份目录；证据只由内核写入显式
  ``--evidence-dir``。
- 退出码（与统一 CLI 冻结面一致）：``0``=成功（含幂等 ``already_restored``）；
  ``1``=受控业务/运行态错误；``2``=argparse 用法错误；``3``=配置/参数语义错误。

依赖纪律：``--occurred-at``/``--event-id`` 缺省按本次尝试生成（审计为追加式，
每次尝试须新 event id）。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import sys
from typing import Any, Final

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
NAME: Final[str] = "restore"
HELP: Final[str] = "从正式备份根级原子恢复到显式新目标根（离线维护）"

_SCHEMA_VERSION: Final[int] = 1
_KIND: Final[str] = "commerce-ops-restore"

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


def _require_absolute(value: str, *, field: str) -> str | None:
    if value is None:
        return None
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
    stamp = occurred_at.strftime("%Y%m%dT%H%M%S%f") + "Z"
    return f"cli-{prefix}:{stamp}"


def _admin_context(actor: str) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
    )


def configure(subparser: Any) -> None:
    """为 ``restore`` 命令添加恢复参数（无子动作）。"""
    subparser.add_argument("--backup-root", required=True,
                          help="正式备份目录（绝对路径；目录名须等于 backup_id）")
    subparser.add_argument("--target-data-root", required=True,
                          help="目标数据根（绝对路径；必须不存在或是新的空真实目录）")
    subparser.add_argument("--secrets-root", default=None,
                          help="凭证根（绝对路径；用于 realpath 重叠防护；建议显式传入）")
    subparser.add_argument("--evidence-dir", default=None,
                          help="证据目录（绝对路径；缺失父目录会被内核安全创建）")
    subparser.add_argument("--occurred-at", default=None,
                          help="ISO-8601 带时区时间（缺省=当前 UTC 时刻）")
    subparser.add_argument("--event-id", default=None,
                          help="审计 event id（每次尝试须新值；缺省自动生成）")
    subparser.add_argument("--actor", default=DEFAULT_ACTOR, help="执行身份（默认 admin:cli）")


def _handle_restore(ns: Any, *, restore_service: Any) -> int:
    if restore_service is None:
        raise ConfigurationError(
            "恢复服务未接线", details={"reason": "dependency_unavailable"}
        )
    backup_root = _require_absolute(ns.backup_root, field="backup_root")
    if backup_root is None:
        raise ConfigurationError(
            "backup_root 缺失或为空", details={"field": "backup_root", "reason": "invalid_value"}
        )
    target_data_root = _require_absolute(ns.target_data_root, field="target_data_root")
    if target_data_root is None:
        raise ConfigurationError(
            "target_data_root 缺失或为空",
            details={"field": "target_data_root", "reason": "invalid_value"},
        )
    secrets_root = _require_absolute(ns.secrets_root, field="secrets_root")
    evidence_dir = _require_absolute(ns.evidence_dir, field="evidence_dir")
    occurred_at = _parse_occurred_at(ns.occurred_at)
    event_id = ns.event_id if ns.event_id is not None else _event_id_default("restore", occurred_at)

    result = restore_service.restore(
        _admin_context(ns.actor),
        backup_root=backup_root,
        target_data_root=target_data_root,
        secrets_root=secrets_root,
        evidence_dir=evidence_dir,
        occurred_at=occurred_at,
        event_id=event_id,
    )
    report = result.report
    _emit_json(
        {
            "schema_version": _SCHEMA_VERSION,
            "kind": _KIND,
            "status": result.status,
            "backup_id": result.backup_id,
            "manifest_sha256": result.manifest_sha256,
            "restore_report_sha256": result.restore_report_sha256,
            "files": {
                "expected": report.files_expected,
                "checked": report.files_checked,
                "bytes": report.files_bytes,
            },
            "references": {
                "revisions": report.references_revisions,
                "blobs": report.references_blobs,
            },
        }
    )
    return EXIT_OK


def dispatch(ns: Any, *, restore_service: Any = None) -> int:
    """``restore`` 命令分派。任何受控错误输出单行错误 JSON 并返回冻结退出码。"""
    try:
        return _handle_restore(ns, restore_service=restore_service)
    except CommerceOpsError as exc:
        _emit_json(
            _error_payload(_public_code_of(exc), str(exc), _reason_of(exc, _CODE_INTERNAL))
        )
        return _exit_for(exc)
    except Exception:  # noqa: BLE001 - 未预期内部错误：只输出固定安全文案
        _emit_json(_error_payload(_CODE_INTERNAL, _MSG_INTERNAL, _CODE_INTERNAL))
        return EXIT_ERROR
