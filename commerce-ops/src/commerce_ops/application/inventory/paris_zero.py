"""One Paris listing per reviewed plan. A quantity write can never execute this action."""

from copy import deepcopy
from datetime import timedelta
import re
import uuid
from commerce_ops.application.contracts import (
    Capability,
    PermissionDeniedError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from .direct_stock import _digest

ACTION = "paris_disable_zero"


def proposal(snapshot):
    doc = deepcopy(snapshot["document"])
    enabled = []
    targets = []
    for variant in doc["variants"]:
        if variant["status"] != "ENABLED":
            continue
        seller = variant["skuSeller"]
        info = snapshot["members"][seller]
        enabled.append(info["sku"])
        if (
            info["approval"] != "approved"
            or type(info["quantity"]) is not int
            or info["quantity"] < 0
        ):
            raise InvalidStateError("变体审核或库存不确定")
        if info["quantity"] == 0:
            targets.append(info["sku"])
            variant["status"] = "DISABLED"
    if (
        not targets
        or snapshot["status"] != "ENABLED"
        or snapshot["approval"] != "approved"
    ):
        raise InvalidStateError("没有可停用的已审核零库存变体")
    return doc, sorted(targets), len(targets) == len(enabled)


class ParisZero:
    def __init__(self, stock):
        self.s = stock

    def account(self, ctx, key, write=False):
        self.s._authorize(ctx, "execute")
        if not ctx.has_capability(Capability.ADMIN) or ctx.actor.startswith("machine:"):
            raise PermissionDeniedError("Paris 停用仅限管理员")
        account = self.s._account(ctx, key)
        if (
            getattr(account.channel, "value", account.channel) != "paris"
            or account.channel_account_key != key
        ):
            raise InvalidArgumentError("请选择 Paris 店铺")
        if write:
            if not ctx.idempotency_key:
                raise InvalidArgumentError("需要幂等键")
            self.s._write_gate.require_write_allowed(ctx, "channel.write")
        return account

    def candidates(self, ctx, key, offset):
        account = self.account(ctx, key)
        if type(offset) is not int or offset < 0:
            raise InvalidArgumentError("分页参数无效")
        try:
            return self.s._gateway.zero_candidates(account, offset)
        except Exception:
            raise InvalidStateError("无法核实 Paris 库存分页") from None

    def preview(self, ctx, key, item):
        account = self.account(ctx, key, True)
        if not re.fullmatch("MK[A-Z0-9]{1,30}", item):
            raise InvalidArgumentError("无效刊登编号")
        try:
            snap = self.s._gateway.zero_snapshot(account, item)
        except Exception:
            raise InvalidStateError(
                "无法完整核实 Paris 商品与库存",
                details={"reason": "paris_snapshot_incomplete"},
            ) from None
        doc, targets, whole = proposal(snap)
        now = self.s._now()
        row = dict(
            row_id=uuid.uuid4().hex,
            item_id=item,
            variation_id=None,
            stock_identity="paris-zero:" + item,
            before_quantity=None,
            target_quantity=None,
            observed_at=now.isoformat(),
            status="READY",
            fingerprint=_digest(snap),
            expected_document=_digest(doc),
            members=snap["members"],
            targets=targets,
            whole_listing=whole,
        )
        plan = dict(
            plan_id=uuid.uuid4().hex,
            action=ACTION,
            account_key=key,
            status="PREVIEW",
            version=1,
            created_at=now.isoformat(),
            expires_at=(now + timedelta(minutes=15)).isoformat(),
            reason="停用零库存刊登或变体",
            rows=[row],
        )
        return self.s._store.save_preview(
            ctx,
            plan,
            actor=ctx.actor,
            idempotency_key=ctx.idempotency_key,
            fingerprint=_digest([ACTION, key, item]),
            write_gate=self.s._write_gate,
        )

    def get(self, ctx, key, pid):
        self.account(ctx, key)
        plan = self.s._store.get_plan(pid)
        if not plan or plan.get("action") != ACTION or plan["account_key"] != key:
            raise NotFoundError("找不到停用计划")
        return plan

    def confirm(self, ctx, key, pid, version):
        account = self.account(ctx, key, True)
        self.get(ctx, key, pid)
        if type(version) is not int or version < 1:
            raise InvalidArgumentError("计划版本无效")
        with self.s._store.execution_guard(pid):
            plan = self.s._store.confirm_plan(
                ctx,
                pid,
                expected_version=version,
                idempotency_key=ctx.idempotency_key,
                fingerprint=_digest([ACTION, key, pid, version]),
                now=self.s._now().isoformat(),
                write_gate=self.s._write_gate,
            )
            if plan.pop("_confirm_replay", False):
                return plan
            claim = self.s._store.claim_next(ctx, pid, write_gate=self.s._write_gate)
            if not claim:
                return self.get(ctx, key, pid)
            row = claim["row"]
            try:
                snap = self.s._gateway.zero_snapshot(account, row["item_id"])
                if _digest(snap) != row["fingerprint"]:
                    raise ValueError()
                doc, targets, whole = proposal(snap)
                if (
                    targets != row["targets"]
                    or whole != row["whole_listing"]
                    or _digest(doc) != row["expected_document"]
                ):
                    raise ValueError()
            except Exception:
                return self.s._finish(
                    ctx, pid, row, "STALE", "商品或库存变化，未发送", None, True
                )
            try:
                self.s._write_gate.require_write_allowed(ctx, "channel.write")
                self.s._gateway.disable_zero(
                    account, row["item_id"], doc, snap["seller"]
                )
            except Exception:
                return self.s._finish(
                    ctx, pid, row, "UNKNOWN", "请求结果不确定，仅可核对", None, False
                )
            return self.verify(ctx, account, pid, row, False)

    def reconcile(self, ctx, key, pid):
        account = self.account(ctx, key, True)
        with self.s._store.execution_guard(pid):
            plan = self.get(ctx, key, pid)
            row = plan["rows"][0]
            if row["status"] not in ("UNKNOWN", "SENDING"):
                return plan
            return self.verify(ctx, account, pid, row, True)

    def verify(self, ctx, account, pid, row, reconcile):
        observed = {}
        ok = False
        try:
            snap = self.s._gateway.zero_snapshot(account, row["item_id"])
            observed = {
                "listing_status": snap["status"],
                "variants": {
                    x["skuSeller"]: x["status"] for x in snap["document"]["variants"]
                },
            }
            ok = (
                snap["status"] == ("DISABLED" if row["whole_listing"] else "ENABLED")
                and snap["approval"] == "approved"
                and snap["members"] == row["members"]
                and _digest(snap["document"]) == row["expected_document"]
            )
        except Exception:
            pass
        return self.s._finish(
            ctx,
            pid,
            row,
            "SUCCEEDED" if ok else "UNKNOWN",
            None if ok else "未确认全部目标状态或其他字段变化，仅可核对",
            observed,
            ok,
            reconcile=reconcile,
        )
