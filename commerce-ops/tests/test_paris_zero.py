from copy import deepcopy
from types import SimpleNamespace
import pytest
from test_direct_channel_stock import (
    setup,
    context,
    Capability,
    ChannelAccount,
    Channel,
    SQLiteChannelAccountRepository,
    PermissionDeniedError,
)
from commerce_ops.application.inventory.paris_zero import (
    ParisZero,
    InvalidStateError,
    NotFoundError,
)

key = "paris-1"


def admin(idem):
    return context(
        "admin", {Capability.ADMIN, Capability.CHANNEL_PUBLISH, Capability.READ}, idem
    )


@pytest.fixture
def service(tmp_path):
    s, g, store = setup(tmp_path)
    a = ChannelAccount(Channel.PARIS, key, "Synthetic", "fake-ref")
    SQLiteChannelAccountRepository(store._database).create(a)
    s._accounts = SimpleNamespace(get_account=lambda ctx, k: a if k == key else None)
    g.snap = dict(
        document=dict(
            variants=[
                dict(skuSeller=k, status="DISABLED" if k == "c" else "ENABLED")
                for k in "abc"
            ]
        ),
        members={
            k: dict(sku="MK1-" + str(i), quantity=q, approval="approved")
            for i, (k, q) in enumerate(zip("abc", [0, 3, 0]))
        },
        status="ENABLED",
        approval="approved",
        seller="test",
    )
    g.zero_snapshot = lambda a, i: deepcopy(g.snap)

    def send(a, i, d, seller):
        assert seller == "test"
        g.writes.append(d)
        g.snap["document"] = d
        if all(v["status"] == "DISABLED" for v in d["variants"]) and not getattr(
            g, "lag", False
        ):
            g.snap["status"] = "DISABLED"
        if g.unknown:
            raise TimeoutError()

    g.disable_zero = send
    return ParisZero(s), g


@pytest.mark.parametrize("whole", [True, False])
def test_confirm(service, whole):
    z, g = service
    if whole:
        g.snap["members"]["b"]["quantity"] = 0
    p = z.preview(admin("pre"), key, "MK1")
    assert p["rows"][0]["whole_listing"] is whole
    pid = p["plan_id"]
    with pytest.raises(NotFoundError):
        z.s.get(admin("read"), key, pid)
    for _ in range(2):
        result = z.confirm(admin("confirm"), key, pid, 1)
        assert result["status"] == "SUCCEEDED"
    assert len(g.writes) == 1
    assert [x["status"] for x in g.writes[0]["variants"]] == [
        "DISABLED",
        "DISABLED" if whole else "ENABLED",
        "DISABLED",
    ]


def test_stale(service):
    z, g = service
    pid = z.preview(admin("pre"), key, "MK1")["plan_id"]
    g.snap["members"]["a"]["quantity"] = 2
    assert z.confirm(admin("confirm"), key, pid, 1)["rows"][0]["status"] == "STALE"
    with pytest.raises(InvalidStateError):
        z.preview(admin("pre2"), key, "MK1")
    assert not g.writes


def test_unconfirmed(service):
    z, g = service
    g.lag = True
    g.snap["members"]["b"]["quantity"] = 0
    pid = z.preview(admin("pre"), key, "MK1")["plan_id"]
    assert z.confirm(admin("confirm"), key, pid, 1)["rows"][0]["status"] == "UNKNOWN"
    g.snap["status"] = "DISABLED"
    assert z.reconcile(admin("check"), key, pid)["status"] == "SUCCEEDED"
    assert len(g.writes) == 1


def test_timeout(service):
    z, g = service
    g.unknown = True
    pid = z.preview(admin("pre"), key, "MK1")["plan_id"]
    assert z.confirm(admin("confirm"), key, pid, 1)["rows"][0]["status"] == "UNKNOWN"
    assert z.reconcile(admin("check"), key, pid)["status"] == "SUCCEEDED"
    assert len(g.writes) == 1


def test_denied(service):
    z, g = service
    with pytest.raises(PermissionDeniedError):
        z.preview(context("writer", {Capability.CHANNEL_PUBLISH}, "pre"), key, "MK1")
    with pytest.raises(NotFoundError):
        z.preview(admin("pre"), "other", "MK1")
    g.snap["members"]["a"]["quantity"] = None
    with pytest.raises(InvalidStateError):
        z.preview(admin("pre"), key, "MK1")


def test_candidates_and_send():
    from commerce_ops.infrastructure.paris_zero_gateway import candidates, disable

    sent = []

    def ok(data):
        return SimpleNamespace(ok=True, status_code=200, data=data)

    p = SimpleNamespace(
        get_stock=lambda q: ok(
            dict(
                pagging=dict(quantity=4, limit=100, offset=0),
                skus=[
                    dict(sku="MK1-" + str(i), quantity=q)
                    for i, q in enumerate([0, 0, 1, None])
                ],
            )
        ),
        authenticate=lambda: ok({"jwtPayload": {"seller_id": "test"}}),
        update_product=lambda i, d: sent.append(i) or ok({"id": i}),
    )
    g = SimpleNamespace(_public=lambda a: p)
    result = candidates(g, None, 0)
    assert (
        result["items"] == {"MK1": ["MK1-0", "MK1-1"]}
        and result["unresolved_rows"] == 1
    )
    with pytest.raises(ValueError):
        disable(g, None, "MK1", {}, "other")
    disable(g, None, "MK1", {}, "test")
    assert sent == ["MK1"]


def test_http(service):
    from test_channel_inventory_api import (
        make_harness,
        InventoryApiServices,
        create_app,
        FixedUserAccessResolver,
        Role,
        SECRET,
        TestClient,
        headers,
    )

    h = make_harness()
    z, g = service
    bundle = InventoryApiServices(
        h.queries,
        h.commands,
        h.alloc_query,
        h.alloc_commands,
        h.media_query,
        h.clock,
        channel_stock=z.s,
        channel_stock_catalog=SimpleNamespace(
            accounts=lambda: None, catalog=lambda: None
        ),
    )
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"dana": Role.ADMIN}),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient"},
        allowed_hosts={"testserver"},
        inventory_services=bundle,
    )
    c = TestClient(app)
    base = "/api/v1/channel/inventory/accounts/paris-1/paris/disable-zero"
    r = c.post(base + "/preview", headers=headers(app), json={"item_id": "MK1"})
    assert r.status_code == 200, r.text
    path = base + "/" + r.json()["data"]["plan_id"] + "/confirm"
    hd = {**headers(app), "Idempotency-Key": "another"}
    assert c.post(path, headers=hd, json={"expected_version": 1}).status_code in (
        400,
        422,
    )
    assert not g.writes
    r = c.post(
        path, headers=hd, json={"expected_version": 1, "confirm": "DISABLE_ZERO"}
    )
    assert r.status_code == 200 and r.json()["data"]["status"] == "SUCCEEDED", r.text


def test_unknown_blocks_second_plan(service):
    z, g = service

    def lost(*args):
        g.writes.append(1)
        raise TimeoutError()

    g.disable_zero = lost
    for i, expected in enumerate(["UNKNOWN", "BLOCKED"]):
        pid = z.preview(admin("p" + str(i)), key, "MK1")["plan_id"]
        result = z.confirm(admin("c" + str(i)), key, pid, 1)
        assert result["rows"][0]["status"] == expected
    assert len(g.writes) == 1
