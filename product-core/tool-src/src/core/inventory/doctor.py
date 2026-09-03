"""Deterministic, read-only inventory diagnostics."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Callable, Mapping

from core.inventory.canonical_variants import read_canonical_variants
from core.inventory.models import InventoryError, Reason
from runtime.inventory_repository import InventoryRepository, SCHEMA_VERSION
from runtime.product_store import CatalogRepository, ProductStoreError


Clock = Callable[[], str | datetime]

_BALANCE_COLUMNS = (
    "product_key",
    "style_key",
    "variant_key",
    "on_hand",
    "status",
    "archived_at",
    "revision",
    "updated_at",
)
_MOVEMENT_COLUMNS = (
    "movement_id",
    "product_key",
    "style_key",
    "variant_key",
    "delta",
    "direction",
    "quantity_before",
    "quantity_after",
    "reason",
    "note",
    "actor",
    "idempotency_key",
    "occurred_at",
    "revision_after",
)
_BALANCE_FIELDS = (
    "product_key",
    "style_key",
    "variant_key",
    "on_hand",
    "status",
    "archived_at",
    "revision",
)
_MOVEMENT_IDENTITY_FIELDS = (
    "movement_id",
    "product_key",
    "style_key",
    "variant_key",
    "idempotency_key",
)
_MOVEMENT_VARIANT_FIELDS = (
    "product_key",
    "style_key",
    "variant_key",
)
_DIRECTION_VALUES = frozenset({"increase", "decrease"})
_REASON_VALUES = frozenset(reason.value for reason in Reason)


@dataclass(frozen=True, slots=True)
class InventoryDoctorIssue:
    """One immutable diagnostic finding."""

    code: str
    severity: str
    message: str
    product_key: str | None = None
    style_key: str | None = None
    variant_key: str | None = None
    details: Mapping[str, object] = field(default_factory=dict)
    repair_action: str = ""

    def __post_init__(self) -> None:
        if not self.code.strip():
            raise ValueError("code must not be empty")
        if self.severity not in {"blocking", "warning"}:
            raise ValueError("severity must be blocking or warning")
        if not self.message.strip():
            raise ValueError("message must not be empty")
        if not isinstance(self.details, Mapping):
            raise TypeError("details must be a mapping")
        object.__setattr__(self, "details", _freeze_json(self.details))

    @property
    def identity(self) -> tuple[str | None, str | None, str | None]:
        return self.product_key, self.style_key, self.variant_key

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "product_key": self.product_key,
            "style_key": self.style_key,
            "variant_key": self.variant_key,
            "details": _json_safe(self.details),
            "repair_action": self.repair_action,
        }

    as_dict = to_dict

    def to_text(self) -> str:
        identity = "/".join(
            value for value in self.identity if isinstance(value, str) and value
        )
        suffix = f" [{identity}]" if identity else ""
        action = f"；修复：{self.repair_action}" if self.repair_action else ""
        return f"[{self.severity}] {self.code}{suffix}：{self.message}{action}"


@dataclass(frozen=True, slots=True)
class InventoryDoctorReport:
    """An immutable inventory diagnosis report."""

    product_key: str
    initialized: bool
    checked_at: str
    schema_status: str
    schema_version: int | None
    issues: tuple[InventoryDoctorIssue, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.initialized, bool):
            raise TypeError("initialized must be a boolean")
        if not isinstance(self.issues, tuple):
            object.__setattr__(self, "issues", tuple(self.issues))
        if any(not isinstance(issue, InventoryDoctorIssue) for issue in self.issues):
            raise TypeError("issues must contain InventoryDoctorIssue values")
        object.__setattr__(self, "issues", tuple(sorted(self.issues, key=_issue_sort_key)))

    @property
    def has_blocking_issues(self) -> bool:
        return any(issue.severity == "blocking" for issue in self.issues)

    def to_dict(self) -> dict[str, object]:
        return {
            "product_key": self.product_key,
            "initialized": self.initialized,
            "checked_at": self.checked_at,
            "schema_status": self.schema_status,
            "schema_version": self.schema_version,
            "issues": [issue.to_dict() for issue in self.issues],
            "has_blocking_issues": self.has_blocking_issues,
        }

    as_dict = to_dict

    def to_json(self) -> str:
        return json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def to_text(self) -> str:
        if not self.issues:
            return f"库存诊断：正常（商品 {self.product_key}，检查时间 {self.checked_at}）"
        lines = [
            f"库存诊断：商品 {self.product_key}，检查时间 {self.checked_at}，"
            f"问题 {len(self.issues)} 项",
        ]
        lines.extend(issue.to_text() for issue in self.issues)
        return "\n".join(lines)

    def __str__(self) -> str:
        return self.to_text()


@dataclass(frozen=True, slots=True)
class InventoryDoctor:
    """Run deterministic inventory diagnostics without changing storage."""

    catalog_repository: CatalogRepository
    inventory_repository: InventoryRepository
    clock: Clock = field(default=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if not callable(self.clock):
            raise TypeError("clock must be callable")

    def check(self, product_key: object) -> InventoryDoctorReport:
        normalized_product_key = _normalize_product_key(product_key)
        checked_at = _normalize_timestamp(self.clock())
        issues: list[InventoryDoctorIssue] = []
        variants: tuple[Any, ...] = ()
        canonical_available = False

        try:
            product = self.catalog_repository.read(normalized_product_key)
        except (ProductStoreError, OSError, ValueError, TypeError):
            product = None
            issues.append(
                _issue(
                    "catalog_unavailable",
                    "商品资料不可读取",
                    product_key=normalized_product_key,
                    details={"reason": "missing_or_malformed"},
                    repair_action="先检查商品资料，再运行库存诊断",
                )
            )

        if product is not None:
            try:
                variants = read_canonical_variants(product)
                canonical_key_mismatch = any(
                    variant.product_key != normalized_product_key
                    for variant in variants
                )
                canonical_available = not canonical_key_mismatch
                if canonical_key_mismatch:
                    issues.append(
                        _issue(
                            "catalog_product_key_mismatch",
                            "商品资料中的 canonical product_key 不一致",
                            product_key=normalized_product_key,
                            repair_action="先修复商品资料中的 product_key",
                        )
                    )
            except (InventoryError, TypeError, ValueError):
                issues.append(
                    _issue(
                        "catalog_malformed",
                        "商品资料缺少可用的 canonical 变体映射",
                        product_key=normalized_product_key,
                        details={"reason": "malformed_catalog_model"},
                        repair_action="先修复 catalog_model，再运行库存 reconcile",
                    )
                )

        # Check the path before opening the repository context. The repository
        # lock is a file-backed coordination mechanism and must not be created
        # for an uninitialized database.
        db_path = self.inventory_repository.db_path
        if not db_path.exists():
            issues.append(
                _issue(
                    "inventory_not_initialized",
                    "库存尚未初始化",
                    product_key=normalized_product_key,
                    repair_action="先运行库存 reconcile --apply 初始化库存",
                )
            )
            return InventoryDoctorReport(
                product_key=normalized_product_key,
                initialized=False,
                checked_at=checked_at,
                schema_status="missing",
                schema_version=None,
                issues=tuple(issues),
            )

        if not db_path.is_file():
            issues.append(
                _issue(
                    "schema_unreadable",
                    "库存数据库文件不可读取",
                    product_key=normalized_product_key,
                    repair_action="人工检查库存数据库文件",
                )
            )
            return InventoryDoctorReport(
                product_key=normalized_product_key,
                initialized=False,
                checked_at=checked_at,
                schema_status="unreadable",
                schema_version=None,
                issues=tuple(issues),
            )

        schema_version: int | None = None
        schema_status = "unreadable"
        try:
            with self.inventory_repository.raw_read_connection() as connection:
                if connection is None:
                    issues.append(
                        _issue(
                            "inventory_not_initialized",
                            "库存尚未初始化",
                            product_key=normalized_product_key,
                            repair_action="先运行库存 reconcile --apply 初始化库存",
                        )
                    )
                else:
                    schema_version = int(
                        connection.execute("PRAGMA user_version").fetchone()[0]
                    )
                    if schema_version == 0:
                        schema_status = "uninitialized"
                        issues.append(
                            _issue(
                                "inventory_not_initialized",
                                "库存尚未初始化",
                                product_key=normalized_product_key,
                                repair_action="先运行库存 reconcile --apply 初始化库存",
                            )
                        )
                    elif schema_version != SCHEMA_VERSION:
                        schema_status = "unsupported"
                        issues.append(
                            _issue(
                                "schema_version_unsupported",
                                "库存 schema 版本不受支持",
                                product_key=normalized_product_key,
                                details={"schema_version": schema_version},
                                repair_action="人工检查 schema 迁移状态",
                            )
                        )
                    else:
                        table_names = {
                            row[0]
                            for row in connection.execute(
                                "SELECT name FROM sqlite_master "
                                "WHERE type = 'table'"
                            )
                        }
                        missing_tables = sorted(
                            {"inventory_balances", "inventory_movements"}
                            - table_names
                        )
                        if missing_tables:
                            schema_status = "invalid"
                            for table_name in missing_tables:
                                issues.append(
                                    _issue(
                                        "schema_missing_table",
                                        f"库存 schema 缺少 {table_name} 表",
                                        product_key=normalized_product_key,
                                        details={"table": table_name},
                                        repair_action="人工检查并恢复库存 schema",
                                    )
                                )
                        else:
                            balance_columns = tuple(
                                row["name"]
                                for row in connection.execute(
                                    "PRAGMA table_info('inventory_balances')"
                                )
                            )
                            movement_columns = tuple(
                                row["name"]
                                for row in connection.execute(
                                    "PRAGMA table_info('inventory_movements')"
                                )
                            )
                            if (
                                balance_columns != _BALANCE_COLUMNS
                                or movement_columns != _MOVEMENT_COLUMNS
                            ):
                                schema_status = "invalid"
                                if balance_columns != _BALANCE_COLUMNS:
                                    issues.append(
                                        _issue(
                                            "schema_columns_mismatch",
                                            "inventory_balances 列定义不匹配",
                                            product_key=normalized_product_key,
                                            details={
                                                "table": "inventory_balances",
                                                "expected": _BALANCE_COLUMNS,
                                                "actual": balance_columns,
                                            },
                                            repair_action="人工检查并恢复库存 schema",
                                        )
                                    )
                                if movement_columns != _MOVEMENT_COLUMNS:
                                    issues.append(
                                        _issue(
                                            "schema_columns_mismatch",
                                            "inventory_movements 列定义不匹配",
                                            product_key=normalized_product_key,
                                            details={
                                                "table": "inventory_movements",
                                                "expected": _MOVEMENT_COLUMNS,
                                                "actual": movement_columns,
                                            },
                                            repair_action="人工检查并恢复库存 schema",
                                        )
                                    )
                            else:
                                schema_status = "valid"
                                balance_rows = connection.execute(
                                    """
                                    SELECT product_key, style_key, variant_key,
                                           on_hand, status, archived_at,
                                           revision, updated_at
                                    FROM inventory_balances
                                    WHERE product_key = ?
                                    ORDER BY style_key, variant_key
                                """,
                                    (normalized_product_key,),
                                ).fetchall()
                                issues.extend(
                                    _inspect_balance_rows(
                                        balance_rows,
                                        variants,
                                        normalized_product_key,
                                        canonical_available,
                                    )
                                )
                                movement_rows = connection.execute(
                                    """
                                    SELECT movement_id, product_key, style_key,
                                           variant_key, delta, direction,
                                           quantity_before, quantity_after,
                                           reason, note, actor, idempotency_key,
                                           occurred_at, revision_after
                                    FROM inventory_movements
                                    WHERE product_key = ?
                                    ORDER BY occurred_at, movement_id
                                    """,
                                    (normalized_product_key,),
                                ).fetchall()
                                issues.extend(
                                    _inspect_movement_rows(
                                        movement_rows,
                                        balance_rows,
                                        variants,
                                        normalized_product_key,
                                        canonical_available,
                                    )
                                )
        except (
            OSError,
            ValueError,
            TypeError,
            InventoryError,
            sqlite3.DatabaseError,
        ) as exc:
            # Deliberately do not expose sqlite exception text: it can contain
            # an absolute database path and is not a stable diagnostic value.
            del exc
            schema_status = "unreadable"
            issues.append(
                _issue(
                    "schema_unreadable",
                    "库存数据库无法读取",
                    product_key=normalized_product_key,
                    repair_action="人工检查库存数据库文件",
                )
            )

        return InventoryDoctorReport(
            product_key=normalized_product_key,
            initialized=schema_status == "valid",
            checked_at=checked_at,
            schema_status=schema_status,
            schema_version=schema_version,
            issues=tuple(issues),
        )

    diagnose = check
    run = check


def doctor_inventory(
    product_key: object,
    *,
    catalog_repository: CatalogRepository,
    inventory_repository: InventoryRepository,
    clock: Clock | None = None,
) -> InventoryDoctorReport:
    return InventoryDoctor(
        catalog_repository=catalog_repository,
        inventory_repository=inventory_repository,
        clock=clock or (lambda: datetime.now(timezone.utc)),
    ).check(product_key)


Doctor = InventoryDoctor


def _inspect_balance_rows(
    rows: list[sqlite3.Row],
    variants: tuple[Any, ...],
    product_key: str,
    canonical_available: bool,
) -> list[InventoryDoctorIssue]:
    """Validate raw balances and compare them with the canonical identities."""
    issues: list[InventoryDoctorIssue] = []
    rows_by_identity: dict[tuple[object, ...], list[sqlite3.Row]] = {}

    for row in rows:
        identity = tuple(row[field] for field in _BALANCE_FIELDS[:3])
        rows_by_identity.setdefault(identity, []).append(row)

        invalid_identity_fields = tuple(
            field
            for field, value in zip(_BALANCE_FIELDS[:3], identity)
            if not isinstance(value, str) or not value.strip()
        )
        if invalid_identity_fields:
            issues.append(
                _issue(
                    "invalid_balance_identity",
                    "库存余额身份键无效",
                    product_key=_issue_key(identity[0]),
                    style_key=_issue_key(identity[1]),
                    variant_key=_issue_key(identity[2]),
                    details={
                        "fields": invalid_identity_fields,
                        "values": tuple(_detail_value(value) for value in identity),
                    },
                    repair_action="人工检查并修复 inventory_balances 身份键",
                )
            )

        on_hand = row["on_hand"]
        if type(on_hand) is not int or on_hand < 0:
            issues.append(
                _issue(
                    "invalid_on_hand",
                    "库存余额 on_hand 无效",
                    product_key=_issue_key(identity[0]),
                    style_key=_issue_key(identity[1]),
                    variant_key=_issue_key(identity[2]),
                    details={
                        "field": "on_hand",
                        "value": _detail_value(on_hand),
                    },
                    repair_action="人工检查并修复 inventory_balances.on_hand",
                )
            )

        status = row["status"]
        if not isinstance(status, str) or status not in {"active", "archived"}:
            issues.append(
                _issue(
                    "invalid_balance_status",
                    "库存余额 status 无效",
                    product_key=_issue_key(identity[0]),
                    style_key=_issue_key(identity[1]),
                    variant_key=_issue_key(identity[2]),
                    details={
                        "field": "status",
                        "value": _detail_value(status),
                    },
                    repair_action="人工检查并修复 inventory_balances.status",
                )
            )
        else:
            archived_at = row["archived_at"]
            archived_at_valid = (
                archived_at is None
                if status == "active"
                else _parse_aware_iso_timestamp(archived_at) is not None
            )
            if not archived_at_valid:
                issues.append(
                    _issue(
                        "invalid_archived_at",
                        "库存余额 archived_at 与 status 不一致",
                        product_key=_issue_key(identity[0]),
                        style_key=_issue_key(identity[1]),
                        variant_key=_issue_key(identity[2]),
                        details={
                            "field": "archived_at",
                            "status": status,
                            "value": _detail_value(archived_at),
                        },
                        repair_action="人工检查并修复 inventory_balances.archived_at",
                    )
                )

        revision = row["revision"]
        if type(revision) is not int or revision <= 0:
            issues.append(
                _issue(
                    "invalid_balance_revision",
                    "库存余额 revision 无效",
                    product_key=_issue_key(identity[0]),
                    style_key=_issue_key(identity[1]),
                    variant_key=_issue_key(identity[2]),
                    details={
                        "field": "revision",
                        "value": _detail_value(revision),
                    },
                    repair_action="人工检查并修复 inventory_balances.revision",
                )
            )

        if _parse_aware_iso_timestamp(row["updated_at"]) is None:
            issues.append(
                _issue(
                    "invalid_balance_updated_at",
                    "库存余额 updated_at 无效",
                    product_key=_issue_key(identity[0]),
                    style_key=_issue_key(identity[1]),
                    variant_key=_issue_key(identity[2]),
                    details={
                        "field": "updated_at",
                        "value": _detail_value(row["updated_at"]),
                    },
                    repair_action="人工检查并修复 inventory_balances.updated_at",
                )
            )

    for identity, identity_rows in rows_by_identity.items():
        if len(identity_rows) > 1:
            issues.append(
                _issue(
                    "duplicate_balance_identity",
                    "库存余额身份键重复",
                    product_key=_issue_key(identity[0]),
                    style_key=_issue_key(identity[1]),
                    variant_key=_issue_key(identity[2]),
                    details={"count": len(identity_rows)},
                    repair_action="人工检查并合并重复 inventory_balances 记录",
                )
            )

    if not canonical_available:
        return issues

    canonical_identities = {
        (variant.product_key, variant.style_key, variant.variant_key)
        for variant in variants
    }
    for canonical_identity in sorted(canonical_identities):
        matching_rows = rows_by_identity.get(canonical_identity, [])
        if not matching_rows:
            issues.append(
                _issue(
                    "missing_balance",
                    "canonical 变体缺少库存余额",
                    product_key=canonical_identity[0],
                    style_key=canonical_identity[1],
                    variant_key=canonical_identity[2],
                    details={"reason": "canonical_balance_missing"},
                    repair_action=f"运行库存 reconcile --product-key {product_key}",
                    severity="warning",
                )
            )
        elif any(row["status"] == "archived" for row in matching_rows):
            issues.append(
                _issue(
                    "canonical_balance_archived",
                    "canonical 变体的库存余额已归档",
                    product_key=canonical_identity[0],
                    style_key=canonical_identity[1],
                    variant_key=canonical_identity[2],
                    details={"reason": "canonical_balance_archived"},
                    repair_action=f"运行库存 reconcile --product-key {product_key} --apply",
                    severity="warning",
                )
            )

    for identity, identity_rows in rows_by_identity.items():
        if (
            len(identity) == 3
            and identity[0] == product_key
            and identity not in canonical_identities
        ):
            for row in identity_rows:
                if row["status"] == "active":
                    issues.append(
                        _issue(
                            "orphan_active_balance",
                            "active 库存余额不属于当前 canonical 变体",
                            product_key=_issue_key(identity[0]),
                            style_key=_issue_key(identity[1]),
                            variant_key=_issue_key(identity[2]),
                            details={"reason": "not_in_canonical_variants"},
                            repair_action=f"运行库存 reconcile --product-key {product_key}",
                            severity="warning",
                        )
                    )

    return issues


def _inspect_movement_rows(
    rows: list[sqlite3.Row],
    balance_rows: list[sqlite3.Row],
    variants: tuple[Any, ...],
    product_key: str,
    canonical_available: bool,
) -> list[InventoryDoctorIssue]:
    """Validate raw movements and compare their facts with raw balances."""
    issues: list[InventoryDoctorIssue] = []
    idempotency_groups: dict[tuple[str, str, str, str], list[sqlite3.Row]] = {}
    revision_groups: dict[tuple[str, str, str, int], list[sqlite3.Row]] = {}
    variant_entries: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    balance_by_identity: dict[
        tuple[str, str, str], list[sqlite3.Row]
    ] = {}

    for balance_row in balance_rows:
        balance_identity = tuple(
            balance_row[field] for field in _MOVEMENT_VARIANT_FIELDS
        )
        if all(_is_non_empty_text(value) for value in balance_identity):
            typed_identity = (
                balance_identity[0],
                balance_identity[1],
                balance_identity[2],
            )
            balance_by_identity.setdefault(typed_identity, []).append(balance_row)

    for row in rows:
        movement_identity = tuple(row[field] for field in _MOVEMENT_IDENTITY_FIELDS)
        invalid_identity_fields = tuple(
            field
            for field, value in zip(
                _MOVEMENT_IDENTITY_FIELDS,
                movement_identity,
            )
            if not _is_non_empty_text(value)
        )
        identity_valid = not invalid_identity_fields
        if invalid_identity_fields:
            issues.append(
                _issue(
                    "invalid_movement_identity",
                    "库存流水身份键无效",
                    product_key=_issue_key(movement_identity[1]),
                    style_key=_issue_key(movement_identity[2]),
                    variant_key=_issue_key(movement_identity[3]),
                    details={
                        "fields": invalid_identity_fields,
                        "values": tuple(
                            _detail_value(value) for value in movement_identity
                        ),
                    },
                    repair_action="人工检查并修复 inventory_movements 身份键",
                )
            )

        delta = row["delta"]
        delta_valid = type(delta) is int and delta > 0
        if not delta_valid:
            issues.append(
                _movement_issue(
                    "invalid_movement_delta",
                    "库存流水 delta 无效",
                    row,
                    details={"field": "delta", "value": _detail_value(delta)},
                    repair_action="人工检查并修复 inventory_movements.delta",
                )
            )

        direction = row["direction"]
        direction_valid = (
            isinstance(direction, str) and direction in _DIRECTION_VALUES
        )
        if not direction_valid:
            issues.append(
                _movement_issue(
                    "invalid_movement_direction",
                    "库存流水 direction 无效",
                    row,
                    details={
                        "field": "direction",
                        "value": _detail_value(direction),
                    },
                    repair_action="人工检查并修复 inventory_movements.direction",
                )
            )

        reason = row["reason"]
        reason_valid = isinstance(reason, str) and reason in _REASON_VALUES
        if not reason_valid:
            issues.append(
                _movement_issue(
                    "invalid_movement_reason",
                    "库存流水 reason 无效",
                    row,
                    details={"field": "reason", "value": _detail_value(reason)},
                    repair_action="人工检查并修复 inventory_movements.reason",
                )
            )

        actor = row["actor"]
        if not _is_non_empty_text(actor):
            _movement_issue(
                "invalid_movement_actor",
                "库存流水 actor 无效",
                row,
                details={"field": "actor", "value": _detail_value(actor)},
                repair_action="人工检查并修复 inventory_movements.actor",
                issues=issues,
            )

        note = row["note"]
        if note is not None and not isinstance(note, str):
            _movement_issue(
                "invalid_movement_note",
                "库存流水 note 无效",
                row,
                details={"field": "note", "value": _detail_value(note)},
                repair_action="人工检查并修复 inventory_movements.note",
                issues=issues,
            )

        quantity_before = row["quantity_before"]
        quantity_after = row["quantity_after"]
        quantity_values = (quantity_before, quantity_after)
        invalid_quantity_fields = tuple(
            field
            for field, value in zip(
                ("quantity_before", "quantity_after"),
                quantity_values,
            )
            if type(value) is not int or value < 0
        )
        quantity_valid = not invalid_quantity_fields
        if invalid_quantity_fields:
            issues.append(
                _movement_issue(
                    "invalid_movement_quantity",
                    "库存流水数量无效",
                    row,
                    details={
                        "fields": invalid_quantity_fields,
                        "values": tuple(
                            _detail_value(value) for value in quantity_values
                        ),
                    },
                    repair_action="人工检查并修复 inventory_movements 数量",
                )
            )

        formula_valid = False
        if delta_valid and direction_valid and quantity_valid:
            expected_after = (
                quantity_before + delta
                if direction == "increase"
                else quantity_before - delta
            )
            formula_valid = quantity_after == expected_after
            if not formula_valid:
                issues.append(
                    _movement_issue(
                        "movement_formula_mismatch",
                        "库存流水前后数量公式不匹配",
                        row,
                        details={
                            "expected_quantity_after": expected_after,
                            "quantity_after": quantity_after,
                        },
                        repair_action="人工检查并修复 inventory_movements 数量公式",
                    )
                )

        revision = row["revision_after"]
        revision_valid = type(revision) is int and revision > 0
        if not revision_valid:
            _movement_issue(
                "invalid_movement_revision",
                "库存流水 revision_after 无效",
                row,
                details={
                    "field": "revision_after",
                    "value": _detail_value(revision),
                },
                repair_action="人工检查并修复 inventory_movements.revision_after",
                issues=issues,
            )

        occurred_at = _parse_aware_iso_timestamp(row["occurred_at"])
        occurred_at_valid = occurred_at is not None
        if not occurred_at_valid:
            _movement_issue(
                "invalid_movement_occurred_at",
                "库存流水 occurred_at 无效",
                row,
                details={
                    "field": "occurred_at",
                    "value": _detail_value(row["occurred_at"]),
                },
                repair_action="人工检查并修复 inventory_movements.occurred_at",
                issues=issues,
            )

        if identity_valid:
            typed_identity = (
                movement_identity[1],
                movement_identity[2],
                movement_identity[3],
            )
            idempotency_key = (
                typed_identity[0],
                typed_identity[1],
                typed_identity[2],
                movement_identity[4],
            )
            idempotency_groups.setdefault(idempotency_key, []).append(row)
            if revision_valid:
                revision_key = (
                    typed_identity[0],
                    typed_identity[1],
                    typed_identity[2],
                    revision,
                )
                revision_groups.setdefault(revision_key, []).append(row)
            variant_entries.setdefault(typed_identity, []).append(
                {
                    "row": row,
                    "movement_id": movement_identity[0],
                    "occurred_at": occurred_at,
                    "occurred_at_text": _detail_value(row["occurred_at"]),
                    "occurred_at_valid": occurred_at_valid,
                    "revision": revision,
                    "revision_valid": revision_valid,
                    "quantity_before": quantity_before,
                    "quantity_after": quantity_after,
                    "quantity_valid": quantity_valid,
                    "formula_valid": formula_valid,
                    "latest_fact_valid": (
                        delta_valid
                        and direction_valid
                        and reason_valid
                        and quantity_valid
                        and formula_valid
                        and revision_valid
                        and occurred_at_valid
                    ),
                }
            )

    for identity, identity_rows in idempotency_groups.items():
        if len(identity_rows) > 1:
            issues.append(
                _issue(
                    "duplicate_idempotency_key",
                    "库存流水幂等键重复",
                    product_key=identity[0],
                    style_key=identity[1],
                    variant_key=identity[2],
                    details={
                        "idempotency_key": identity[3],
                        "count": len(identity_rows),
                    },
                    repair_action="人工检查并合并重复库存流水",
                )
            )

    for identity, identity_rows in revision_groups.items():
        if len(identity_rows) > 1:
            issues.append(
                _issue(
                    "duplicate_movement_revision",
                    "同一变体的库存流水 revision_after 重复",
                    product_key=identity[0],
                    style_key=identity[1],
                    variant_key=identity[2],
                    details={
                        "revision_after": identity[3],
                        "count": len(identity_rows),
                    },
                    repair_action="人工检查并修复库存流水 revision_after",
                )
            )

    orphan_entries: dict[tuple[str, str, str], list[str]] = {}
    for identity, entries in variant_entries.items():
        if identity not in balance_by_identity:
            orphan_entries[identity] = [
                entry["movement_id"]
                for entry in entries
                if isinstance(entry["movement_id"], str)
            ]
    for identity in sorted(orphan_entries):
        issues.append(
            _issue(
                "orphan_movement_balance",
                "库存流水没有对应的库存余额",
                product_key=identity[0],
                style_key=identity[1],
                variant_key=identity[2],
                details={"movement_ids": tuple(orphan_entries[identity])},
                repair_action="人工检查 inventory_movements 与 inventory_balances 的对应关系",
            )
        )

    latest_revision_by_variant: dict[tuple[str, str, str], int] = {}
    latest_quantity_entries: dict[tuple[str, str, str], dict[str, Any]] = {}
    for identity, entries in variant_entries.items():
        valid_revisions = [
            entry["revision"] for entry in entries if entry["revision_valid"]
        ]
        unique_revision_entries = (
            all(entry["revision_valid"] for entry in entries)
            and len(valid_revisions) == len(set(valid_revisions))
        )
        if not unique_revision_entries:
            continue
        latest_revision_by_variant[identity] = max(valid_revisions)

        revision_order = sorted(entries, key=lambda entry: entry["revision"])
        time_reversal = False
        if all(entry["occurred_at_valid"] for entry in revision_order):
            for previous, current in zip(revision_order, revision_order[1:]):
                if current["occurred_at"] < previous["occurred_at"]:
                    time_reversal = True
                    issues.append(
                        _issue(
                            "movement_revision_non_increasing",
                            "同一变体的库存流水时间未随 revision_after 递增",
                            product_key=identity[0],
                            style_key=identity[1],
                            variant_key=identity[2],
                            details={
                                "previous_movement_id": previous["movement_id"],
                                "previous_revision_after": previous["revision"],
                                "previous_occurred_at": previous["occurred_at_text"],
                                "movement_id": current["movement_id"],
                                "revision_after": current["revision"],
                                "occurred_at": current["occurred_at_text"],
                            },
                            repair_action="人工检查并修复库存流水时间和 revision_after 顺序",
                        )
                    )

        chain_prerequisites_valid = (
            not time_reversal
            and all(entry["occurred_at_valid"] for entry in revision_order)
            and all(entry["quantity_valid"] for entry in revision_order)
            and all(entry["formula_valid"] for entry in revision_order)
        )
        if not chain_prerequisites_valid:
            continue

        chain_break = False
        for previous, current in zip(revision_order, revision_order[1:]):
            if current["quantity_before"] != previous["quantity_after"]:
                chain_break = True
                issues.append(
                    _issue(
                        "movement_quantity_chain_break",
                        "同一变体的库存流水数量链断裂",
                        product_key=identity[0],
                        style_key=identity[1],
                        variant_key=identity[2],
                        details={
                            "previous_movement_id": previous["movement_id"],
                            "previous_quantity_after": previous["quantity_after"],
                            "movement_id": current["movement_id"],
                            "quantity_before": current["quantity_before"],
                        },
                        repair_action="人工检查并修复库存流水数量链",
                    )
                )
        if not chain_break and all(
            entry["latest_fact_valid"] for entry in revision_order
        ):
            latest_quantity_entries[identity] = revision_order[-1]

    balance_revision_issues, latest_quantity_issues = _compare_latest_movements(
        latest_revision_by_variant,
        latest_quantity_entries,
        balance_by_identity,
    )
    issues.extend(balance_revision_issues)
    issues.extend(latest_quantity_issues)

    if canonical_available:
        issues.extend(
            _derived_total_issues(
                variants,
                latest_quantity_entries,
                variant_entries,
                balance_by_identity,
                product_key,
            )
        )

    return issues


def _movement_issue(
    code: str,
    message: str,
    row: sqlite3.Row,
    *,
    details: Mapping[str, object],
    repair_action: str,
    issues: list[InventoryDoctorIssue] | None = None,
) -> InventoryDoctorIssue:
    issue = _issue(
        code,
        message,
        product_key=_issue_key(row["product_key"]),
        style_key=_issue_key(row["style_key"]),
        variant_key=_issue_key(row["variant_key"]),
        details=details,
        repair_action=repair_action,
    )
    if issues is not None:
        issues.append(issue)
    return issue


def _compare_latest_movements(
    latest_revision_by_variant: Mapping[tuple[str, str, str], int],
    latest_quantity_entries: Mapping[tuple[str, str, str], dict[str, Any]],
    balance_by_identity: Mapping[tuple[str, str, str], list[sqlite3.Row]],
) -> tuple[list[InventoryDoctorIssue], list[InventoryDoctorIssue]]:
    revision_issues: list[InventoryDoctorIssue] = []
    quantity_issues: list[InventoryDoctorIssue] = []
    for identity in sorted(latest_revision_by_variant):
        balance_matches = balance_by_identity.get(identity, [])
        if len(balance_matches) != 1:
            continue
        balance = balance_matches[0]
        if not _valid_balance_for_comparison(balance):
            continue

        latest_revision = latest_revision_by_variant[identity]
        if latest_revision > balance["revision"]:
            revision_issues.append(
                _issue(
                    "balance_revision_behind_history",
                    "库存余额 revision 落后于库存流水历史",
                    product_key=identity[0],
                    style_key=identity[1],
                    variant_key=identity[2],
                    details={
                        "balance_revision": balance["revision"],
                        "latest_movement_revision_after": latest_revision,
                    },
                    repair_action="人工检查并修复库存余额 revision",
                )
            )

        entry = latest_quantity_entries.get(identity)
        if entry is not None and balance["on_hand"] != entry["quantity_after"]:
            quantity_issues.append(
                _issue(
                    "latest_movement_quantity_mismatch",
                    "最新库存流水数量与库存余额不一致",
                    product_key=identity[0],
                    style_key=identity[1],
                    variant_key=identity[2],
                    details={
                        "balance_on_hand": balance["on_hand"],
                        "latest_quantity_after": entry["quantity_after"],
                    },
                    repair_action="人工检查并修复库存余额与库存流水",
                )
            )
    return revision_issues, quantity_issues


def _derived_total_issues(
    variants: tuple[Any, ...],
    latest_quantity_entries: Mapping[tuple[str, str, str], dict[str, Any]],
    variant_entries: Mapping[tuple[str, str, str], list[dict[str, Any]]],
    balance_by_identity: Mapping[tuple[str, str, str], list[sqlite3.Row]],
    product_key: str,
) -> list[InventoryDoctorIssue]:
    canonical_identities = sorted(
        (variant.product_key, variant.style_key, variant.variant_key)
        for variant in variants
    )
    derived_total = 0
    active_balance_total = 0
    for identity in canonical_identities:
        balance_matches = balance_by_identity.get(identity, [])
        if len(balance_matches) != 1:
            return []
        balance = balance_matches[0]
        if not _valid_active_balance_for_total(balance):
            return []
        active_balance_total += balance["on_hand"]

        latest = latest_quantity_entries.get(identity)
        if latest is None:
            if identity in variant_entries:
                return []
            continue
        if not latest["latest_fact_valid"]:
            return []
        derived_total += latest["quantity_after"]

    if derived_total == active_balance_total:
        return []
    return [
        _issue(
            "derived_total_mismatch",
            "库存流水派生总数与 active canonical 库存余额总数不一致",
            product_key=product_key,
            details={
                "derived_total": derived_total,
                "active_balance_total": active_balance_total,
            },
            repair_action="人工检查并修复库存流水与 canonical 库存余额",
        )
    ]


def _valid_balance_for_comparison(row: sqlite3.Row) -> bool:
    identity = tuple(row[field] for field in _MOVEMENT_VARIANT_FIELDS)
    status = row["status"]
    archived_at = row["archived_at"]
    return (
        all(_is_non_empty_text(value) for value in identity)
        and type(row["on_hand"]) is int
        and row["on_hand"] >= 0
        and status in {"active", "archived"}
        and (
            archived_at is None
            if status == "active"
            else _parse_aware_iso_timestamp(archived_at) is not None
        )
        and type(row["revision"]) is int
        and row["revision"] > 0
        and _parse_aware_iso_timestamp(row["updated_at"]) is not None
    )


def _valid_active_balance_for_total(row: sqlite3.Row) -> bool:
    return row["status"] == "active" and _valid_balance_for_comparison(row)


def _is_non_empty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_aware_iso_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    source = value.strip()
    try:
        parsed = datetime.fromisoformat(
            source[:-1] + "+00:00" if source.endswith("Z") else source
        )
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _issue_key(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _detail_value(value: object) -> object:
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _safe_text(str(value))


def _issue(
    code: str,
    message: str,
    *,
    product_key: str | None = None,
    style_key: str | None = None,
    variant_key: str | None = None,
    details: Mapping[str, object] | None = None,
    repair_action: str = "",
    severity: str = "blocking",
) -> InventoryDoctorIssue:
    return InventoryDoctorIssue(
        code=code,
        severity=severity,
        message=message,
        product_key=_safe_text(product_key),
        style_key=_safe_text(style_key),
        variant_key=_safe_text(variant_key),
        details={} if details is None else details,
        repair_action=repair_action,
    )


def _normalize_product_key(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InventoryError("invalid_request", "product_key 必须为非空字符串")
    return value.strip()


def _normalize_timestamp(value: str | datetime) -> str:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        source = value.strip()
        try:
            parsed = datetime.fromisoformat(
                source[:-1] + "+00:00" if source.endswith("Z") else source
            )
        except ValueError as exc:
            raise InventoryError("internal_error", "clock 返回了无效 ISO-8601 时间") from exc
    else:
        raise InventoryError("internal_error", "clock 返回了无效 ISO-8601 时间")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InventoryError("internal_error", "clock 不得返回无时区时间")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def _safe_text(value: str | None) -> str | None:
    if value is None or not isinstance(value, str):
        return None
    normalized = value.lstrip()
    windows_absolute = (
        len(normalized) >= 3
        and normalized[0].isalpha()
        and normalized[1] == ":"
        and normalized[2] in "/\\"
    )
    if (
        normalized.startswith(("/", "\\"))
        or windows_absolute
        or "\x00" in value
    ):
        return "<不显示>"
    return value


def _freeze_json(value: object) -> object:
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, Mapping):
        return MappingProxyType(
            {
                _safe_text(str(key)) or "": _freeze_json(item)
                for key, item in value.items()
            }
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(item) for item in value)
    if isinstance(value, (set, frozenset)):
        frozen_items = [_freeze_json(item) for item in value]
        return tuple(
            sorted(
                frozen_items,
                key=lambda item: json.dumps(
                    _json_safe(item),
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
        )
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return _safe_text(str(value))


def _json_safe(value: object) -> object:
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, Mapping):
        return {
            _safe_text(str(key)) or "": _json_safe(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [
            _json_safe(item)
            for item in sorted(
                value,
                key=lambda item: json.dumps(
                    _json_safe(item),
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
        ]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return "<不显示>"


def _issue_sort_key(issue: InventoryDoctorIssue) -> tuple[object, ...]:
    severity_order = {"blocking": 0, "warning": 1}
    return (
        severity_order.get(issue.severity, 99),
        issue.code,
        issue.product_key or "",
        issue.style_key or "",
        issue.variant_key or "",
        json.dumps(_json_safe(issue.details), ensure_ascii=False, sort_keys=True),
        issue.repair_action,
    )


__all__ = [
    "Doctor",
    "InventoryDoctor",
    "InventoryDoctorIssue",
    "InventoryDoctorReport",
    "doctor_inventory",
]
