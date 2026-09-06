"""S4-02B1 Product Gallery 正式素材合同测试（application/media/assets.py）。

覆盖（全部为合成元数据与内存对象，零 IO；不读取正式 data root / workspace /
state / secrets / 日志 / 媒体文件 / 环境变量）：

- 公共导出：``ProductGalleryAsset`` / ``ProductGalleryRepository`` /
  ``gallery_entry_issue`` / ``GALLERY_ENTRY_MIN_SIDE`` 与两个稳定 issue 常量。
- 合同定位：字段集固定为 Product 级显式关联的不可变完整事实（product_key + 小写
  sha256 为产品内稳定身份、脱敏 basename、稳定小写 image_format、正整数
  width/height/byte_size、created_by、timezone-aware created_at）；**不含** bytes、
  Path/客户端路径、Intake 临时 media_id、旧 asset_key、角色或顺序；无 delete/物理
  Blob 语义；frozen 不可变；repr 恒为 ``<redacted>``。
- 构造校验：坏 SHA（大写/非 hex/长度错）、坏 basename（路径分隔符/控制字符/
  空/超长）、坏 image_format（大写/斜杠/空）、非正整数或非法类型的 width/height/
  byte_size、坏 product_key/created_by（空/控制字符/非字符串）、naive 或非 datetime
  created_at 一律稳定 ``InvalidArgumentError``（details 只含 field/reason）。
- UTC 规范化：timezone-aware 输入归一为 ``+00:00``；同一时刻不同时区构造结果
  canonical 相等（幂等重放的等价基础）。
- 基础录入门槛 ``gallery_entry_issue``（纯派生，不混入 MediaBlobRepository）：
  方图/竖图通过；横图拒绝（``not_square_or_portrait``）；799 最小边拒绝
  （``below_min_side``）；800 边界通过；方向优先、判定确定。
- Protocol：``ProductGalleryRepository`` runtime_checkable、方法签名最小
  （get/list/register）、结构 conform 对象可通过 isinstance；无 delete。
- 导入纯度：assets.py AST 只允许标准库 + ``application.contracts``；进程加载不
  引入 infrastructure / adapters / web / cli / intake / sqlite / 路径 / 网络库。

本文件只用内存对象与模块源码 AST 静态检查，不做任何 IO。
"""

from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import importlib
import inspect
import json
import sys
import typing
from pathlib import Path
from typing import Any

import pytest

