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
        ("stock", {"sku": "MK-7", "limit": "100", "offset": "0"})]


def test_read_many_batches_exact_skus_and_maps_reordered_rows_without_defaulting_missing():
    product = {"id": "MK-PARENT", "sellerId": "seller", "status": "ENABLED", "variants": [
        {"id": "7", "sku": "MK-7", "skuSeller": "S-7"},
        {"id": "8", "sku": "MK-8", "skuSeller": "S-8"},
    ]}
    rows = [
        {"sku": "MK-8", "quantity": 8, "availableStock": 8, "warehouseName": "Store", "isFulfillment": False},
        {"sku": "MK-7", "quantity": 7, "availableStock": 7, "warehouseName": "Store", "isFulfillment": False},
    ]
    page = {"pagging": {"quantity": 2, "limit": 100, "offset": 0}, "skus": rows}
    gateway, account, public = setup(Public(product=product, pages=[page]))
    result = gateway.read_many(account, [{"item_id": "MK-PARENT", "variation_id": "7"},
                                       {"item_id": "MK-PARENT", "variation_id": "8"}])
    assert [row["quantity"] for row in result] == [7, 8]
    assert public.auth_calls == 1
    assert [call[1]["sku"] for call in public.calls if call[0] == "stock"] == ["MK-7,MK-8"]
    single_page = {"pagging": {"quantity": 1, "limit": 100, "offset": 0}, "skus": [rows[1]]}
    single_gateway, single_account, _ = setup(Public(product=product, pages=[single_page]))
    single = single_gateway.read(single_account, "MK-PARENT", "7")
    assert result[0]["fingerprint"] == single["fingerprint"]
    assert single_gateway.write(single_account, "MK-PARENT", "7", 0, result[0]["fingerprint"])["status"] == "accepted"

    missing = {"pagging": {"quantity": 1, "limit": 100, "offset": 0}, "skus": [rows[0]]}
    gateway, account, _ = setup(Public(product=product, pages=[missing]))
    result = gateway.read_many(account, [{"item_id": "MK-PARENT", "variation_id": "7"},
                                       {"item_id": "MK-PARENT", "variation_id": "8"}])
    assert [row["quantity"] for row in result] == [None, 8]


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


def test_read_many_rejects_duplicate_extra_sku_and_inconsistent_pagination():
    product = {"id": "MK-PARENT", "sellerId": "seller", "status": "ENABLED", "variants": [
        {"id": "7", "sku": "MK-7", "skuSeller": "S-7"},
        {"id": "8", "sku": "MK-8", "skuSeller": "S-8"},
    ]}
    target = [{"item_id": "MK-PARENT", "variation_id": "7"},
              {"item_id": "MK-PARENT", "variation_id": "8"}]
    row = {"sku": "MK-7", "quantity": 3, "availableStock": 3, "warehouseName": "Store", "isFulfillment": False}
    duplicate = {"pagging": {"quantity": 2, "limit": 100, "offset": 0}, "skus": [row, dict(row)]}
    gateway, account, _ = setup(Public(product=product, pages=[duplicate]))
    result = gateway.read_many(account, target)
    assert [entry["reason"] for entry in result] == ["stock_ambiguous", "stock_unavailable"]

    extra = {"pagging": {"quantity": 1, "limit": 100, "offset": 0},
             "skus": [dict(row, sku="UNREQUESTED") ]}
    gateway, account, _ = setup(Public(product=product, pages=[extra]))
    assert all(entry["reason"] == "read_failed" for entry in gateway.read_many(account, target))

    class ChangingTotal(Public):
        def get_stock(self, params):
            self.calls.append(("stock", dict(params)))
            offset = int(params["offset"])
            if offset == 0:
                return Result({"pagging": {"quantity": 2, "limit": 100, "offset": 0}, "skus": [row]})
            return Result({"pagging": {"quantity": 3, "limit": 100, "offset": 1},
                           "skus": [dict(row, sku="MK-8")]})
    gateway, account, public = setup(ChangingTotal(product=product))
    assert all(entry["reason"] == "read_failed" for entry in gateway.read_many(account, target))
    assert [call[1]["offset"] for call in public.calls if call[0] == "stock"] == ["0", "1"]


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
