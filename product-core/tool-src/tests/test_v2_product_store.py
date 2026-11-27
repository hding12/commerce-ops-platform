"""S2-03A V2 Product Revision 纯内存 codec 测试（先写后实现）。

覆盖：canonical product.json 字节精确性、确定性媒体 Blob Manifest（schema
_version=1 / product_key / 按 sha256 排序去重 blobs，每项 sha256 + 排序去重
非空 basename filenames）、稳定往返、输入对象不变、相同内容字节相同、无媒体/
复用/多 filename/归档 Variant 媒体收集、Product 内媒体角色与顺序仍以
product.json 为权威、坏 product/manifest 与 mismatch 全部 fail-closed、
错误不回显输入正文、不可变与防御复制。

明确不做：真实文件/SQLite I/O、Repository、RevisionMetadata、Blob put、
Mutation、网络、随机海量输入或 fuzz。
"""

from __future__ import annotations

import dataclasses
import json

import pytest
import runtime.v2_product_store as revision_store

from core.v2 import (
    DEFAULT_KEY,
    InvalidArgumentError,
    ItemStatus,
    MediaRef,
    Product,
    Style,
    ValidationFailedError,
    Variant,
    VariantDims,
    product_from_dict,
    product_to_dict,
    product_to_json,
)
from runtime.v2_product_store import (
    V2ProductRevisionContent,
    decode_product_revision,
    decode_product_revision_documents,
    encode_product_revision,
    revision_content_from_documents,
)


