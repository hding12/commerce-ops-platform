"""仅供临时测试库构造历史流水及对应快照。"""
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from commerce_ops.application.inventory.contracts import MovementType
from commerce_ops.infrastructure.sqlite._time import encode_datetime


@dataclass(frozen=True)
class HistoryLine:
    internal_sku: str
    movement_type: MovementType
    quantity_delta: int
    reference_type: str | None = None
    reference_id: str | None = None


@dataclass(frozen=True)
class HistorySample:
    operation_id: str
    actor_id: str
    reason: str
    idempotency_key: str
    occurred_at: datetime
    lines: tuple[HistoryLine, ...]


def seed_history(ledger, sample: HistorySample) -> None:
    at = encode_datetime(sample.occurred_at)
    conn = ledger._database.connect()
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO inventory_operations(operation_id,kind,idempotency_key,request_fingerprint,occurred_at)"
            " VALUES (?, 'adjustment', ?, ?, ?)",
            (sample.operation_id, sample.idempotency_key, "a" * 64, at),
        )
        for line in sample.lines:
            sku = line.internal_sku
            prior = conn.execute("SELECT on_hand FROM inventory_balances WHERE internal_sku=?", (sku,)).fetchone()
            balance = (prior[0] if prior else 0) + line.quantity_delta
            conn.execute(
                "INSERT INTO inventory_movements(movement_id,operation_id,internal_sku,movement_type,quantity_delta,"
                "resulting_balance,reason,actor_id,idempotency_key,occurred_at,reference_type,reference_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (uuid4().hex, sample.operation_id, sku, line.movement_type.value, line.quantity_delta,
                 balance, sample.reason, sample.actor_id, sample.idempotency_key, at, line.reference_type, line.reference_id),
            )
            conn.execute(
                "INSERT INTO inventory_balances(internal_sku,on_hand,revision,updated_at) VALUES (?,?,1,?)"
                " ON CONFLICT(internal_sku) DO UPDATE SET on_hand=excluded.on_hand,revision=revision+1,updated_at=excluded.updated_at",
                (sku, balance, at),
            )
        conn.execute("COMMIT")
    finally:
        conn.close()
