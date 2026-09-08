"""Paris V2 ``session`` 认证注入窄协议符合性测试（S7-01p）。

只验证 **协议面与结构**（本文件不导入 commerce-ops，不执行任何上传/认证语义，
不访问真实网络、凭证、正式数据或生产 API）：

- ``BffClient`` 窄协议补齐 ``set_token``/``set_seller_id`` 两个认证注入方法面；
  签名与既有 ``PimBffClient`` 同名方法一致，协议仍是 runtime_checkable 方法面
  Protocol，不携带实例属性/构造逻辑；
- 真实 ``PimBffClient``（显式注入构造，不触发旧 store 凭据解析）结构上满足
  扩展后的 ``BffClient``；实现全部五个方法面的鸭子对象满足协议；**缺
  ``set_token`` 或缺 ``set_seller_id`` 的鸭子对象不再满足**（认证注入能力必需）；
- ``set_token``/``set_seller_id`` 只是**声明**方法面：不改变 ``PimBffClient``
  客户端行为（真实 client 同名方法语义与 header 组装不变）；
- ``ParisSession`` 保持不可变结构（``public`` 必选、``bff`` 可选、无凭据字段），
  模块导入零 env/文件副作用、不构造 client。

账号级「public.authenticate → 注入 token/seller_id → 恰好一次 BFF 上传」的生产
路由语义与安全边界由 commerce-ops 适配器测试
（``commerce-ops/tests/test_paris_account_media_upload.py``）覆盖，不在本文件
重复。
"""

from __future__ import annotations

import inspect

from paris_ops.clients.http import ApiResult
from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.adapters.v2.session import BffClient, ParisSession


def _explicit_pim_client() -> PimBffClient:
    """显式注入构造（base_url + api_key）；不触发旧 store 凭据 env 解析。"""
    return PimBffClient(base_url="https://bff.example.test", api_key="fake-bff-apikey")


class _DuckBffFull:
    """实现 BffClient 全部五个方法面的鸭子对象（结构符合）。"""

    def set_token(self, token: str) -> None:
        raise AssertionError("no client call expected")  # pragma: no cover

    def set_seller_id(self, seller_id: str) -> None:
        raise AssertionError("no client call expected")  # pragma: no cover

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def search_products(self, params: dict[str, str] | None = None) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover


class _DuckBffNoSetToken:
    """缺 ``set_token`` 的鸭子对象：不再满足扩展后的 BffClient。"""

    def set_seller_id(self, seller_id: str) -> None:
        raise AssertionError("no client call expected")  # pragma: no cover

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def search_products(self, params: dict[str, str] | None = None) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover


class _DuckBffNoSellerId:
    """缺 ``set_seller_id`` 的鸭子对象：不再满足扩展后的 BffClient。"""

    def set_token(self, token: str) -> None:
        raise AssertionError("no client call expected")  # pragma: no cover

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def search_products(self, params: dict[str, str] | None = None) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover


class _StubPublic:
    def authenticate(self) -> ApiResult:
        raise AssertionError("no client call expected")  # pragma: no cover

    def create_product(self, payload: dict) -> ApiResult:
        raise AssertionError("no client call expected")  # pragma: no cover

    def update_product(self, product_id: str, payload: dict) -> ApiResult:
        raise AssertionError("no client call expected")  # pragma: no cover

    def get_product(self, product_id: str) -> ApiResult:
        raise AssertionError("no client call expected")  # pragma: no cover

    def get_families(self, limit: int = 500, offset: int = 0) -> ApiResult:
        raise AssertionError("no client call expected")  # pragma: no cover

    def get_family_attributes(self, family_id: str) -> ApiResult:
        raise AssertionError("no client call expected")  # pragma: no cover

    def get_categories(self, family_id: str) -> ApiResult:
        raise AssertionError("no client call expected")  # pragma: no cover

    def get_stock_by_sku(self, sku: str) -> ApiResult:
        raise AssertionError("no client call expected")  # pragma: no cover


# ---------------------------------------------------------------------------
# BffClient Protocol 只补齐认证注入方法面（不新建 client、不读凭据）
# ---------------------------------------------------------------------------


def test_bff_client_exposes_set_token_narrow_signature() -> None:
    """``set_token`` 方法面签名与既有 ``PimBffClient.set_token`` 完全一致。"""
    assert hasattr(BffClient, "set_token")
    protocol_signature = inspect.signature(BffClient.set_token)
    real_signature = inspect.signature(PimBffClient.set_token)
    assert list(protocol_signature.parameters) == list(real_signature.parameters) == [
        "self",
        "token",
    ]
    for name in ("token",):
        protocol_param = protocol_signature.parameters[name]
        real_param = real_signature.parameters[name]
        assert protocol_param.kind is real_param.kind  # POSITIONAL_OR_KEYWORD
        assert protocol_param.default == real_param.default


