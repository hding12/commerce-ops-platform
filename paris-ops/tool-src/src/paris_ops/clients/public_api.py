"""Paris Public Developers API client.

Endpoints:
- POST /v1/auth/apiKey           — authenticate, get bearer token
- GET /v2/products/{id}          — get single product
- POST /v2/products              — create product
- PATCH /v2/products/{id}        — update product
- POST /v2/stock                 — set stock
- GET /v2/stock                  — list stock
- GET /v2/stock/sku/{sku}        — get stock by SKU
- GET /v2/families               — list families
- GET /v2/products/search        — search products (public)
- GET /v1/orders                 — list orders
- GET /v1/orders/simple          — simple order cursor
- GET /v1/orders/{orderNumber}   — order detail
- GET /v3/sub-orders             — list sub-orders
- GET /v2/shipments              — list shipments
"""

from typing import Any, Optional

from paris_ops.clients.http import ApiResult, HttpClient
from paris_ops.runtime.env import (
    get_paris_api_key,
    get_paris_base_url,
)


def _require_explicit_value(value: object, field: str) -> str:
    """显式注入字段校验：必须严格 ``str``、去除首尾空白后非空。

    - 拒绝 bool/int/object 等任意对象（不做 ``str()`` 兜底）；
    - 拒绝含首尾空白的值（fail-closed，不悄悄 trim）；
    - 错误消息只含字段名与类型，不含值本身（值可能是凭据）。
    """
    if not isinstance(value, str):
        raise ValueError(
            f"PublicApiClient: {field} 必须是 str 类型（收到 {type(value).__name__}），"
            "不允许 bool/int/object 等非 str 对象"
        )
    if value != value.strip():
        raise ValueError(
            f"PublicApiClient: {field} 不得包含首尾空白"
        )
    if not value:
        raise ValueError(
            f"PublicApiClient: {field} 不能为空"
        )
    return value


