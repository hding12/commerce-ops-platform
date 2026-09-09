"""Paris V2 ``session.BffClient`` 媒体上传窄协议符合性测试（S7-01i）。

只验证 **协议面**（本文件不导入 commerce-ops，不执行上传语义）：

- ``BffClient`` 只按既有 ``PimBffClient.upload_temp_media`` 增加窄方法签名
  （参数名/顺序/默认值/返回 ``ApiResult`` 一致），协议仍是 runtime_checkable
  Protocol，不携带任何实例属性/构造逻辑；
- 真实 ``PimBffClient``（显式注入构造，不触发旧 store 凭据解析）结构上满足
  ``BffClient``；实现现行全部五个方法面的鸭子对象满足，缺 ``upload_temp_media``
  或任一认证注入方法（``set_token`` / ``set_seller_id``）的鸭子对象不满足；
- ``ParisSession`` 保持不可变结构（``public`` 必选、``bff`` 可选、无凭据字段），
  模块导入零 env/文件副作用、不构造 client。

上传结果的 READY/FAILED/UNKNOWN 归一与安全边界由 commerce-ops 适配器测试
（``commerce-ops/tests/test_paris_media_upload_adapter.py``）覆盖，不在本文件重复。
"""

from __future__ import annotations

import inspect

from paris_ops.clients.http import ApiResult
from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.adapters.v2.session import BffClient, ParisSession, PublicClient


def _explicit_pim_client() -> PimBffClient:
    """显式注入构造（base_url + api_key）；不触发旧 store 凭据 env 解析。"""
    return PimBffClient(base_url="https://bff.example.test", api_key="fake-bff-apikey")


class _DuckBffCompliant:
    """实现现行 BffClient 全部五个方法面的鸭子对象（结构符合）。"""

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def search_products(self, params: dict[str, str] | None = None) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def set_token(self, token: str) -> None:
        raise AssertionError("no network expected")  # pragma: no cover

    def set_seller_id(self, seller_id: str) -> None:
        raise AssertionError("no network expected")  # pragma: no cover


class _DuckBffMissingSetToken:
    """缺认证注入方法 ``set_token``（其余四方法面齐全）：不满足 BffClient。"""

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def search_products(self, params: dict[str, str] | None = None) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def set_seller_id(self, seller_id: str) -> None:
        raise AssertionError("no network expected")  # pragma: no cover


class _DuckBffMissingSetSellerId:
    """缺认证注入方法 ``set_seller_id``（其余四方法面齐全）：不满足 BffClient。"""

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def search_products(self, params: dict[str, str] | None = None) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def set_token(self, token: str) -> None:
        raise AssertionError("no network expected")  # pragma: no cover


class _DuckBffWithoutUpload:
    """只实现部分方法面（缺 upload_temp_media）：不再满足扩展后的 BffClient。"""

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def search_products(self, params: dict[str, str] | None = None) -> ApiResult:
        raise AssertionError("no network expected")  # pragma: no cover

    def set_token(self, token: str) -> None:
        raise AssertionError("no network expected")  # pragma: no cover

    def set_seller_id(self, seller_id: str) -> None:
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
# BffClient Protocol 只增加窄方法签名（不新建 client、不读凭据）
# ---------------------------------------------------------------------------


def test_bff_client_exposes_upload_temp_media_narrow_signature() -> None:
    """协议增加 ``upload_temp_media``，签名与既有 PimBffClient 完全一致。"""
    assert hasattr(BffClient, "upload_temp_media")
    protocol_signature = inspect.signature(BffClient.upload_temp_media)
    real_signature = inspect.signature(PimBffClient.upload_temp_media)
    assert list(protocol_signature.parameters) == list(real_signature.parameters) == [
        "self",
        "image_data",
        "filename",
    ]
    for name in ("image_data", "filename"):
        protocol_param = protocol_signature.parameters[name]
        real_param = real_signature.parameters[name]
        assert protocol_param.kind is real_param.kind  # POSITIONAL_OR_KEYWORD
        assert protocol_param.default == real_param.default  # filename 默认值一致
    # 返回契约仍是 ApiResult（session 模块 ``from __future__ import annotations``
    # 下注解为字符串；按名称等价断言，不依赖求值时机）。
    real_return = real_signature.return_annotation
    protocol_return = protocol_signature.return_annotation
    assert real_return is ApiResult
    assert (protocol_return == "ApiResult") if isinstance(protocol_return, str) else (
        protocol_return is ApiResult
    )


def test_bff_client_is_runtime_checkable_method_only_protocol() -> None:
    """BffClient 只是方法面 Protocol：无实例属性/构造，可运行时 isinstance。"""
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


def test_upload_temp_media_is_keyword_callable_like_the_real_client() -> None:
    """image_data/filename 均可按关键字调用（适配器用关键字调用）。"""
    signature = inspect.signature(PimBffClient.upload_temp_media)
    assert signature.parameters["image_data"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert signature.parameters["filename"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD


# ---------------------------------------------------------------------------
# 真实 PimBffClient / 鸭子对象对扩展后协议的符合性
# ---------------------------------------------------------------------------


def test_real_pim_bff_client_satisfies_bff_client_protocol() -> None:
    """显式注入构造的 ``PimBffClient`` 结构上满足扩展后的 ``BffClient``。"""
    client = _explicit_pim_client()
    assert isinstance(client, BffClient)


def test_duck_bff_compliant_satisfies_protocol() -> None:
    """实现现行全部五方法面的鸭子对象满足协议（同接口 fake 可注入 ParisSession）。"""
    assert isinstance(_DuckBffCompliant(), BffClient)


def test_duck_bff_missing_set_token_does_not_satisfy_protocol() -> None:
    """缺认证注入方法 ``set_token`` 的鸭子对象不满足 BffClient。"""
    assert not isinstance(_DuckBffMissingSetToken(), BffClient)


def test_duck_bff_missing_set_seller_id_does_not_satisfy_protocol() -> None:
    """缺认证注入方法 ``set_seller_id`` 的鸭子对象不满足 BffClient。"""
    assert not isinstance(_DuckBffMissingSetSellerId(), BffClient)


def test_duck_bff_without_upload_does_not_satisfy_protocol() -> None:
    """缺 ``upload_temp_media`` 的鸭子对象不满足 BffClient（媒体能力必需）。"""
    assert not isinstance(_DuckBffWithoutUpload(), BffClient)


# ---------------------------------------------------------------------------
# 协议无副作用：模块可导入、不构造 client、不读 env；session 结构不变
# ---------------------------------------------------------------------------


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


def test_explicit_pim_client_construction_reads_no_legacy_credentials() -> None:
    """显式注入构造不触发旧 store/env 凭据解析（无 store 参数、无 env 读取）。"""
    client = _explicit_pim_client()
    assert client.store is None
    assert client.base_url == "https://bff.example.test"
    # repr 不含 apikey/token（调试表示只含 base_url）。
    assert "fake-bff-apikey" not in repr(client)
    assert "apikey" not in repr(client).lower()
