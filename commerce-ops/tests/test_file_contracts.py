"""文件侧 Port 合同测试（S1-01b：RevisionSnapshot / StagedRevisionArtifact 不可变
DTO 与 RevisionSnapshotRepository / MediaBlobRepository runtime_checkable Protocol）。

覆盖：DTO 不可变性、JSON object / UTF-8 / 空文档拒绝、确定性内容哈希（不接受调用方
提供或覆盖哈希）、Protocol 结构性检查与方法面冻结、payload_ref 安全边界文档、
无文件系统副作用 / 不触碰正式数据根、公共面导出。
本测试只用内存值与 tmp_path，不读取/创建任何正式数据根、state、secrets 或媒体。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import get_type_hints

import pytest

import commerce_ops.application.contracts as contracts
import commerce_ops.application.contracts.files as files
from commerce_ops.application.contracts import (
    MediaBlobRepository,
    RevisionSnapshot,
    RevisionSnapshotRepository,
    StagedRevisionArtifact,
)
from commerce_ops.application.contracts.errors import InvalidArgumentError

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

PRODUCT_DOC = json.dumps(
    {
        "product_key": "cal-0001",
        "product_type_key": "socks",
        "title": "Calcetines algodón",
    },
    ensure_ascii=False,
).encode("utf-8")
MANIFEST_DOC = json.dumps(
    {"schema_version": 1, "media": [{"sha256": "a" * 64, "role": "hero"}]}
).encode("utf-8")


def _snapshot(**overrides: object) -> RevisionSnapshot:
    defaults: dict[str, object] = {
        "product_key": "cal-0001",
        "revision_id": "rev-0001",
        "product_json": PRODUCT_DOC,
        "media_manifest_json": MANIFEST_DOC,
    }
    defaults.update(overrides)
    return RevisionSnapshot(**defaults)  # type: ignore[arg-type]


def _artifact(**overrides: object) -> StagedRevisionArtifact:
    defaults: dict[str, object] = {
        "payload_ref": "stage-rev-0001",
        "product_key": "cal-0001",
        "revision_id": "rev-0001",
        "product_sha256": hashlib.sha256(PRODUCT_DOC).hexdigest(),
        "media_manifest_sha256": hashlib.sha256(MANIFEST_DOC).hexdigest(),
    }
    defaults.update(overrides)
    return StagedRevisionArtifact(**defaults)  # type: ignore[arg-type]


class _FakeRevisionSnapshotRepository:
    """仅用于 isinstance 结构性检查的最小桩；不含任何存储语义 / IO。"""

    def plan(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact: ...
    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact: ...
    def get_staged(self, payload_ref: str) -> StagedRevisionArtifact | None: ...
    def promote(self, artifact: StagedRevisionArtifact) -> None: ...
    def discard_staged(self, payload_ref: str) -> None: ...
    def get(self, product_key: str, revision_id: str) -> RevisionSnapshot | None: ...


class _FakeMediaBlobRepository:
    """仅用于 isinstance 结构性检查的最小桩；不含任何存储语义 / IO。"""

    def put(self, blob: bytes) -> str:
        return hashlib.sha256(blob).hexdigest()

    def get(self, sha256: str) -> bytes | None: ...
    def contains(self, sha256: str) -> bool: ...


class _RevisionRepoWithoutPromote:
    def plan(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact: ...
    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact: ...
    def get_staged(self, payload_ref: str) -> StagedRevisionArtifact | None: ...
    def discard_staged(self, payload_ref: str) -> None: ...
    def get(self, product_key: str, revision_id: str) -> RevisionSnapshot | None: ...


class _RevisionRepoWithoutPlan:
    """缺 plan 方法的面：结构性上不是 RevisionSnapshotRepository 实现。"""

    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact: ...
    def get_staged(self, payload_ref: str) -> StagedRevisionArtifact | None: ...
    def promote(self, artifact: StagedRevisionArtifact) -> None: ...
    def discard_staged(self, payload_ref: str) -> None: ...
    def get(self, product_key: str, revision_id: str) -> RevisionSnapshot | None: ...


class _MediaRepoWithoutContains:
    def put(self, blob: bytes) -> str:
        return hashlib.sha256(blob).hexdigest()

    def get(self, sha256: str) -> bytes | None: ...


# ---------------------------------------------------------------- RevisionSnapshot


def test_snapshot_minimal_and_required_fields() -> None:
    snapshot = _snapshot()
    assert snapshot.product_key == "cal-0001"
    assert snapshot.revision_id == "rev-0001"
    assert snapshot.product_json == PRODUCT_DOC
    assert snapshot.media_manifest_json == MANIFEST_DOC
    required = {"product_key", "revision_id", "product_json", "media_manifest_json"}
    assert required <= {field.name for field in dataclasses.fields(RevisionSnapshot)}


def test_snapshot_hashes_are_content_derived_lowercase_sha256() -> None:
    snapshot = _snapshot()
    assert snapshot.product_sha256 == hashlib.sha256(PRODUCT_DOC).hexdigest()
    assert snapshot.media_manifest_sha256 == hashlib.sha256(MANIFEST_DOC).hexdigest()
    assert _SHA256_RE.fullmatch(snapshot.product_sha256) is not None
    assert _SHA256_RE.fullmatch(snapshot.media_manifest_sha256) is not None
    # 同内容 -> 相同哈希（确定性）
    assert _snapshot(revision_id="rev-0002").product_sha256 == snapshot.product_sha256


def test_snapshot_hash_is_over_exact_bytes_not_normalized() -> None:
    compact = b'{"a":1}'
    padded = b' { "a" : 1 } '
    assert RevisionSnapshot(
        product_key="p",
        revision_id="r",
        product_json=compact,
        media_manifest_json=b"{}",
    ).product_sha256 == hashlib.sha256(compact).hexdigest()
    assert (
        RevisionSnapshot(
            product_key="p",
            revision_id="r",
            product_json=padded,
            media_manifest_json=b"{}",
        ).product_sha256
        == hashlib.sha256(padded).hexdigest()
    )
    assert hashlib.sha256(compact).hexdigest() != hashlib.sha256(padded).hexdigest()


def test_snapshot_hash_is_not_a_suppliable_field() -> None:
    # 构造参数中不存在哈希字段：调用方无法提供或覆盖哈希
    field_names = {field.name for field in dataclasses.fields(RevisionSnapshot)}
    assert "product_sha256" not in field_names
    assert "media_manifest_sha256" not in field_names
    with pytest.raises(TypeError):
        _snapshot(product_sha256="a" * 64)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        _snapshot(media_manifest_sha256="b" * 64)  # type: ignore[call-arg]


def test_snapshot_hash_property_cannot_be_overwritten() -> None:
    snapshot = _snapshot()
    before = snapshot.product_sha256
    with pytest.raises((AttributeError, TypeError, FrozenInstanceError)):
        snapshot.product_sha256 = "0" * 64  # type: ignore[misc]
    assert snapshot.product_sha256 == before


@pytest.mark.parametrize("field", ["product_json", "media_manifest_json"])
def test_json_documents_must_be_bytes(field: str) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _snapshot(**{field: '{"a": 1}'})  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] == "invalid_type"
    with pytest.raises(InvalidArgumentError):
        _snapshot(**{field: bytearray(b"{}")})  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        _snapshot(**{field: None})  # type: ignore[arg-type]


@pytest.mark.parametrize("field", ["product_json", "media_manifest_json"])
def test_empty_json_documents_rejected(field: str) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _snapshot(**{field: b""})
    assert excinfo.value.details["field"] == field
    assert excinfo.value.details["reason"] == "empty"


@pytest.mark.parametrize("field", ["product_json", "media_manifest_json"])
def test_invalid_utf8_rejected(field: str) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _snapshot(**{field: b"\xff\xfe{}"})  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] == "invalid_utf8"


@pytest.mark.parametrize(
    "document",
    [b"not json", b"   ", b'{"a": 1', b'{"a": }', b"\xef\xbb\xbf{}"],
)
def test_malformed_json_rejected(document: bytes) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _snapshot(product_json=document)
    assert excinfo.value.details["field"] == "product_json"
    assert excinfo.value.details["reason"] == "invalid_json"


@pytest.mark.parametrize("document", [b"[1, 2]", b'"x"', b"42", b"null", b"true"])
def test_non_object_json_rejected(document: bytes) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _snapshot(product_json=document)
    assert excinfo.value.details["reason"] == "not_json_object"


@pytest.mark.parametrize("field", ["product_json", "media_manifest_json"])
@pytest.mark.parametrize(
    "document",
    [b'{"a": NaN}', b'{"a": Infinity}', b'{"a": -Infinity}', b'{"a": 1e999}'],
)
def test_non_finite_json_values_rejected(field: str, document: bytes) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _snapshot(**{field: document})
    assert excinfo.value.details["field"] == field
    assert excinfo.value.details["reason"] == "non_finite_number"


@pytest.mark.parametrize("document", [b"NaN", b"Infinity", b"-Infinity", b"1e999"])
def test_top_level_non_finite_constants_rejected(document: bytes) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _snapshot(product_json=document)
    assert excinfo.value.details["reason"] == "non_finite_number"


@pytest.mark.parametrize("field", ["product_json", "media_manifest_json"])
@pytest.mark.parametrize(
    "document",
    [
        b'{"a": 1, "a": 2}',  # 顶层重复键
        b'{"o": {"b": 1, "b": 2}}',  # 嵌套对象重复键
        b'{"l": [{"c": 1, "c": 2}]}',  # 数组内对象重复键
    ],
)
def test_duplicate_json_keys_rejected_at_any_depth(field: str, document: bytes) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _snapshot(**{field: document})
    assert excinfo.value.details["field"] == field
    assert excinfo.value.details["reason"] == "duplicate_key"


def test_same_key_in_distinct_objects_is_not_duplicate() -> None:
    # 不同层级 / 不同对象各自出现同名键不属于重复键，应正常接受
    snapshot = _snapshot(product_json=b'{"a": {"a": 1}, "b": [{"a": 2}, {"a": 3}]}')
    assert snapshot.product_sha256 == hashlib.sha256(b'{"a": {"a": 1}, "b": [{"a": 2}, {"a": 3}]}').hexdigest()


def test_json_validation_errors_do_not_echo_document_content() -> None:
    # 低熵 sentinel：若校验错误意外回显文档内容，将能在此被检出
    marker = "zzzz"
    for document in [
        b'{"a": NaN, "x": "zzzz"}',
        b'{"a": 1, "a": "zzzz"}',
        b'{"bad": "zzzz"',
    ]:
        with pytest.raises(InvalidArgumentError) as excinfo:
            _snapshot(product_json=document)
        error = excinfo.value
        assert marker not in error.message
        assert marker not in repr(error)
        assert marker not in json.dumps(error.to_public())
        assert set(error.details) == {"field", "reason"}


def test_valid_json_objects_accepted_including_unicode() -> None:
    product = json.dumps({"nombre": "Calcetines", "描述": "袜子"}, ensure_ascii=False).encode("utf-8")
    manifest = json.dumps({"media": []}).encode("utf-8")
    snapshot = _snapshot(product_json=product, media_manifest_json=manifest)
    assert snapshot.product_json == product
    assert snapshot.media_manifest_json == manifest
    # 空 object 是合法 JSON object
    _snapshot(product_json=b"{}", media_manifest_json=b"{ }")


def test_snapshot_identity_tokens_are_cleaned() -> None:
    snapshot = _snapshot(product_key=" cal-0001 ", revision_id=" rev-0001 ")
    assert snapshot.product_key == "cal-0001"
    assert snapshot.revision_id == "rev-0001"
    for kwargs in [{"product_key": ""}, {"product_key": "   "}, {"revision_id": ""}, {"revision_id": "rev\n1"}]:
        with pytest.raises(InvalidArgumentError):
            _snapshot(**kwargs)  # type: ignore[arg-type]


def test_snapshot_is_immutable_and_hashable() -> None:
    snapshot = _snapshot()
    with pytest.raises(FrozenInstanceError):
        snapshot.product_key = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        snapshot.revision_id = "rev-9"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        snapshot.product_json = b"{}"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        snapshot.media_manifest_json = b"{}"  # type: ignore[misc]
    assert hash(snapshot) == hash(_snapshot())
    assert snapshot == _snapshot()


# ------------------------------------------------------------- StagedRevisionArtifact


def test_artifact_minimal_and_required_fields() -> None:
    artifact = _artifact()
    assert artifact.payload_ref == "stage-rev-0001"
    assert artifact.product_key == "cal-0001"
    assert artifact.revision_id == "rev-0001"
    assert artifact.product_sha256 == hashlib.sha256(PRODUCT_DOC).hexdigest()
    assert artifact.media_manifest_sha256 == hashlib.sha256(MANIFEST_DOC).hexdigest()
    required = {
        "payload_ref",
        "product_key",
        "revision_id",
        "product_sha256",
        "media_manifest_sha256",
    }
    assert required <= {field.name for field in dataclasses.fields(StagedRevisionArtifact)}


def test_artifact_hashes_match_snapshot_content() -> None:
    snapshot = _snapshot()
    artifact = _artifact(
        product_sha256=snapshot.product_sha256,
        media_manifest_sha256=snapshot.media_manifest_sha256,
    )
    assert artifact.product_key == snapshot.product_key
    assert artifact.revision_id == snapshot.revision_id
    assert artifact.product_sha256 == snapshot.product_sha256
    assert artifact.media_manifest_sha256 == snapshot.media_manifest_sha256


def test_artifact_sha256_uppercase_is_canonicalized_to_lowercase() -> None:
    artifact = _artifact(product_sha256="A" * 64, media_manifest_sha256="B" * 64)
    assert artifact.product_sha256 == "a" * 64
    assert artifact.media_manifest_sha256 == "b" * 64


@pytest.mark.parametrize("sha_field", ["product_sha256", "media_manifest_sha256"])
def test_artifact_sha256_must_be_64_hex(sha_field: str) -> None:
    with pytest.raises(InvalidArgumentError):
        _artifact(**{sha_field: "short"})  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        _artifact(**{sha_field: "z" * 64})  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        _artifact(**{sha_field: "a" * 63})  # type: ignore[arg-type]


def test_payload_ref_is_frozen_opaque_token() -> None:
    # 合法形态：字母/数字开头，仅 [A-Za-z0-9._-]，总长 1–256
    for valid in [
        "stage-rev-0001",
        "stage.rev.1",
        "stage_rev_1",
        "A1",
        "a",
        "a" + "x" * 255,  # 恰好 256 字符
    ]:
        assert _artifact(payload_ref=valid).payload_ref == valid


@pytest.mark.parametrize(
    "payload_ref",
    [
        "",  # 空
        "/etc/passwd",  # 绝对路径
        "../escape",  # 目录遍历
        "staged/rev-0001",  # 含 / 的相对路径形态
        "a\\b",  # 反斜杠
        "a:b",  # 冒号
        "a b",  # 空白
        " stage-rev-0001",  # 前导空白
        "stage-rev-0001 ",  # 尾随空白
        "\t",
        "a\nb",
        "a" + "x" * 256,  # 超长（257 字符）
        "-stage",  # 不能以非字母数字开头
        ".stage",
    ],
)
def test_payload_ref_rejects_non_opaque_forms(payload_ref: str) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _artifact(payload_ref=payload_ref)
    assert excinfo.value.details["field"] == "payload_ref"
    # 公开错误不回显输入值（空串无内容可回显，跳过）
    if payload_ref:
        assert payload_ref not in excinfo.value.message
        assert payload_ref not in repr(excinfo.value)


@pytest.mark.parametrize("payload_ref", [None, 7, b"stage-rev-0001", ["stage"]])
def test_payload_ref_rejects_non_strings(payload_ref: object) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        _artifact(payload_ref=payload_ref)  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] == "invalid_type"


def test_artifact_identity_tokens_are_cleaned() -> None:
    # product_key / revision_id 沿用既有 clean_required_token 语义（strip 后接受）
    artifact = _artifact(product_key=" cal-0001 ", revision_id=" rev-1 ")
    assert artifact.product_key == "cal-0001"
    assert artifact.revision_id == "rev-1"
    for kwargs in [{"product_key": "  "}, {"revision_id": ""}]:
        with pytest.raises(InvalidArgumentError):
            _artifact(**kwargs)  # type: ignore[arg-type]


def test_artifact_is_immutable() -> None:
    artifact = _artifact()
    with pytest.raises(FrozenInstanceError):
        artifact.payload_ref = "stage-other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        artifact.product_sha256 = "0" * 64  # type: ignore[misc]
    assert artifact == _artifact()


# --------------------------------------------------------------------- Protocols


def test_revision_snapshot_repository_protocol_method_surface_is_frozen() -> None:
    expected = {"plan", "stage", "get_staged", "promote", "discard_staged", "get"}
    assert set(RevisionSnapshotRepository.__protocol_attrs__) >= expected


def test_media_blob_repository_protocol_method_surface_is_frozen() -> None:
    expected = {"put", "get", "contains"}
    assert set(MediaBlobRepository.__protocol_attrs__) >= expected
    # 本阶段不提供 delete
    assert "delete" not in set(MediaBlobRepository.__protocol_attrs__)


def test_stubs_are_recognized_as_protocol_implementations() -> None:
    assert isinstance(_FakeRevisionSnapshotRepository(), RevisionSnapshotRepository)
    assert isinstance(_FakeMediaBlobRepository(), MediaBlobRepository)
    # 缺方法的面 -> 结构上不是实现
    assert not isinstance(_RevisionRepoWithoutPromote(), RevisionSnapshotRepository)
    assert not isinstance(_RevisionRepoWithoutPlan(), RevisionSnapshotRepository)
    assert not isinstance(_MediaRepoWithoutContains(), MediaBlobRepository)


def test_protocols_reference_frozen_dto_types() -> None:
    plan_hints = get_type_hints(RevisionSnapshotRepository.plan)
    assert plan_hints["snapshot"] is RevisionSnapshot
    assert plan_hints["return"] is StagedRevisionArtifact
    stage_hints = get_type_hints(RevisionSnapshotRepository.stage)
    assert stage_hints["snapshot"] is RevisionSnapshot
    assert stage_hints["return"] is StagedRevisionArtifact
    get_staged_hints = get_type_hints(RevisionSnapshotRepository.get_staged)
    assert get_staged_hints["payload_ref"] is str
    assert get_staged_hints["return"] == StagedRevisionArtifact | None
    promote_hints = get_type_hints(RevisionSnapshotRepository.promote)
    assert promote_hints["artifact"] is StagedRevisionArtifact
    assert promote_hints["return"] is type(None)
    get_hints = get_type_hints(RevisionSnapshotRepository.get)
    assert get_hints["product_key"] is str
    assert get_hints["revision_id"] is str
    assert get_hints["return"] == RevisionSnapshot | None
    put_hints = get_type_hints(MediaBlobRepository.put)
    assert put_hints["blob"] is bytes
    assert put_hints["return"] is str
    assert get_type_hints(MediaBlobRepository.contains)["return"] is bool


def test_protocol_semantics_documented_stage_promote_get() -> None:
    assert "ConflictError" in (RevisionSnapshotRepository.promote.__doc__ or "")
    assert "ConflictError" in (RevisionSnapshotRepository.stage.__doc__ or "")
    assert "None" in (RevisionSnapshotRepository.get.__doc__ or "")
    # 幂等 / 原子语义在 promote docstring 冻结
    promote_doc = RevisionSnapshotRepository.promote.__doc__ or ""
    assert "幂等" in promote_doc
    assert "原子" in promote_doc
    assert "NotFoundError" in promote_doc


def test_plan_semantics_documented_zero_io_and_matches_stage() -> None:
    """plan 合同语义：零 IO / 无副作用 / 未初始化 data root 可用 / 与 stage 完全一致。"""
    repo_doc = RevisionSnapshotRepository.__doc__ or ""
    assert "plan" in repo_doc
    plan_doc = RevisionSnapshotRepository.plan.__doc__ or ""
    assert "副作用" in plan_doc
    assert "data root" in plan_doc  # 未初始化同样可用
    assert "stage(snapshot)" in plan_doc
    assert "完全相同" in plan_doc  # stage 必须返回与 plan 完全相同的 artifact
    assert "payload_ref" in plan_doc


def test_payload_ref_contract_is_documented_as_opaque_token() -> None:
    docs = "\n".join(
        filter(
            None,
            [
                (files.__doc__ or ""),
                (RevisionSnapshotRepository.__doc__ or ""),
                (StagedRevisionArtifact.__doc__ or ""),
                (RevisionSnapshotRepository.get_staged.__doc__ or ""),
            ],
        )
    )
    assert "payload_ref" in docs
    assert "opaque" in docs
    assert "absolute path" in docs
    assert "traversal" in docs
    # S1-04 崩溃恢复桥接：payload_ref 原样写入 MutationJournalRecord.payload_ref
    assert "MutationJournalRecord" in (files.__doc__ or "")
    assert "MutationJournalRecord" in (StagedRevisionArtifact.__doc__ or "")


def test_media_blob_contract_documents_content_addressing() -> None:
    doc = MediaBlobRepository.__doc__ or ""
    assert "SHA-256" in doc
    for name in ("put", "get", "contains"):
        assert name in doc
    put_doc = MediaBlobRepository.put.__doc__ or ""
    assert "幂等" in put_doc
    # get 不存在返回 None
    assert "None" in (MediaBlobRepository.get.__doc__ or "")


# ------------------------------------------------- public surface / side effects


def test_file_contract_symbols_exported_from_public_surface() -> None:
    for name in (
        "RevisionSnapshot",
        "StagedRevisionArtifact",
        "RevisionSnapshotRepository",
        "MediaBlobRepository",
    ):
        assert name in contracts.__all__
        assert getattr(contracts, name) is getattr(files, name)


def test_contract_exercises_have_no_filesystem_side_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_root = tmp_path / "data-root"
    secrets_root = tmp_path / "secrets-root"
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data_root))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets_root))
    monkeypatch.chdir(tmp_path)

    # 完整演练一遍合同面（构造、哈希、结构性 isinstance、拒绝路径）
    snapshot = _snapshot()
    assert _SHA256_RE.fullmatch(snapshot.product_sha256) is not None
    artifact = _artifact(product_sha256=snapshot.product_sha256, media_manifest_sha256=snapshot.media_manifest_sha256)
    assert isinstance(_FakeRevisionSnapshotRepository(), RevisionSnapshotRepository)
    assert isinstance(_FakeMediaBlobRepository(), MediaBlobRepository)
    assert not isinstance(_RevisionRepoWithoutPromote(), RevisionSnapshotRepository)
    with pytest.raises(InvalidArgumentError):
        _snapshot(product_json=b"")
    with pytest.raises(InvalidArgumentError):
        _artifact(product_sha256="short")

    # 未产生任何文件 / 目录；未创建或触碰正式数据根与 secrets 根
    assert list(tmp_path.iterdir()) == []
    assert not data_root.exists()
    assert not secrets_root.exists()