from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.application.media.assets import (
    GALLERY_ENTRY_ISSUE_MIN_SIDE,
    GALLERY_ENTRY_ISSUE_ORIENTATION,
    GALLERY_ENTRY_MIN_SIDE,
    ProductGalleryAsset,
    ProductGalleryRepository,
    gallery_dimensions_issue,
    gallery_entry_issue,
)
from commerce_ops.application.media.assets import (
    _REASON_CONTROL_CHARACTERS,
    _REASON_EMPTY,
    _REASON_INVALID_CHARS,
    _REASON_INVALID_DATETIME,
    _REASON_INVALID_FORMAT,
    _REASON_INVALID_SHA256,
    _REASON_INVALID_TYPE,
    _REASON_NOT_POSITIVE,
    _REASON_TOO_LONG,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_ASSETS_PATH = _SRC / "commerce_ops" / "application" / "media" / "assets.py"

UTC = dt.timezone.utc
PLUS8 = dt.timezone(dt.timedelta(hours=8))
MINUS5 = dt.timezone(dt.timedelta(hours=-5))
T0 = dt.datetime(2026, 9, 6, 8, 0, 0, tzinfo=UTC)


def sha_tag(seed: int) -> str:
    """可排序唯一小写 sha256（seed 0..255 → '00'..'ff' + '0'*62）。"""
    assert 0 <= seed <= 255
    return f"{seed:02x}" + "0" * 62


def asset(
    *,
    product_key: str = "calzas-rojas",
    sha256: str = sha_tag(1),
    basename: str = "foto-principal.jpg",
    image_format: str = "jpeg",
    width: int = 1200,
    height: int = 1600,
    byte_size: int = 4096,
    created_by: str = "alice",
    created_at: dt.datetime = T0,
) -> ProductGalleryAsset:
    return ProductGalleryAsset(
        product_key=product_key,
        sha256=sha256,
        basename=basename,
        image_format=image_format,
        width=width,
        height=height,
        byte_size=byte_size,
        created_by=created_by,
        created_at=created_at,
    )


def _invalid_field(error: InvalidArgumentError) -> tuple[str, str]:
    """构造失败错误的 (field, reason)（details 只含这两个固定键）。"""
    assert isinstance(error, InvalidArgumentError)
    assert set(error.details) == {"field", "reason"}
    return error.details["field"], error.details["reason"]


def _not_echoed(value: object, error: Exception) -> bool:
    """公开错误不回显给定输入值（非字符串/空串天然不可能被 echo）。"""
    if not isinstance(value, str) or not value:
        return True
    return value not in json.dumps(error.to_public(), ensure_ascii=False)


# ================================================================ 合同定位与导出


def test_public_exports_and_frozen_field_contract() -> None:
    """字段集固定为 Product 级完整事实；不含旧/临时/角色/顺序/路径/bytes。"""
    assert GALLERY_ENTRY_MIN_SIDE == 800
    names = [field.name for field in dataclasses.fields(ProductGalleryAsset)]
    assert names == [
        "product_key",
        "sha256",
        "basename",
        "image_format",
        "width",
        "height",
        "byte_size",
        "created_by",
        "created_at",
    ]
    # 正式 V2 Gallery 不复用 Intake 临时 media_id、不恢复旧 asset_key/目录路径/
    # 角色语义；无角色/顺序/当前默认字段。
    for forbidden in ("media_id", "asset_key", "source_path", "origin_source_path",
                      "role", "sub_role", "roles", "order", "position",
                      "index", "is_current", "is_default", "status",
                      "sha", "digest"):
        assert forbidden not in names, forbidden
    annotations = dataclasses.fields(ProductGalleryAsset)[0].type  # 任意字段示意
    assert isinstance(annotations, str)  # 全部为字符串注解
    text = " ".join(field.type for field in dataclasses.fields(ProductGalleryAsset))
    for forbidden in ("bytes", "Path", "tuple", "list", "dict"):
        assert forbidden not in text, forbidden


def test_valid_asset_roundtrip_normalized_fields() -> None:
    item = asset()
    assert item.product_key == "calzas-rojas"
    assert item.sha256 == sha_tag(1)
    assert item.basename == "foto-principal.jpg"
    assert item.image_format == "jpeg"
    assert item.width == 1200
    assert item.height == 1600
    assert item.byte_size == 4096
    assert item.created_by == "alice"
    assert item.created_at == T0
    # 全等 = canonical 事实（构造即规范化，可直接作为重放比较基准）。
    assert item == asset()
    assert hash(item) == hash(asset())


def test_asset_is_immutable_frozen() -> None:
    item = asset()
    with pytest.raises(dataclasses.FrozenInstanceError):
        item.width = 900  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        item.sha256 = sha_tag(2)  # type: ignore[misc]
    assert item.width == 1200  # 原对象不受影响


def test_asset_repr_never_echoes_values() -> None:
    item = asset(basename="秘密-内部-名称.jpg", created_by="alice",
                 product_key="p-内部-商品", sha256=sha_tag(7))
    text = repr(item)
    assert "<redacted>" in text
    for leaked in ("秘密-内部-名称.jpg", "alice", "p-内部-商品", sha_tag(7),
                   "jpeg", "calzas-rojas", "foto-principal.jpg", "1200", "1600"):
        assert leaked not in text, leaked


# ================================================================ 构造校验（坏输入）


def test_rejects_bad_sha256() -> None:
    cases = [
        # 大写不是"严格小写 hex"；非 hex；长度错；空；非字符串。
        ("A" + "0" * 63, _REASON_INVALID_SHA256),
        ("g" + "0" * 63, _REASON_INVALID_SHA256),
        ("0" * 63, _REASON_INVALID_SHA256),
        ("0" * 65, _REASON_INVALID_SHA256),
        ("", _REASON_INVALID_SHA256),
        (123, _REASON_INVALID_SHA256),
    ]
    for bad, reason in cases:
        with pytest.raises(InvalidArgumentError) as exc:
            asset(sha256=bad)
        assert _invalid_field(exc.value) == ("sha256", reason)
        assert _not_echoed(str(bad), exc.value)


def test_accepts_only_64_lowercase_hex() -> None:
    for seed in (0, 1, 9, 255):
        assert asset(sha256=sha_tag(seed)).sha256 == sha_tag(seed)


def test_rejects_bad_basename() -> None:
    cases = [
        ("dir/foto.jpg", _REASON_INVALID_CHARS),
        ("dir\\foto.jpg", _REASON_INVALID_CHARS),
        ("foto\nprincipal.jpg", _REASON_INVALID_CHARS),
        ("foto\x00.jpg", _REASON_INVALID_CHARS),
        ("", _REASON_EMPTY),
        ("   ", _REASON_EMPTY),
        (None, _REASON_INVALID_TYPE),
        (42, _REASON_INVALID_TYPE),
        ("x" * 256, _REASON_TOO_LONG),
    ]
    for bad, reason in cases:
        with pytest.raises(InvalidArgumentError) as exc:
            asset(basename=bad)
        assert _invalid_field(exc.value) == ("basename", reason)
        assert _not_echoed(str(bad), exc.value)


def test_basename_trims_and_max_length_boundary() -> None:
    # 首尾空白剥离后存储（与 MediaRef.filename 同规则）；255 为边界允许值。
    assert asset(basename="  foto principal.jpg  ").basename == "foto principal.jpg"
    assert asset(basename="foto-中国-2.jpg").basename == "foto-中国-2.jpg"
    assert asset(basename="x" * 255).basename == "x" * 255
    with pytest.raises(InvalidArgumentError):
        asset(basename="x" * 256)


def test_rejects_bad_image_format() -> None:
    cases = [
        ("JPEG", _REASON_INVALID_FORMAT),
        ("Jpeg", _REASON_INVALID_FORMAT),
        ("image/jpeg", _REASON_INVALID_FORMAT),
        ("jpeg/png", _REASON_INVALID_FORMAT),
        ("", _REASON_INVALID_FORMAT),
        ("1png", _REASON_INVALID_FORMAT),
        ("png ", _REASON_INVALID_FORMAT),
        (None, _REASON_INVALID_FORMAT),
        (42, _REASON_INVALID_FORMAT),
    ]
    for bad, reason in cases:
        with pytest.raises(InvalidArgumentError) as exc:
            asset(image_format=bad)
        assert _invalid_field(exc.value) == ("image_format", reason)
        assert _not_echoed(str(bad), exc.value)


def test_accepts_stable_lowercase_format_codes() -> None:
    for code in ("jpeg", "png", "webp", "gif", "tiff", "heic"):
        assert asset(image_format=code).image_format == code


def test_rejects_non_positive_or_wrong_type_dimensions() -> None:
    for field in ("width", "height", "byte_size"):
        for bad, reason in [
            (0, _REASON_NOT_POSITIVE),
            (-1, _REASON_NOT_POSITIVE),
            (1.5, _REASON_INVALID_TYPE),
            (True, _REASON_INVALID_TYPE),
            (False, _REASON_INVALID_TYPE),
            ("800", _REASON_INVALID_TYPE),
            (None, _REASON_INVALID_TYPE),
        ]:
            with pytest.raises(InvalidArgumentError) as exc:
                asset(**{field: bad})
            assert _invalid_field(exc.value) == (field, reason)
            assert _not_echoed(str(bad), exc.value)
    # 合法正整数原样保留。
    for field in ("width", "height", "byte_size"):
        assert asset(**{field: 1}).__getattribute__(field) == 1
        assert asset(**{field: 2**31}).__getattribute__(field) == 2**31


def test_rejects_bad_product_key_and_created_by() -> None:
    for field in ("product_key", "created_by"):
        for bad, reason in [
            ("", _REASON_EMPTY),
            ("   ", _REASON_EMPTY),
            ("ok\nkey", _REASON_CONTROL_CHARACTERS),
            ("ok\x00key", _REASON_CONTROL_CHARACTERS),
            (None, _REASON_INVALID_TYPE),
            (42, _REASON_INVALID_TYPE),
        ]:
            with pytest.raises(InvalidArgumentError) as exc:
                asset(**{field: bad})
            assert _invalid_field(exc.value) == (field, reason)
            assert _not_echoed(str(bad), exc.value)


def test_rejects_bad_created_at() -> None:
    naive = dt.datetime(2026, 9, 6, 8, 0, 0)
    for bad, reason in [(naive, _REASON_INVALID_DATETIME),
                        ("2026-09-06T08:00:00Z", _REASON_INVALID_DATETIME),
                        (None, _REASON_INVALID_DATETIME),
                        (T0.timestamp(), _REASON_INVALID_DATETIME)]:
        with pytest.raises(InvalidArgumentError) as exc:
            asset(created_at=bad)
        assert _invalid_field(exc.value) == ("created_at", reason)
        assert _not_echoed(str(bad), exc.value)


# ================================================================ UTC 规范化


def test_created_at_normalized_to_utc() -> None:
    plus8 = dt.datetime(2026, 9, 6, 16, 0, 0, tzinfo=PLUS8)  # = T0
    minus5 = dt.datetime(2026, 9, 6, 3, 0, 0, tzinfo=MINUS5)  # = T0
    for given in (T0, plus8, minus5):
        item = asset(created_at=given)
        assert item.created_at == T0
        assert item.created_at.tzinfo is UTC
        assert item.created_at.utcoffset() == dt.timedelta(0)
        assert item.created_at.isoformat().endswith("+00:00")
    # 同一时刻不同时区构造 → canonical 相等（幂等重放比较基准）。
    assert asset(created_at=plus8) == asset(created_at=T0)
    assert asset(created_at=minus5) == asset(created_at=T0)


# ================================================================ 基础录入门槛（纯派生）


def test_entry_gate_accepts_square_and_portrait() -> None:
    assert gallery_entry_issue(asset(width=800, height=800)) is None
    assert gallery_entry_issue(asset(width=800, height=1600)) is None
    assert gallery_entry_issue(asset(width=801, height=1200)) is None
    assert gallery_entry_issue(asset(width=3000, height=4000)) is None


def test_entry_gate_rejects_landscape() -> None:
    # 横图（width > height）拒绝；即使最小边 >= 800 也不放行。
    for width, height in [(1200, 800), (800, 799), (4000, 3000), (801, 800)]:
        assert gallery_entry_issue(asset(width=width, height=height)) \
            == GALLERY_ENTRY_ISSUE_ORIENTATION


def test_entry_gate_799_boundary_rejected_and_800_accepted() -> None:
    # 799 最小边拒绝（方图/竖图形态）：799x800 与 799x799 都 < 800。
    assert gallery_entry_issue(asset(width=799, height=800)) \
        == GALLERY_ENTRY_ISSUE_MIN_SIDE
    assert gallery_entry_issue(asset(width=799, height=799)) \
        == GALLERY_ENTRY_ISSUE_MIN_SIDE
    # 800 边界通过。
    assert gallery_entry_issue(asset(width=800, height=800)) is None
    assert gallery_entry_issue(asset(width=800, height=1200)) is None


def test_entry_gate_deterministic_issue_order() -> None:
    # 同时违反方向与最小边时固定报告方向 issue（判定确定、无歧义）。
    assert gallery_entry_issue(asset(width=1200, height=700)) \
        == GALLERY_ENTRY_ISSUE_ORIENTATION
    assert gallery_entry_issue(asset(width=900, height=700)) \
        == GALLERY_ENTRY_ISSUE_ORIENTATION
    # 纯派生只读：不修改素材、不抛异常。
    item = asset(width=700, height=900)
    assert gallery_entry_issue(item) == GALLERY_ENTRY_ISSUE_MIN_SIDE
    assert item.width == 700 and item.height == 900


# ================================================================ 尺寸纯派生


def test_dimensions_gate_accepts_square_and_portrait() -> None:
    # 与素材级门槛一致：方图/竖图且最小边 >= 800 通过（纯 int 宽高直接判定）。
    assert gallery_dimensions_issue(800, 800) is None
    assert gallery_dimensions_issue(800, 1600) is None
    assert gallery_dimensions_issue(801, 1200) is None
    assert gallery_dimensions_issue(3000, 4000) is None
    assert gallery_dimensions_issue(2**31, 2**31) is None


def test_dimensions_gate_rejects_landscape() -> None:
    # 横图（width > height）拒绝；即使最小边 >= 800 也不放行。
    assert gallery_dimensions_issue(1200, 800) \
        == GALLERY_ENTRY_ISSUE_ORIENTATION
    assert gallery_dimensions_issue(800, 799) \
        == GALLERY_ENTRY_ISSUE_ORIENTATION
    assert gallery_dimensions_issue(4000, 3000) \
        == GALLERY_ENTRY_ISSUE_ORIENTATION
    assert gallery_dimensions_issue(801, 800) \
        == GALLERY_ENTRY_ISSUE_ORIENTATION


def test_dimensions_gate_799_boundary_rejected_and_800_accepted() -> None:
    # 799 最小边拒绝（方图/竖图形态）：799x800 与 799x799 都 < 800。
    assert gallery_dimensions_issue(799, 800) \
        == GALLERY_ENTRY_ISSUE_MIN_SIDE
    assert gallery_dimensions_issue(799, 799) \
        == GALLERY_ENTRY_ISSUE_MIN_SIDE
    # 800 边界通过。
    assert gallery_dimensions_issue(800, 800) is None
    assert gallery_dimensions_issue(800, 1200) is None


def test_dimensions_gate_deterministic_issue_order() -> None:
    # 同时违反方向与最小边时固定报告方向 issue（判定确定、无歧义）。
    assert gallery_dimensions_issue(1200, 700) \
        == GALLERY_ENTRY_ISSUE_ORIENTATION
    assert gallery_dimensions_issue(900, 700) \
        == GALLERY_ENTRY_ISSUE_ORIENTATION


def test_dimensions_gate_rejects_invalid_dimension_inputs() -> None:
    # 非正整数/类型错：稳定 InvalidArgumentError（details 只含 field/reason）。
    cases = [
        ("width", 0, _REASON_NOT_POSITIVE),
        ("width", -1, _REASON_NOT_POSITIVE),
        ("width", True, _REASON_INVALID_TYPE),
        ("width", 1.5, _REASON_INVALID_TYPE),
        ("width", "800", _REASON_INVALID_TYPE),
        ("width", None, _REASON_INVALID_TYPE),
        ("height", 0, _REASON_NOT_POSITIVE),
        ("height", -7, _REASON_NOT_POSITIVE),
        ("height", True, _REASON_INVALID_TYPE),
        ("height", 1.5, _REASON_INVALID_TYPE),
        ("height", "1200", _REASON_INVALID_TYPE),
        ("height", None, _REASON_INVALID_TYPE),
    ]
    for field, bad, reason in cases:
        with pytest.raises(InvalidArgumentError) as exc:
            if field == "width":
                gallery_dimensions_issue(bad, 800)  # type: ignore[arg-type]
            else:
                gallery_dimensions_issue(800, bad)  # type: ignore[arg-type]
        assert _invalid_field(exc.value) == (field, reason)
        assert _not_echoed(str(bad), exc.value)


def test_entry_gate_delegates_to_dimensions_function() -> None:
    """既有 gallery_entry_issue(asset) 委托纯尺寸函数（同一权威判定）。"""
    cases = [
        (800, 800), (800, 1600), (3000, 4000),   # 通过
        (1200, 800), (800, 799), (801, 800),     # 方向
        (799, 800), (799, 799),                  # 最小边
        (1200, 700), (900, 700),                 # 方向优先
    ]
    for width, height in cases:
        expected = gallery_dimensions_issue(width, height)
        assert gallery_entry_issue(asset(width=width, height=height)) \
            == expected


# ================================================================ Repository Port


def test_gallery_repository_is_minimal_runtime_protocol() -> None:
    assert getattr(ProductGalleryRepository, "_is_runtime_protocol", False) is True
    for name in ("get", "list", "register"):
        assert hasattr(ProductGalleryRepository, name)
    # 无 delete/物理 Blob 语义、无批量写/排序写入。
    for forbidden in ("delete", "delete_all", "clear", "update", "replace",
                      "put", "contains", "save", "create_draft"):
        assert not hasattr(ProductGalleryRepository, forbidden), forbidden


def test_gallery_repository_method_signatures() -> None:
    def params(method: Any) -> list[str]:
        return [p for p in inspect.signature(method).parameters
                if p != "self"]

    assert params(ProductGalleryRepository.get) == ["product_key", "sha256"]
    assert params(ProductGalleryRepository.list) == ["product_key"]
    assert params(ProductGalleryRepository.register) == ["asset"]
    # PEP 563：注解为字符串，用 get_type_hints 解析真实类型。
    hints_get = typing.get_type_hints(ProductGalleryRepository.get)
    hints_register = typing.get_type_hints(ProductGalleryRepository.register)
    assert hints_get == {
        "product_key": str,
        "sha256": str,
        "return": ProductGalleryAsset | None,
    }
    assert hints_register == {
        "asset": ProductGalleryAsset,
        "return": ProductGalleryAsset,
    }


def test_gallery_repository_runtime_checkable_conformance() -> None:
    class _Conforming:
        def get(self, product_key: str, sha256: str):
            return None

        def list(self, product_key: str):
            return ()

        def register(self, asset_obj: ProductGalleryAsset):
            return asset_obj

    class _MissingRegister:
        def get(self, product_key: str, sha256: str):
            return None

        def list(self, product_key: str):
            return ()

    class _MissingGet:
        def list(self, product_key: str):
            return ()

        def register(self, asset_obj: ProductGalleryAsset):
            return asset_obj

    assert isinstance(_Conforming(), ProductGalleryRepository)
    assert not isinstance(_MissingRegister(), ProductGalleryRepository)
    assert not isinstance(_MissingGet(), ProductGalleryRepository)
    assert not isinstance(42, ProductGalleryRepository)


# ================================================================ 错误脱敏


def test_construction_errors_never_echo_dynamic_values() -> None:
    probes = [
        ("sha256", "F" + "0" * 63),
        ("basename", "../secrets/token-dir/foto.jpg"),
        ("basename", "foto\n内部.jpg"),
        ("image_format", "IMAGE/JPEG"),
        ("width", -800),
        ("byte_size", -1),
        ("product_key", "商品\n内部"),
        ("created_by", "admin\n内部"),
    ]
    for field, bad in probes:
        with pytest.raises(InvalidArgumentError) as exc:
            asset(**{field: bad})
        assert _not_echoed(str(bad), exc.value), field
        public = exc.value.to_public()
        assert set(public) == {"code", "message", "details"}
        assert public["code"] == "invalid_argument"


# ================================================================ 导入纯度


def test_assets_module_imports_only_stdlib_and_contracts() -> None:
    """AST 导入审计：assets.py 只允许标准库与 application.contracts；不导入
    infrastructure / adapters / cli / web / intake / 其它 application 子模块 /
    sqlite / os / io / pathlib / 网络库；不读取路径、环境变量或媒体 bytes。"""
    tree = ast.parse(_ASSETS_PATH.read_text(encoding="utf-8"),
                     filename=str(_ASSETS_PATH))
    resolved: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                resolved.append(node.module or "")
    forbidden_prefixes = (
        "commerce_ops.infrastructure",
        "commerce_ops.adapters",
        "commerce_ops.cli",
        "commerce_ops.web",
        "commerce_ops.application.intake",
        "commerce_ops.application.migration",
        "commerce_ops.application.media.hero",
        "commerce_ops.application.media.repository",
        "commerce_ops.application.media.detail_service",
        "commerce_ops.application.mutation",
        "commerce_ops.application.product",
        "core",  # product-core runtime
        "product_ingest",
        "sqlite",
        "os",
        "pathlib",
        "io",
        "socket",
        "http",
        "urllib",
        "subprocess",
        "requests",
        "hashlib",
        "zlib",
        "PIL",
    )
    for name in resolved:
        lowered = name.lower()
        assert not lowered.startswith(forbidden_prefixes), \
            f"forbidden import: {name}"
    for name in resolved:
        if name.startswith("commerce_ops"):
            assert name.startswith("commerce_ops.application.contracts"), \
                f"unexpected import: {name}"
        elif name.split(".")[0] not in sys.stdlib_module_names:
            raise AssertionError(f"unexpected third-party import: {name}")
    assert any(name.startswith("commerce_ops") for name in resolved)


def test_assets_module_does_not_pull_heavy_packages() -> None:
    before = set(sys.modules)
    module = importlib.import_module("commerce_ops.application.media.assets")
    newly_loaded = sorted(set(sys.modules) - before)
    for name in newly_loaded:
        assert not name.startswith("commerce_ops.infrastructure"), name
        assert not name.startswith("commerce_ops.adapters"), name
        assert not name.startswith("commerce_ops.web"), name
        assert not name.startswith("commerce_ops.cli"), name
        assert not name.startswith("commerce_ops.application.intake"), name
        assert not name.startswith("core"), name
    # 模块无顶层 Blob 写面（put/get/contains/delete 都不属于本模块公共符号）。
    for forbidden in ("put", "get", "contains", "delete"):
        assert not hasattr(module, forbidden), forbidden