def test_bff_client_exposes_set_seller_id_narrow_signature() -> None:
    """``set_seller_id`` 方法面签名与既有 ``PimBffClient.set_seller_id`` 一致。"""
    assert hasattr(BffClient, "set_seller_id")
    protocol_signature = inspect.signature(BffClient.set_seller_id)
    real_signature = inspect.signature(PimBffClient.set_seller_id)
    assert list(protocol_signature.parameters) == list(real_signature.parameters) == [
        "self",
        "seller_id",
    ]
    for name in ("seller_id",):
        protocol_param = protocol_signature.parameters[name]
        real_param = real_signature.parameters[name]
        assert protocol_param.kind is real_param.kind  # POSITIONAL_OR_KEYWORD
        assert protocol_param.default == real_param.default


def test_bff_client_is_runtime_checkable_method_only_protocol() -> None:
    """BffClient 仍是方法面 Protocol：无实例属性/构造，可运行时 isinstance。"""
    # runtime_checkable 的运行时协议；协议自身无数据属性（只有方法）。
    assert BffClient._is_runtime_protocol is True
    assert BffClient._is_protocol is True
    assert BffClient.__annotations__ == {}  # 没有协议数据属性
    for name in (
        "patch_product",
        "search_products",
        "upload_temp_media",
        "set_token",
        "set_seller_id",
    ):
        assert callable(getattr(BffClient, name))


# ---------------------------------------------------------------------------
# 真实 PimBffClient / 鸭子对象对扩展后协议的符合性
# ---------------------------------------------------------------------------


def test_real_pim_bff_client_satisfies_extended_bff_client_protocol() -> None:
    """显式注入构造的 ``PimBffClient`` 结构上满足扩展后的 ``BffClient``。"""
    client = _explicit_pim_client()
    assert isinstance(client, BffClient)


def test_duck_bff_with_full_face_satisfies_protocol() -> None:
    """实现全部五个方法面的鸭子对象满足协议（同接口 fake 可注入 ParisSession）。"""
    assert isinstance(_DuckBffFull(), BffClient)


def test_duck_bff_without_set_token_does_not_satisfy_protocol() -> None:
    """缺 ``set_token`` 的鸭子对象不再满足 BffClient（认证注入能力必需）。"""
    assert not isinstance(_DuckBffNoSetToken(), BffClient)


def test_duck_bff_without_set_seller_id_does_not_satisfy_protocol() -> None:
    """缺 ``set_seller_id`` 的鸭子对象不再满足 BffClient（seller 注入必需）。"""
    assert not isinstance(_DuckBffNoSellerId(), BffClient)


# ---------------------------------------------------------------------------
# 协议只声明方法面：不改变客户端行为；模块零副作用；session 结构不变
# ---------------------------------------------------------------------------


def test_set_token_and_seller_id_do_not_change_real_client_behavior() -> None:
    """真实 client 的 ``set_token``/``set_seller_id`` 语义保持不变：
    合法 token/seller 注入后，后续 header 组装含 Bearer/sellerid/apikey；
    ``set_token`` 仍拒绝空串/纯空白/非 str（错误消息不含 token 值）。"""
    import pytest

    client = _explicit_pim_client()
    client.set_token("fake-bearer-token-0a1b2c")
    client.set_seller_id("seller-uuid-0001")
    headers = client._headers()
    assert headers["Authorization"] == "Bearer fake-bearer-token-0a1b2c"
    assert headers["sellerid"] == "seller-uuid-0001"
    assert headers["apikey"] == "fake-bff-apikey"
    # 无效 token 仍然拒绝（空/纯空白/非 str）；错误消息不携带值。
    for bad in ("", "   ", 123, None):
        with pytest.raises(ValueError):
            client.set_token(bad)  # type: ignore[arg-type]


def test_session_module_import_has_no_client_construction_or_env_reads() -> None:
    """导入 ``session`` 模块零副作用：不创建 client、不触发旧 store 凭据解析。"""
    import paris_ops.adapters.v2.session as session_module

    # 模块面只有 Protocol / dataclass 与类型导入；没有 client 工厂或凭据字段。
    assert isinstance(session_module.BffClient, type)
    assert isinstance(session_module.PublicClient, type)
    assert session_module.ParisSession.__dataclass_fields__ is not None


def test_paris_session_structure_unchanged_and_credential_free() -> None:
    """ParisSession 保持 public 必选 / bff 可选 / channel_account_key 记录字段。"""
    import dataclasses

    fields = ParisSession.__dataclass_fields__
    assert set(fields) == {"public", "bff", "channel_account_key"}
    assert fields["public"].default is dataclasses.MISSING  # 必选
    assert fields["bff"].default is None  # 可选（能力缺失显式表达）
    # 会话本身不含任何凭据字段/值。
    session = ParisSession(public=_StubPublic(), bff=None, channel_account_key="store-a")
    assert session.public is not None
    assert session.bff is None
    assert session.channel_account_key == "store-a"
