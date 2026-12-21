"""仅为已有完整流水追加官方合单费用凭据。"""
from copy import deepcopy
from commerce_ops.application.finance.service import _public_job, _safe_error
from commerce_ops.application.contracts import InvalidStateError, Source, PermissionDeniedError


def refresh_pack_fees(service, context, account, month):
    service._identity(context, sync=True)
    if context.source != Source.CLI:
        raise PermissionDeniedError("CLI only")
    key = f"pack-fees-{month}-v1"
    if context.idempotency_key != key or service._period(month) != [month]:
        raise InvalidStateError("Expected one month and matching request identity")
    keys, months = service._account_keys(context, account), [month]
    snapshots = service._store.load_months(keys, months)
    if keys != [account] or len(snapshots) != 1:
        raise InvalidStateError("Missing finance snapshot")
    p = snapshots[0]["payload"]
    old = p.get("cash") or {}
    if not p.get("complete") or not old.get("complete"):
        raise InvalidStateError("Incomplete source")
    gate = service._gate
    gate.require_write_allowed(context, "finance.sync")
    store = service._store
    args = dict(context=context, write_gate=gate)
    job = store.create_job(**args, account_keys=keys, months=months, period=month,
                           idempotency_key="monthly-cash:"+key, now=service._clock())
    args["job_id"] = job["job_id"]
    if job.get("replayed") or not store.claim_job(**args, now=service._clock()):
        return _public_job(job, service._clock())
    try:
        candidate = deepcopy(old)
        candidate.pop("supplemental_fees_pending", None)
        service._supplement_fees(context, account, candidate, deepcopy(p), old)
        fees = candidate.get("supplemental_fees", [])
        index = {x["detail_id"]: x for x in fees}
        if (candidate.get("supplemental_fees_pending") or len(index) != len(fees)
                or not fees or any(index.get(x["detail_id"]) != x for x in old.get("supplemental_fees", []))
                or any(not x.get("order_ids") or not set(x["order_ids"]) <= old["orders"].keys() for x in fees)):
            raise InvalidStateError("Incomplete or conflicting fee evidence")
        cash = dict(old, supplemental_fees=fees)
        cash.pop("supplemental_fees_pending", None)
        if account not in service._account_keys(context, None):
            raise InvalidStateError("Account changed")
        store.replace_cash_snapshot(**args, account_key=account, month=month,
                                    expected_payload=p, payload=dict(p, cash=cash), now=service._clock())
        store.progress_job(**args, completed_months=1, now=service._clock())
    except Exception as exc:
        store.finish_job(**args, status="failed", last_error_code=_safe_error(exc), now=service._clock())
        raise
    store.finish_job(**args, status="succeeded", last_error_code=None, now=service._clock())
    return _public_job(store.get_job(job["job_id"]), service._clock())
