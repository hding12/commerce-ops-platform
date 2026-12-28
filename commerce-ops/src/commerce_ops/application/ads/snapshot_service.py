"""账户授权下的完整只读广告导出；无持久任务或业务写入。"""
from commerce_ops.application.api_usage import metered
from datetime import datetime
from zoneinfo import ZoneInfo

from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts.errors import NotFoundError, PermissionDeniedError
from .permissions import require_ads_access
from .read_service import _validate_query, _query_key


class AdsSnapshotService:
    def __init__(self, *, accounts, grants, exporter, clock, costing_service=None):
        self.accounts, self.grants, self.exporter, self.clock = accounts, grants, exporter, clock
        self.costing = costing_service

    def validate(self, context, account_key, *, date_from, date_to):
        require_ads_access(context, account_key, grants=self.grants, action="read")
        today = self.clock().astimezone(ZoneInfo("America/Santiago")).date()
        _validate_query(date_from, date_to, None, today=today)
        account = self.accounts.get_account(account_key)
        if account is None or account.channel is not Channel.MERCADO_LIBRE or account.status is not ChannelAccountStatus.ENABLED:
            raise NotFoundError("Ads account was not found", details={"reason": "account_not_found"})
        return account

    @metered("广告", "广告快照")
    def collect(self, context, account_key, *, date_from, date_to, on_progress, cancelled):
        account = self.validate(context, account_key, date_from=date_from, date_to=date_to)
        binding = _query_key(date_from, date_to, None, account)

        def check_access():
            current = self.validate(context, account_key, date_from=date_from, date_to=date_to)
            if _query_key(date_from, date_to, None, current) != binding:
                raise PermissionDeniedError("Ads account binding changed", details={"reason": "account_binding_changed"})

        result = self.exporter.collect(account, date_from=date_from, date_to=date_to,
                                       on_progress=on_progress, check_access=check_access, cancelled=cancelled)
        check_access()
        if self.costing is not None:
            from commerce_ops.application.cost_sources.exports import cost_evidence
            rows = result.get("ad_state_observations", [])
            estimates = cost_evidence(self.costing, context, account_key, [r.get("item_id") for r in rows])
            result["cost_estimate_basis"] = "latest_saved_estimate_not_historical_actual_cost"
            for row in rows:
                row["cost_estimates"] = estimates.get(row.get("item_id"), [])
            check_access()
        return result


class AdsServices:
    """组合两个只读用例，保持已有页面与CSV接口兼容。"""
    def __init__(self, read, snapshot, analytics=None):
        self.read, self.snapshot = read, snapshot
        self.analytics = analytics

    def accounts(self, *args, **kwargs):
        return self.read.accounts(*args, **kwargs)

    def report(self, *args, **kwargs):
        return self.read.report(*args, **kwargs)

    def export_csv(self, *args, **kwargs):
        return self.read.export_csv(*args, **kwargs)

    def validate_export(self, *args, **kwargs):
        return self.snapshot.validate(*args, **kwargs)

    def export_snapshot(self, *args, **kwargs):
        return self.snapshot.collect(*args, **kwargs)
