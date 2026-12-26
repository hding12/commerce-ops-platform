"""S2-03B ProductCoreRevisionAdapter 定向测试（先写后实现）。

覆盖：

- commerce-ops 对 product-core/tool-src 的**显式 pyproject 直接依赖**（无
  sys.path 拼接 / shell / HTTP / 复制模型）；适配器源码不含旁路导入。
- 构造注入 RevisionSnapshotRepository 门禁（None / 缺方法对象一律拒绝）。
- make_snapshot 使用 product-core ``encode_product_revision`` 的 canonical
  product.json / media-manifest 字节构造 commerce-ops RevisionSnapshot；
  product_key 必须来自 Product（含 legacy 带空格 key 原样保留），revision_id
  由调用方显式提供；坏类型 / 坏 revision_id 安全拒绝且不回显输入。
- plan/stage/promote/discard_staged/get 只委托既有两阶段语义（fake repository
  精确委托 + 调用记录）；同内容幂等；异内容冲突透传；缺失 get 返回 None。
- 真实 RevisionFileRepository + 临时数据根（tmp_path）两阶段文件集成：往返、
  缺失 None、坏 manifest / 非 canonical product 在 get decode 路径 fail-closed
  （不回显文档正文）。

只使用显式临时数据根；不读取、不修改正式 workspace / secrets / state / logs。
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path

import pytest

from core.v2 import (
    DEFAULT_KEY,
    InvalidArgumentError as CoreInvalidArgumentError,
    MediaRef,
    Product,
    Style,
    Variant,
    VariantDims,
    product_to_json,
)
from runtime.v2_product_store import encode_product_revision

from commerce_ops.adapters.product_core.revision_adapter import (
    ProductCoreRevisionAdapter,
)
from commerce_ops.application.contracts import (
    ConflictError,
    InvalidArgumentError,
    NotFoundError,
    RevisionSnapshot,
    RevisionSnapshotRepository,
    StagedRevisionArtifact,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.files import RevisionFileRepository
from commerce_ops.infrastructure.paths import DataPaths

# 适配器源码禁止出现的旁路/副作用 token（防止 sys.path hack / shell / HTTP / 环境依赖）。
BANNED_SOURCE_TOKENS = (
    "sys.path",
    "import sys",
    "subprocess",
    "os.environ",
    "http",
    "urllib",
    "requests",
    "socket",
    "shell=True",
    "PYTHONPATH",
)


def sha_tag(tag: int) -> str:
    """可排序唯一小写 sha256（tag 0..9 → '01..09' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def canonical_dumps(doc: object) -> str:
    """与 codec 冻结格式一致的 canonical JSON 文本（测试独立拼装）。"""
    return json.dumps(doc, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def make_product(name: str = "Mallas deportivas Ñandú") -> Product:
    """跨变体媒体复用商品（构造方式与 product-core 冻结测试同款 core.v2 API）。"""
    return Product(
        product_id="p-1",
        product_key="mallas-deporte",
        product_type_key="leggings",
        adapter_version="1",
        name=name,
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
                              )),
                          Variant(
                              variant_id="v-12", variant_key="verde",
                              dimensions=VariantDims(color="verde", size="l"),
                              detail_media_refs=(
                                  MediaRef(sha_tag(1), "detalle-a.jpg"),
                                  MediaRef(sha_tag(3), None),
                              )),
                      ),),),
    )


def legacy_product() -> Product:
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


def payload_ref_for(snapshot: RevisionSnapshot) -> str:
    """与真实仓库一致的确定性 opaque payload_ref（stage- + sha256(身份)）。"""
    identity = snapshot.product_key + "\x00" + snapshot.revision_id
    return "stage-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def artifact_for(snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
    return StagedRevisionArtifact(
        payload_ref=payload_ref_for(snapshot),
        product_key=snapshot.product_key,
        revision_id=snapshot.revision_id,
        product_sha256=hashlib.sha256(snapshot.product_json).hexdigest(),
        media_manifest_sha256=hashlib.sha256(
            snapshot.media_manifest_json).hexdigest(),
    )