class PublicApiClient:
    """Client for Paris Public Developers API.

    两种互斥构造模式（二选一，混用或缺字段即报错）：

    - 旧 store 模式（既有 CLI）：``PublicApiClient(store)`` —— ``store`` 必填，
      base_url/api_key 从旧 store credentials env 解析（``paris_ops.runtime.env``）。
    - V2 显式注入：``PublicApiClient(base_url=..., api_key=...)`` —— 不触发
      runtime.env，base_url 与 api_key 由组合根注入（凭据来自 V2 secrets root）。
    """

    def __init__(
        self,
        store: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        save_raw_dir: Optional[str] = None,
    ):
        if store is not None and (base_url is not None or api_key is not None):
            raise ValueError(
                "PublicApiClient: store 模式与显式 base_url/api_key 注入不能混用；"
                "要么 PublicApiClient(store=...)，要么 PublicApiClient(base_url=..., api_key=...)。"
            )
        if store is None:
            missing = [
                name
                for name, value in (("base_url", base_url), ("api_key", api_key))
                if value is None
            ]
            if missing:
                raise ValueError(
                    "PublicApiClient: 未提供 store 时，显式注入必须同时给出 base_url 与 "
                    f"api_key；缺少: {', '.join(missing)}"
                )
            self.store = None
            self.base_url = _require_explicit_value(base_url, "base_url")
            self.api_key = _require_explicit_value(api_key, "api_key")
        else:
            self.store = store
            # 旧 store 模式：凭据从 store credentials env 文件解析。
            self.base_url = get_paris_base_url(store)
            self.api_key = get_paris_api_key(store)
        self._save_raw_dir = save_raw_dir
        self._http: Optional[HttpClient] = None
        self._token: Optional[str] = None

    def __repr__(self) -> str:
        """Debug 表示不含 api key / Authorization 值。"""
        if self.store:
            return f"<PublicApiClient store={self.store!r} base_url={self.base_url!r}>"
        return f"<PublicApiClient base_url={self.base_url!r}>"

    @property
    def http(self) -> HttpClient:
        """Lazy-initialized HTTP client."""
        if self._http is None:
            self._http = HttpClient(base_url=self.base_url, save_raw_dir=self._save_raw_dir)
        return self._http

    def authenticate(self) -> ApiResult:
        """POST /v1/auth/apiKey — exchange API key for bearer token.

        Returns:
            ApiResult with accessToken in data
        """
        result = self.http.post(
            "/v1/auth/apiKey",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        if result.ok and isinstance(result.data, dict):
            token = result.data.get("accessToken")
            # 拒绝空/非 str token：accessToken 缺失或为空时不视为已认证，
            # 避免后续请求发出 ``Authorization: Bearer <空>``。
            if isinstance(token, str) and token.strip():
                self._token = token
        return result

    def _ensure_auth(self):
        """Authenticate if not already done."""
        if self._token is None:
            result = self.authenticate()
            if not result.ok:
                raise RuntimeError(
                    f"Authentication failed: {result.error}"
                )

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        """Get headers with auth token."""
        self._ensure_auth()
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    def get_seller_id(self) -> Optional[str]:
        """Extract seller_id from the JWT payload after auth."""
        self._ensure_auth()
        # seller_id is in jwtPayload of auth response
        # We need to re-auth to get it
        result = self.http.get("/v1/auth/apiKey", headers={
            "Authorization": f"Bearer {self.api_key}",
        })
        if result.ok and isinstance(result.data, dict):
            jwt = result.data.get("jwtPayload", {})
            return str(jwt.get("seller_id", ""))
        return None

    # ── Products ──────────────────────────────────────────────────────

    def get_product(self, product_id: str) -> ApiResult:
        """GET /v2/products/{id}"""
        return self.http.get(
            f"/v2/products/{product_id}",
            headers=self._headers(),
        )

    def create_product(self, payload: dict) -> ApiResult:
        """POST /v2/products"""
        return self.http.post(
            "/v2/products",
            headers=self._headers(),
            body=payload,
        )

    def update_product(self, product_id: str, payload: dict) -> ApiResult:
        """PATCH /v2/products/{id}"""
        return self.http.patch(
            f"/v2/products/{product_id}",
            headers=self._headers(),
            body=payload,
        )

    def search_products(self, params: Optional[dict[str, str]] = None) -> ApiResult:
        """GET /v2/products/search with query params."""
        qs = _build_query_string(params or {})
        return self.http.get(
            f"/v2/products/search{qs}",
            headers=self._headers(),
        )

    # ── Stock ─────────────────────────────────────────────────────────

    def set_stock(self, skus: list[dict[str, Any]]) -> ApiResult:
        """POST /v2/stock

        Args:
            skus: list of {"sku": str, "quantity": int}

        Returns:
            ApiResult with skusUpdated info
        """
        return self.http.post(
            "/v2/stock",
            headers=self._headers(),
            body={"skus": skus},
        )

    def get_stock(self, params: Optional[dict[str, str]] = None) -> ApiResult:
        """GET /v2/stock"""
        qs = _build_query_string(params or {})
        return self.http.get(
            f"/v2/stock{qs}",
            headers=self._headers(),
        )

    def get_stock_by_sku(self, sku: str) -> ApiResult:
        """GET /v2/stock/sku/{sku}"""
        return self.http.get(
            f"/v2/stock/sku/{sku}",
            headers=self._headers(),
        )

    # ── Families ──────────────────────────────────────────────────────

    def get_families(self, limit: int = 50, offset: int = 0) -> ApiResult:
        """GET /v2/families"""
        return self.http.get(
            f"/v2/families?limit={limit}&offset={offset}",
            headers=self._headers(),
        )

    def get_family_attributes(self, family_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        """GET /v2/attributes/product/family/{familyId}"""
        return self.http.get(
            f"/v2/attributes/product/family/{family_id}?limit={limit}&offset={offset}",
            headers=self._headers(),
        )

    def get_variant_family_attributes(self, family_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        """GET /v2/attributes/variant/family/{familyId}"""
        return self.http.get(
            f"/v2/attributes/variant/family/{family_id}?limit={limit}&offset={offset}",
            headers=self._headers(),
        )

    def get_attribute_options(self, attribute_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        """GET /v2/attributes-options/attribute/{id} (paginated)."""
        return self.http.get(
            f"/v2/attributes-options/attribute/{attribute_id}?limit={limit}&offset={offset}",
            headers=self._headers(),
        )

    def get_categories(self, family_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        """GET /v2/categories/family/{familyId}"""
        return self.http.get(
            f"/v2/categories/family/{family_id}?limit={limit}&offset={offset}",
            headers=self._headers(),
        )

    def get_store_prices(self) -> ApiResult:
        """GET /v2/store-prices — available store price identities."""
        return self.http.get("/v2/store-prices", headers=self._headers())

    def get_price_types(self) -> ApiResult:
        """GET /v2/price-types — available price type identities."""
        return self.http.get("/v2/price-types", headers=self._headers())

    # ── Orders ────────────────────────────────────────────────────────

    def list_orders(self, limit: int = 50, offset: int = 0) -> ApiResult:
        """GET /v1/orders"""
        return self.http.get(
            f"/v1/orders?limit={limit}&offset={offset}",
            headers=self._headers(),
        )

    def list_orders_simple(self, limit: int = 50, offset: int = 0) -> ApiResult:
        """GET /v1/orders/simple"""
        return self.http.get(
            f"/v1/orders/simple?limit={limit}&offset={offset}",
            headers=self._headers(),
        )

    def get_order_detail(self, order_number: str) -> ApiResult:
        """GET /v1/orders/{orderNumber}"""
        return self.http.get(
            f"/v1/orders/{order_number}",
            headers=self._headers(),
        )

    def list_sub_orders(self, limit: int = 50, offset: int = 0) -> ApiResult:
        """GET /v3/sub-orders"""
        return self.http.get(
            f"/v3/sub-orders?limit={limit}&offset={offset}",
            headers=self._headers(),
        )

    def list_shipments(self, params: Optional[dict[str, str]] = None) -> ApiResult:
        """GET /v2/shipments"""
        qs = _build_query_string(params or {})
        return self.http.get(
            f"/v2/shipments{qs}",
            headers=self._headers(),
        )


def _build_query_string(params: dict[str, str]) -> str:
    """Build URL query string from params dict."""
    if not params:
        return ""
    parts = [f"{k}={v}" for k, v in params.items()]
    return "?" + "&".join(parts)
