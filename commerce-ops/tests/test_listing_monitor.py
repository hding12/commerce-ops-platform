from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as Stub

import pytest

from commerce_ops.application.channel.listing_monitor import ListingMonitor, observations
from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import ExecutionContext, Capability, Source, PermissionDeniedError

now = datetime.now(timezone.utc)
ctx = ExecutionContext("test", Source.CLI, frozenset({Capability.READ, Capability.CHANNEL_SYNC}))
account = Stub(channel_account_key="shop", channel=Channel.MERCADO_LIBRE,
               status=ChannelAccountStatus.ENABLED, config_profile={"site_id": "MLC"})


def listing(key="1", **kw):
    return Stub(**dict(dict(channel_account_key="shop", listing_key=key, channel=account.channel,
                    external_listing_id="MLC"+key, lifecycle_status="active",
                    created_at=now-timedelta(days=10)), **kw))


def cache(row, values, hours=2):
    snap = Stub(**vars(row), observed_at=now-timedelta(hours=hours), values=values)
    return Stub(get_many=lambda shop, keys: {row.listing_key: snap})


def test_cached_moderation_and_recovery():
    row = listing()
    def state(values):
        return observations(ctx, account, [row], cache(row, values), now)["1"]
    blocked = state({"status":"under_review","sub_status":"forbidden","moderation.count":1,
                     "moderation.0.code":"DOMAIN_WRONG_CATEG_V2","moderation.is_stale":1})
    assert blocked["forbidden"] and blocked["alert"] and blocked["stale"] and blocked["reason_stale"]
    active = state({"status":"active","moderation.error_code":"not_found"})
    assert not active["alert"] and not active["stale"]
    assert state({"status":"active","moderation.count":1})["alert"]
    assert not state({"status":"active","moderation.count":1, "moderation.is_stale":1,
                      "moderation.error_code":"not_found"})["alert"]
    assert observations(ctx, account, [row], cache(listing(channel_account_key="other"), {}), now)["1"]["status"] == "unknown"
    with pytest.raises(PermissionDeniedError):
        observations(ExecutionContext("x", Source.CLI, frozenset({Capability.READ})), account, [row], None, now)


def test_monitor_single_lookup_and_failure_cooldown():
    calls = []
    rows = [listing("1", lifecycle_status="external_deleted"), listing("2",channel_account_key="other"),
            listing("3",external_listing_id="MLA123"),listing("4"),listing("5",created_at=now),listing("6")]
    query = Stub(list_accounts=lambda ctx:[account], list_listings_for_account=lambda ctx,key:rows)
    def get_many(shop, keys):
        assert set(keys) == {"4","5","6"}
        return {k: Stub(**vars(rows[int(k)-1]), observed_at=now-timedelta(hours=2), values={"status":"active"})
                for k in ("4","5")}
    def lookup(acc, row):
        calls.append(row.listing_key)
        return Stub(is_current=False, failure=Stub(kind="rate_limit"))
    monitor = ListingMonitor(query,Stub(get_many=get_many),Stub(query=lookup),lambda:now)
    assert monitor.tick() == "limited" and calls == ["5"]
    assert monitor.tick() == "limited" and calls == ["5","6"]
    assert monitor.tick() == "idle"

def test_urgent_lane_does_not_starve_regular_listing():
    calls = []
    rows = [listing("1")] + [listing(str(i), created_at=now) for i in (2,3,4)]
    query = Stub(list_accounts=lambda ctx:[account], list_listings_for_account=lambda ctx,key:rows)
    def lookup(acc, row):
        calls.append(row.listing_key)
        return Stub(is_current=False, failure=Stub(kind="listing"))
    monitor = ListingMonitor(query, Stub(get_many=lambda *args:{}), Stub(query=lookup),lambda:now)
    for _ in range(4):
        assert monitor.tick() == "unavailable"
    assert calls == ["2","3","1","4"]
    assert monitor.tick() == "idle"
