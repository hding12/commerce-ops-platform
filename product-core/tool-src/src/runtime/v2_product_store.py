"""V2 Product Revision 纯内存 codec（S2-03A）。

在 ``core.v2`` public API 之上实现 Product Revision 的**纯内存**编码/解码：

- ``product.json``：即 ``core.v2 product_to_json`` 的 UTF-8 canonical bytes；
  Product 中媒体角色/顺序仍以 product.json 为权威，本模块不建第二套关系。
- ``media-manifest.json``（冻结 schema）：

  .. code-block:: json

      {
        "schema_version": 1,
        "product_key": "<product.json 中的 product_key 原值>",
        "blobs": [
          {"sha256": "<64 位小写 hex>", "filenames": ["<basename>", ...]},
          ...
        ]
      }

  - ``blobs`` 按 ``sha256`` 升序、逐项唯一；每个 blob 的 ``filenames`` 为
    排序去重后的非空 basename 列表（无 filename 的引用不产生文件名，允许空表）。
  - 同一 sha256 在多个 Style/Variant（含归档 Variant）的 ``detail_media_refs``
    中多次出现只生成一个 blob 项；不同 filename 合并进同一 ``filenames``。
  - decode 校验时每个 blob 的 ``filenames`` 集合必须与 product.json 中该
    sha256 的全部引用（排序去重）精确一致：缺失/多余/改名分别以固定 reason
    ``filename_missing`` / ``filename_extra`` / ``filename_mismatch`` 拒绝，
    不回显文件名正文；角色/顺序/重复仍只在 product.json 表达。
  - canonical 序列化：紧凑 JSON、键排序、``ensure_ascii=False``、分隔符
    ``(",", ":")``，与 ``core.v2 product_to_json`` 风格一致。
- ``referenced_blob_sha256s``：与 manifest blobs 严格一致的排序元组，由
  manifest 派生并在构造时核对，杜绝不一致内容。

约束与边界：

- 只使用标准库与 ``core.v2`` public API；**不**读取环境/路径/文件/SQLite/网络；
  **不**导入 commerce-ops、旧 ``runtime.product_store`` 或任何渠道模块。
- 不承担持久化：不写文件、不分配 revision_id/revision_number、不做 Blob put、
  不落 SQLite——这些属后续存储层。
- 构造即严格验证：非 bytes、非 UTF-8、坏 JSON、重复键、非 object、未知/缺失
  字段、非有限数、错误 schema_version、product_key 不一致、sha/filename 非
  规范、重复/未排序 blob、manifest 缺失/多余 Product 引用、逐 sha filename
  集合缺失/多余/不同、非 canonical 文档、referenced 不一致，一律 fail-closed
  抛 ``core.v2`` 安全 ``DomainError``（``InvalidArgumentError`` /
  ``ValidationFailedError``），固定 reason/field、不回显文档正文，绝不静默
  修复或重排外部输入。
- decode 后重编码（encode ∘ decode）字节完全一致；对象不可变且防御复制。

S2-03B 追加**存储读取入口**（仍纯内存，无 I/O）：

- ``revision_content_from_documents(product_json, media_manifest_json)``：只凭两份
  文档安全重建不可变 ``V2ProductRevisionContent``；``referenced_blob_sha256s``
  **由已严格校验 manifest 的排序去重 blob 键派生**，不接受调用方提供或覆盖，
  commerce-ops 侧不得重复解析 manifest 或信任调用方引用列表。
- ``decode_product_revision_documents(product_json, media_manifest_json)``：
  文档直接 decode 为 ``core.v2 Product``；manifest 优先校验，再各验证一次
  Product 与两份文档的一致性，不构造中间 Revision 内容对象。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Final, NoReturn

from core.v2 import (
    InvalidArgumentError,
    Product,
    product_from_dict,
    product_to_json,
)

#: manifest 冻结 schema 版本（只能向前追加，不允许改写既有含义）。
_MANIFEST_SCHEMA_VERSION: Final[int] = 1
#: manifest 顶层固定键集合（顺序只用于错误定位，不承载排序语义）。
_TOP_KEYS: Final[tuple[str, ...]] = ("schema_version", "product_key", "blobs")
#: 单个 blob 项的固定键集合。
_BLOB_KEYS: Final[tuple[str, ...]] = ("sha256", "filenames")
#: sha256 与 core.v2 MediaRef 同款：64 位小写 hex。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
#: basename 长度上限与 core.v2 MediaRef 一致。
_FILENAME_MAX: Final[int] = 255

#: 公开错误 reason（固定机器值；后续只能追加，不得改写既有值）。
_INVALID_TYPE: Final[str] = "invalid_type"
_INVALID_UTF8: Final[str] = "invalid_utf8"
_MALFORMED_JSON: Final[str] = "malformed_json"
_DUPLICATE_KEY: Final[str] = "duplicate_key"
_NON_FINITE_NUMBER: Final[str] = "non_finite_number"
_UNKNOWN_FIELD: Final[str] = "unknown_field"
_MISSING_FIELD: Final[str] = "missing_field"
_WRONG_SCHEMA_VERSION: Final[str] = "wrong_schema_version"
_INVALID_SHA256: Final[str] = "invalid_sha256"
_INVALID_FILENAME: Final[str] = "invalid_filename"
_DUPLICATE_BLOB: Final[str] = "duplicate_blob"
_UNSORTED_BLOBS: Final[str] = "unsorted_blobs"
_DUPLICATE_FILENAME: Final[str] = "duplicate_filename"
_UNSORTED_FILENAMES: Final[str] = "unsorted_filenames"
_NON_CANONICAL: Final[str] = "non_canonical"
_CANNOT_ENCODE: Final[str] = "cannot_encode"
_PRODUCT_KEY_MISMATCH: Final[str] = "product_key_mismatch"
_MANIFEST_MISSING_BLOB: Final[str] = "manifest_missing_blob"
_MANIFEST_EXTRA_BLOB: Final[str] = "manifest_extra_blob"
_FILENAME_MISMATCH: Final[str] = "filename_mismatch"
_FILENAME_MISSING: Final[str] = "filename_missing"
_FILENAME_EXTRA: Final[str] = "filename_extra"
_REFERENCED_MISMATCH: Final[str] = "referenced_mismatch"


def _reject(message: str, *, field: str, reason: str) -> NoReturn:
    """抛固定 reason/field 的安全 InvalidArgumentError（不回显输入正文）。"""
    raise InvalidArgumentError(message, field=field,
                               details={"reason": reason})


class _DuplicateKeyError(ValueError):
    pass


class _NonFiniteNumberError(ValueError):
    pass


def _reject_duplicate_pairs(
        pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError
        result[key] = value
    return result


def _reject_non_finite(_token: str) -> NoReturn:
    raise _NonFiniteNumberError


def _parse_document(raw: bytes, *, name: str) -> object:
    """bytes → UTF-8 → JSON（任意层级重复键/非有限数/坏 JSON fail-closed）。"""
    if not isinstance(raw, bytes):
        _reject(f"{name} must be bytes", field=name, reason=_INVALID_TYPE)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        _reject(f"{name} is not valid UTF-8", field=name,
                reason=_INVALID_UTF8)
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_pairs,
                          parse_constant=_reject_non_finite)
    except _DuplicateKeyError:
        _reject(f"{name} JSON contains a duplicate key", field=name,
                reason=_DUPLICATE_KEY)
    except _NonFiniteNumberError:
        _reject(f"{name} JSON contains a non-finite number", field=name,
                reason=_NON_FINITE_NUMBER)
    except json.JSONDecodeError:
        _reject(f"{name} is not valid JSON", field=name,
                reason=_MALFORMED_JSON)


def _collect_product_blob_filenames(
        product: Product) -> dict[str, set[str]]:
    """收集全部 Style/Variant（含归档）``detail_media_refs`` 的 filename 集合。"""
    grouped: dict[str, set[str]] = {}
    for style_item in product.styles:
        for refs in style_item.shared_detail_media.values():
            for ref in refs:
                filenames = grouped.setdefault(ref.sha256, set())
                if ref.filename is not None:
                    filenames.add(ref.filename)
        for variant_item in style_item.variants:
            for ref in variant_item.detail_media_refs:
                filenames = grouped.setdefault(ref.sha256, set())
                if ref.filename is not None:
                    filenames.add(ref.filename)
    return grouped


def _validate_product_document(raw: bytes) -> Product:
    """严格验证 canonical product.json：UTF-8/JSON/结构/canonical 字节一致。"""
    doc = _parse_document(raw, name="product_json")
    if not isinstance(doc, dict):
        _reject("product document must be a JSON object",
                field="product_json", reason=_INVALID_TYPE)
    # core.v2 严格反序列化：未知/缺失字段、坏 enum、类型漂移等原样上抛
    # （其公开 message/field 固定且不回显输入键正文）。
    product = product_from_dict(doc)
    try:
        canonical = product_to_json(product).encode("utf-8")
    except UnicodeEncodeError:
        _reject("product document text cannot be encoded as UTF-8",
                field="product_json", reason=_CANNOT_ENCODE)
    if canonical != raw:
        _reject("product document is not in canonical form",
                field="product_json", reason=_NON_CANONICAL)
    return product


def _validate_manifest_document(
        raw: bytes) -> tuple[str, dict[str, list[str]]]:
    """严格验证 media manifest；返回 (product_key, sha→有序 filenames 映射)。

    映射键为按升序去重后的 blob sha256；值为每个 blob 已排序去重的
    basename 列表（受控结构，供与 product 派生集合精确比对）。
    """
    doc = _parse_document(raw, name="media_manifest_json")
    if not isinstance(doc, dict):
        _reject("media manifest must be a JSON object",
                field="media_manifest_json", reason=_INVALID_TYPE)
    extra = [key for key in doc if key not in _TOP_KEYS]
    if extra:
        _reject("media manifest contains an unknown field",
                field="media_manifest_json.*", reason=_UNKNOWN_FIELD)
    missing = [key for key in _TOP_KEYS if key not in doc]
    if missing:
        _reject("media manifest is missing a required field",
                field=f"media_manifest_json.{missing[0]}",
                reason=_MISSING_FIELD)

    schema = doc["schema_version"]
    if type(schema) is not int:  # noqa: E721 —— bool 也是 int，必须排除
        _reject("media manifest schema_version must be an integer",
                field="media_manifest_json.schema_version",
                reason=_INVALID_TYPE)
    if schema != _MANIFEST_SCHEMA_VERSION:
        _reject("unsupported media manifest schema_version",
                field="media_manifest_json.schema_version",
                reason=_WRONG_SCHEMA_VERSION)

    product_key = doc["product_key"]
    if not isinstance(product_key, str):
        _reject("media manifest product_key must be a string",
                field="media_manifest_json.product_key",
                reason=_INVALID_TYPE)

    blobs_node = doc["blobs"]
    if not isinstance(blobs_node, list):
        _reject("media manifest blobs must be an array",
                field="media_manifest_json.blobs", reason=_INVALID_TYPE)
    filenames_by_sha: dict[str, list[str]] = {}
    for index, entry in enumerate(blobs_node):
        path = f"media_manifest_json.blobs[{index}]"
        if not isinstance(entry, dict):
            _reject("media manifest blob entries must be JSON objects",
                    field=path, reason=_INVALID_TYPE)
        extra_keys = [key for key in entry if key not in _BLOB_KEYS]
        if extra_keys:
            _reject("media manifest blob entry contains an unknown field",
                    field=f"{path}.*", reason=_UNKNOWN_FIELD)
        missing_keys = [key for key in _BLOB_KEYS if key not in entry]
        if missing_keys:
            _reject("media manifest blob entry is missing a required field",
                    field=f"{path}.{missing_keys[0]}",
                    reason=_MISSING_FIELD)

        sha256 = entry["sha256"]
        if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
            _reject("media manifest blob sha256 is not canonical",
                    field=f"{path}.sha256", reason=_INVALID_SHA256)

        filenames_node = entry["filenames"]
        if not isinstance(filenames_node, list):
            _reject("media manifest blob filenames must be an array",
                    field=f"{path}.filenames", reason=_INVALID_TYPE)
        previous: str | None = None
        for j, filename in enumerate(filenames_node):
            filename_path = f"{path}.filenames[{j}]"
            if not isinstance(filename, str):
                _reject("media manifest blob filenames must be strings",
                        field=filename_path, reason=_INVALID_TYPE)
            if not _valid_filename(filename):
                _reject("media manifest blob filename is not canonical",
                        field=filename_path, reason=_INVALID_FILENAME)
            if previous is not None:
                if filename == previous:
                    _reject("media manifest blob filenames contain duplicates",
                            field=filename_path, reason=_DUPLICATE_FILENAME)
                if filename < previous:
                    _reject("media manifest blob filenames are not sorted",
                            field=filename_path, reason=_UNSORTED_FILENAMES)
            previous = filename

        if filenames_by_sha:
            previous_sha = next(reversed(filenames_by_sha))
            if sha256 == previous_sha:
                _reject("media manifest contains duplicate blob entries",
                        field=path, reason=_DUPLICATE_BLOB)
            if sha256 < previous_sha:
                _reject("media manifest blobs are not sorted by sha256",
                        field=path, reason=_UNSORTED_BLOBS)
        filenames_by_sha[sha256] = list(filenames_node)

    try:
        canonical = json.dumps(doc, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError:
        _reject("media manifest text cannot be encoded as UTF-8",
                field="media_manifest_json", reason=_CANNOT_ENCODE)
    if canonical != raw:
        _reject("media manifest is not in canonical form",
                field="media_manifest_json", reason=_NON_CANONICAL)
    return product_key, filenames_by_sha


def _valid_filename(filename: str) -> bool:
    """MediaRef 同款 basename 约束（规范形态：不 trim/不回显，直接拒绝）。"""
    if not filename or filename != filename.strip():
        return False
    if "/" in filename or "\\" in filename:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in filename):
        return False
    if len(filename) > _FILENAME_MAX:
        return False
    return True


def _check_cross_consistency(
        product: Product, manifest_product_key: str,
        filenames_by_sha: dict[str, list[str]],
        referenced_blob_sha256s: tuple[str, ...]) -> None:
    """product_key / blob 集合 / 逐 sha filename 集合 / referenced 四方严格一致。

    ``filenames_by_sha`` 为 manifest 解析出的受控结构（键按升序去重、值为已
    排序去重的 basename 列表）；与 ``_collect_product_blob_filenames`` 派生的
    每个 sha 文件名集合精确比较：漏一个（filename_missing）、多一个
    （filename_extra）、同数量但内容不同（filename_mismatch）一律 fail-closed，
    固定 reason/field，不回显任何文件名正文。
    """
    if manifest_product_key != product.product_key:
        _reject("media manifest product_key does not match product document",
                field="media_manifest_json", reason=_PRODUCT_KEY_MISMATCH)
    expected_grouped = _collect_product_blob_filenames(product)
    expected_shas = sorted(expected_grouped)
    manifest_shas = list(filenames_by_sha)
    expected_set = set(expected_shas)
    manifest_set = set(manifest_shas)
    missing = [sha for sha in expected_shas if sha not in manifest_set]
    if missing:
        _reject("media manifest is missing blobs referenced by the product",
                field="media_manifest_json", reason=_MANIFEST_MISSING_BLOB)
    extra = [sha for sha in manifest_shas if sha not in expected_set]
    if extra:
        _reject("media manifest references blobs absent from the product",
                field="media_manifest_json", reason=_MANIFEST_EXTRA_BLOB)
    if list(referenced_blob_sha256s) != manifest_shas:
        _reject("referenced_blob_sha256s does not match the media manifest "
                "blobs", field="referenced_blob_sha256s",
                reason=_REFERENCED_MISMATCH)
    # 逐 sha 精确 filename 集合比对（manifest 已排序去重；product 派生后排序）。
    for index, sha in enumerate(manifest_shas):
        expected = sorted(expected_grouped[sha])
        actual = filenames_by_sha[sha]
        if actual == expected:
            continue
        path = f"media_manifest_json.blobs[{index}]"
        if len(actual) == len(expected):
            _reject("media manifest blob filenames do not match the product "
                    "document", field=path, reason=_FILENAME_MISMATCH)
        if len(actual) < len(expected):
            _reject("media manifest blob is missing filenames present in the "
                    "product document", field=path, reason=_FILENAME_MISSING)
        _reject("media manifest blob lists filenames absent from the product "
                "document", field=path, reason=_FILENAME_EXTRA)


def _build_manifest(product: Product) -> tuple[bytes, tuple[str, ...]]:
    """由 Product 派生确定性 manifest bytes 与 referenced 元组。"""
    grouped = _collect_product_blob_filenames(product)
    blobs = [{"sha256": sha, "filenames": sorted(grouped[sha])}
             for sha in sorted(grouped)]
    doc = {"schema_version": _MANIFEST_SCHEMA_VERSION,
           "product_key": product.product_key, "blobs": blobs}
    try:
        text = json.dumps(doc, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
        return text.encode("utf-8"), tuple(sorted(grouped))
    except UnicodeEncodeError:
        _reject("product media references cannot be encoded as UTF-8",
                field="media_manifest_json", reason=_CANNOT_ENCODE)


@dataclass(frozen=True, slots=True, init=False)
class V2ProductRevisionContent:
    """不可变 Revision 内容：canonical product.json + media manifest + 引用列表。

    - ``product_json`` / ``media_manifest_json`` 均为防御复制的不可变 bytes。
    - 构造即对两份文档做与 ``decode_product_revision`` 一致的严格验证；
      因此任意 ``V2ProductRevisionContent`` 实例在构造后必为合法一致内容。
    - ``referenced_blob_sha256s`` 必须与 manifest blobs 列表完全一致
      （排序、去重、逐项 sha256），否则构造失败。
    """

    product_json: bytes
    media_manifest_json: bytes
    referenced_blob_sha256s: tuple[str, ...]

    def __init__(self, product_json: bytes, media_manifest_json: bytes,
                 referenced_blob_sha256s: tuple[str, ...]) -> None:
        if not isinstance(product_json, bytes):
            _reject("product_json must be bytes", field="product_json",
                    reason=_INVALID_TYPE)
        if not isinstance(media_manifest_json, bytes):
            _reject("media_manifest_json must be bytes",
                    field="media_manifest_json", reason=_INVALID_TYPE)
        if not isinstance(referenced_blob_sha256s, tuple):
            _reject("referenced_blob_sha256s must be a tuple",
                    field="referenced_blob_sha256s", reason=_INVALID_TYPE)
        for item in referenced_blob_sha256s:
            if not isinstance(item, str):
                _reject("referenced_blob_sha256s must contain only strings",
                        field="referenced_blob_sha256s",
                        reason=_INVALID_TYPE)
        copied_product = bytes(product_json)
        copied_manifest = bytes(media_manifest_json)
        copied_referenced = tuple(referenced_blob_sha256s)
        # 严格验证两份文档 + 四方一致性（fail-closed，不静默修复）。
        product = _validate_product_document(copied_product)
        manifest_key, filenames_by_sha = _validate_manifest_document(
            copied_manifest)
        _check_cross_consistency(product, manifest_key, filenames_by_sha,
                                 copied_referenced)
        object.__setattr__(self, "product_json", copied_product)
        object.__setattr__(self, "media_manifest_json", copied_manifest)
        object.__setattr__(self, "referenced_blob_sha256s", copied_referenced)


def encode_product_revision(product: Product) -> V2ProductRevisionContent:
    """Product → 不可变 V2ProductRevisionContent（纯内存，无 I/O）。

    product_json 精确使用 ``core.v2 product_to_json`` 的 UTF-8 canonical
    bytes；manifest/referenced 由全部 Style/Variant（含归档）的
    ``detail_media_refs`` 确定性派生。
    """
    if not isinstance(product, Product):
        _reject("product must be a core.v2 Product object",
                field="product", reason=_INVALID_TYPE)
    try:
        product_json = product_to_json(product).encode("utf-8")
    except UnicodeEncodeError:
        _reject("product document text cannot be encoded as UTF-8",
                field="product_json", reason=_CANNOT_ENCODE)
    manifest_json, referenced = _build_manifest(product)
    return V2ProductRevisionContent(product_json, manifest_json, referenced)


def decode_product_revision(content: object) -> Product:
    """V2ProductRevisionContent → Product（防御性重校验两份文档）。

    Product 中媒体角色与顺序完全来自 product.json；manifest 不建第二套关系，
    但每个 blob 的 filenames 集合必须与 product.json 派生结果逐 sha 精确一致
    （缺失/多余/改名一律 fail-closed）。
    """
    if not isinstance(content, V2ProductRevisionContent):
        _reject("revision content must be a V2ProductRevisionContent object",
                field="content", reason=_INVALID_TYPE)
    product = _validate_product_document(content.product_json)
    manifest_key, filenames_by_sha = _validate_manifest_document(
        content.media_manifest_json)
    _check_cross_consistency(product, manifest_key, filenames_by_sha,
                             content.referenced_blob_sha256s)
    return product


def revision_content_from_documents(
        product_json: bytes, media_manifest_json: bytes
) -> V2ProductRevisionContent:
    """由两份存储文档安全重建不可变 V2ProductRevisionContent（纯内存，无 I/O）。

    - ``referenced_blob_sha256s`` **不来自调用方**：由已严格校验 manifest 的
      排序去重 blob 键派生（与 ``encode_product_revision`` 的派生规则一致），
      从结构上杜绝“调用方提供与 manifest 不一致的引用列表”。
    - 随后委托 ``V2ProductRevisionContent`` 构造器执行与构造一致的完整重校验
      （product canonical/结构、manifest、product_key、逐 sha filename 集合、
      referenced 四方一致），坏文档 / mismatch 一律 fail-closed，不回显正文。
    """
    _manifest_key, filenames_by_sha = _validate_manifest_document(
        media_manifest_json)
    referenced = tuple(filenames_by_sha)
    return V2ProductRevisionContent(
        product_json, media_manifest_json, referenced)


def decode_product_revision_documents(
        product_json: bytes, media_manifest_json: bytes) -> Product:
    """只凭 product.json 与 media-manifest.json 两份文档 decode 为 Product。

    按既有错误优先级先校验 manifest，再严格校验 Product 文档并核对
    product_key、blob 集合及逐 sha filename 一致性。manifest 的有序 blob 键
    直接作为 referenced 参与一致性校验，避免为该只读入口重复解析 Product。
    Revision 内容构造器及 ``decode_product_revision`` 保持各自完整的防御校验。
    """
    manifest_key, filenames_by_sha = _validate_manifest_document(
        media_manifest_json)
    product = _validate_product_document(product_json)
    _check_cross_consistency(product, manifest_key, filenames_by_sha,
                             tuple(filenames_by_sha))
    return product


__all__ = [
    "V2ProductRevisionContent",
    "decode_product_revision",
    "decode_product_revision_documents",
    "encode_product_revision",
    "revision_content_from_documents",
]
