"""Paris PIM BFF Client for seller-center operations.

Endpoints:
- GET /api/products/search       — search PIM products (seller-center truth source)
- POST /api/medias/upload-temp   — upload temp media
- PATCH /api/products/{id}       — update product (BFF path)
- GET /api/attribute-options/attribute/{id} — attribute options search

Headers required:
- Authorization: Bearer <accessToken>
- apikey: <pim_bff_apikey>
- sellerid: <seller_id>
- country: cl
- brand: mkp
"""

import re
from typing import Any, Optional

from paris_ops.clients.http import ApiResult, HttpClient
from paris_ops.runtime.env import (
    get_pim_bff_apikey,
    get_pim_bff_base_url,
)

# 请求快照/raw capture 时不得落盘的敏感 header 名（值即凭据）。
_SENSITIVE_HEADER_KEYS = frozenset({"authorization", "apikey", "x-api-key"})


def _require_explicit_value(value: object, field: str) -> str:
    """显式注入字段校验：必须严格 ``str``、去除首尾空白后非空。

    - 拒绝 bool/int/object 等任意对象（不做 ``str()`` 兜底）；
    - 拒绝含首尾空白的值（fail-closed，不悄悄 trim）；
    - 错误消息只含字段名与类型，不含值本身（值可能是凭据）。
    """
    if not isinstance(value, str):
        raise ValueError(
            f"PimBffClient: {field} 必须是 str 类型（收到 {type(value).__name__}），"
            "不允许 bool/int/object 等非 str 对象"
        )
    if value != value.strip():
        raise ValueError(
            f"PimBffClient: {field} 不得包含首尾空白"
        )
    if not value:
        raise ValueError(
            f"PimBffClient: {field} 不能为空"
        )
    return value