def sha_tag(tag: int) -> str:
    """可排序唯一小写 sha256（tag 0..9 → '01..09' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def canonical_dumps(doc: object) -> str:
    """与 codec 冻结格式一致的 canonical JSON 文本（测试独立拼装）。"""
    return json.dumps(doc, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def canonical_manifest_bytes(product_key: str,
                             blobs: list[dict[str, object]]) -> bytes:
    return canonical_dumps(
        {"schema_version": 1, "product_key": product_key, "blobs": blobs}
    ).encode("utf-8")


def blob(sha: str, filenames: list[str]) -> dict[str, object]:
    return {"sha256": sha, "filenames": filenames}


# --------------------------------------------------------------------------
# Product fixtures（只经 core.v2 public API 构造，无 I/O）
# --------------------------------------------------------------------------


def no_media_product() -> Product:
    return Product(
        product_id="p-2",
        product_key="bufanda-algodon",
        product_type_key="shawl",
        adapter_version="1",
        name="Bufanda de algodón",
        styles=(Style(style_id="s-2", style_key=DEFAULT_KEY, name="Base",
                      variants=(Variant(variant_id="v-2",
                                        variant_key=DEFAULT_KEY),),),),
    )


def legacy_no_media_product() -> Product:
    """legacy 商品：product_key/variant_key 原样保留（空格/括号）。"""
    return Product(
        product_id="p-2001",
        product_key="Toalla de playa [2024-verano]",
        legacy_key=True,
        product_type_key="toalla-y-toallon",
        adapter_version="2024.1",
        name="Toalla de playa",
        styles=(Style(style_id="s-2001", style_key="playa",
                      name="Diseño playa",
                      variants=(Variant(
                          variant_id="v-2001",
                          variant_key="Azul [Talla única]",
                          legacy_key=True,
                          dimensions=VariantDims(color="azul")),),),),
    )


def golden_product() -> Product:
    """单变体：同 sha 多 filename + 重复 filename + 无 filename + 非 ASCII。"""
    return Product(
        product_id="p-9",
        product_key="leggings-golden",
        product_type_key="leggings",
        adapter_version="1.2.0",
        name="Leggings oro",
        styles=(Style(style_id="s-9", style_key=DEFAULT_KEY, name="Único",
                      variants=(Variant(
                          variant_id="v-9", variant_key=DEFAULT_KEY,
                          detail_media_refs=(
                              MediaRef(sha_tag(5), "b.jpg"),
                              MediaRef(sha_tag(5), "a.png"),
                              MediaRef(sha_tag(5), "b.jpg"),
                              MediaRef(sha_tag(6), None),
                          )),),),),
    )


def media_product() -> Product:
    """跨变体复用（含归档 Variant）：sha1 出现于活动+归档变体并带同名 filename，
    sha2 单 filename，sha3 仅内容寻址（无 filename）。"""
    return Product(
        product_id="p-1",
        product_key="mallas-deporte",
        product_type_key="leggings",
        adapter_version="1",
        name="Mallas deportivas Ñandú",
        styles=(Style(style_id="s-1", style_key=DEFAULT_KEY,
                      name="Dinosaurio",
                      variants=(
                          Variant(
                              variant_id="v-11", variant_key="azul",
                              dimensions=VariantDims(color="azul", size="m"),
                              detail_media_refs=(
                                  MediaRef(sha_tag(1), "detalle-b.png"),
                                  MediaRef(sha_tag(2), "detalle-azul-2.jpg"),
                                  MediaRef(sha_tag(1), "detalle-a.jpg"),
                                  MediaRef(sha_tag(1), "detalle-a.jpg"),
                              )),
                          Variant(
                              variant_id="v-12", variant_key="verde",
                              status=ItemStatus.ARCHIVED,
                              dimensions=VariantDims(color="verde", size="l"),
                              detail_media_refs=(
                                  MediaRef(sha_tag(1), "detalle-a.jpg"),
                                  MediaRef(sha_tag(3), None),
                              )),
                      ),),),
    )


def product_bytes(product: Product) -> bytes:
    return product_to_json(product).encode("utf-8")


def reason_of(exc: InvalidArgumentError) -> str:
    return str(exc.details["reason"])


# --------------------------------------------------------------------------
# 导入边界 / 模块表面
# --------------------------------------------------------------------------


def test_module_import_stays_pure() -> None:
    """纯度断言在全新 Python 子进程中执行，不读已被其它测试污染的父 pytest 进程
    sys.modules。子进程把当前 checkout 的 ``tool-src/src`` 显式置于 ``sys.path``
    首位，先导入 ``runtime.v2_product_store``，再断言 banned 模块均未进入该子进程
    sys.modules；不删除 banned 项、不预 pop sys.modules、不改测试顺序、不跳过。
    """
    import os
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    src_dir = str(Path(__file__).resolve().parents[1] / "src")

    child = textwrap.dedent(
        """
        import sys
        sys.path.insert(0, sys.argv[1])

        # 全新进程中先导入目标模块，再核对 banned 模块均未随之加载。
        import runtime.v2_product_store as store

        banned = ("commerce_ops", "sqlite3", "PIL", "runtime.product_store")
        present = [name for name in banned if name in sys.modules]
        assert hasattr(store, "V2ProductRevisionContent")
        if present:
            raise AssertionError(
                "runtime.v2_product_store 导入后不应加载以下模块，但已加载: "
                + ", ".join(present)
            )
        """
    )

    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [sys.executable, "-c", child, src_dir],
        capture_output=True,
        text=True,
        env=env,
        cwd=src_dir,
    )
    assert proc.returncode == 0, (
        "runtime.v2_product_store 纯导入边界被破坏（意外加载 banned 模块）;\n"
        f"child stderr: {proc.stderr.strip()}\n"
        f"child stdout: {proc.stdout.strip()}"
    )


# --------------------------------------------------------------------------
# encode：canonical 字节与冻结 manifest 格式
# --------------------------------------------------------------------------


def test_encode_product_json_equals_core_canonical_bytes() -> None:
    for product in (no_media_product(), golden_product(), media_product()):
        content = encode_product_revision(product)
        assert isinstance(content.product_json, bytes)
        assert content.product_json == product_bytes(product)


def test_encode_keeps_non_ascii_unescaped_utf8() -> None:
    content = encode_product_revision(media_product())
    assert "Ñandú".encode("utf-8") in content.product_json


def test_media_manifest_golden_bytes() -> None:
    content = encode_product_revision(golden_product())
    expected = (
        '{"blobs":[{"filenames":["a.png","b.jpg"],"sha256":"'
        + sha_tag(5)
        + '"},{"filenames":[],"sha256":"'
        + sha_tag(6)
        + '"}],"product_key":"leggings-golden","schema_version":1}'
    ).encode("utf-8")
    assert content.media_manifest_json == expected
    assert content.referenced_blob_sha256s == (sha_tag(5), sha_tag(6))


def test_no_media_manifest_golden_bytes_legacy_key() -> None:
    content = encode_product_revision(legacy_no_media_product())
    expected = (
        '{"blobs":[],"product_key":"Toalla de playa [2024-verano]",'
        '"schema_version":1}'
    ).encode("utf-8")
    assert content.media_manifest_json == expected
    assert content.referenced_blob_sha256s == ()


def test_blob_collection_reuse_and_multi_filename() -> None:
    content = encode_product_revision(media_product())
    doc = json.loads(content.media_manifest_json.decode("utf-8"))
    assert doc["schema_version"] == 1
    assert doc["product_key"] == "mallas-deporte"
    # 同 sha 多处复用（活动+归档 Variant、同变体内重复）只生成一个 blob。
    assert [b["sha256"] for b in doc["blobs"]] == [
        sha_tag(1), sha_tag(2), sha_tag(3)]
    by_sha = {b["sha256"]: b["filenames"] for b in doc["blobs"]}
    assert by_sha[sha_tag(1)] == ["detalle-a.jpg", "detalle-b.png"]
    assert by_sha[sha_tag(2)] == ["detalle-azul-2.jpg"]
    assert by_sha[sha_tag(3)] == []
    assert content.referenced_blob_sha256s == (sha_tag(1), sha_tag(2),
                                               sha_tag(3))
    # 归档 Variant 的媒体引用同样被收集。
    assert "detalle-a.jpg" in by_sha[sha_tag(1)]


def test_media_roles_and_order_stay_in_product_json_only() -> None:
    content = encode_product_revision(media_product())
    product_json_text = content.product_json.decode("utf-8")
    # product.json 保留每变体 detail_media_refs 的原始顺序与重复（角色/顺序权威）。
    assert product_json_text.index(sha_tag(1)) < \
        product_json_text.index(sha_tag(2)) < \
        product_json_text.index(sha_tag(3))
    # manifest 只含 schema/product_key/blobs 三类顶层信息，无任何 role/顺序字段。
    manifest_doc = json.loads(content.media_manifest_json.decode("utf-8"))
    assert set(manifest_doc) == {"schema_version", "product_key", "blobs"}
    for blob_item in manifest_doc["blobs"]:
        assert set(blob_item) == {"sha256", "filenames"}


# --------------------------------------------------------------------------
# 稳定往返 / 确定性 / 输入对象不变 / 不可变
# --------------------------------------------------------------------------


def test_roundtrip_stable_and_role_order_preserved() -> None:
    for product in (no_media_product(), golden_product(), media_product(),
                    legacy_no_media_product()):
        content = encode_product_revision(product)
        restored = decode_product_revision(content)
        assert product_to_json(restored) == product_to_json(product)
        # 变体 detail_media_refs（顺序/重复）逐位保留。
        for orig_style, new_style in zip(product.styles, restored.styles):
            for orig_variant, new_variant in zip(orig_style.variants,
                                                 new_style.variants):
                assert (new_variant.detail_media_refs ==
                        orig_variant.detail_media_refs)


def test_reencode_after_decode_is_byte_identical() -> None:
    for product in (no_media_product(), media_product()):
        content = encode_product_revision(product)
        again = encode_product_revision(decode_product_revision(content))
        assert again.product_json == content.product_json
        assert again.media_manifest_json == content.media_manifest_json
        assert again.referenced_blob_sha256s == content.referenced_blob_sha256s


def test_encode_does_not_mutate_input() -> None:
    product = media_product()
    before = product_to_json(product)
    encode_product_revision(product)
    assert product_to_json(product) == before


def test_encode_is_deterministic_same_bytes() -> None:
    product = media_product()
    first = encode_product_revision(product)
    second = encode_product_revision(product)
    assert first.product_json == second.product_json
    assert first.media_manifest_json == second.media_manifest_json
    assert first.referenced_blob_sha256s == second.referenced_blob_sha256s


def test_content_is_frozen_and_defensively_copied() -> None:
    product = media_product()
    content = encode_product_revision(product)
    with pytest.raises(dataclasses.FrozenInstanceError):
        content.product_json = b"x"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        content.referenced_blob_sha256s = ()  # type: ignore[misc]
    # 同文档/引用显式再构造 → 全字段相等。
    rebuilt = V2ProductRevisionContent(content.product_json,
                                       content.media_manifest_json,
                                       content.referenced_blob_sha256s)
    assert rebuilt == content
    assert isinstance(content.referenced_blob_sha256s, tuple)
    assert all(isinstance(item, str) for item in content.referenced_blob_sha256s)


# --------------------------------------------------------------------------
# decode：内容类型门禁与防御性重校验
# --------------------------------------------------------------------------


def test_decode_rejects_non_content_inputs() -> None:
    for bad in (None, b"raw bytes", "text", 42, ["x"], no_media_product()):
        with pytest.raises(InvalidArgumentError) as exc:
            decode_product_revision(bad)  # type: ignore[arg-type]
        assert exc.value.field == "content"
        assert reason_of(exc.value) == "invalid_type"


def test_decode_revalidates_both_documents() -> None:
    # decode 对文档做与构造一致的严格校验；合法内容正常返回 Product。
    content = encode_product_revision(media_product())
    product = decode_product_revision(content)
    assert product.product_key == "mallas-deporte"
    assert product_to_json(product) == product_to_json(media_product())


def test_constructor_rejects_non_bytes_documents() -> None:
    manifest = canonical_manifest_bytes("bufanda-algodon", [])
    referenced: tuple[str, ...] = ()
    for bad_product in ("text", bytearray(b"x"), [b"x"], 1, None):
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(bad_product, manifest, referenced)  # type: ignore[arg-type]
        assert exc.value.field == "product_json"
        assert reason_of(exc.value) == "invalid_type"
    product_doc = product_bytes(no_media_product())
    for bad_manifest in ("text", bytearray(b"x"), [b"x"], 1, None):
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(product_doc, bad_manifest, referenced)  # type: ignore[arg-type]
        assert exc.value.field == "media_manifest_json"
        assert reason_of(exc.value) == "invalid_type"


def test_constructor_rejects_bad_referenced_tuple() -> None:
    manifest = canonical_manifest_bytes("bufanda-algodon", [])
    product_doc = product_bytes(no_media_product())
    for bad in (["a"], {"sha": sha_tag(1)}, "sha", None, 1,
                (1,), (None,), (b"a",)):
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(product_doc, manifest, bad)  # type: ignore[arg-type]
        assert exc.value.field == "referenced_blob_sha256s"
        assert reason_of(exc.value) == "invalid_type"


# --------------------------------------------------------------------------
# 坏 product 文档 fail-closed
# --------------------------------------------------------------------------


def test_product_doc_invalid_utf8_and_malformed_json() -> None:
    manifest = canonical_manifest_bytes("bufanda-algodon", [])
    for bad_doc in (b"\xff\xfe\x00\x01", b"{\"product_id\": ",
                    b"", b"not json at all"):
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(bad_doc, manifest, ())
        assert exc.value.field == "product_json"
        assert reason_of(exc.value) in ("invalid_utf8", "malformed_json")


def test_product_doc_duplicate_key_rejected_without_echo() -> None:
    text = product_bytes(no_media_product()).decode("utf-8")
    text = text.replace(
        '"product_key":"bufanda-algodon"',
        '"product_key":"bufanda-algodon","product_key":"FRAUD-DUP"')
    manifest = canonical_manifest_bytes("bufanda-algodon", [])
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(text.encode("utf-8"), manifest, ())
    assert exc.value.field == "product_json"
    assert reason_of(exc.value) == "duplicate_key"
    rendered = " ".join((exc.value.message, exc.value.field,
                         json.dumps(exc.value.to_public())))
    assert "FRAUD" not in rendered


def test_product_doc_must_be_object() -> None:
    manifest = canonical_manifest_bytes("bufanda-algodon", [])
    for bad_doc in (b"[1, 2]", b'"bufanda"', b"42", b"null", b"true"):
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(bad_doc, manifest, ())
        assert exc.value.field == "product_json"
        assert reason_of(exc.value) == "invalid_type"


def test_product_doc_non_finite_number_rejected() -> None:
    text = product_bytes(no_media_product()).decode("utf-8")
    manifest = canonical_manifest_bytes("bufanda-algodon", [])
    for literal in ("NaN", "Infinity"):
        # 只替换值（保留键名）→ 仍是合法 JSON，parse_constant 触发非有限数拒绝。
        bad = text.replace('"status":"active"', f'"status":{literal}')
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(bad.encode("utf-8"), manifest, ())
        assert exc.value.field == "product_json"
        assert reason_of(exc.value) == "non_finite_number"


def test_product_doc_unknown_missing_and_bad_enum_fail_closed() -> None:
    manifest = canonical_manifest_bytes("bufanda-algodon", [])
    doc = product_to_dict(no_media_product())

    doc_unknown = dict(doc)
    doc_unknown["unknown_field"] = 1
    with pytest.raises(ValidationFailedError) as exc:
        V2ProductRevisionContent(canonical_dumps(doc_unknown).encode("utf-8"),
                                 manifest, ())
    codes = [issue.code for issue in exc.value.issues]
    assert "unknown_field" in codes

    doc_missing = {k: v for k, v in doc.items() if k != "styles"}
    with pytest.raises(ValidationFailedError) as exc:
        V2ProductRevisionContent(canonical_dumps(doc_missing).encode("utf-8"),
                                 manifest, ())
    assert (".styles", "missing_field") in [
        (issue.field, issue.code) for issue in exc.value.issues]

    doc_enum = dict(doc)
    doc_enum["status"] = "zzz-not-a-status"
    with pytest.raises(ValidationFailedError) as exc:
        V2ProductRevisionContent(canonical_dumps(doc_enum).encode("utf-8"),
                                 manifest, ())
    assert ("status", "invalid_enum") in [
        (issue.field, issue.code) for issue in exc.value.issues]


def test_product_doc_must_be_canonical_bytes() -> None:
    manifest = canonical_manifest_bytes("bufanda-algodon", [])
    canonical = product_bytes(no_media_product())
    # 追加换行 → 非 canonical。
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(canonical + b"\n", manifest, ())
    assert exc.value.field == "product_json"
    assert reason_of(exc.value) == "non_canonical"
    # 键序乱排（与 canonical 的排序相反）→ 非 canonical。
    doc = json.loads(canonical.decode("utf-8"))
    unsorted = json.dumps({key: doc[key] for key in reversed(list(doc))},
                          ensure_ascii=False, sort_keys=False,
                          separators=(",", ":"))
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(unsorted.encode("utf-8"), manifest, ())
    assert reason_of(exc.value) == "non_canonical"


def test_product_doc_with_lone_surrogate_rejected() -> None:
    manifest = canonical_manifest_bytes("bufanda-algodon", [])
    doc = product_to_dict(no_media_product())
    doc["name"] = {"locale": "es-CL", "value": "\ud800"}
    # 以转义形态编码（ensure_ascii=True），JSON 文本本身可安全 UTF-8 编码；
    # 构造器（canonical 比较/UTF-8 编码）必须 fail-closed，不回显正文。
    surrogate_doc = json.dumps(doc, ensure_ascii=True, sort_keys=True,
                               separators=(",", ":")).encode("utf-8")
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(surrogate_doc, manifest, ())
    assert exc.value.field == "product_json"
    assert reason_of(exc.value) == "cannot_encode"
    rendered = " ".join((exc.value.message, json.dumps(exc.value.to_public())))
    assert "surrogate" not in rendered


def test_encode_rejects_surrogate_text_without_echo() -> None:
    doc = product_to_dict(no_media_product())
    doc["name"] = {"locale": "es-CL", "value": "\ud800"}
    product = product_from_dict(doc)
    with pytest.raises(InvalidArgumentError) as exc:
        encode_product_revision(product)
    assert exc.value.field == "product_json"
    assert reason_of(exc.value) == "cannot_encode"
    rendered = " ".join((exc.value.message, json.dumps(exc.value.to_public())))
    assert "surrogate" not in rendered and "\\ud800" not in rendered


def test_encode_rejects_non_product_input() -> None:
    for bad in (None, "product", b"bytes", no_media_product().product_key):
        with pytest.raises(InvalidArgumentError) as exc:
            encode_product_revision(bad)  # type: ignore[arg-type]
        assert exc.value.field == "product"
        assert reason_of(exc.value) == "invalid_type"


# --------------------------------------------------------------------------
# 坏 manifest 文档 fail-closed
# --------------------------------------------------------------------------

_PRODUCT_DOC = product_bytes(media_product())


def _manifest_media_blobs() -> list[dict[str, object]]:
    return [blob(sha_tag(1), ["detalle-a.jpg", "detalle-b.png"]),
            blob(sha_tag(2), ["detalle-azul-2.jpg"]),
            blob(sha_tag(3), [])]


def test_manifest_invalid_utf8_and_malformed_json() -> None:
    for bad_manifest in (b"\xff\xfe\x00", b"{\"blobs\": ",
                         b"", b"oops"):
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(_PRODUCT_DOC, bad_manifest,
                                     (sha_tag(1), sha_tag(2), sha_tag(3)))
        assert exc.value.field == "media_manifest_json"
        assert reason_of(exc.value) in ("invalid_utf8", "malformed_json")


def test_manifest_duplicate_key_rejected_without_echo() -> None:
    text = canonical_manifest_bytes("mallas-deporte",
                                    _manifest_media_blobs()).decode("utf-8")
    text = text.replace(
        '"product_key":"mallas-deporte"',
        '"product_key":"mallas-deporte","product_key":"FRAUD-again"')
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(_PRODUCT_DOC, text.encode("utf-8"),
                                 (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "duplicate_key"
    rendered = " ".join((exc.value.message, exc.value.field,
                         json.dumps(exc.value.to_public())))
    assert "FRAUD" not in rendered


def test_manifest_must_be_object() -> None:
    for bad_manifest in (b"[]", b'"x"', b"42", b"null", b"true"):
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(_PRODUCT_DOC, bad_manifest,
                                     (sha_tag(1), sha_tag(2), sha_tag(3)))
        assert exc.value.field == "media_manifest_json"
        assert reason_of(exc.value) == "invalid_type"


def test_manifest_top_level_fields_exact() -> None:
    doc = {"schema_version": 1, "product_key": "mallas-deporte",
           "blobs": _manifest_media_blobs()}

    # 未知顶层键 → unknown_field（不回显键文本）。
    doc_extra = dict(doc)
    doc_extra["FRAUD-unknown"] = 1
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(_PRODUCT_DOC,
                                 canonical_dumps(doc_extra).encode("utf-8"),
                                 (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.*"
    assert reason_of(exc.value) == "unknown_field"
    rendered = " ".join((exc.value.message, exc.value.field,
                          json.dumps(exc.value.to_public())))
    assert "FRAUD" not in rendered

    # 缺顶层 blobs → missing_field。
    doc_missing = {k: v for k, v in doc.items() if k != "blobs"}
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(_PRODUCT_DOC,
                                 canonical_dumps(doc_missing).encode("utf-8"),
                                 (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs"
    assert reason_of(exc.value) == "missing_field"


def test_manifest_schema_version_must_be_exact_int_one() -> None:
    for bad_schema, expected_reason in (
            (2, "wrong_schema_version"), (0, "wrong_schema_version"),
            ("1", "invalid_type"), (1.0, "invalid_type"),
            (True, "invalid_type"), (None, "invalid_type")):
        doc = {"schema_version": bad_schema,
               "product_key": "mallas-deporte",
               "blobs": _manifest_media_blobs()}
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(
                _PRODUCT_DOC, canonical_dumps(doc).encode("utf-8"),
                (sha_tag(1), sha_tag(2), sha_tag(3)))
        assert exc.value.field == "media_manifest_json.schema_version"
        assert reason_of(exc.value) == expected_reason


def test_manifest_non_finite_number_rejected() -> None:
    text = canonical_manifest_bytes("mallas-deporte",
                                    _manifest_media_blobs()).decode("utf-8")
    for literal in ("NaN", "Infinity"):
        bad = text.replace('"schema_version":1', f'"schema_version":{literal}')
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(_PRODUCT_DOC, bad.encode("utf-8"),
                                     (sha_tag(1), sha_tag(2), sha_tag(3)))
        assert exc.value.field == "media_manifest_json"
        assert reason_of(exc.value) == "non_finite_number"


def test_manifest_blob_entries_shape_strict() -> None:
    good = _manifest_media_blobs()

    # 缺顶层 product_key → missing_field。
    missing_key = {"schema_version": 1, "blobs": good}
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(_PRODUCT_DOC,
                                 canonical_dumps(missing_key).encode("utf-8"),
                                 (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.product_key"

    # blobs 非数组 → invalid_type。
    bad_blobs = {"schema_version": 1, "product_key": "mallas-deporte",
                 "blobs": {}}
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(_PRODUCT_DOC,
                                 canonical_dumps(bad_blobs).encode("utf-8"),
                                 (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs"

    # blob 项非对象 / 未知键 / 缺 filenames。
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes("mallas-deporte", ["not-a-dict"]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert reason_of(exc.value) == "invalid_type"

    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [{"sha256": sha_tag(1), "filenames": [], "zzz": 1}]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs[0].*"
    assert reason_of(exc.value) == "unknown_field"

    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes("mallas-deporte",
                                     [{"sha256": sha_tag(1)}]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs[0].filenames"
    assert reason_of(exc.value) == "missing_field"


def test_manifest_invalid_sha256_and_filenames() -> None:
    def blobs_with(entries: list[dict[str, object]]) -> bytes:
        return canonical_manifest_bytes("mallas-deporte", entries)

    bad_sha_cases = ["AB" + "0" * 62, "z" * 64, "0" * 63]
    for bad_sha in bad_sha_cases:
        entries = [blob(bad_sha, []),
                   blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                   blob(sha_tag(3), [])]
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(_PRODUCT_DOC, blobs_with(entries),
                                     (sha_tag(1), sha_tag(2), sha_tag(3)))
        assert exc.value.field == "media_manifest_json.blobs[0].sha256"
        assert reason_of(exc.value) == "invalid_sha256"

    bad_filename_cases = [
        "", " ", " a.jpg", "a.jpg ", "dir/a.jpg", "dir\\a.jpg",
        "a\tb.jpg", "a\nb.jpg", "\x00abc", "x" * 256,
    ]
    for filename in bad_filename_cases:
        entries = [blob(sha_tag(1), [filename]),
                   blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                   blob(sha_tag(3), [])]
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(_PRODUCT_DOC, blobs_with(entries),
                                     (sha_tag(1), sha_tag(2), sha_tag(3)))
        assert exc.value.field == "media_manifest_json.blobs[0].filenames[0]"
        assert reason_of(exc.value) == "invalid_filename"

    # 非字符串 filename / 非字符串 sha256。
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            blobs_with([blob(sha_tag(1), [42]),
                        blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                        blob(sha_tag(3), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert reason_of(exc.value) == "invalid_type"


def test_manifest_duplicate_and_unsorted_filenames() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(1), ["a.jpg", "a.jpg"]),
                 blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs[0].filenames[1]"
    assert reason_of(exc.value) == "duplicate_filename"

    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(1), ["b.png", "a.jpg"]),
                 blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs[0].filenames[1]"
    assert reason_of(exc.value) == "unsorted_filenames"


def test_manifest_duplicate_and_unsorted_blobs() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(1), ["detalle-a.jpg"]),
                 blob(sha_tag(1), ["detalle-b.png"]),
                 blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs[1]"
    assert reason_of(exc.value) == "duplicate_blob"

    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(1), ["detalle-a.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs[1]"
    assert reason_of(exc.value) == "unsorted_blobs"


def test_manifest_must_be_canonical_bytes() -> None:
    valid = canonical_manifest_bytes("mallas-deporte", _manifest_media_blobs())
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(_PRODUCT_DOC, valid + b"\n",
                                 (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "non_canonical"

    # 非 ASCII filename 被 \u 转义 → 字节不同于 canonical（ensure_ascii=False）。
    blobs_named = [blob(sha_tag(1), ["foto-a.jpg", "ñandú.jpg"]),
                   blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                   blob(sha_tag(3), [])]
    doc = {"schema_version": 1, "product_key": "mallas-deporte",
           "blobs": blobs_named}
    escaped = json.dumps(doc, ensure_ascii=True, sort_keys=True,
                         separators=(",", ":"))
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(_PRODUCT_DOC, escaped.encode("utf-8"),
                                 (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "non_canonical"


def test_manifest_product_key_mismatch() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes("otro-producto", _manifest_media_blobs()),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "product_key_mismatch"


def test_manifest_missing_and_extra_blob_references() -> None:
    # 缺 01：product.json 引用但 manifest 未列出。
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "manifest_missing_blob"

    # 多余 04：manifest 列出 product.json 未引用的 blob。
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(1), ["detalle-a.jpg"]),
                 blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), []),
                 blob(sha_tag(4), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3), sha_tag(4)))
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "manifest_extra_blob"


def test_manifest_filename_rename_rejected_without_echo() -> None:
    # 同 sha 改名：长度一致但集合内容不同 → filename_mismatch（不回显文件名）。
    def rendered(exc: InvalidArgumentError) -> str:
        return " ".join((exc.message, exc.field,
                         json.dumps(exc.to_public())))

    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(1), ["detalle-a.jpg", "detalle-z.jpg"]),
                 blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs[0]"
    assert reason_of(exc.value) == "filename_mismatch"
    assert "detalle-z" not in rendered(exc.value)
    assert "detalle-a" not in rendered(exc.value)


def test_manifest_missing_filename_rejected() -> None:
    # 漏一个 filename：manifest 的 blob 列表少于 product.json 引用集合。
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(1), ["detalle-a.jpg"]),
                 blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs[0]"
    assert reason_of(exc.value) == "filename_missing"


def test_manifest_extra_filename_rejected() -> None:
    # 多一个 filename：manifest 的 blob 列表多于 product.json 引用集合。
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(1), ["detalle-a.jpg", "detalle-b.png",
                                  "detalle-c.jpg"]),
                 blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert exc.value.field == "media_manifest_json.blobs[0]"
    assert reason_of(exc.value) == "filename_extra"


def test_manifest_filenames_exact_match_roundtrip() -> None:
    # 同内容同 filename 跨变体复用 + 归档引用：逐 sha 集合与 product 派生一致。
    content = encode_product_revision(media_product())
    restored = decode_product_revision(content)
    assert product_to_json(restored) == product_to_json(media_product())
    assert content.media_manifest_json == canonical_manifest_bytes(
        "mallas-deporte", _manifest_media_blobs())


def test_referenced_must_match_manifest_blobs() -> None:
    valid = canonical_manifest_bytes("mallas-deporte", _manifest_media_blobs())
    full = (sha_tag(1), sha_tag(2), sha_tag(3))
    for bad_refs in ((), (sha_tag(1),), full + (sha_tag(4),),
                     (sha_tag(1), sha_tag(1), sha_tag(2), sha_tag(3)),
                     (sha_tag(3), sha_tag(2), sha_tag(1))):
        with pytest.raises(InvalidArgumentError) as exc:
            V2ProductRevisionContent(_PRODUCT_DOC, valid, bad_refs)
        assert exc.value.field == "referenced_blob_sha256s"
        assert reason_of(exc.value) == "referenced_mismatch"


def test_manifest_empty_product_doc_consistency() -> None:
    # 无媒体商品：manifest blobs=[]、referenced=()，三者一致才合法。
    product_doc = product_bytes(no_media_product())
    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            product_doc,
            canonical_manifest_bytes("bufanda-algodon",
                                     [blob(sha_tag(1), [])]),
            (sha_tag(1),))
    assert reason_of(exc.value) == "manifest_extra_blob"

    valid = V2ProductRevisionContent(
        product_doc, canonical_manifest_bytes("bufanda-algodon", []), ())
    assert decode_product_revision(valid) == no_media_product()


def test_error_surface_never_echoes_document_content() -> None:
    # 统一抽查：坏 sha256/坏 filename/坏 schema 的公开错误不含输入正文片段。
    def rendered(exc: InvalidArgumentError) -> str:
        return " ".join((exc.message, exc.field,
                         json.dumps(exc.to_public())))

    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob("00" + "1" * 62 + "FRAUD", ["sneaky.jpg"]),
                 blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(2), sha_tag(3)))
    assert "FRAUD" not in rendered(exc.value)
    assert "sneaky" not in rendered(exc.value)

    with pytest.raises(InvalidArgumentError) as exc:
        V2ProductRevisionContent(
            _PRODUCT_DOC,
            canonical_manifest_bytes(
                "mallas-deporte",
                [blob(sha_tag(1), ["leak-here.jpg", "leak-here.jpg"]),
                 blob(sha_tag(2), ["detalle-azul-2.jpg"]),
                 blob(sha_tag(3), [])]),
            (sha_tag(1), sha_tag(2), sha_tag(3)))
    assert reason_of(exc.value) == "duplicate_filename"
    assert "leak-here" not in rendered(exc.value)


# --------------------------------------------------------------------------
# S2-03B：存储读取 public factory/decoder（只凭两份文档重建）
# --------------------------------------------------------------------------


def test_revision_content_from_documents_rebuilds_equal_content() -> None:
    """合法 canonical 文档 → 与 encode 产物逐字段相等的不可变内容。"""
    for product in (no_media_product(), golden_product(), media_product(),
                    legacy_no_media_product()):
        content = encode_product_revision(product)
        rebuilt = revision_content_from_documents(
            content.product_json, content.media_manifest_json)
        assert rebuilt == content
        # 不可变与防御复制：改外部列表/字节不影响实例。
        with pytest.raises(dataclasses.FrozenInstanceError):
            rebuilt.product_json = b"x"  # type: ignore[misc]


def test_revision_content_from_documents_derives_referenced_from_manifest() -> None:
    """referenced 由已严格校验 manifest 的 blob 键派生，不接受调用方注入。"""
    for product in (no_media_product(), golden_product(), media_product()):
        content = encode_product_revision(product)
        manifest_blob_shas = tuple(
            entry["sha256"]
            for entry in json.loads(content.media_manifest_json)["blobs"])
        rebuilt = revision_content_from_documents(
            content.product_json, content.media_manifest_json)
        assert rebuilt.referenced_blob_sha256s == manifest_blob_shas
        assert rebuilt.referenced_blob_sha256s == \
            content.referenced_blob_sha256s


def test_decode_product_revision_documents_roundtrip() -> None:
    """文档 → Product：decode 后重编码字节完全一致（存储读取路径稳定）。"""
    for product in (no_media_product(), golden_product(), media_product(),
                    legacy_no_media_product()):
        content = encode_product_revision(product)
        restored = decode_product_revision_documents(
            content.product_json, content.media_manifest_json)
        assert product_to_json(restored) == product_to_json(product)
        again = encode_product_revision(restored)
        assert again.product_json == content.product_json
        assert again.media_manifest_json == content.media_manifest_json
        assert again.referenced_blob_sha256s == \
            content.referenced_blob_sha256s


def test_decode_documents_validates_each_document_once(monkeypatch) -> None:
    content = encode_product_revision(media_product())
    calls = {"product": 0, "manifest": 0, "cross": 0}
    original_product = revision_store._validate_product_document
    original_manifest = revision_store._validate_manifest_document
    original_cross = revision_store._check_cross_consistency

    def validate_product(raw):
        calls["product"] += 1
        return original_product(raw)

    def validate_manifest(raw):
        calls["manifest"] += 1
        return original_manifest(raw)

    def check_cross(*args):
        calls["cross"] += 1
        return original_cross(*args)

    monkeypatch.setattr(revision_store, "_validate_product_document",
                        validate_product)
    monkeypatch.setattr(revision_store, "_validate_manifest_document",
                        validate_manifest)
    monkeypatch.setattr(revision_store, "_check_cross_consistency", check_cross)

    assert decode_product_revision_documents(
        content.product_json, content.media_manifest_json) == media_product()
    assert calls == {"product": 1, "manifest": 1, "cross": 1}


def test_decode_documents_preserves_manifest_error_priority() -> None:
    # 两份输入都坏时，维持旧路径先解析 manifest 的既有错误优先级。
    with pytest.raises(InvalidArgumentError) as exc:
        decode_product_revision_documents(b"not-json", b"not-json")
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "malformed_json"


def test_decode_documents_no_media_empty_referenced() -> None:
    content = encode_product_revision(no_media_product())
    assert content.referenced_blob_sha256s == ()
    restored = decode_product_revision_documents(
        content.product_json, content.media_manifest_json)
    assert restored == no_media_product()


def test_documents_api_rejects_non_bytes_inputs() -> None:
    content = encode_product_revision(media_product())
    # factory 先严格解析 manifest：坏 manifest 报 field=media_manifest_json。
    for bad_manifest in ("text", bytearray(b"x"), [b"x"], 1, None):
        with pytest.raises(InvalidArgumentError) as exc:
            revision_content_from_documents(
                content.product_json, bad_manifest)  # type: ignore[arg-type]
        assert exc.value.field == "media_manifest_json"
        assert reason_of(exc.value) == "invalid_type"
    # product 非 bytes（manifest 合法）由构造器拒绝。
    for bad_product in ("text", bytearray(b"x"), [b"x"], 1, None):
        with pytest.raises(InvalidArgumentError) as exc:
            revision_content_from_documents(
                bad_product, content.media_manifest_json)  # type: ignore[arg-type]
        assert exc.value.field == "product_json"
        assert reason_of(exc.value) == "invalid_type"


def test_documents_factory_rejects_bad_manifest_shape() -> None:
    content = encode_product_revision(media_product())
    # 非 canonical（追加换行）与重复顶层键。
    with pytest.raises(InvalidArgumentError) as exc:
        revision_content_from_documents(
            content.product_json, content.media_manifest_json + b"\n")
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "non_canonical"

    text = content.media_manifest_json.decode("utf-8").replace(
        '"product_key":"mallas-deporte"',
        '"product_key":"mallas-deporte","product_key":"FRAUD-dup"')
    with pytest.raises(InvalidArgumentError) as exc:
        revision_content_from_documents(
            content.product_json, text.encode("utf-8"))
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "duplicate_key"

    # 未排序 blobs（structural，factory 阶段直接拒绝）。
    doc = json.loads(content.media_manifest_json)
    doc["blobs"] = list(reversed(doc["blobs"]))
    with pytest.raises(InvalidArgumentError) as exc:
        revision_content_from_documents(
            content.product_json,
            canonical_dumps(doc).encode("utf-8"))
    assert exc.value.field == "media_manifest_json.blobs[1]"
    assert reason_of(exc.value) == "unsorted_blobs"


def test_documents_factory_rejects_cross_mismatches() -> None:
    content = encode_product_revision(media_product())
    manifest_doc = json.loads(content.media_manifest_json)

    # product_key mismatch。
    bad_key = dict(manifest_doc)
    bad_key["product_key"] = "FRAUD-key"
    with pytest.raises(InvalidArgumentError) as exc:
        revision_content_from_documents(
            content.product_json, canonical_dumps(bad_key).encode("utf-8"))
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "product_key_mismatch"

    # 额外 blob：manifest 列出 product.json 未引用的 sha。
    extra = dict(manifest_doc)
    blobs = list(manifest_doc["blobs"]) + [
        {"sha256": sha_tag(8), "filenames": []}]
    extra["blobs"] = sorted(blobs, key=lambda entry: entry["sha256"])
    with pytest.raises(InvalidArgumentError) as exc:
        revision_content_from_documents(
            content.product_json, canonical_dumps(extra).encode("utf-8"))
    assert exc.value.field == "media_manifest_json"
    assert reason_of(exc.value) == "manifest_extra_blob"

    # 漏一个 filename：manifest 的 blob filenames 少于 product 派生集合。
    missing = dict(manifest_doc)
    blobs = [dict(entry) for entry in manifest_doc["blobs"]]
    blobs[0]["filenames"] = ["detalle-a.jpg"]
    missing["blobs"] = sorted(blobs, key=lambda entry: entry["sha256"])
    with pytest.raises(InvalidArgumentError) as exc:
        revision_content_from_documents(
            content.product_json, canonical_dumps(missing).encode("utf-8"))
    assert exc.value.field == "media_manifest_json.blobs[0]"
    assert reason_of(exc.value) == "filename_missing"


def test_decode_documents_rejects_bad_product_semantics() -> None:
    content = encode_product_revision(media_product())
    # 未知字段 → core.v2 ValidationFailedError（issue code 固定，不回显正文）。
    doc = product_to_dict(media_product())
    doc["unknown_field"] = "FRAUD-leak"
    with pytest.raises(ValidationFailedError) as exc:
        decode_product_revision_documents(
            canonical_dumps(doc).encode("utf-8"),
            content.media_manifest_json)
    assert "unknown_field" in [issue.code for issue in exc.value.issues]
    rendered = " ".join((exc.value.message,
                          json.dumps(exc.value.to_public())))
    assert "FRAUD-leak" not in rendered
    # 非 canonical product 字节。
    with pytest.raises(InvalidArgumentError) as exc:
        decode_product_revision_documents(
            content.product_json + b"\n", content.media_manifest_json)
    assert exc.value.field == "product_json"
    assert reason_of(exc.value) == "non_canonical"


def test_documents_error_surface_never_echoes_content() -> None:
    def rendered(exc: InvalidArgumentError) -> str:
        return " ".join((exc.message, exc.field,
                         json.dumps(exc.to_public())))

    content = encode_product_revision(media_product())
    manifest_doc = json.loads(content.media_manifest_json)
    bad_key = dict(manifest_doc)
    bad_key["product_key"] = "FRAUD-key"
    with pytest.raises(InvalidArgumentError) as exc:
        revision_content_from_documents(
            content.product_json, canonical_dumps(bad_key).encode("utf-8"))
    assert reason_of(exc.value) == "product_key_mismatch"
    assert "FRAUD" not in rendered(exc.value)
    assert "mallas-deporte" not in rendered(exc.value)
