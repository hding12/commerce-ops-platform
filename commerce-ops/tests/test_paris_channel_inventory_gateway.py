from types import SimpleNamespace

from commerce_ops.infrastructure.paris_channel_inventory_gateway import ParisDirectStockGateway


class Result:
    def __init__(self, data, status=200, ok=True):
        self.data, self.status_code, self.ok = data, status, ok


class Public:
    def __init__(self, *, product=None, pages=None):
        self.product = product or {"id": "MK-PARENT", "sellerId": "seller", "status": "ENABLED",
                                   "variants": [{"id": "7", "sku": "MK-7", "skuSeller": "S-7"}]}
        self.pages = pages or [{"pagging": {"quantity": 1, "limit": 100, "offset": 0},
                                 "skus": [{"sku": "MK-7", "quantity": 4, "availableStock": 4,
                                           "warehouseName": "Store", "isFulfillment": False}]}]
        self.calls, self.writes, self.auth_calls = [], [], 0

    def get_product(self, pid):
        self.calls.append(("product", pid)); return Result(self.product)

    def authenticate(self):
        self.auth_calls += 1
        return Result({"accessToken": "synthetic-token", "jwtPayload": {"seller_id": "seller"}})

    def get_stock(self, params):
        self.calls.append(("stock", dict(params)))
        return Result(self.pages[min(int(params["offset"]) // 100, len(self.pages)-1)])

    def set_stock(self, skus):
        self.writes.append(skus); return Result({"stock": skus})


def setup(public=None):
    from commerce_ops.application.channel.accounts import Channel, ChannelAccount
    account = ChannelAccount(channel=Channel.PARIS, channel_account_key="seller", display_name="Synthetic",
                             credential_ref="cred", config_profile={"public_base_url": "https://api-developers.ecomm.cencosud.com"})
    public = public or Public()
    resolver = SimpleNamespace(paris_credentials_for=lambda ref: None)
    gateway = ParisDirectStockGateway(resolver, session_builder=lambda **kw: SimpleNamespace(public=public))
    return gateway, account, public


def test_read_uses_verified_variant_and_precise_marketplace_sku():
    gateway, account, public = setup()
    row = gateway.read(account, "MK-PARENT", "7")
    assert row["quantity"] == 4 and row["can_write"] is True
    assert row["stock_identity"] and row["fingerprint"]
    assert public.calls[-1] == ("stock", {"sku": "MK-7", "limit": "100", "offset": "0"})


def test_read_many_reuses_parent_product_within_batch_only():
    gateway, account, public = setup()
    gateway.read_many(account, [{"item_id": "MK-PARENT", "variation_id": "7"},
                                {"item_id": "MK-PARENT", "variation_id": "7"}])
    assert [c for c in public.calls if c[0] == "product"] == [("product", "MK-PARENT")]
    assert public.auth_calls == 1
    assert [c for c in public.calls if c[0] == "stock"] == [
        ("stock", {"sku": "MK-7", "limit": "100", "offset": "0"}),
        ("stock", {"sku": "MK-7", "limit": "100", "offset": "0"})]
    single = gateway.read(account, "MK-PARENT", "7")
    batch_row = gateway.read_many(account, [{"item_id": "MK-PARENT", "variation_id": "7"}])[0]
    assert batch_row["fingerprint"] == single["fingerprint"]
    assert gateway.write(account, "MK-PARENT", "7", 0, batch_row["fingerprint"])["status"] == "accepted"


def test_read_many_authentication_failure_stops_before_product_and_stock_reads():
    class AuthFailure(Public):
        def authenticate(self):
            self.auth_calls += 1
            return Result(None, status=401, ok=False)
    gateway, account, public = setup(AuthFailure())
    result = gateway.read_many(account, [{"item_id": "MK-PARENT", "variation_id": "7"}])
    assert result[0]["quantity"] is None
    assert public.auth_calls == 1
    assert public.calls == []


def test_read_many_owner_mismatch_does_not_query_stock_for_foreign_product():
    product = {"id": "MK-PARENT", "sellerId": "another-seller", "status": "ENABLED",
               "variants": [{"id": "7", "sku": "MK-7", "skuSeller": "S-7"}]}
    gateway, account, public = setup(Public(product=product))
    result = gateway.read_many(account, [{"item_id": "MK-PARENT", "variation_id": "7"}])
    assert result[0]["reason"] == "account_mismatch"
    assert not any(call[0] == "stock" for call in public.calls)


def test_write_sends_only_stock_fields_and_accepts_zero_target():
    gateway, account, public = setup()
    live = gateway.read(account, "MK-PARENT", "7")
    result = gateway.write(account, "MK-PARENT", "7", 0, live["fingerprint"])
    assert result["status"] == "accepted"
    assert public.writes == [[{"sku": "MK-7", "quantity": 0}]]


def test_rejects_owner_mismatch_and_full_or_ambiguous_inventory():
    product = {"id": "MK-PARENT", "sellerId": "other", "status": "ENABLED",
               "variants": [{"id": "7", "sku": "MK-7", "skuSeller": "S-7"}]}
    gateway, account, _ = setup(Public(product=product))
    assert gateway.read(account, "MK-PARENT", "7")["reason"] == "account_mismatch"
    gateway, account, _ = setup(Public(pages=[{"pagging": {"quantity": 1}, "skus": [
        {"sku": "MK-7", "quantity": 4, "availableStock": 4, "warehouseName": "Fulfillment", "isFulfillment": True}]}]))
    assert gateway.read(account, "MK-PARENT", "7")["can_write"] is False


def test_rejects_quantity_available_delta_unknown_fulfillment_and_unfiltered_rows():
    delta = {"pagging": {"quantity": 1, "limit": 100, "offset": 0}, "skus": [
        {"sku": "MK-7", "quantity": 4, "availableStock": 3, "warehouseName": "Store", "isFulfillment": False}]}
    gateway, account, _ = setup(Public(pages=[delta]))
    assert gateway.read(account, "MK-PARENT", "7")["reason"] == "stock_quantity_ambiguous"
    unknown_full = {"pagging": {"quantity": 1, "limit": 100, "offset": 0}, "skus": [
        {"sku": "MK-7", "quantity": 4, "availableStock": 4, "warehouseName": "Store"}]}
    gateway, account, _ = setup(Public(pages=[unknown_full]))
    assert gateway.read(account, "MK-PARENT", "7")["can_write"] is False


def test_rejects_stock_seller_sku_mismatch_negative_quantity_and_pagination_overflow():
    wrong_seller = {"pagging": {"quantity": 1, "limit": 100, "offset": 0}, "skus": [
        {"sku": "MK-7", "sku_seller": "OTHER", "quantity": 2, "availableStock": 2,
         "warehouseName": "Store", "isFulfillment": False}]}
    gateway, account, _ = setup(Public(pages=[wrong_seller]))
    assert gateway.read(account, "MK-PARENT", "7")["reason"] == "stock_identity_mismatch"
    negative = {"pagging": {"quantity": 1, "limit": 100, "offset": 0}, "skus": [
        {"sku": "MK-7", "quantity": -1, "availableStock": -1, "warehouseName": "Store", "isFulfillment": False}]}
    gateway, account, _ = setup(Public(pages=[negative]))
    assert gateway.read(account, "MK-PARENT", "7")["reason"] == "stock_quantity_ambiguous"
    overflow = {"pagging": {"quantity": 1, "limit": 100, "offset": 0}, "skus": [
        {"sku": "MK-7", "quantity": 1, "availableStock": 1, "warehouseName": "Store", "isFulfillment": False},
        {"sku": "MK-7", "quantity": 1, "availableStock": 1, "warehouseName": "Store", "isFulfillment": False}]}
    gateway, account, _ = setup(Public(pages=[overflow]))
    assert gateway.read(account, "MK-PARENT", "7")["reason"] == "read_failed"


def test_unsafe_parent_or_variant_ids_never_reach_public_client():
    gateway, account, public = setup()
    for item, variation in (("MK-PARENT?x=1", "7"), ("MK-PARENT", "7/../stock")):
        row = gateway.read(account, item, variation)
        assert not row["can_write"]
    rows = gateway.read_many(account, [{"item_id": "MK-PARENT?x=1", "variation_id": "7"}])
    assert not rows[0]["can_write"]
    assert all(call[0] != "product" for call in public.calls)
    foreign = {"pagging": {"quantity": 1, "limit": 100, "offset": 0}, "skus": [
        {"sku": "OTHER", "quantity": 4, "availableStock": 4, "warehouseName": "Store", "isFulfillment": False}]}
    gateway, account, _ = setup(Public(pages=[foreign]))
    assert gateway.read(account, "MK-PARENT", "7")["can_write"] is False


def test_pagination_reads_every_page_and_rejects_repeated_page():
    first = {"pagging": {"quantity": 101, "limit": 100, "offset": 0},
             "skus": [{"sku": "MK-7", "quantity": 4, "availableStock": 4,
                       "warehouseName": f"Store-{i}", "isFulfillment": False} for i in range(100)]}
    second = {"pagging": {"quantity": 101, "limit": 100, "offset": 100}, "skus": [
        {"sku": "MK-7", "quantity": 4, "availableStock": 4, "warehouseName": "Store", "isFulfillment": False}]}
    gateway, account, public = setup(Public(pages=[first, second]))
    assert gateway.read(account, "MK-PARENT", "7")["reason"] == "stock_ambiguous"
    assert [c[1]["offset"] for c in public.calls if c[0] == "stock"] == ["0", "100"]
    gateway, account, _ = setup(Public(pages=[first, first]))
    assert gateway.read(account, "MK-PARENT", "7")["can_write"] is False


def test_real_public_client_and_session_compose_stock_gateway_over_synthetic_http():
    from urllib.parse import urlsplit, parse_qs
    from paris_ops.clients.http import ApiResult
    from paris_ops.clients.public_api import PublicApiClient
    from paris_ops.adapters.v2.session import ParisSession

    class SyntheticHttp:
        def __init__(self): self.calls = []; self.quantity = 4
        def post(self, path, *, headers=None, body=None):
            self.calls.append(("POST", path, body))
            if path == "/v1/auth/apiKey":
                return ApiResult(True, 200, {"accessToken": "fake", "jwtPayload": {"seller_id": "seller"}})
            if path == "/v2/stock":
                self.quantity = body["skus"][0]["quantity"]
                return ApiResult(True, 200, {"stock": body["skus"]})
            return ApiResult(False, 404, None)
        def get(self, path, *, headers=None):
            self.calls.append(("GET", path, None))
            if path == "/v2/products/MK-PARENT":
                return ApiResult(True, 200, {"id": "MK-PARENT", "sellerId": "seller", "status": "ENABLED",
                    "variants": [{"id": "7", "sku": "MK-7", "skuSeller": "S-7"}]})
            parsed = urlsplit(path)
            if parsed.path == "/v2/stock":
                query = parse_qs(parsed.query)
                offset = int(query["offset"][0])
                return ApiResult(True, 200, {"pagging": {"quantity": 1, "limit": 100, "offset": offset},
                    "skus": [{"sku": "MK-7", "quantity": self.quantity, "availableStock": self.quantity,
                              "warehouseName": "Store", "isFulfillment": False}]})
            return ApiResult(False, 404, None)

    client = PublicApiClient(base_url="https://synthetic.invalid", api_key="invalid-synthetic")
    http = SyntheticHttp(); client._http = http
    resolver = SimpleNamespace(paris_credentials_for=lambda ref: None)
    gateway, account, _ = setup()
    gateway = ParisDirectStockGateway(resolver,
        session_builder=lambda **kwargs: ParisSession(public=client, channel_account_key="synthetic"))
    row = gateway.read(account, "MK-PARENT", "7")
    assert row["quantity"] == 4 and row["can_write"]
    result = gateway.write(account, "MK-PARENT", "7", 0, row["fingerprint"])
    assert result["status"] == "accepted"
    assert ("POST", "/v2/stock", {"skus": [{"sku": "MK-7", "quantity": 0}]}) in http.calls
    after = gateway.read(account, "MK-PARENT", "7")
    assert after["quantity"] == 0 and after["can_write"]
    assert all("price" not in repr(call).lower() and "status" not in repr(call).lower() for call in http.calls if call[0] == "POST" and call[1] == "/v2/stock")


def test_http_408_stock_write_remains_unknown():
    from paris_ops.clients.http import ApiResult
    class TimeoutPublic(Public):
        def set_stock(self, skus): return ApiResult(False, 408, None)
    gateway, account, _ = setup(TimeoutPublic())
    live = gateway.read(account, "MK-PARENT", "7")
    result = gateway.write(account, "MK-PARENT", "7", 0, live["fingerprint"])
    assert result == {"status": "unknown", "reason": "request_outcome_unknown"}


def test_default_paris_session_builder_uses_account_config_and_resolver(monkeypatch):
    from paris_ops.clients.http import ApiResult
    from paris_ops.clients.public_api import PublicApiClient
    from commerce_ops.infrastructure.credentials.model import ParisCredential

    class SyntheticHttp:
        quantity = 2
        def post(self, path, *, headers=None, body=None):
            if path == "/v2/stock":
                self.quantity = body["skus"][0]["quantity"]
            return ApiResult(True, 200, {"accessToken": "synthetic", "jwtPayload": {"seller_id": "seller"}})
        def get(self, path, *, headers=None):
            if path == "/v2/products/MK-PARENT":
                return ApiResult(True, 200, {"id": "MK-PARENT", "sellerId": "seller", "status": "ENABLED",
                    "variants": [{"id": "7", "sku": "MK-7", "skuSeller": "S-7"}]})
            return ApiResult(True, 200, {"pagging": {"quantity": 1, "limit": 100, "offset": 0}, "skus": [
                {"sku": "MK-7", "quantity": self.quantity, "availableStock": self.quantity, "warehouseName": "Store", "isFulfillment": False}]})

    http = SyntheticHttp()
    monkeypatch.setattr(PublicApiClient, "http", property(lambda self: http))
    resolver = SimpleNamespace(paris_credentials_for=lambda ref: ParisCredential("synthetic-invalid"))
    gateway, account, _ = setup()
    gateway = ParisDirectStockGateway(resolver)
    row = gateway.read(account, "MK-PARENT", "7")
    assert row["quantity"] == 2 and row["can_write"]
    result = gateway.write(account, "MK-PARENT", "7", 0, row["fingerprint"])
    assert result["status"] == "accepted"
    assert gateway.read(account, "MK-PARENT", "7")["quantity"] == 0


def test_disabled_listing_preserves_approval_without_changing_write_gate():
    for approval in ("pending", "rejected", "approved", None):
        gateway, account, public = setup()
        public.product.update(status="DISABLED", statusApproval=approval)
        public.product["variants"][0].update(status="LOCKED", statusApproval=approval,
            rejectionReasons=[{"code": "IMAGE", "message": "Imagen inválida"}] if approval == "rejected" else [])
        row = gateway.read(account, "MK-PARENT", "7")
        assert row["approval_status"] == approval
        assert row["variant_status"] == "LOCKED"
        assert row["quantity"] == 4 and row["can_write"] is False
        assert row["reason"] == "listing_not_writable"
        assert row["rejection_reason"] == ("Imagen inválida" if approval == "rejected" else None)
        assert gateway.write(account, "MK-PARENT", "7", 0, row["fingerprint"])["status"] == "rejected"
        assert public.writes == []


def test_approval_metadata_survives_unavailable_stock():
    gateway, account, public = setup()
    public.product.update(status="DISABLED", statusApproval="pending")
    public.pages = [{"pagging": {"quantity": 0}, "skus": []}]
    row = gateway.read(account, "MK-PARENT", "7")
    assert row["approval_status"] == "pending"
    assert row["quantity"] is None and not row["can_write"]


def test_one_failed_product_does_not_erase_other_inventory_results():
    class Partial(Public):
        def get_product(self, pid):
            if pid == "MK-FAILED":
                raise TimeoutError("synthetic")
            return super().get_product(pid)
    gateway, account, public = setup(Partial())
    rows = gateway.read_many(account, [{"item_id": "MK-FAILED", "variation_id": "7"},
                                       {"item_id": "MK-PARENT", "variation_id": "7"}])
    assert rows[0]["quantity"] is None
    assert rows[1]["quantity"] == 4
    assert public.writes == []


def test_batch_preserves_safe_failure_stage_and_status():
    for method, stage in [('authenticate','authentication'),('get_product','product'),('get_stock','stock_check')]:
        gateway, account, public = setup()
        setattr(public, method, lambda *args: Result({"private":"not-exported"},429,False))
        row, = gateway.read_many(account,[{"item_id":"MK-PARENT","variation_id":"7"}])
        assert row.get("http_status")==429 and row.get("read_stage")==stage
        assert row["quantity"] is None and not row["can_write"] and "not-exported" not in str(row)


def test_batch_timeout_does_not_expose_exception_or_trigger_writes():
    gateway, account, public = setup()
    def timeout(*args):
        raise TimeoutError("private detail")
    public.get_product = timeout
    rows = gateway.read_many(account, [{"item_id":"MK-PARENT", "variation_id":str(i)} for i in range(4)])
    assert len(rows) == 4 and not public.writes
    assert all(r["read_reason"] == "timeout" and r["read_stage"] == "product" for r in rows)
    assert "private detail" not in str(rows)


def test_parallel_read_preserves_sku_order_and_bounds_concurrency():
    from threading import Barrier
    gateway, account, public = setup()
    public.product["variants"] = [
        {"id": str(i), "sku": f"MK-{i}", "skuSeller": f"S-{i}"} for i in range(6)]
    barrier = Barrier(3, timeout=3)

    def stock(params):
        barrier.wait()
        qty = int(params["sku"].split("-")[1])
        return Result({"pagging": public.pages[0]["pagging"], "skus": [
            dict(public.pages[0]["skus"][0], sku=params["sku"], quantity=qty, availableStock=qty)]})

    public.get_stock = stock
    rows = gateway.read_many(account, [{"item_id": "MK-PARENT", "variation_id": str(i)} for i in range(6)])
    assert [row["quantity"] for row in rows] == list(range(6))
    assert public.auth_calls == 1 and not public.writes