class PimBffClient:
    """Client for Paris PIM BFF (seller-center) API.

    两种互斥构造模式（二选一，混用或缺字段即报错）：

    - 旧 store 模式（既有 CLI）：``PimBffClient(store, seller_id=...)`` ——
      ``store`` 必填，base_url / PIM BFF apikey 从旧 store credentials env 解析
      （``PARIS_PIM_BFF_BASE_URL`` 可覆盖默认端点；``PARIS_PIM_BFF_API_KEY``
      必填）。
    - V2 显式注入：``PimBffClient(base_url=..., api_key=...)`` —— 不触发
      runtime.env，base_url 与 PIM BFF apikey（发送到 ``apikey`` header）由组合
      根注入；bearer access token 仍通过 ``set_token()`` 提供。

    ``api_key`` 即 PIM BFF apikey；源码不包含任何固定凭证值。
    """

    def __init__(
        self,
        store: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        seller_id: Optional[str] = None,
        save_raw_dir: Optional[str] = None,
        http_timeout: int = 30,
    ):
        if store is not None and (base_url is not None or api_key is not None):
            raise ValueError(
                "PimBffClient: store 模式与显式 base_url/api_key 注入不能混用；"
                "要么 PimBffClient(store=...)，要么 PimBffClient(base_url=..., api_key=...)。"
            )
        if store is None:
            missing = [
                name
                for name, value in (("base_url", base_url), ("api_key", api_key))
                if value is None
            ]
            if missing:
                raise ValueError(
                    "PimBffClient: 未提供 store 时，显式注入必须同时给出 base_url 与 "
                    f"api_key；缺少: {', '.join(missing)}"
                )
            self.store = None
            self.base_url = _require_explicit_value(base_url, "base_url")
            self.pim_apikey = _require_explicit_value(api_key, "api_key")
        else:
            self.store = store
            # 旧 store 模式：凭据从 store credentials env 文件解析。
            self.base_url = get_pim_bff_base_url(store)
            self.pim_apikey = get_pim_bff_apikey(store)
        self._save_raw_dir = save_raw_dir
        self._http_timeout = http_timeout
        self._http: Optional[HttpClient] = None
        self._token: Optional[str] = None
        self._seller_id = seller_id

        # We also need the public API client for initial auth
        self._public_token: Optional[str] = None

    def __repr__(self) -> str:
        """Debug 表示不含 PIM BFF apikey / Authorization 值。"""
        if self.store:
            return f"<PimBffClient store={self.store!r} base_url={self.base_url!r}>"
        return f"<PimBffClient base_url={self.base_url!r}>"

    def _scrub_result(self, result: ApiResult) -> ApiResult:
        """清理返回结果中的凭据 header 快照，并在清理后按需落盘。

        Transport 层只剔除 ``authorization``；PIM BFF 的 ``apikey``（即
        ``self.pim_apikey``）也属于凭据，必须在结果向上返回前清除，保证
        ApiResult/repr 与落盘 raw 内容不输出 API key / Authorization 值。
        所有返回 ApiResult 的网络方法都必须经过本方法；``save_raw_dir`` 的保存
        也在此（清理后）统一执行。
        """
        info = result.request_info
        headers = info.get("headers") if isinstance(info, dict) else None
        if isinstance(headers, dict):
            info["headers"] = {
                key: value
                for key, value in headers.items()
                if key.lower() not in _SENSITIVE_HEADER_KEYS
            }
        # 所有返回 ApiResult 的网络方法都经过本方法：清理后才按需落盘。
        if self._save_raw_dir is not None:
            result.save_raw(self._save_raw_dir)
        return result

    @property
    def http(self) -> HttpClient:
        """Lazy-initialized HTTP client.

        ``save_raw_dir`` 不交给 transport：HttpClient 会在结果返回前自动落盘
        （早于本 client 的凭据清理），会泄漏 ``apikey`` header。raw 保存统一在
        ``_scrub_result`` 清理完成后由本 client 自行执行（见 ``_save_raw_dir``）。
        """
        if self._http is None:
            self._http = HttpClient(
                base_url=self.base_url,
                save_raw_dir=None,
                timeout=self._http_timeout,
            )
        return self._http

    def set_token(self, token: str):
        """Set bearer token directly (from PublicApiClient auth).

        token 必须是去除首尾空白后非空的 str；空串/纯空白/非 str 一律拒绝
        （错误消息不含 token 值）。
        """
        if (
            not isinstance(token, str)
            or not token.strip()
            or token != token.strip()
        ):
            raise ValueError(
                "PimBffClient.set_token: token 必须是去除首尾空白后非空的 str"
            )
        self._token = token

    def set_seller_id(self, seller_id: str):
        """Set seller ID."""
        self._seller_id = seller_id

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        """Get PIM BFF headers with auth."""
        if self._token is None:
            raise RuntimeError(
                "PIM BFF not authenticated. Call set_token() first."
            )
        headers = {
            "Authorization": f"Bearer {self._token}",
            "apikey": self.pim_apikey,
            "sellerid": self._seller_id or "",
            "country": "cl",
            "brand": "mkp",
            "Content-Type": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    # ── Products ──────────────────────────────────────────────────────

    def search_products(
        self,
        params: Optional[dict[str, str]] = None,
    ) -> ApiResult:
        """GET /api/products/search

        Common params:
        - sellerId=<seller_id>
        - sort=-createdAt
        - statusApproval=rejected|pending|approved
        - statusApprovalVariant=rejected|pending
        - limit=50
        - offset=0
        """
        qs = _build_query_string(params or {})
        result = self.http.get(
            f"/api/products/search{qs}",
            headers=self._headers(),
        )
        return self._scrub_result(result)

    def get_category_sale_channels(self, category_id: str) -> ApiResult:
        """GET the Seller Center category sale-channel configuration (read-only)."""
        if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", category_id):
            raise ValueError("PimBffClient: invalid category id")
        result = self.http.get(
            f"/api/categories/category-sale-channel/{category_id}",
            headers=self._headers(),
        )
        return self._scrub_result(result)

    def get_channels(self) -> ApiResult:
        """GET the official Seller Center channel directory (read-only)."""
        result = self.http.get("/api/channels/", headers=self._headers())
        return self._scrub_result(result)

    def get_product_search_by_sku(
        self,
        seller_sku: str,
        seller_id: str,
    ) -> ApiResult:
        """Search PIM products by seller SKU."""
        return self.search_products({
            "sellerId": seller_id,
            "search": seller_sku,
        })

    # ── Media ─────────────────────────────────────────────────────────

    def upload_temp_media(
        self,
        image_data: bytes,
        filename: str = "image.jpg",
    ) -> ApiResult:
        """POST /api/medias/upload-temp — single file.

        Delegates to upload_temp_medias for consistent multipart handling.
        """
        return self.upload_temp_medias(
            [(filename, image_data, _mime_from_ext(filename))]
        )

    def upload_temp_medias(
        self,
        files: list[tuple[str, bytes, str]],
    ) -> ApiResult:
        """POST /api/medias/upload-temp — batch upload.

        Uploads multiple files in a single multipart/form-data request.
        Each file part uses the same field name ``file``.

        Args:
            files: List of (filename, file_bytes, mime_type) tuples.

        Returns:
            ApiResult with list of temp URLs in data (list[str] or {\"results\": [...]})
        """
        import uuid
        boundary = f"----ParisOpsBoundary{uuid.uuid4().hex}"
        chunks: list[bytes] = []
        for filename, file_bytes, mime_type in files:
            chunks.append(b"--%b\r\n" % boundary.encode("utf-8"))
            header = (
                'Content-Disposition: form-data; name="file"; filename="%s"\r\n'
                'Content-Type: %s\r\n\r\n'
            ) % (filename, mime_type)
            chunks.append(header.encode("utf-8"))
            chunks.append(file_bytes)
            chunks.append(b"\r\n")
        chunks.append(b"--%b--\r\n" % boundary.encode("utf-8"))

        body = b"".join(chunks)
        headers = self._headers({
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        })
        result = self.http.post(
            "/api/medias/upload-temp",
            headers=headers,
            body=body,
        )
        return self._scrub_result(result)

    # ── PATCH product (BFF) ──────────────────────────────────────────

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        """PATCH /api/products/{id} — BFF product update.

        Args:
            product_id: PIM product ID (numeric string)
            payload: Full product update payload

        Returns:
            ApiResult — note that HTTP 200 may mask business errors
        """
        result = self.http.patch(
            f"/api/products/{product_id}",
            headers=self._headers(),
            body=payload,
        )
        return self._scrub_result(result)

    # ── Attribute options ─────────────────────────────────────────────

    def search_attribute_options(
        self,
        attribute_id: str,
        query: str = "",
    ) -> ApiResult:
        """GET /api/attribute-options/attribute/{attributeId}?q={query}"""
        qs = f"?q={query}" if query else ""
        result = self.http.get(
            f"/api/attribute-options/attribute/{attribute_id}{qs}",
            headers=self._headers(),
        )
        return self._scrub_result(result)


def _build_query_string(params: dict[str, str]) -> str:
    """Build URL query string from params dict."""
    if not params:
        return ""
    parts = [f"{k}={v}" for k, v in params.items()]
    return "?" + "&".join(parts)


def _mime_from_ext(filename: str) -> str:
    """Detect MIME type from filename extension."""
    ext = filename.lower()
    if ext.endswith(".jpg") or ext.endswith(".jpeg"):
        return "image/jpeg"
    if ext.endswith(".png"):
        return "image/png"
    if ext.endswith(".gif"):
        return "image/gif"
    if ext.endswith(".webp"):
        return "image/webp"
    return "image/jpeg"