def _content_matches(snapshot: RevisionSnapshot,
                     artifact: StagedRevisionArtifact) -> bool:
    return (hashlib.sha256(snapshot.product_json).hexdigest()
            == artifact.product_sha256
            and hashlib.sha256(snapshot.media_manifest_json).hexdigest()
            == artifact.media_manifest_sha256)


class MemoryRevisionRepository:
    """In-memory RevisionSnapshotRepository（忠实最小两阶段语义 + 调用记录）。

    只实现 ``contracts/files.py`` 冻结的 Port 语义：plan 零副作用确定性派生
    artifact；stage 同内容幂等 / 同 key 异内容冲突；promote 同内容幂等 /
    异内容冲突 / 暂存缺失 NotFound；discard_staged 幂等；get_staged/get
    不存在返回 None。所有错误为 commerce-ops 既有安全错误（不回显内容正文）。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self._staged: dict[str, tuple[StagedRevisionArtifact,
                                      RevisionSnapshot]] = {}
        self._authoritative: dict[tuple[str, str], RevisionSnapshot] = {}

    def _record(self, method: str, args: tuple[object, ...]) -> None:
        self.calls.append((method, args))

    def plan(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        self._record("plan", (snapshot,))
        return artifact_for(snapshot)

    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        self._record("stage", (snapshot,))
        artifact = artifact_for(snapshot)
        existing = self._staged.get(artifact.payload_ref)
        if existing is not None and not _content_matches(
                existing[1], artifact):
            raise ConflictError(
                "a staged revision with different content already exists "
                "for this product identity",
                details={"reason": "staged_conflict"})
        self._staged[artifact.payload_ref] = (artifact, snapshot)
        return artifact

    def get_staged(self, payload_ref: str) -> StagedRevisionArtifact | None:
        self._record("get_staged", (payload_ref,))
        existing = self._staged.get(payload_ref)
        return None if existing is None else existing[0]

    def promote(self, artifact: StagedRevisionArtifact) -> None:
        self._record("promote", (artifact,))
        staged = self._staged.get(artifact.payload_ref)
        if staged is None:
            raise NotFoundError(
                "staged revision content is missing",
                details={"reason": "staged_missing"})
        identity = (artifact.product_key, artifact.revision_id)
        existing = self._authoritative.get(identity)
        if existing is not None and not _content_matches(existing, artifact):
            raise ConflictError(
                "an authoritative revision with different content already "
                "exists for this product identity",
                details={"reason": "promoted_conflict"})
        self._authoritative[identity] = staged[1]

    def discard_staged(self, payload_ref: str) -> None:
        self._record("discard_staged", (payload_ref,))
        self._staged.pop(payload_ref, None)

    def get(self, product_key: str,
            revision_id: str) -> RevisionSnapshot | None:
        self._record("get", (product_key, revision_id))
        return self._authoritative.get((product_key, revision_id))


class _IncompleteRepository:
    """缺多个 Port 方法的对象：不满足 RevisionSnapshotRepository Protocol。"""

    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        raise NotImplementedError("must not be called")

    def get(self, product_key: str,
            revision_id: str) -> RevisionSnapshot | None:
        return None


def _real_repo(tmp_path) -> tuple[DataPaths, RevisionFileRepository]:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        secrets_root=str(tmp_path / "secrets"),
    )
    paths = DataPaths(config)
    paths.initialize()
    return paths, RevisionFileRepository(paths)


def _rendered(exc: BaseException) -> str:
    public = exc.to_public() if hasattr(exc, "to_public") else {}
    return " ".join((str(exc), json.dumps(public)))


# --------------------------------------------------------------------------
# 依赖形态 / 纯度 / 表面
# --------------------------------------------------------------------------


def test_pyproject_declares_direct_product_core_dependency() -> None:
    """pyproject 显式声明已批准直接依赖（path source，非 sys.path hack）。"""
    import tomllib

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with pyproject.open("rb") as handle:
        data = tomllib.load(handle)
    # 精确冻结当前已批准的直接依赖等值列表且顺序与 pyproject 一致，不放宽成
    # 任意依赖均可。含四个本地包依赖：product-core / product-ingest（S2-03B /
    # S3-04A）加 S6-03D 的 Mercado/Paris 独立渠道 v2 Adapter 包。
    assert data["project"]["dependencies"] == [
        "product-core",
        "product-ingest",
        "mercado-ops",
        "paris-ops",
        "fastapi",
        "jinja2",
        "uvicorn",
        "python-multipart>=0.0.9",
        # S4-02D1：infrastructure.media.image_probe 显式直接依赖 Pillow（白名单
        # JPEG/PNG/WEBP 解码）；与 pyproject 已批准直接依赖保持一致。
        "pillow>=10.0",
        # 141d7134 接入商品 MCP 时锁定的服务端直接依赖。
        "fastmcp-slim[server]==3.4.16",
    ]
    # 四个本地 path source 精确锁定：product-core → product-core/tool-src、
    # product-ingest → ../product-ingest、mercado-ops → ../mercado-ops/tool-src、
    # paris-ops → ../paris-ops/tool-src。不得混入其它 source 或改走 HTTP/git。
    sources = data["tool"]["uv"]["sources"]
    assert set(sources) == {
        "product-core",
        "product-ingest",
        "mercado-ops",
        "paris-ops",
    }
    assert sources["product-core"] == {"path": "../product-core/tool-src"}
    assert sources["product-ingest"] == {"path": "../product-ingest"}
    assert sources["mercado-ops"] == {"path": "../mercado-ops/tool-src"}
    assert sources["paris-ops"] == {"path": "../paris-ops/tool-src"}


def test_adapter_resolves_installed_product_core_distribution() -> None:
    dist = importlib.metadata.distribution("product-core")
    assert dist.version == "0.1.0"
    import runtime.v2_product_store as store
    # 模块经已安装发行版解析（venv site-packages），不是影子源树。
    module_path = Path(store.__file__).resolve()
    assert "tool-src" not in module_path.parts
    # 没有 sys.path 条目指向 product-core 源树（无 sys.path hack）。
    assert not any(
        "product-core" in entry and "tool-src" in entry
        for entry in sys.path)


def test_adapter_import_loads_no_side_channel_modules() -> None:
    """适配器导入链在隔离 Python 子进程中采集 import 前后模块差集。

    全量 pytest 收集期间其它测试文件可能已把 PIL/socket/… 导入当前进程，
    进程内 ``sys.modules`` 差集测试会因此产生**顺序污染**（假失败）。这里
    在一个干净子进程里先快照 sys.modules，再只触发适配器及其依赖模块的导入，
    用差集判定是否意外加载禁用旁路模块。子进程失败 / 非 JSON 输出 / 发现
    禁用模块都必须在父进程明确失败。
    """
    probe = (
        "import json, sys\n"
        "before = set(sys.modules)\n"
        "import core.v2\n"
        "import runtime.v2_product_store\n"
        "import commerce_ops.adapters.product_core.revision_adapter\n"
        "import commerce_ops.application.contracts\n"
        "import commerce_ops.config\n"
        "import commerce_ops.infrastructure.files\n"
        "import commerce_ops.infrastructure.paths\n"
        "print(json.dumps({'loaded': sorted(set(sys.modules) - before)}))\n"
    )
    cwd = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True, text=True, cwd=cwd)
    if result.returncode != 0:
        pytest.fail(
            "adapter import purity probe subprocess failed "
            f"(exit {result.returncode}): {result.stderr.strip()}")
    try:
        payload = json.loads(result.stdout.strip())
    except (json.JSONDecodeError, ValueError) as exc:
        pytest.fail(
            f"adapter import purity probe returned non-JSON stdout: {exc!r}")
    loaded = payload.get("loaded")
    if not isinstance(loaded, list):
        pytest.fail(
            "adapter import purity probe JSON missing 'loaded' module list")
    # 真正会开启外部侧信道的根：网络客户端（socket/HTTP/mail/ftp/xmlrpc）、
    # 进程创建/底层 (subprocess/pty/ctypes)、第三方成像 (PIL) 与本地 DB (sqlite3)。
    # 注意：标准库 ``urllib.parse``（随 pathlib 载入，纯 URL 解析，不开 socket）与
    # ``shutil``（随 tempfile 载入，纯文件系统）**不是**侧信道，不得误报——旧版以
    # 顶层根名一刀切会在正确的隔离测试里把这两项判为禁用。
    banned_roots = {
        "PIL", "socket", "subprocess", "pty", "ctypes", "sqlite3",
        "requests", "aiohttp", "httpx",
        "ftplib", "imaplib", "poplib", "smtplib", "telnetlib", "xmlrpc",
    }
    banned_dotted = {"http.client", "http.server", "urllib.request",
                     "urllib.error", "urllib.response"}

    def _is_side_channel(name: str) -> bool:
        if name.split(".")[0] in banned_roots:
            return True
        return any(name == dot or name.startswith(dot + ".")
                   for dot in banned_dotted)

    unexpected = sorted(name for name in loaded if _is_side_channel(name))
    assert unexpected == [], (
        "adapter import chain loaded side-channel modules in isolated "
        f"process: {unexpected}")


def test_adapter_source_has_no_side_channel_or_path_tokens() -> None:
    import commerce_ops.adapters.product_core.revision_adapter as module
    source = Path(module.__file__).read_text(encoding="utf-8")
    for token in BANNED_SOURCE_TOKENS:
        assert token not in source, f"banned token in adapter source: {token}"


def test_adapter_requires_repository_injection() -> None:
    for bad in (None, object(), _IncompleteRepository()):
        with pytest.raises(InvalidArgumentError) as exc:
            ProductCoreRevisionAdapter(bad)  # type: ignore[arg-type]
        assert exc.value.public_code == "invalid_argument"
        assert exc.value.details["reason"] == "invalid_repository"


def test_adapter_accepts_protocol_conforming_repository() -> None:
    repository = MemoryRevisionRepository()
    assert isinstance(repository, RevisionSnapshotRepository)
    adapter = ProductCoreRevisionAdapter(repository)
    assert adapter is not None


# --------------------------------------------------------------------------
# make_snapshot：canonical 字节 / product_key 来源 / revision_id 显式
# --------------------------------------------------------------------------


def test_make_snapshot_uses_core_encoder_canonical_bytes() -> None:
    product = make_product()
    adapter = ProductCoreRevisionAdapter(MemoryRevisionRepository())
    snapshot = adapter.make_snapshot(product, "rev-0001")
    content = encode_product_revision(product)
    assert snapshot.product_key == product.product_key
    assert snapshot.revision_id == "rev-0001"
    assert snapshot.product_json == content.product_json
    assert snapshot.media_manifest_json == content.media_manifest_json
    assert snapshot.product_json == product_to_json(product).encode("utf-8")
    assert snapshot.product_sha256 == hashlib.sha256(
        content.product_json).hexdigest()
    assert snapshot.media_manifest_sha256 == hashlib.sha256(
        content.media_manifest_json).hexdigest()
    assert isinstance(snapshot, RevisionSnapshot)


def test_make_snapshot_no_media_and_legacy_product_key() -> None:
    adapter = ProductCoreRevisionAdapter(MemoryRevisionRepository())
    for product in (make_product(), legacy_product()):
        snapshot = adapter.make_snapshot(product, "rev-1")
        # product_key 必须来自 Product（legacy 空格/括号 key 原样保留，无覆盖参数）。
        assert snapshot.product_key == product.product_key
        assert snapshot.revision_id == "rev-1"
        assert snapshot.product_json.startswith(b"{")
        assert snapshot.media_manifest_json.startswith(b"{")


def test_make_snapshot_rejects_non_product_without_echo() -> None:
    adapter = ProductCoreRevisionAdapter(MemoryRevisionRepository())
    for bad in (None, "product", b"bytes", 42, ["x"], {"product_key": "p"}):
        with pytest.raises(InvalidArgumentError) as exc:
            adapter.make_snapshot(bad, "rev-0001")  # type: ignore[arg-type]
        assert exc.value.public_code == "invalid_argument"
        assert exc.value.details["field"] == "product"
        assert exc.value.details["reason"] == "invalid_type"
        assert "0x" not in _rendered(exc.value)


def test_make_snapshot_rejects_bad_revision_id_without_echo() -> None:
    adapter = ProductCoreRevisionAdapter(MemoryRevisionRepository())
    product = make_product()
    for bad_rev in ("", "   ", "rev\x01x"):
        with pytest.raises(InvalidArgumentError) as exc:
            adapter.make_snapshot(product, bad_rev)
        assert exc.value.details["field"] == "revision_id"
        assert exc.value.details["reason"] in ("empty",
                                               "control_characters")


# --------------------------------------------------------------------------
# fake repository 精确委托
# --------------------------------------------------------------------------


def test_plan_stage_delegate_exactly_and_share_artifact() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    product = make_product()
    snapshot = adapter.make_snapshot(product, "rev-0001")
    planned = adapter.plan(snapshot)
    assert repository.calls == [("plan", (snapshot,))]
    assert planned == adapter.stage(snapshot)
    assert repository.calls[-1] == ("stage", (snapshot,))
    # stage 复用 plan 的同一 artifact 规则。
    assert repository.stage(snapshot) == planned
    assert repository.calls[-1] == ("stage", (snapshot,))
    assert isinstance(planned, StagedRevisionArtifact)
    assert planned.payload_ref.startswith("stage-")
    assert planned.product_key == "mallas-deporte"
    assert planned.revision_id == "rev-0001"


def test_promote_discard_delegate_exactly() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    snapshot = adapter.make_snapshot(make_product(), "rev-0001")
    artifact = adapter.stage(snapshot)
    repository.calls.clear()
    adapter.promote(artifact)
    assert repository.calls == [("promote", (artifact,))]
    adapter.discard_staged(artifact.payload_ref)
    assert repository.calls == [("promote", (artifact,)),
                                ("discard_staged", (artifact.payload_ref,))]
    # discard 幂等：再次丢弃不报错，暂存已清理。
    adapter.discard_staged(artifact.payload_ref)
    assert repository.get_staged(artifact.payload_ref) is None


def test_get_delegates_and_decodes_product() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    product = make_product()
    snapshot = adapter.make_snapshot(product, "rev-0001")
    artifact = adapter.stage(snapshot)
    adapter.promote(artifact)
    repository.calls.clear()
    restored = adapter.get(product.product_key, "rev-0001")
    assert repository.calls == [("get", ("mallas-deporte", "rev-0001"))]
    assert restored is not None
    assert isinstance(restored, Product)
    assert product_to_json(restored) == product_to_json(product)


def test_get_missing_returns_none() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    assert adapter.get("no-such-product", "rev-9999") is None


def test_promote_missing_staged_notfound_passthrough() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    snapshot = adapter.make_snapshot(make_product(), "rev-0001")
    artifact = adapter.plan(snapshot)  # 只 plan，不 stage
    with pytest.raises(NotFoundError) as exc:
        adapter.promote(artifact)
    assert exc.value.public_code == "not_found"


def test_stage_same_content_idempotent() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    snapshot = adapter.make_snapshot(make_product(), "rev-0001")
    first = adapter.stage(snapshot)
    second = adapter.stage(snapshot)
    assert first == second
    assert len(repository.calls) == 2
    assert repository.get_staged(first.payload_ref) == first


def test_stage_different_content_same_identity_conflicts_passthrough() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    v1 = adapter.make_snapshot(make_product("Mallas deportivas Ñandú"),
                               "rev-0001")
    v2 = adapter.make_snapshot(make_product("Mallas deportivas Zorro"),
                               "rev-0001")
    adapter.stage(v1)
    with pytest.raises(ConflictError) as exc:
        adapter.stage(v2)
    assert exc.value.public_code == "conflict"
    assert "Zorro" not in _rendered(exc.value)
    assert "Ñandú" not in _rendered(exc.value)
    # 冲突后原暂存内容保持；清理后可重试成功。
    adapter.discard_staged(payload_ref_for(v1))
    staged_again = adapter.stage(v2)
    assert staged_again.payload_ref == payload_ref_for(v2)


def test_promote_roundtrip_and_same_content_idempotent() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    product = make_product()
    snapshot = adapter.make_snapshot(product, "rev-0001")
    artifact = adapter.stage(snapshot)
    adapter.promote(artifact)
    # promote 幂等同内容：再次 promote 不报错。
    adapter.promote(artifact)
    restored = adapter.get(product.product_key, "rev-0001")
    assert restored is not None
    assert product_to_json(restored) == product_to_json(product)


# --------------------------------------------------------------------------
# 真实 RevisionFileRepository + 临时数据根文件集成
# --------------------------------------------------------------------------


def test_real_repo_two_phase_roundtrip_via_adapter(tmp_path) -> None:
    _, repository = _real_repo(tmp_path)
    adapter = ProductCoreRevisionAdapter(repository)
    product = make_product()
    snapshot = adapter.make_snapshot(product, "rev-0001")
    artifact = adapter.plan(snapshot)
    assert adapter.stage(snapshot) == artifact
    adapter.promote(artifact)
    restored = adapter.get(product.product_key, "rev-0001")
    assert restored is not None
    assert product_to_json(restored) == product_to_json(product)
    # 第二 revision（同商品新 revision）不冲突。
    artifact2 = adapter.stage(
        adapter.make_snapshot(product, "rev-0002"))
    adapter.promote(artifact2)
    both = adapter.get(product.product_key, "rev-0001")
    assert both is not None
    assert product_to_json(both) == product_to_json(product)
    # 清理暂存（幂等）。
    adapter.discard_staged(artifact.payload_ref)
    adapter.discard_staged(artifact2.payload_ref)
    assert repository.get_staged(artifact.payload_ref) is None
    assert repository.get_staged(artifact2.payload_ref) is None


def test_real_repo_get_missing_returns_none(tmp_path) -> None:
    _, repository = _real_repo(tmp_path)
    adapter = ProductCoreRevisionAdapter(repository)
    assert adapter.get("mallas-deporte", "rev-0001") is None


def test_real_repo_stage_conflict_passthrough(tmp_path) -> None:
    _, repository = _real_repo(tmp_path)
    adapter = ProductCoreRevisionAdapter(repository)
    v1 = adapter.make_snapshot(make_product("Mallas deportivas Ñandú"),
                               "rev-0001")
    v2 = adapter.make_snapshot(make_product("Mallas deportivas Zorro"),
                               "rev-0001")
    adapter.stage(v1)
    with pytest.raises(ConflictError) as exc:
        adapter.stage(v2)
    assert exc.value.public_code == "conflict"
    assert "Zorro" not in _rendered(exc.value)


def test_real_repo_get_decodes_only_valid_documents(tmp_path) -> None:
    """坏 manifest（product_key mismatch）在 get decode 路径 fail-closed。"""
    _, repository = _real_repo(tmp_path)
    adapter = ProductCoreRevisionAdapter(repository)
    product = make_product()
    content = encode_product_revision(product)
    manifest_doc = json.loads(content.media_manifest_json)
    manifest_doc["product_key"] = "FRAUD-key"
    tampered_manifest = canonical_dumps(manifest_doc).encode("utf-8")
    snapshot = RevisionSnapshot(
        product_key=product.product_key,
        revision_id="rev-bad",
        product_json=content.product_json,
        media_manifest_json=tampered_manifest,
    )
    artifact = adapter.stage(snapshot)
    adapter.promote(artifact)
    with pytest.raises(CoreInvalidArgumentError) as exc:
        adapter.get(product.product_key, "rev-bad")
    assert exc.value.field == "media_manifest_json"
    assert exc.value.details["reason"] == "product_key_mismatch"
    assert "FRAUD" not in _rendered(exc.value)
    assert "mallas-deporte" not in _rendered(exc.value)


def test_real_repo_get_rejects_non_canonical_product_doc(tmp_path) -> None:
    """非 canonical product 文档（追加换行）在 get decode 路径 fail-closed。"""
    _, repository = _real_repo(tmp_path)
    adapter = ProductCoreRevisionAdapter(repository)
    product = make_product()
    content = encode_product_revision(product)
    snapshot = RevisionSnapshot(
        product_key=product.product_key,
        revision_id="rev-bad2",
        product_json=content.product_json + b"\n",
        media_manifest_json=content.media_manifest_json,
    )
    artifact = adapter.stage(snapshot)
    adapter.promote(artifact)
    with pytest.raises(CoreInvalidArgumentError) as exc:
        adapter.get(product.product_key, "rev-bad2")
    assert exc.value.field == "product_json"
    assert exc.value.details["reason"] == "non_canonical"
    assert "rev-bad2" not in _rendered(exc.value)
