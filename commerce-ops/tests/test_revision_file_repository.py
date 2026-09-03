"""RevisionFileRepository 测试（S1-03，实现 contracts/files.py 文件侧 Port）。

覆盖：两阶段 stage → promote → discard_staged → get 全语义；幂等同内容 / 冲突拒绝 /
暂存缺失 / 暂存不一致；promote 原子与故障注入（只留下旧完整或新完整状态）；promote
后暂存保留（崩溃恢复窗口）；discard 只删三个已知文件、拒绝符号链接/未知条目、幂等；
get 只返回完整且哈希自洽快照、损坏 fail-closed；路径 traversal / 绝对路径 / 符号链接
逃逸 / 未初始化根；并发同内容写。测试只用 tmp_path。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.contracts.files import (
    RevisionSnapshot,
    RevisionSnapshotRepository,
    StagedRevisionArtifact,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.files import RevisionFileRepository
from commerce_ops.infrastructure.paths import DataPaths

PRODUCT_DOC = json.dumps(
    {
        "product_key": "cal-0001",
        "product_type_key": "socks",
        "title": "Calcetines de algodón",
    },
    ensure_ascii=False,
    sort_keys=True,
).encode("utf-8")
MANIFEST_DOC = json.dumps(
    {"schema_version": 1, "media": [{"sha256": "a" * 64, "role": "hero"}]},
    sort_keys=True,
).encode("utf-8")
PRODUCT_DOC_OTHER = json.dumps(
    {
        "product_key": "cal-0001",
        "product_type_key": "socks",
        "title": "Calcetines de lana",
    },
    ensure_ascii=False,
    sort_keys=True,
).encode("utf-8")

_STAGE_REF_RE = re.compile(r"^stage-[0-9a-f]{64}$")

STAGED_FILES = {"artifact.json", "product.json", "media-manifest.json"}
REVISION_FILES = {"product.json", "media-manifest.json"}


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _snapshot(**overrides: object) -> RevisionSnapshot:
    defaults: dict[str, object] = {
        "product_key": "cal-0001",
        "revision_id": "rev-0001",
        "product_json": PRODUCT_DOC,
        "media_manifest_json": MANIFEST_DOC,
    }
    defaults.update(overrides)
    return RevisionSnapshot(**defaults)  # type: ignore[arg-type]


@pytest.fixture()
def repo(tmp_path):
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        secrets_root=str(tmp_path / "secrets"),
    )
    paths = DataPaths(config)
    paths.initialize()
    return paths, RevisionFileRepository(paths)


def _stage_dir(paths: DataPaths, payload_ref: str) -> str:
    return os.path.join(paths.staging_revisions_root, payload_ref)


def _revision_dir(paths: DataPaths, product_key: str, revision_id: str) -> str:
    return os.path.join(paths.revisions_root, product_key, revision_id)


def _tree_snapshot(root: str) -> dict[str, str]:
    """递归记录 root 下每条目的形态与内容哈希（目录='dir'，符号链接='symlink'）。"""
    result: dict[str, str] = {}
    try:
        entries = sorted(os.listdir(root))
    except FileNotFoundError:
        return result
    for name in entries:
        path = os.path.join(root, name)
        if os.path.islink(path):
            result[path] = "symlink"
        elif os.path.isdir(path):
            result[path] = "dir"
            result.update(_tree_snapshot(path))
        else:
            with open(path, "rb") as handle:
                result[path] = hashlib.sha256(handle.read()).hexdigest()
    return result


# ------------------------------------------------------------ stage


def test_stage_writes_only_staging_and_returns_artifact(repo) -> None:
    paths, repository = repo
    snapshot = _snapshot()
    artifact = repository.stage(snapshot)
    assert _STAGE_REF_RE.match(artifact.payload_ref) is not None
    assert artifact.product_key == "cal-0001"
    assert artifact.revision_id == "rev-0001"
    assert artifact.product_sha256 == _sha(PRODUCT_DOC)
    assert artifact.media_manifest_sha256 == _sha(MANIFEST_DOC)
    # 权威侧不被触碰
    assert not os.path.lexists(os.path.join(paths.revisions_root, "cal-0001"))
    # 暂存区只有该 artifact 目录，且恰好三个已知文件
    assert os.listdir(paths.staging_revisions_root) == [artifact.payload_ref]
    assert set(os.listdir(_stage_dir(paths, artifact.payload_ref))) == STAGED_FILES


def test_stage_idempotent_same_content_returns_same_artifact(repo) -> None:
    _, repository = repo
    artifact_a = repository.stage(_snapshot())
    artifact_b = repository.stage(_snapshot())
    assert artifact_a == artifact_b
    root = _stage_dir(repo[0], artifact_a.payload_ref)
    assert set(os.listdir(root)) == STAGED_FILES


def test_stage_different_content_same_key_conflicts(repo) -> None:
    _, repository = repo
    first = repository.stage(_snapshot())
    second = _snapshot(product_json=PRODUCT_DOC_OTHER)
    with pytest.raises(ConflictError) as exc_info:
        repository.stage(second)
    assert exc_info.value.details["reason"] == "staged_conflict"
    # 原暂存内容保持 v1
    staged = repository.get_staged(first.payload_ref)
    assert staged is not None
    assert staged.product_sha256 == _sha(PRODUCT_DOC)


def test_stage_different_revision_same_product_does_not_conflict(repo) -> None:
    _, repository = repo
    repository.stage(_snapshot(revision_id="rev-0001"))
    artifact_b = repository.stage(_snapshot(revision_id="rev-0002"))
    assert artifact_b.revision_id == "rev-0002"
    assert artifact_b.payload_ref == "stage-" + _sha(b"cal-0001\x00rev-0002")
    assert artifact_b.payload_ref != "stage-" + _sha(b"cal-0001\x00rev-0001")


@pytest.mark.parametrize(
    "product_key, revision_id",
    [
        ("../evil", "rev-0001"),
        ("a/b", "rev-0001"),
        ("a\\b", "rev-0001"),
        (".", "rev-0001"),
        ("..", "rev-0001"),
        ("cal-0001", "../evil"),
        ("cal-0001", "/abs/rev"),
        ("cal-0001", "a" * 201),
        ("cal-0001", "rev id"),
    ],
)
def test_stage_rejects_keys_unsafe_as_path_components(repo, product_key, revision_id) -> None:
    _, repository = repo
    snapshot = _snapshot(product_key=product_key, revision_id=revision_id)
    # 合同级 DTO 允许这些键；文件实现必须以路径组件规则拒绝且不写任何内容
    with pytest.raises(InvalidArgumentError) as exc_info:
        repository.stage(snapshot)
    assert exc_info.value.public_code == "invalid_argument"
    rendered = f"{exc_info.value} {exc_info.value.to_public()}"
    assert ".." not in rendered
    assert os.listdir(repo[0].staging_revisions_root) == []


def test_stage_rejects_wrong_type(repo) -> None:
    _, repository = repo
    with pytest.raises(TypeError):
        repository.stage(None)  # type: ignore[arg-type]


def test_repo_fails_closed_before_initialize(tmp_path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        secrets_root=str(tmp_path / "secrets"),
    )
    paths = DataPaths(config)  # 未 initialize()
    repository = RevisionFileRepository(paths)
    for operation in (
        lambda: repository.stage(_snapshot()),
        lambda: repository.get_staged("stage-0001"),
        lambda: repository.discard_staged("stage-0001"),
        lambda: repository.get("cal-0001", "rev-0001"),
    ):
        with pytest.raises(ConfigurationError) as exc_info:
            operation()
        assert exc_info.value.details["reason"] == "not_initialized"


# ------------------------------------------------------------ plan（零 IO 预计算）


def test_plan_requires_no_initialization_and_has_no_side_effects(tmp_path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        secrets_root=str(tmp_path / "secrets"),
    )
    paths = DataPaths(config)  # 未 initialize()
    repository = RevisionFileRepository(paths)
    snapshot = _snapshot()
    artifact = repository.plan(snapshot)
    assert artifact.payload_ref == "stage-" + _sha(b"cal-0001\x00rev-0001")
    assert artifact.product_key == "cal-0001"
    assert artifact.revision_id == "rev-0001"
    assert artifact.product_sha256 == _sha(PRODUCT_DOC)
    assert artifact.media_manifest_sha256 == _sha(MANIFEST_DOC)
    # 零 IO / 零副作用：未创建任何受管目录或文件（data/secrets 根都不存在）
    assert not os.path.lexists(str(tmp_path / "data"))
    assert not os.path.lexists(str(tmp_path / "secrets"))
    # 初始化前后 plan 一致，且与后续 stage 返回的 artifact 完全相同
    paths.initialize()
    assert repository.plan(snapshot) == artifact
    assert repository.stage(snapshot) == artifact


def test_plan_does_not_touch_managed_layout(repo) -> None:
    """plan 前后受管目录结构、文件数与内容哈希完全不变（重复 plan 确定性相等）。"""
    paths, repository = repo
    before = _tree_snapshot(paths.data_root)
    first = repository.plan(_snapshot())
    second = repository.plan(_snapshot())
    assert first == second
    assert _tree_snapshot(paths.data_root) == before
    # 带 plan 的 RevisionFileRepository 仍满足 runtime_checkable Protocol
    assert isinstance(repository, RevisionSnapshotRepository)


def test_plan_matches_stage_exactly_and_repeats_deterministically(repo) -> None:
    _, repository = repo
    snapshot = _snapshot()
    planned = repository.plan(snapshot)
    assert repository.plan(snapshot) == planned
    assert repository.stage(snapshot) == planned  # stage 复用 plan 的唯一 artifact 规则
    assert repository.stage(snapshot) == planned  # 同内容幂等命中仍相同
    assert repository.get_staged(planned.payload_ref) == planned


def test_plan_stable_across_failed_stage_and_discard(repo) -> None:
    """异常/冲突 stage 与后续清理都不改变 plan 的确定性结果。"""
    _, repository = repo
    v1 = _snapshot()
    v2 = _snapshot(product_json=PRODUCT_DOC_OTHER)
    v1_plan = repository.plan(v1)
    v2_plan = repository.plan(v2)
    assert v1_plan.payload_ref == v2_plan.payload_ref  # 同身份 → 同 payload_ref
    repository.stage(v1)
    with pytest.raises(ConflictError):
        repository.stage(v2)  # 同 key 不同内容 → 冲突
    assert repository.plan(v1) == v1_plan
    assert repository.plan(v2) == v2_plan
    repository.discard_staged(v1_plan.payload_ref)
    assert repository.stage(v2) == v2_plan
    assert repository.plan(v2) == v2_plan


def test_plan_same_identity_different_content_changes_only_hashes(repo) -> None:
    _, repository = repo
    first = repository.plan(_snapshot())
    second = repository.plan(_snapshot(product_json=PRODUCT_DOC_OTHER))
    assert second.payload_ref == first.payload_ref
    assert second.product_key == first.product_key
    assert second.revision_id == first.revision_id
    assert second.product_sha256 == _sha(PRODUCT_DOC_OTHER)
    assert second.product_sha256 != first.product_sha256
    assert second.media_manifest_sha256 == first.media_manifest_sha256


def test_plan_independent_of_cwd(repo, tmp_path, monkeypatch) -> None:
    _, repository = repo
    default = repository.plan(_snapshot())
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    assert repository.plan(_snapshot()) == default


def test_plan_rejects_wrong_type(repo) -> None:
    _, repository = repo
    with pytest.raises(TypeError):
        repository.plan(None)  # type: ignore[arg-type]


def test_plan_rejects_unsafe_keys_without_writing(repo) -> None:
    paths, repository = repo
    before = _tree_snapshot(paths.data_root)
    for product_key, revision_id in [
        ("../evil", "rev-0001"),
        ("a/b", "rev-0001"),
        ("a\\b", "rev-0001"),
        ("cal-0001", "../evil"),
        ("cal-0001", "a" * 201),
        ("cal-0001", "rev id"),
    ]:
        with pytest.raises(InvalidArgumentError) as exc_info:
            repository.plan(_snapshot(product_key=product_key, revision_id=revision_id))
        assert exc_info.value.public_code == "invalid_argument"
        rendered = f"{exc_info.value} {exc_info.value.to_public()}"
        assert ".." not in rendered
    assert _tree_snapshot(paths.data_root) == before


# ------------------------------------------------------------ get_staged


def test_get_staged_roundtrip(repo) -> None:
    _, repository = repo
    artifact = repository.stage(_snapshot())
    assert repository.get_staged(artifact.payload_ref) == artifact


def test_get_staged_unknown_ref_returns_none(repo) -> None:
    _, repository = repo
    assert repository.get_staged("stage-" + "0" * 64) is None
    assert repository.get_staged("some-opaque-token") is None


@pytest.mark.parametrize("ref", ["", "../x", "a/b", "a\\b", "a:b", "a b", None, 42])
def test_get_staged_invalid_ref_argument(repo, ref) -> None:
    _, repository = repo
    with pytest.raises(InvalidArgumentError):
        repository.get_staged(ref)  # type: ignore[arg-type]


def _corrupt_staged(repo, artifact, mutation) -> None:
    """对暂存目录做给定破坏并断言读取 fail-closed（internal_error）。"""
    _, repository = repo
    target = _stage_dir(repo[0], artifact.payload_ref)
    mutation(target)
    with pytest.raises(CommerceOpsError) as exc_info:
        repository.get_staged(artifact.payload_ref)
    assert exc_info.value.public_code == "internal_error"
    assert exc_info.value.details["reason"] == "corrupt_staged_revision"


def test_get_staged_missing_document_is_corruption(repo) -> None:
    artifact = repo[1].stage(_snapshot())

    def remove_product(target: str) -> None:
        os.unlink(os.path.join(target, "product.json"))

    _corrupt_staged(repo, artifact, remove_product)


def test_get_staged_invalid_json_document_is_corruption(repo) -> None:
    artifact = repo[1].stage(_snapshot())

    def corrupt_doc(target: str) -> None:
        os.unlink(os.path.join(target, "product.json"))
        with open(os.path.join(target, "product.json"), "wb") as handle:
            handle.write(b"{not json")

    _corrupt_staged(repo, artifact, corrupt_doc)


def test_get_staged_content_hash_mismatch_is_corruption(repo) -> None:
    artifact = repo[1].stage(_snapshot())

    def swap_doc(target: str) -> None:
        os.unlink(os.path.join(target, "product.json"))
        with open(os.path.join(target, "product.json"), "wb") as handle:
            handle.write(PRODUCT_DOC_OTHER)  # 合法 JSON 但哈希与元数据不符

    _corrupt_staged(repo, artifact, swap_doc)


def test_get_staged_extra_file_is_corruption(repo) -> None:
    artifact = repo[1].stage(_snapshot())

    def add_extra(target: str) -> None:
        with open(os.path.join(target, "evil.txt"), "wb") as handle:
            handle.write(b"x")

    _corrupt_staged(repo, artifact, add_extra)


def test_get_staged_symlinked_document_is_corruption(repo, tmp_path) -> None:
    artifact = repo[1].stage(_snapshot())
    outside = tmp_path / "outside.json"
    outside.write_bytes(PRODUCT_DOC)

    def link_doc(target: str) -> None:
        os.unlink(os.path.join(target, "product.json"))
        os.symlink(str(outside), os.path.join(target, "product.json"))

    _corrupt_staged(repo, artifact, link_doc)
    assert outside.read_bytes() == PRODUCT_DOC  # 未被跟随/修改


def test_get_staged_artifact_metadata_corruption(repo) -> None:
    artifact = repo[1].stage(_snapshot())
    target = _stage_dir(repo[0], artifact.payload_ref)

    with open(os.path.join(target, "artifact.json"), "wb") as handle:
        # 未知字段 + 伪造 sha → 损坏
        handle.write(
            json.dumps(
                {
                    "payload_ref": artifact.payload_ref,
                    "product_key": "cal-0001",
                    "revision_id": "rev-0001",
                    "product_sha256": "0" * 64,
                    "media_manifest_sha256": "0" * 64,
                    "extra": 1,
                }
            ).encode("utf-8")
        )
    with pytest.raises(CommerceOpsError):
        repo[1].get_staged(artifact.payload_ref)

    with open(os.path.join(target, "artifact.json"), "wb") as handle:
        handle.write(b'{"payload_ref":"x","payload_ref":"y"}')  # 重复键
    with pytest.raises(CommerceOpsError):
        repo[1].get_staged(artifact.payload_ref)


# ------------------------------------------------------------ promote


def test_promote_makes_authoritative_revision_and_keeps_staging(repo) -> None:
    paths, repository = repo
    artifact = repository.stage(_snapshot())
    repository.promote(artifact)
    revision_dir = _revision_dir(paths, "cal-0001", "rev-0001")
    assert set(os.listdir(revision_dir)) == REVISION_FILES
    with open(os.path.join(revision_dir, "product.json"), "rb") as handle:
        assert handle.read() == PRODUCT_DOC
    with open(os.path.join(revision_dir, "media-manifest.json"), "rb") as handle:
        assert handle.read() == MANIFEST_DOC
    # promote 成功后暂存保留（崩溃恢复窗口可用 get_staged + get 判定）
    assert repository.get_staged(artifact.payload_ref) == artifact
    assert set(os.listdir(_stage_dir(paths, artifact.payload_ref))) == STAGED_FILES


def test_promote_idempotent_same_content(repo) -> None:
    _, repository = repo
    artifact = repository.stage(_snapshot())
    repository.promote(artifact)
    repository.promote(artifact)  # 幂等：不重复写、不报错
    repository.promote(artifact)


def test_promote_missing_staged_raises_not_found(repo) -> None:
    _, repository = repo
    artifact = repository.stage(_snapshot())
    repository.promote(artifact)
    repository.discard_staged(artifact.payload_ref)
    with pytest.raises(NotFoundError) as exc_info:
        repository.promote(artifact)
    assert exc_info.value.public_code == "not_found"
    assert exc_info.value.details["reason"] == "staged_not_found"


def test_promote_never_staged_raises_not_found(repo) -> None:
    _, repository = repo
    snapshot = _snapshot()
    artifact = StagedRevisionArtifact(
        payload_ref="stage-" + _sha(b"cal-0001\x00rev-0001"),
        product_key="cal-0001",
        revision_id="rev-0001",
        product_sha256=snapshot.product_sha256,
        media_manifest_sha256=snapshot.media_manifest_sha256,
    )
    with pytest.raises(NotFoundError):
        repository.promote(artifact)


def test_promote_staged_mismatch_raises_invalid_state(repo) -> None:
    _, repository = repo
    first = repository.stage(_snapshot())
    # 清空并换入不同内容（同一 pk/rid 会映射同一 payload_ref）
    repository.discard_staged(first.payload_ref)
    second = repository.stage(_snapshot(product_json=PRODUCT_DOC_OTHER))
    assert second.payload_ref == first.payload_ref
    with pytest.raises(InvalidStateError) as exc_info:
        repository.promote(first)  # artifact 是 v1，暂存现在是 v2
    assert exc_info.value.public_code == "invalid_state"
    assert exc_info.value.details["reason"] == "staged_mismatch"


def test_promote_conflicts_with_existing_authoritative_different_content(repo) -> None:
    paths, repository = repo
    first = repository.stage(_snapshot())
    repository.promote(first)
    repository.discard_staged(first.payload_ref)
    second = repository.stage(_snapshot(product_json=PRODUCT_DOC_OTHER))
    with pytest.raises(ConflictError) as exc_info:
        repository.promote(second)
    assert exc_info.value.public_code == "conflict"
    assert exc_info.value.details["reason"] == "revision_conflict"
    # 权威内容未被覆盖
    revision_dir = _revision_dir(paths, "cal-0001", "rev-0001")
    with open(os.path.join(revision_dir, "product.json"), "rb") as handle:
        assert handle.read() == PRODUCT_DOC


def test_promote_rejects_unsafe_artifact_keys(repo) -> None:
    _, repository = repo
    snapshot = _snapshot()
    artifact = StagedRevisionArtifact(
        payload_ref="stage-" + _sha(b"a/b\x00rev-0001"),
        product_key="a/b",
        revision_id="rev-0001",
        product_sha256=snapshot.product_sha256,
        media_manifest_sha256=snapshot.media_manifest_sha256,
    )
    with pytest.raises(InvalidArgumentError):
        repository.promote(artifact)


def test_promote_failure_injection_leaves_no_partial_revision(repo, monkeypatch) -> None:
    paths, repository = repo
    artifact = repository.stage(_snapshot())

    def boom(src, dst):  # type: ignore[no-untyped-def]
        raise OSError("injected rename failure")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(CommerceOpsError):
        repository.promote(artifact)
    monkeypatch.undo()
    # 权威侧：无任何可见半 Revision（revision 目录不存在）
    assert not os.path.lexists(_revision_dir(paths, "cal-0001", "rev-0001"))
    # 暂存仍完整 → 重试成功
    repository.promote(artifact)
    assert set(os.listdir(_revision_dir(paths, "cal-0001", "rev-0001"))) == REVISION_FILES


def test_promote_file_write_failure_leaves_no_partial_revision(repo, monkeypatch) -> None:
    paths, repository = repo
    artifact = repository.stage(_snapshot())

    def boom(fd, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("injected fsync failure")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(CommerceOpsError):
        repository.promote(artifact)
    monkeypatch.undo()
    assert not os.path.lexists(_revision_dir(paths, "cal-0001", "rev-0001"))
    repository.promote(artifact)
    assert set(os.listdir(_revision_dir(paths, "cal-0001", "rev-0001"))) == REVISION_FILES


def test_promote_dir_fsync_failure_after_rename_leaves_complete_new_state(
    repo, monkeypatch
) -> None:
    """rename 已成功后父目录 fsync 失败：报错但状态已是完整新 Revision（可幂等重试）。"""
    paths, repository = repo
    artifact = repository.stage(_snapshot())
    product_dir = os.path.join(paths.revisions_root, "cal-0001")
    import commerce_ops.infrastructure.files.revision_repository as module

    original_fsync_directory = module.fsync_directory

    def raiser(directory: str) -> None:
        if directory == product_dir:
            raise CommerceOpsError(
                "filesystem storage operation failed",
                code=ErrorCode.INTERNAL_ERROR,
                details={"reason": "storage_failure"},
            )
        original_fsync_directory(directory)

    monkeypatch.setattr(module, "fsync_directory", raiser)
    with pytest.raises(CommerceOpsError):
        repository.promote(artifact)
    monkeypatch.undo()
    # 新完整状态已可见（rename 原子完成）
    assert set(os.listdir(_revision_dir(paths, "cal-0001", "rev-0001"))) == REVISION_FILES
    # 重试幂等成功
    repository.promote(artifact)


def test_concurrent_promote_same_artifact_succeeds_once(repo) -> None:
    _, repository = repo
    artifact = repository.stage(_snapshot())

    def promote_once(_: int) -> None:
        repository.promote(artifact)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(promote_once, range(16)))
    assert set(os.listdir(_revision_dir(repo[0], "cal-0001", "rev-0001"))) == REVISION_FILES
    assert repo[1].get("cal-0001", "rev-0001") is not None
    # 暂存保留
    assert repo[1].get_staged(artifact.payload_ref) == artifact


# ------------------------------------------------------------ get


def test_get_missing_returns_none(repo) -> None:
    _, repository = repo
    assert repository.get("cal-0001", "rev-0001") is None
    assert repository.get("missing-product", "rev-0001") is None
    assert repository.get("cal-0001", "missing-revision") is None


def test_get_roundtrip_after_promote(repo) -> None:
    _, repository = repo
    artifact = repository.stage(_snapshot())
    repository.promote(artifact)
    snapshot = repository.get("cal-0001", "rev-0001")
    assert snapshot is not None
    assert snapshot.product_key == "cal-0001"
    assert snapshot.revision_id == "rev-0001"
    assert snapshot.product_json == PRODUCT_DOC
    assert snapshot.media_manifest_json == MANIFEST_DOC
    assert snapshot.product_sha256 == artifact.product_sha256
    assert snapshot.media_manifest_sha256 == artifact.media_manifest_sha256


def _corrupt_authoritative(repo, mutation) -> None:
    _, repository = repo
    artifact = repository.stage(_snapshot())
    repository.promote(artifact)
    mutation(_revision_dir(repo[0], "cal-0001", "rev-0001"))
    with pytest.raises(CommerceOpsError) as exc_info:
        repository.get("cal-0001", "rev-0001")
    assert exc_info.value.public_code == "internal_error"
    assert exc_info.value.details["reason"] == "corrupt_revision"


def test_get_extra_file_is_corruption(repo) -> None:
    def add_extra(target: str) -> None:
        with open(os.path.join(target, "extra.json"), "wb") as handle:
            handle.write(b"{}")

    _corrupt_authoritative(repo, add_extra)


def test_get_missing_document_is_corruption(repo) -> None:
    def remove_doc(target: str) -> None:
        os.unlink(os.path.join(target, "media-manifest.json"))

    _corrupt_authoritative(repo, remove_doc)


def test_get_invalid_json_is_corruption(repo) -> None:
    def corrupt_doc(target: str) -> None:
        with open(os.path.join(target, "product.json"), "wb") as handle:
            handle.write(b"[1,2,3]")  # 合法 JSON 但顶层不是 object

    _corrupt_authoritative(repo, corrupt_doc)


def test_get_content_hash_is_derived_from_stored_bytes(repo) -> None:
    """权威目录无外部元数据：合法内容替换后 get 返回按新字节计算的自洽哈希快照。

    语义不符（哈希与 SQLite 元数据不一致）由编排方（S1-04）经 get 结果与
    artifact/元数据比对发现；文件层只保证结构完整 + 严格 JSON + 按内容计算哈希。
    非法 JSON / 部分 / 额外文件 / 符号链接仍按损坏 fail-closed。
    """
    _, repository = repo
    artifact = repository.stage(_snapshot())
    repository.promote(artifact)
    target = _revision_dir(repo[0], "cal-0001", "rev-0001")
    with open(os.path.join(target, "product.json"), "wb") as handle:
        handle.write(PRODUCT_DOC_OTHER)  # 合法 JSON，不同内容
    snapshot = repository.get("cal-0001", "rev-0001")
    assert snapshot is not None
    assert snapshot.product_json == PRODUCT_DOC_OTHER
    assert snapshot.product_sha256 == _sha(PRODUCT_DOC_OTHER)
    assert snapshot.product_sha256 != artifact.product_sha256


def test_get_unsafe_key_arguments_rejected(repo) -> None:
    _, repository = repo
    for product_key, revision_id in [("a/b", "r"), ("..", "r"), ("x", "../r"), ("x", "")]:
        with pytest.raises(InvalidArgumentError):
            repository.get(product_key, revision_id)


def test_get_rejects_symlinked_revision_dir_without_following(repo, tmp_path) -> None:
    paths, repository = repo
    artifact = repository.stage(_snapshot())
    repository.promote(artifact)
    revision_dir = _revision_dir(paths, "cal-0001", "rev-0001")
    backup = str(tmp_path / "backup")
    os.rename(revision_dir, backup)
    os.symlink(backup, revision_dir)
    with pytest.raises(CommerceOpsError) as exc_info:
        repository.get("cal-0001", "rev-0001")
    assert exc_info.value.details["reason"] == "corrupt_revision"
    # 符号链接目标（备份目录）未被修改
    assert set(os.listdir(backup)) == REVISION_FILES


def test_get_rejects_symlinked_product_dir_escape(repo, tmp_path) -> None:
    """product 目录被换成指向外部的符号链接：get fail-closed，绝不静默读取外部内容。"""
    paths, repository = repo
    # 在外部构造一份看似有效的 revision 布局
    outside = tmp_path / "outside-product"
    outside_rev = outside / "cal-0001" / "rev-0001"
    outside_rev.mkdir(parents=True)
    (outside_rev / "product.json").write_bytes(PRODUCT_DOC)
    (outside_rev / "media-manifest.json").write_bytes(MANIFEST_DOC)
    product_dir = os.path.join(paths.revisions_root, "cal-0001")
    os.symlink(str(outside / "cal-0001"), product_dir)
    with pytest.raises(CommerceOpsError) as exc_info:
        repository.get("cal-0001", "rev-0001")
    assert exc_info.value.public_code == "internal_error"
    assert exc_info.value.details["reason"] == "corrupt_revision"


def test_get_other_revision_ignores_sibling_entries(repo) -> None:
    paths, repository = repo
    first = repository.stage(_snapshot(revision_id="rev-0001"))
    repository.promote(first)
    # 同一 product 下存在第二个 revision
    second = repository.stage(_snapshot(revision_id="rev-0002", product_json=PRODUCT_DOC_OTHER))
    repository.promote(second)
    first_snapshot = repository.get("cal-0001", "rev-0001")
    second_snapshot = repository.get("cal-0001", "rev-0002")
    assert first_snapshot is not None and second_snapshot is not None
    assert first_snapshot.product_json == PRODUCT_DOC
    assert second_snapshot.product_json == PRODUCT_DOC_OTHER
    assert set(os.listdir(os.path.join(paths.revisions_root, "cal-0001"))) == {
        "rev-0001",
        "rev-0002",
    }


# ------------------------------------------------------------ discard_staged


def test_discard_staged_removes_only_known_files_and_empty_dir(repo) -> None:
    paths, repository = repo
    artifact = repository.stage(_snapshot())
    target = _stage_dir(paths, artifact.payload_ref)
    repository.discard_staged(artifact.payload_ref)
    assert not os.path.lexists(target)
    assert repository.get_staged(artifact.payload_ref) is None
    assert os.listdir(paths.staging_revisions_root) == []


def test_discard_staged_is_idempotent_and_tolerates_unknown_ref(repo) -> None:
    _, repository = repo
    artifact = repository.stage(_snapshot())
    repository.discard_staged(artifact.payload_ref)
    repository.discard_staged(artifact.payload_ref)  # 幂等
    repository.discard_staged("never-staged-token")  # 不存在的引用同样成功
    repository.discard_staged("stage-" + "f" * 64)


def test_discard_staged_refuses_unknown_entries(repo) -> None:
    paths, repository = repo
    artifact = repository.stage(_snapshot())
    target = _stage_dir(paths, artifact.payload_ref)
    with open(os.path.join(target, "evil.txt"), "wb") as handle:
        handle.write(b"x")
    with pytest.raises(InvalidStateError) as exc_info:
        repository.discard_staged(artifact.payload_ref)
    assert exc_info.value.details["reason"] == "unexpected_entry"
    # 拒绝后内容完整保留（没有删除任何已知文件）
    assert set(os.listdir(target)) == STAGED_FILES | {"evil.txt"}
    os.unlink(os.path.join(target, "evil.txt"))
    repository.discard_staged(artifact.payload_ref)
    assert not os.path.lexists(target)


def test_discard_staged_refuses_symlink_entry(repo, tmp_path) -> None:
    paths, repository = repo
    artifact = repository.stage(_snapshot())
    target = _stage_dir(paths, artifact.payload_ref)
    outside = tmp_path / "outside.json"
    outside.write_bytes(PRODUCT_DOC)
    os.unlink(os.path.join(target, "product.json"))
    os.symlink(str(outside), os.path.join(target, "product.json"))
    with pytest.raises(InvalidStateError) as exc_info:
        repository.discard_staged(artifact.payload_ref)
    assert exc_info.value.details["reason"] == "unsafe_entry"
    assert outside.read_bytes() == PRODUCT_DOC


def test_discard_staged_refuses_symlink_directory(repo, tmp_path) -> None:
    paths, repository = repo
    artifact = repository.stage(_snapshot())
    target = _stage_dir(paths, artifact.payload_ref)
    outside = tmp_path / "outside-stage"
    outside.mkdir()
    os.rename(target, str(tmp_path / "moved"))
    os.symlink(str(outside), target)
    with pytest.raises(InvalidStateError):
        repository.discard_staged(artifact.payload_ref)
    assert os.listdir(outside) == []


def test_discard_after_promote_keeps_authoritative(repo) -> None:
    paths, repository = repo
    artifact = repository.stage(_snapshot())
    repository.promote(artifact)
    repository.discard_staged(artifact.payload_ref)
    assert repository.get_staged(artifact.payload_ref) is None
    snapshot = repository.get("cal-0001", "rev-0001")
    assert snapshot is not None
    assert set(os.listdir(_revision_dir(paths, "cal-0001", "rev-0001"))) == REVISION_FILES


def test_discard_invalid_ref_argument(repo) -> None:
    _, repository = repo
    for ref in ("", "../x", "a/b", None):
        with pytest.raises(InvalidArgumentError):
            repository.discard_staged(ref)  # type: ignore[arg-type]


# ------------------------------------------------------------ 恢复窗口与并发 stage


def test_recovery_window_promote_then_get_staged_and_get_agree(repo) -> None:
    """promote 成功但 journal 未 completed：get_staged 与 get 均可判定幂等完成。"""
    _, repository = repo
    artifact = repository.stage(_snapshot())
    repository.promote(artifact)
    staged = repository.get_staged(artifact.payload_ref)
    authoritative = repository.get("cal-0001", "rev-0001")
    assert staged == artifact
    assert authoritative is not None
    assert authoritative.product_sha256 == staged.product_sha256
    assert authoritative.media_manifest_sha256 == staged.media_manifest_sha256


def test_concurrent_stage_same_content_is_idempotent(repo) -> None:
    paths, repository = repo
    snapshot = _snapshot()

    def stage_once(_: int) -> StagedRevisionArtifact:
        return repository.stage(snapshot)

    with ThreadPoolExecutor(max_workers=8) as pool:
        artifacts = list(pool.map(stage_once, range(16)))
    assert len({artifact.payload_ref for artifact in artifacts}) == 1
    assert all(artifact.product_sha256 == _sha(PRODUCT_DOC) for artifact in artifacts)
    staged_root = _stage_dir(paths, artifacts[0].payload_ref)
    assert set(os.listdir(staged_root)) == STAGED_FILES


def test_concurrent_stage_different_content_one_wins_other_conflicts(repo) -> None:
    """同 (product_key, revision_id) 并发 stage 两种内容：胜出内容的全部线程幂等成功
    （胜者 rename + 同内容者 EEXIST 后幂等），另一内容的全部线程 ConflictError。"""
    repository = repo[1]
    outcomes: list[str] = []
    barrier = threading.Barrier(8)

    def stage_once(index: int) -> None:
        content = PRODUCT_DOC if index % 2 == 0 else PRODUCT_DOC_OTHER
        barrier.wait()
        try:
            repository.stage(_snapshot(product_json=content))
            outcomes.append("ok")
        except ConflictError:
            outcomes.append("conflict")

    threads = [threading.Thread(target=stage_once, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count("ok") == 4  # 胜出内容的 4 个线程全部成功（1 胜 + 3 幂等）
    assert outcomes.count("conflict") == 4  # 另一内容的 4 个线程全部冲突
    staged_dir = os.path.join(
        repo[0].staging_revisions_root, os.listdir(repo[0].staging_revisions_root)[0]
    )
    with open(os.path.join(staged_dir, "product.json"), "rb") as handle:
        content = json.loads(handle.read())
    assert content["title"] in ("Calcetines de algodón", "Calcetines de lana")


def test_stage_rename_failure_leaves_no_payload_dir(repo, monkeypatch) -> None:
    paths, repository = repo

    def boom(src, dst):  # type: ignore[no-untyped-def]
        raise OSError("injected rename failure")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(CommerceOpsError):
        repository.stage(_snapshot())
    monkeypatch.undo()
    # 读取面只能看到 None 或完整：失败后暂存根为空、get_staged 为 None
    assert os.listdir(paths.staging_revisions_root) == []
    assert repository.get_staged("stage-" + _sha(b"cal-0001\x00rev-0001")) is None
    artifact = repository.stage(_snapshot())  # 重试成功
    assert set(os.listdir(_stage_dir(paths, artifact.payload_ref))) == STAGED_FILES


def test_stage_write_failure_leaves_no_payload_dir(repo, monkeypatch) -> None:
    paths, repository = repo

    def boom(fd, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("injected fsync failure")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(CommerceOpsError):
        repository.stage(_snapshot())
    monkeypatch.undo()
    assert os.listdir(paths.staging_revisions_root) == []
    artifact = repository.stage(_snapshot())
    assert set(os.listdir(_stage_dir(paths, artifact.payload_ref))) == STAGED_FILES


def test_full_lifecycle_and_staged_conflict_after_promote(repo) -> None:
    paths, repository = repo
    first = repository.stage(_snapshot())
    repository.promote(first)
    repository.discard_staged(first.payload_ref)
    second = repository.stage(_snapshot(product_json=PRODUCT_DOC_OTHER))
    assert second.payload_ref == first.payload_ref
    with pytest.raises(ConflictError):
        repository.promote(second)  # 权威内容不同 → 冲突
    repository.discard_staged(second.payload_ref)
    repository.stage(_snapshot(product_json=PRODUCT_DOC_OTHER))
    # 权威仍是 v1
    snapshot = repository.get("cal-0001", "rev-0001")
    assert snapshot is not None and snapshot.product_json == PRODUCT_DOC
    assert set(os.listdir(paths.revisions_root)) == {"cal-0001"}


def test_errors_never_leak_input_values(repo) -> None:
    _, repository = repo
    with pytest.raises(InvalidArgumentError) as exc_info:
        repository.get("../secrets", "x")
    text = f"{exc_info.value} {exc_info.value.to_public()}"
    assert "../" not in text
    assert "secrets" not in text
    with pytest.raises(InvalidArgumentError) as exc_info:
        repository.get_staged("../../etc/passwd")
    text = f"{exc_info.value} {exc_info.value.to_public()}"
    assert "etc" not in text and "passwd" not in text


# ------------------------------------------------------------ artifact 元数据 key 一致性


def _tamper_artifact_key(repo, artifact, *, product_key=None, revision_id=None) -> None:
    target = _stage_dir(repo[0], artifact.payload_ref)
    artifact_path = os.path.join(target, "artifact.json")
    with open(artifact_path, "rb") as handle:
        data = json.loads(handle.read())
    if product_key is not None:
        data["product_key"] = product_key
    if revision_id is not None:
        data["revision_id"] = revision_id
    with open(artifact_path, "wb") as handle:
        handle.write(json.dumps(data, sort_keys=True).encode("utf-8"))


def test_get_staged_rejects_artifact_metadata_with_foreign_safe_key(repo) -> None:
    """artifact 元数据换成另一个安全 key（payload_ref 未变）→ 派生不一致 → 损坏拒绝。"""
    repository = repo[1]
    artifact = repository.stage(_snapshot())
    _tamper_artifact_key(repo, artifact, product_key="otro-0001")
    with pytest.raises(CommerceOpsError) as exc_info:
        repository.get_staged(artifact.payload_ref)
    assert exc_info.value.public_code == "internal_error"
    assert exc_info.value.details["reason"] == "corrupt_staged_revision"
    # stage 同样不接受损坏暂存（fail-closed，不静默覆盖/返回）
    with pytest.raises(CommerceOpsError):
        repository.stage(_snapshot())
    # discard 只针对三个已知文件，可清理损坏暂存后恢复正常
    repository.discard_staged(artifact.payload_ref)
    recovered = repository.stage(_snapshot())
    assert repository.get_staged(recovered.payload_ref) == recovered


def test_get_staged_rejects_artifact_metadata_with_unsafe_key(repo) -> None:
    """artifact 元数据 key 不是安全单路径组件（保留旧 payload_ref）→ 损坏拒绝。"""
    repository = repo[1]
    artifact = repository.stage(_snapshot())
    _tamper_artifact_key(repo, artifact, product_key="a/b")
    with pytest.raises(CommerceOpsError) as exc_info:
        repository.get_staged(artifact.payload_ref)
    assert exc_info.value.details["reason"] == "corrupt_staged_revision"
    with pytest.raises(CommerceOpsError):
        repository.stage(_snapshot())
    repository.discard_staged(artifact.payload_ref)
    repository.stage(_snapshot())
    # 路径分隔形态同样拒绝
    for bad_key in ("../x", "..", ".", "rev\\x", "café"):
        artifact = repository.stage(_snapshot(revision_id="rev-1001", product_key="otro-prod"))
        _tamper_artifact_key(repo, artifact, revision_id=bad_key)
        with pytest.raises(CommerceOpsError):
            repository.get_staged(artifact.payload_ref)
        repository.discard_staged(artifact.payload_ref)


def test_get_staged_rejects_artifact_metadata_revision_id_mismatch(repo) -> None:
    """revision_id 换成另一个安全值（payload_ref 未变）→ 派生不一致 → 损坏拒绝。"""
    repository = repo[1]
    artifact = repository.stage(_snapshot())
    _tamper_artifact_key(repo, artifact, revision_id="rev-9999")
    with pytest.raises(CommerceOpsError) as exc_info:
        repository.get_staged(artifact.payload_ref)
    assert exc_info.value.details["reason"] == "corrupt_staged_revision"
    repository.discard_staged(artifact.payload_ref)
    healthy = repository.stage(_snapshot())
    assert repository.get_staged(healthy.payload_ref) == healthy
