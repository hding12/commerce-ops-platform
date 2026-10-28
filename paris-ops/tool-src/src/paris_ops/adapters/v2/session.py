"""Paris 渠道会话：结构化的 client 组合（S6-03；S7-01p 认证注入面）。

真实运行由组合根把既有 ``paris_ops.clients.public_api.PublicApiClient`` /
``paris_ops.clients.pim_bff.PimBffClient`` 实例注入 ``ParisSession``；本包**不**
导入、不构造带凭据读取的 client（凭据解析在包外/组合根，Adapter 不读取真实
credential）。测试注入同接口的 fake client（见 tests/test_v2_adapter.py）。

S7-01p：``BffClient`` 窄协议补齐 ``set_token``/``set_seller_id`` 两个**认证注入**
方法面 —— 多账号媒体上传路由先经 ``public.authenticate()`` 换发 token 并把
``jwtPayload.seller_id`` 注入该次 BFF client。既有 ``PimBffClient`` 已实现同名
方法且行为不变（协议只声明方法面，不新建 client、不读取凭证、不改客户端
行为）；补齐后协议要求的完整方法面 =
``patch_product``/``search_products``/``upload_temp_media``/
``set_token``/``set_seller_id``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from paris_ops.clients.http import ApiResult


@runtime_checkable
class PublicClient(Protocol):
    """``PublicApiClient`` 的窄结构接口（仅 Adapter 用到的方法面）。"""

    def authenticate(self) -> ApiResult:
        """POST /v1/auth/apiKey — 换发 accessToken（响应含 jwtPayload.seller_id）。"""

    def create_product(self, payload: dict) -> ApiResult:
        """POST /v2/products — 建品（只发送冻结载荷）。"""

    def update_product(self, product_id: str, payload: dict) -> ApiResult:
        """PATCH /v2/products/{id} — 公共渠道更新。"""

    def get_product(self, product_id: str) -> ApiResult:
        """GET /v2/products/{id} — 公共稳定读回源。"""

    def get_families(self, limit: int = 500, offset: int = 0) -> ApiResult:
        """GET /v2/families — 官方类目（family）实时查询。"""

    def get_family_attributes(self, family_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        """GET /v2/attributes/product/family/{familyId} — 官方属性 Schema。"""

    def get_variant_family_attributes(self, family_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        """GET /v2/attributes/variant/family/{familyId} — 官方变体轴 Schema。"""

    def get_attribute_options(self, attribute_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        """GET /v2/attributes-options/attribute/{id} — 属性选项完整分页。"""

    def get_categories(self, family_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        """GET /v2/categories/family/{familyId} — family 下类别树（编译映射用）。"""

    def get_store_prices(self) -> ApiResult:
        """GET /v2/store-prices — pricing store IDs and names."""

    def get_price_types(self) -> ApiResult:
        """GET /v2/price-types — price type IDs and names."""

    def get_stock_by_sku(self, sku: str) -> ApiResult:
        """GET /v2/stock/sku/{sku} — 单 SKU 库存只读查询。"""

    def get_stock(self, params: dict[str, str] | None = None) -> ApiResult:
        """GET /v2/stock — 分页 Marketplace SKU 库存只读查询。"""


@runtime_checkable
class BffClient(Protocol):
    """``PimBffClient`` 的窄结构接口（仅 Adapter 用到的方法面）。

    S7-01p 起包含认证注入面：``set_token``/``set_seller_id``（方法签名与既有
    ``PimBffClient`` 同名方法一致；媒体上传路由在 ``public.authenticate()``
    成功后调用）。协议只声明方法面，不创建 client、不读取凭证；真实 client
    行为不变。
    """

    def set_token(self, token: str) -> None:
        """注入 bearer access token（来自 Public API 认证；auth 后调用）。"""

    def set_seller_id(self, seller_id: str) -> None:
        """注入 seller_id（来自认证响应 ``jwtPayload.seller_id``）。"""

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        """PATCH /api/products/{id} — PIM BFF full-context 更新（补图/修图链）。"""

    def search_products(self, params: dict[str, str] | None = None) -> ApiResult:
        """GET /api/products/search — seller-center 商品搜索（只读）。"""

    def get_category_sale_channels(self, category_id: str) -> ApiResult:
        """GET category-specific sale-channel eligibility (read-only)."""

    def get_channels(self) -> ApiResult:
        """GET the official Seller Center channel directory (read-only)."""

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> ApiResult:
        """POST /api/medias/upload-temp — 单文件临时媒体上传（补图链前先传图）。

        与既有 ``PimBffClient.upload_temp_media`` 相同的窄签名：上传单张图片
        （multipart 单文件，Content-Type 由 ``filename`` 扩展名推导），返回
        已清洗的 ``ApiResult``（临时媒体 URL 见响应 ``data``）。协议只声明
        方法面，**不创建 client、不读取凭证**（真实 client 由组合根注入并
        认证）。
        """


@dataclass(frozen=True, slots=True)
class ParisSession:
    """一次渠道执行的 client 组合（不可变；不含任何凭据值）。

    - ``public``：必选，公共 Developers API client（结构接口见上）。
    - ``bff``：可选，PIM BFF client（BFF full-context PATCH 才需要；缺失时按
      明确能力缺失处理，不猜测）。
    - ``channel_account_key``：账号展示用 key（只读记录；不作为鉴权依据）。
    """

    public: PublicClient
    bff: BffClient | None = None
    channel_account_key: str = ""
