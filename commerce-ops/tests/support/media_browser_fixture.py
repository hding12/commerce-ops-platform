"""S4-03C 商品图片管理 Web 合成 fixture（仅供测试 / 真实浏览器验收）。

本模块把「商品图片管理」页（media 页面壳 + Gallery / 详情图 / Hero 版本 /
工作区五个媒体 API）装配成可运行的 FastAPI 应用。**全部状态在内存中**：不读取
``COMMERCE_OPS_DATA_ROOT`` / ``COMMERCE_OPS_SECRETS_ROOT``，不使用正式数据根、
真实凭证、真实媒体或生产模型；图片为确定性合成 bytes（Pillow 生成、可解码），
商品内容使用合成西语，界面仍为中文。

装配原则（与既有 Intake 浏览器 fixture 同一纪律，media 页面/API/DTO 合同见
S4-02/S4-03）：

- **Web 层一律使用正式合入的真实代码**：``create_app``（S4-03C 起媒体页面
  router 与五个媒体 API Router 绑定同一整组开关）+ media 页面 + 全部冻结
  ``web.api.media_*`` Router。fixture 只注入 ``MediaApiServices`` 六字段的受控
  实现，不复制 Web 路由或生产 Application 代码。
- **查询/写语义尽量复用真实 Application 服务**（``GalleryUploadService`` /
  ``GalleryQueryService`` / ``HeroQueryService`` / ``HeroMutationService``）并
  在 **Port / Repository 边界**注入内存 fake（内存 Gallery/Blob/Product 存在性、
  内存 Hero 版本存储与原子提交、确定性图片 probe、固定时钟、放行维护门禁）。
- **详情图（detail）fixture 服务**：生产 ``DetailMediaService`` 绑定文件式
  Revision Adapter（source Revision 读取 / Snapshot / MutationExecutor），fixture
  无法在内存复刻该链路；故以**受控最小实现**提供相同命令/返回 DTO
  （``DetailMediaCommand`` → ``DetailMediaResult``），在其内存模型中完成
  move / replace_at / set_ordered / apply_source_to_all，每次写推进 Revision
  编号并返回新 Revision 身份，刷新（重新 query 工作区）可观察持久化后的内存
  状态；幂等键 + 载荷指纹与 source Revision CAS 语义与生产同方向。
- **工作区（workspace）fixture 服务**：生产 ``MediaWorkspaceQueryService`` 绑定
  Revision 元数据存储与 product-core 解码 Port；fixture 以受控实现把内存商品
  状态投影为冻结 ``MediaWorkspaceView`` DTO（不复制生产投影规则之外的业务）。

fixture 只监听回环；身份由 ``demo_identity`` 包装在回环 peer 且缺少
``X-Authenticated-User`` 时注入演示 actor（viewer alice / editor bob /
admin dana）；非回环 peer 不做任何注入，仍走安全门禁 fail-closed。
``allowed_hosts`` / Origin / CSRF 支持带端口的真实浏览器同源写请求（同时提供
裸回环 hostname 与 ``host:port`` 两项），但不放松生产门禁（peer 仍只信回环）。

fixture 专用只读/控制端点（**只**经 ``build_fixture_app`` 挂载，绝不进入正式
``create_app``）：

- ``POST /api/v1/fixture/fail-next-detail``：单次武装「下一次详情写注入失败」，
  受身份 / CSRF / Idempotency-Key 门禁保护；用于真实浏览器验证乐观排序失败
  完整回滚（失败后内存状态零变化，且自动解除武装，后续写恢复正常）。

启动入口（真实浏览器验收）：

.. code-block:: console

    uv run --project commerce-ops python \\
        commerce-ops/tests/support/media_browser_fixture.py --port 8878

然后浏览器打开 ``http://127.0.0.1:8878/products/calzas-rojas/media/gallery``
（demo 身份缺省 bob=editor）。

测试使用（低层，不启动真实网络；全部合成数据）：

.. code-block:: python

    from support.media_browser_fixture import build_fixture_composition
    composition = build_fixture_composition()
    bundle = composition.bundle()
    # bundle.gallery_upload.upload(...) / bundle.hero_mutation.execute(...) ...
    app = build_fixture_app(composition)   # TestClient 可用
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Sequence

from fastapi import APIRouter, Depends, Response
from PIL import Image

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    MutationStatus,
    NotFoundError,
    PermissionDeniedError,
    Role,
    Source,
    ValidationFailedError,
)
from commerce_ops.application.contracts.capabilities import capabilities_for_role
from commerce_ops.application.media.assets import ProductGalleryAsset
from commerce_ops.application.media.detail_service import (
    DetailMediaAction,
    DetailMediaApplyStatus,
    DetailMediaCommand,
    DetailMediaResult,
)
from commerce_ops.application.media.gallery_service import (
    GalleryImageFacts,
    GalleryRegistrationRequest,
    GalleryRegistrationResult,
    GalleryQueryService,
    GalleryUploadService,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.media.hero_query_service import HeroQueryService
from commerce_ops.application.media.hero_service import (
    HeroMutationRequest,
    HeroMutationReplayRequest,
    HeroMutationService,
    HeroSubmitResult,
)
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceMediaView,
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
)
from commerce_ops.application.product.hero import HeroVersionBinding
from commerce_ops.web import FixedUserAccessResolver, create_app
from commerce_ops.web.deps import require_capability

# ---------------------------------------------------------------------------
# 冻结合成常量（全部为明确标注的合成值；不含真实店铺 / 凭证 / 生产数据）
# ---------------------------------------------------------------------------

#: 演示 Product（商品内容为合成西语；界面仍为中文）。
FIXTURE_PRODUCT_KEY = "calzas-rojas"
FIXTURE_PRODUCT_NAME = "Calzas rojas de compresión"
FIXTURE_PRODUCT_TYPE_KEY = "calzas-deportivas"
FIXTURE_PRODUCT_STATUS = "active"

#: 演示用户（viewer alice / editor bob / admin dana）。
DEMO_USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "dana": Role.ADMIN,
}

#: 合成 CSRF secret（仅本 fixture 进程内有效）。
FIXTURE_CSRF_SECRET = "s4-03c-media-browser-fixture-secret-0123456789abcdef"

#: fixture 服务只允许监听回环地址（拒绝 0.0.0.0 / localhost / 主机名等；fail-closed）。
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})

#: 初始 Revision 身份（seed 商品）。
SEED_REVISION_ID = "rev-1000"
SEED_REVISION_NUMBER = 1

#: Hero 版本名（V2 10.3：仅 Unicode 字母/数字/'-'/'_'，无空白，1–60）。
SEED_READY_VERSION_ID = "hero-venta-invierno"
SEED_READY_VERSION_NAME = "Venta-Invierno-2026"

#: 合成 seed 时刻基（UTC；确定、与真实时间无关）。
_BASE_AT = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)


def _at(offset_seconds: int) -> datetime:
    """基时刻 + 确定偏移（timezone-aware UTC）。"""
    return _BASE_AT + timedelta(seconds=offset_seconds)


def validate_loopback_host(host: object) -> str:
    """校验监听地址**只允许回环**（``127.0.0.1`` / ``::1``）。

    任何其它 host（含 ``0.0.0.0``、``localhost``、主机名）在启动前抛
    ``ValueError`` fail-closed —— fixture 承诺只监听回环，绝不绑定公网接口。
    """
    if not isinstance(host, str) or host.strip() not in LOOPBACK_HOSTS:
        raise ValueError(
            "the fixture server host must be loopback-only (127.0.0.1 or ::1)"
        )
    return host.strip()


# ---------------------------------------------------------------------------
# 确定性合成图片（Pillow 生成；内容可解码；格式受控）
# ---------------------------------------------------------------------------

#: 合成色板（RGB；按素材序号循环取色，彼此可区分）。
_SEED_PALETTE: tuple[tuple[int, int, int], ...] = (
    (26, 54, 93),
    (13, 148, 136),
    (76, 29, 149),
    (190, 18, 60),
    (30, 64, 175),
    (217, 119, 6),
    (16, 185, 129),
    (99, 102, 241),
    (147, 51, 234),
    (234, 88, 12),
    (14, 116, 144),
    (5, 150, 105),
    (79, 70, 229),
    (219, 39, 119),
)

#: 合成尺寸循环（全部竖图 / 方图；最小边 >= 1000，满足 Gallery 录入门槛）。
_SEED_SIZES: tuple[tuple[int, int], ...] = (
    (1000, 1200),
    (1024, 1280),
    (1080, 1350),
    (960, 1200),
    (1100, 1375),
    (1120, 1400),
    (1000, 1250),
    (1040, 1300),
)


def make_synthetic_png_bytes(
    *, width: int, height: int, rgb: tuple[int, int, int],
) -> bytes:
    """生成一张确定性的 RGB PNG（Pillow；内存 bytes；无文件副作用）。

    内容为纯色（合成演示用）；bytes 只在内存传递，不落盘。生成失败（参数非法）
    抛 ``ValueError``（fixture 内部编码错误，不属业务路径）。
    """
    if not isinstance(width, int) or not isinstance(height, int) \
            or width <= 0 or height <= 0:
        raise ValueError("synthetic image size must be positive")
    if len(rgb) != 3 or any(not isinstance(channel, int) or not 0 <= channel <= 255
                            for channel in rgb):
        raise ValueError("synthetic image rgb must be three 0-255 integers")
    image = Image.new("RGB", (width, height), tuple(rgb))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def probe_image_bytes(content: bytes) -> GalleryImageFacts:
    """解码给定 bytes → 稳定图片事实（受控 fake probe；对应 S4-02D1 probe Port）。

    用 Pillow 真实解码（确定性）：只接受 PNG/JPEG/WEBP 三白名单格式，返回稳定
    小写格式代码与像素尺寸；**解码失败 / 非白名单格式**抛稳定
    ``ValidationFailedError``（不回显内容/文件名/格式细节）。fixture 不复制
    生产 infrastructure probe 实现，只在本合成边界复刻「可解码 + 白名单 + 稳定
    事实」语义。
    """
    if not isinstance(content, bytes) or not content:
        raise ValidationFailedError(
            "uploaded media must be decodable image bytes",
            details={"field": "content", "reason": "undecodable_image"},
        )
    try:
        image = Image.open(io.BytesIO(content))
        image.load()
    except Exception as exc:  # noqa: BLE001 - 解码失败统一为稳定错误
        raise ValidationFailedError(
            "uploaded media must be a decodable image",
            details={"field": "content", "reason": "undecodable_image"},
        ) from exc
    fmt = (image.format or "").upper()
    width, height = image.size
    if fmt not in ("PNG", "JPEG", "WEBP"):
        raise ValidationFailedError(
            "uploaded media format is not supported",
            details={"field": "content", "reason": "unsupported_image_format"},
        )
    return GalleryImageFacts(
        image_format=fmt.lower(),
        width=int(width),
        height=int(height),
    )


def decode_synthetic_png(content: bytes) -> tuple[int, int]:
    """把 fixture 合成的 PNG bytes 完整解码为 (width, height)（测试可解码性用）。

    与 ``probe_image_bytes`` 同一 Pillow 解码路径；任何损坏内容抛
    ``ValidationFailedError``。
    """
    if not isinstance(content, bytes) or not content:
        raise ValidationFailedError(
            "synthetic image bytes must not be empty",
            details={"field": "content", "reason": "undecodable_image"},
        )
    try:
        with Image.open(io.BytesIO(content)) as image:
            image.load()
            return (int(image.size[0]), int(image.size[1]))
    except Exception as exc:  # noqa: BLE001
        raise ValidationFailedError(
            "synthetic image bytes are not decodable",
            details={"field": "content", "reason": "undecodable_image"},
        ) from exc


# ---------------------------------------------------------------------------
# 纯 helper（内存；确定性）
# ---------------------------------------------------------------------------


def _canon(value: object) -> str:
    """稳定紧凑键排序 JSON（指纹 / 幂等判定共用）。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _static_error(
    message: str, *, field: str, reason: str,
) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason，不回显输入）。"""
    return InvalidArgumentError(message, details={"field": field,
                                                  "reason": reason})


class FixtureClock:
    """单调确定性时钟（timezone-aware UTC；每次 ``now()`` 前进固定步长）。"""

    __slots__ = ("_at", "_step")

    def __init__(self, *, start: datetime | None = None,
                 step_seconds: int = 1) -> None:
        self._at = start if start is not None else _at(0)
        self._step = step_seconds

    def now(self) -> datetime:
        current = self._at
        self._at = current + timedelta(seconds=self._step)
        return current


class FixtureWriteGate:
    """维护只读门禁等价 Port（fixture 不持久化运行模式 → 恒放行）。

    仍校验 ``require_write_allowed(context, operation)`` 的调用形状（context 必须
    是 ``ExecutionContext``），与生产消费面一致；fixture 无 MAINTENANCE_READ_ONLY
    持久状态，故不拦截。角色/能力门禁由各 Application 服务自身判定。
    """

    def require_write_allowed(self, context: ExecutionContext,
                              operation: str) -> None:
        if not isinstance(context, ExecutionContext):
            raise _static_error("context must be an ExecutionContext",
                                field="context", reason="request_invalid")


# ---------------------------------------------------------------------------
# 内存商品 / 变体 / 详情图状态
# ---------------------------------------------------------------------------


@dataclass
class FixtureVariant:
    """内存 Variant：身份、尺寸（color/size）、内部状态与**有序详情图 sha**。"""

    variant_id: str
    variant_key: str
    color: str | None = None
    size: str | None = None
    status: str = "active"
    detail_shas: list[str] = field(default_factory=list)


@dataclass
class FixtureStyle:
    """内存 Style：身份 / 西语名称 / 状态 / 变体列表。"""

    style_id: str
    style_key: str
    name: str
    status: str = "active"
    variants: list[FixtureVariant] = field(default_factory=list)


@dataclass
class FixtureProduct:
    """内存 Product：身份栏事实 + 款式树 + 当前（最新）Revision 身份。"""

    product_key: str
    product_name: str
    product_status: str
    product_type_key: str
    revision_id: str
    revision_number: int
    styles: list[FixtureStyle] = field(default_factory=list)

    def all_variants(self) -> list[FixtureVariant]:
        return [variant for style in self.styles for variant in style.variants]

    def find_variant(self, variant_id: str) -> FixtureVariant | None:
        for variant in self.all_variants():
            if variant.variant_id == variant_id:
                return variant
        return None

    def active_variant_ids(self) -> tuple[str, ...]:
        """样式与变体均为 active 的 Variant id（升序，与工作区口径一致）。"""
        ids = [
            variant.variant_id
            for style in self.styles
            if style.status == "active"
            for variant in style.variants
            if variant.status == "active"
        ]
        return tuple(sorted(ids))


# ---------------------------------------------------------------------------
# 内存存储 fake（真实 Application 服务的注入边界）
# ---------------------------------------------------------------------------


class MemProductExistence:
    """``ProductExistenceQuery``：按内存商品是否存在回答。"""

    __slots__ = ("state",)

    def __init__(self, state: "MediaFixtureState") -> None:
        self.state = state

    def exists(self, product_key: str) -> bool:
        return self.state.products.get(product_key) is not None


class MemMediaBlobRepository:
    """内容寻址 Blob 内存库（``MediaBlobRepository`` 形状：put/get/contains）。

    按内容 SHA-256 单份存储；重复 put 幂等（返回既有 sha）；无删除。
    """

    __slots__ = ("state",)

    def __init__(self, state: "MediaFixtureState") -> None:
        self.state = state

    def put(self, blob: bytes) -> str:
        if not isinstance(blob, bytes) or not blob:
            raise _static_error("blob content must be non-empty bytes",
                                field="content", reason="request_invalid")
        digest = hashlib.sha256(blob).hexdigest()
        self.state.blobs.setdefault(digest, blob)
        return digest

    def get(self, sha256: str) -> bytes | None:
        return self.state.blobs.get(sha256)

    def contains(self, sha256: str) -> bool:
        return sha256 in self.state.blobs


class MemGalleryRepository:
    """``ProductGalleryRepository``：按 (product_key, sha256) 只增不删登记。

    同身份 + 完全相同事实 → 幂等返回既有行；同身份 + 任一事实不同 →
    ``ConflictError``（零写入）。``list`` 固定 ``created_at`` 升序、同刻按
    ``sha256`` 升序。
    """

    __slots__ = ("state",)

    def __init__(self, state: "MediaFixtureState") -> None:
        self.state = state

    def get(self, product_key: str, sha256: str) -> ProductGalleryAsset | None:
        return self.state.gallery_rows.get((product_key, sha256))

    def list(self, product_key: str) -> Sequence[ProductGalleryAsset]:
        rows = [
            asset for (key, _sha), asset in self.state.gallery_rows.items()
            if key == product_key
        ]
        rows.sort(key=lambda asset: (asset.created_at, asset.sha256))
        return tuple(rows)

    def register(self, asset: ProductGalleryAsset) -> ProductGalleryAsset:
        existing = self.state.gallery_rows.get(
            (asset.product_key, asset.sha256))
        if existing is not None:
            if _asset_facts(existing) != _asset_facts(asset):
                raise ConflictError(
                    "a gallery asset with this identifier already exists "
                    "with different facts",
                    details={"field": "sha256", "reason": "asset_conflict"},
                )
            return existing
        self.state.gallery_rows[(asset.product_key, asset.sha256)] = asset
        return asset


def _asset_facts(asset: ProductGalleryAsset) -> tuple[Any, ...]:
    """素材登记事实（幂等判定用；含 created_by，不含 created_at）。"""
    return (
        asset.product_key,
        asset.sha256,
        asset.basename,
        asset.image_format,
        asset.width,
        asset.height,
        asset.byte_size,
        asset.created_by,
    )


class FixtureHeroStore:
    """``HeroVersionRepository`` 内存实现（get/list + CAS create/save/delete）。

    遵守 repository Port 语义：``list`` 按 (created_at, hero_version_id) 升序；
    ``save`` 乐观 CAS（previous 与库存逐字段一致才写）；``create_draft`` 拒绝
    重复 version id / 同 Product 名称（不区分大小写）/ 重复来源 mutation；
    ``delete_draft`` 只删与 previous 精确一致的 DRAFT。状态迁移方向（DRAFT→
    DRAFT / DRAFT→READY / READY→ARCHIVED）由领域方法产出，本存储只做 CAS 与
    唯一性判定，不再复制状态机。
    """

    __slots__ = ("state",)

    def __init__(self, state: "MediaFixtureState") -> None:
        self.state = state

    def _rows(self) -> dict[tuple[str, str], HeroVersion]:
        return self.state.hero_rows

    def get(self, hero_version_id: str) -> HeroVersion | None:
        for (product_key, version_id), version in self._rows().items():
            if version_id == hero_version_id:
                return version
        return None

    def list(self, product_key: str) -> Sequence[HeroVersion]:
        versions = [
            version for (key, _vid), version in self._rows().items()
            if key == product_key
        ]
        versions.sort(key=lambda v: (v.created_at, v.hero_version_id))
        return tuple(versions)

    def create_draft(self, version: HeroVersion, *,
                     source_mutation_id: str) -> HeroVersion:
        if version.status is not HeroVersionStatus.DRAFT:
            raise _static_error("a created hero version must be a DRAFT",
                                field="hero_version",
                                reason="create_requires_draft")
        if (version.product_key, version.hero_version_id) in self._rows():
            raise ConflictError(
                "a hero version with this id already exists",
                details={"field": "hero_version_id",
                         "reason": "duplicate_version"},
            )
        for (key, _vid), existing in self._rows().items():
            if key != version.product_key:
                continue
            if existing.name_key == version.name_key:
                raise ConflictError(
                    "a hero version with this name already exists for the "
                    "product",
                    details={"field": "version_name",
                             "reason": "duplicate_version_name"},
                )
        if source_mutation_id in self.state.hero_source_mutations:
            raise ConflictError(
                "this source mutation already created a hero version",
                details={"field": "source_mutation_id",
                         "reason": "duplicate_source_mutation"},
            )
        self.state.hero_rows[(version.product_key,
                              version.hero_version_id)] = version
        self.state.hero_source_mutations.add(source_mutation_id)
        return version

    def save(self, previous: HeroVersion, current: HeroVersion) -> HeroVersion:
        stored = self._rows().get((current.product_key,
                                   current.hero_version_id))
        if stored is None:
            raise NotFoundError(
                "the target hero version does not exist",
                details={"field": "hero_version_id",
                         "reason": "hero_version_not_found"},
            )
        if stored != previous:
            raise ConflictError(
                "the hero version drifted from the expected snapshot",
                details={"field": "hero_version_id",
                         "reason": "version_mismatch"},
            )
        _assert_store_transition(previous, current)
        # 改名后的名称唯一性（同 Product，任一状态，不区分大小写）。
        if current.version_name != previous.version_name:
            for (key, _vid), existing in self._rows().items():
                if key == current.product_key \
                        and existing.hero_version_id != current.hero_version_id \
                        and existing.name_key == current.name_key:
                    raise ConflictError(
                        "a hero version with this name already exists for the "
                        "product",
                        details={"field": "version_name",
                                 "reason": "duplicate_version_name"},
                    )
        self._rows()[(current.product_key, current.hero_version_id)] = current
        return current

    def delete_draft(self, previous: HeroVersion) -> None:
        stored = self._rows().get((previous.product_key,
                                   previous.hero_version_id))
        if stored is None:
            raise NotFoundError(
                "the target hero version does not exist",
                details={"field": "hero_version_id",
                         "reason": "hero_version_not_found"},
            )
        if stored != previous:
            raise ConflictError(
                "the hero version drifted from the expected snapshot",
                details={"field": "hero_version_id",
                         "reason": "version_mismatch"},
            )
        if previous.status is not HeroVersionStatus.DRAFT:
            raise _static_error("only draft hero versions can be deleted",
                                field="hero_version",
                                reason="delete_requires_draft")
        del self._rows()[(previous.product_key, previous.hero_version_id)]


def _assert_store_transition(previous: HeroVersion,
                             current: HeroVersion) -> None:
    """存储层只允许 Repository Port 文档化的三种保存方向（防御 CAS 违约）。"""
    if previous.status is current.status \
            and previous.status is HeroVersionStatus.DRAFT:
        return
    if previous.status is HeroVersionStatus.DRAFT \
            and current.status is HeroVersionStatus.READY:
        if not current.bindings:
            raise InvalidArgumentError(
                "a promoted hero version must carry at least one binding",
                details={"field": "bindings",
                         "reason": "empty_bindings"},
            )
        return
    if previous.status is HeroVersionStatus.READY \
            and current.status is HeroVersionStatus.ARCHIVED:
        return
    raise InvalidArgumentError(
        "the hero version storage rejected this state transition",
        details={"field": "hero_version", "reason": "invalid_transition"},
    )


class FixtureHeroContextQuery:
    """``HeroProductContextQuery``：从内存商品状态返回当前活动上下文。"""

    __slots__ = ("state",)

    def __init__(self, state: "MediaFixtureState") -> None:
        self.state = state

    def get_context(self, product_key: str):
        product = self.state.products.get(product_key)
        if product is None:
            return None
        from commerce_ops.application.media.hero_service import (
            HeroProductContext,
        )

        return HeroProductContext(
            product_key=product.product_key,
            variant_ids=frozenset(
                variant.variant_id for variant in product.all_variants()),
            active_variant_ids=frozenset(product.active_variant_ids()),
        )


class FixtureImageProbe:
    """``GalleryImageProbe``：bytes → 稳定图片事实（Pillow 真实解码）。"""

    def probe(self, content: bytes) -> GalleryImageFacts:
        return probe_image_bytes(content)


# ---------------------------------------------------------------------------
# 幂等日志 / 原子提交器 fake
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class JournalRecord:
    """一次已提交写操作的幂等记录（mutation_id → 指纹 + 结果身份）。"""

    kind: str
    fingerprint: str
    #: 结果身份（只存安全运行字段；回放据此重建 replayed 结果）。
    identity: dict[str, Any]


def _detail_fingerprint(command: DetailMediaCommand) -> str:
    """详情图写命令的**语义载荷指纹**（含 source Revision 身份与动作载荷）。

    相同 (mutation_id, 指纹) 才能幂等回放；不同载荷 / 不同 source 一律冲突。
    """
    media_shas = [ref.sha256 for ref in command.media_refs]
    media_sha = command.media_ref.sha256 if command.media_ref is not None \
        else None
    semantic: dict[str, object] = {
        "action": command.action.value,
        "product_key": command.product_key,
        "source_revision_id": command.source_revision_id,
        "source_revision_number": command.source_revision_number,
        "variant_id": command.variant_id,
        "source_variant_id": command.source_variant_id,
        "media_refs": media_shas,
        "media_ref": media_sha,
        "index": command.index,
        "from_index": command.from_index,
        "to_index": command.to_index,
        "change_reason": command.change_reason,
    }
    return _sha256_text(_canon(semantic))


class FixtureGallerySubmitter:
    """``GalleryMutationSubmitter``：内存原子登记（幂等日志 + Gallery 行登记）。

    首次提交生成并持久化 ``created_at``（共享 fixture 时钟，单调确定）；同
    mutation 幂等重放返回原记录；同 mutation 不同载荷 → ``IdempotencyConflictError``。
    """

    __slots__ = ("state",)

    def __init__(self, state: "MediaFixtureState") -> None:
        self.state = state

    def submit(self, request: GalleryRegistrationRequest
               ) -> GalleryRegistrationResult:
        fingerprint = _sha256_text(_canon({
            "kind": "gallery-register",
            "mutation_id": request.mutation_id,
            "product_key": request.product_key,
            "sha256": request.sha256,
            "basename": request.basename,
            "image_format": request.image_format,
            "width": request.width,
            "height": request.height,
            "byte_size": request.byte_size,
        }))
        entry = self.state.journal.get(request.mutation_id)
        if entry is not None:
            if entry.kind != "gallery-register" or entry.fingerprint != fingerprint:
                raise _idempotency_conflict()
            return GalleryRegistrationResult(
                mutation_id=entry.identity["mutation_id"],
                product_key=entry.identity["product_key"],
                sha256=entry.identity["sha256"],
                created_at=_iso_to_dt(entry.identity["created_at"]),
                replayed=True,
            )
        asset = ProductGalleryAsset(
            product_key=request.product_key,
            sha256=request.sha256,
            basename=request.basename,
            image_format=request.image_format,
            width=request.width,
            height=request.height,
            byte_size=request.byte_size,
            created_by=request.context.actor,
            created_at=self.state.clock.now(),
        )
        stored = self.state.gallery.register(asset)
        result = GalleryRegistrationResult(
            mutation_id=request.mutation_id,
            product_key=stored.product_key,
            sha256=stored.sha256,
            created_at=stored.created_at,
            replayed=False,
        )
        self.state.journal[request.mutation_id] = JournalRecord(
            kind="gallery-register",
            fingerprint=fingerprint,
            identity={
                "mutation_id": result.mutation_id,
                "product_key": result.product_key,
                "sha256": result.sha256,
                "created_at": result.created_at.isoformat(),
            },
        )
        return result


def _idempotency_conflict() -> IdempotencyConflictError:
    """同幂等键 + 不同载荷的稳定拒绝。"""
    return IdempotencyConflictError(
        "this idempotency key was already used with a different request",
        details={"reason": "idempotency_key_conflict"},
    )


def _iso_to_dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("journal identity datetime must be timezone-aware")
    return parsed.astimezone(timezone.utc)


class FixtureHeroSubmitter:
    """``HeroMutationSubmitter``：内存原子提交（幂等预检 + CAS 落库）。

    ``resolve_replay`` 命中（同 mutation + 同指纹）返回既有终态（replayed=True）；
    同 mutation 不同指纹在 ``execute`` 抛 ``IdempotencyConflictError``（零写入）。
    ``execute`` 把 HeroMutationRequest 精确映射到 ``FixtureHeroStore`` 的
    create / save（CAS）/ delete 三写方法（不复制领域状态机）。
    """

    __slots__ = ("store", "state")

    def __init__(self, store: FixtureHeroStore,
                 state: "MediaFixtureState") -> None:
        self.store = store
        self.state = state

    def resolve_replay(
        self, probe: HeroMutationReplayRequest,
    ) -> HeroSubmitResult | None:
        entry = self.state.journal.get(probe.mutation_id)
        if entry is None:
            return None
        if entry.kind != "hero-mutation" \
                or entry.fingerprint != probe.request_fingerprint:
            # 同键不同载荷：不按重放处理（后续 execute 抛幂等冲突）。
            return None
        identity = entry.identity
        return HeroSubmitResult(
            mutation_id=identity["mutation_id"],
            product_key=identity["product_key"],
            hero_version_id=identity["hero_version_id"],
            status=MutationStatus.COMPLETED
            if identity["needs_review"] is False
            else MutationStatus.NEEDS_REVIEW,
            replayed=True,
        )

    def execute(self, request: HeroMutationRequest) -> HeroSubmitResult:
        entry = self.state.journal.get(request.mutation_id)
        if entry is not None:
            if entry.kind == "hero-mutation" \
                    and entry.fingerprint == request.request_fingerprint:
                identity = entry.identity
                return HeroSubmitResult(
                    mutation_id=identity["mutation_id"],
                    product_key=identity["product_key"],
                    hero_version_id=identity["hero_version_id"],
                    status=MutationStatus.COMPLETED,
                    replayed=True,
                )
            raise _idempotency_conflict()
        snapshot = request.current if request.current is not None \
            else request.previous
        if snapshot is None:  # pragma: no cover - 请求形状已在构造期校验
            raise _static_error("invalid hero mutation request shape",
                                field="request", reason="request_invalid")
        if request.current is not None and request.previous is None:
            # create（CREATE_DRAFT / CLONE_DRAFT）
            self.store.create_draft(
                request.current, source_mutation_id=request.mutation_id)
        elif request.current is not None and request.previous is not None:
            self.store.save(request.previous, request.current)
        elif request.current is None and request.previous is not None:
            self.store.delete_draft(request.previous)
        else:  # pragma: no cover - 请求形状已在构造期校验
            raise _static_error("invalid hero mutation request shape",
                                field="request", reason="request_invalid")
        result = HeroSubmitResult(
            mutation_id=request.mutation_id,
            product_key=snapshot.product_key,
            hero_version_id=snapshot.hero_version_id,
            status=MutationStatus.COMPLETED,
            replayed=False,
        )
        self.state.journal[request.mutation_id] = JournalRecord(
            kind="hero-mutation",
            fingerprint=request.request_fingerprint,
            identity={
                "mutation_id": result.mutation_id,
                "product_key": result.product_key,
                "hero_version_id": result.hero_version_id,
                "needs_review": False,
            },
        )
        return result


# ---------------------------------------------------------------------------
# 内存总状态（一个 fixture 组合 = 一个状态实例；零文件副作用）
# ---------------------------------------------------------------------------


class MediaFixtureState:
    """fixture 全部内存状态：商品 + 详情图 + Blob + Gallery + Hero + 幂等日志。

    构造即播种一个合成商品（``calzas-rojas``）：1 个活动 Style、3 个活动
    Variant（每 Variant 3 张有序详情图）、Gallery 多张素材（含 3 张主图素材与
    未使用素材）、1 个覆盖全部活动 Variant 的 READY Hero 版本。构造**零文件 /
    环境 / 网络副作用**。
    """

    def __init__(self) -> None:
        self.products: dict[str, FixtureProduct] = {}
        self.blobs: dict[str, bytes] = {}
        self.gallery_rows: dict[tuple[str, str], ProductGalleryAsset] = {}
        self.hero_rows: dict[tuple[str, str], HeroVersion] = {}
        self.hero_source_mutations: set[str] = set()
        self.journal: dict[str, JournalRecord] = {}
        #: 单次 fail-next 武装（只影响详情图下一次真实写；自动解除）。
        self.fail_next_detail = False
        #: 共享确定性时钟（Gallery 登记 created_at / Hero 时间源）。
        self.clock = FixtureClock(start=_at(2000), step_seconds=1)
        #: 注入边界对象（供装配真实 Application 服务）。
        self.gallery = MemGalleryRepository(self)
        self.blob_repo = MemMediaBlobRepository(self)
        self.existence = MemProductExistence(self)
        self.hero_store = FixtureHeroStore(self)
        self.hero_contexts = FixtureHeroContextQuery(self)
        self.probe = FixtureImageProbe()
        self._seed()

    # ---------------------------------------------------------- 播种

    def _seed(self) -> None:
        product = FixtureProduct(
            product_key=FIXTURE_PRODUCT_KEY,
            product_name=FIXTURE_PRODUCT_NAME,
            product_status=FIXTURE_PRODUCT_STATUS,
            product_type_key=FIXTURE_PRODUCT_TYPE_KEY,
            revision_id=SEED_REVISION_ID,
            revision_number=SEED_REVISION_NUMBER,
        )
        style = FixtureStyle(
            style_id="st-1001",
            style_key="DEFAULT",
            name="Estándar",
        )
        variants = (
            ("v-1001", "negro-s", "negro", "s"),
            ("v-1002", "negro-m", "negro", "m"),
            ("v-1003", "azul-m", "azul", "m"),
        )
        for variant_id, variant_key, color, size in variants:
            style.variants.append(FixtureVariant(
                variant_id=variant_id,
                variant_key=variant_key,
                color=color,
                size=size,
            ))
        product.styles.append(style)

        # 素材 spec：详情图（每 Variant 3 张）+ 主图素材（每 Variant 1 张）+
        # 两张未使用素材；全部登记 Gallery 并按内容 sha 落 Blob。
        specs: list[tuple[str, str]] = []
        for variant_key, _color, _size in (
                ("negro-s", "negro", "s"),
                ("negro-m", "negro", "m"),
                ("azul-m", "azul", "m")):
            for index in (1, 2, 3):
                specs.append((f"detalle-{variant_key}-{index:02d}.png",
                              variant_key))
        for variant_key, _color, _size in (
                ("negro-s", "negro", "s"),
                ("negro-m", "negro", "m"),
                ("azul-m", "azul", "m")):
            specs.append((f"portada-{variant_key}.png", variant_key))
        specs.append(("material-ficha-01.png", "extra"))
        specs.append(("material-ficha-02.png", "extra"))

        seeded: dict[str, str] = {}
        hero_cover_sha: dict[str, str] = {}
        for position, (basename, variant_key) in enumerate(specs):
            width, height = _SEED_SIZES[position % len(_SEED_SIZES)]
            rgb = _SEED_PALETTE[position % len(_SEED_PALETTE)]
            content = make_synthetic_png_bytes(width=width, height=height,
                                               rgb=rgb)
            digest = hashlib.sha256(content).hexdigest()
            self.blobs.setdefault(digest, content)
            asset = ProductGalleryAsset(
                product_key=FIXTURE_PRODUCT_KEY,
                sha256=digest,
                basename=basename,
                image_format="png",
                width=width,
                height=height,
                byte_size=len(content),
                created_by="dana",
                created_at=_at(10 + position),
            )
            self.gallery.register(asset)
            seeded[basename] = digest
            if basename.startswith("portada-"):
                hero_cover_sha[variant_key] = digest

        # 有序详情图分配（每 Variant 3 张，按 detalle-{variant_key}-NN 顺序）。
        for variant in product.all_variants():
            variant.detail_shas = [
                seeded[f"detalle-{variant.variant_key}-{i:02d}.png"]
                for i in (1, 2, 3)
            ]
        self.products[product.product_key] = product

        # 初始 READY Hero 版本（覆盖全部活动 Variant；V2 10.3 状态机）。
        active_ids = product.active_variant_ids()
        if sorted(hero_cover_sha) != sorted(
                variant.variant_key for variant in product.all_variants()):
            raise AssertionError("fixture seed cover mapping is incomplete")
        bindings = tuple(
            HeroVersionBinding(
                variant_id=variant.variant_id,
                sha256=hero_cover_sha[variant.variant_key],
            )
            for variant in product.all_variants()
            if variant.variant_key in hero_cover_sha
        )
        draft = HeroVersion(
            hero_version_id=SEED_READY_VERSION_ID,
            product_key=product.product_key,
            version_name=SEED_READY_VERSION_NAME,
            created_by="dana",
            created_at=_at(1000),
            status=HeroVersionStatus.DRAFT,
            bindings=bindings,
        )
        ready = draft.promote(active_variant_ids=active_ids, at=_at(1001))
        self.hero_rows[(product.product_key, ready.hero_version_id)] = ready
        # 合成一个更新的 READY 版本，故意只覆盖两个变体，验证界面在“最新版本
        # 部分缺绑定”时明确显示空态，不混用旧版本或其它变体图片。
        partial = HeroVersion(
            hero_version_id="hero-ready-partial",
            product_key=product.product_key,
            version_name="Revision-Parcial",
            created_by="dana",
            created_at=_at(1100),
            status=HeroVersionStatus.READY,
            bindings=tuple(
                binding for binding in ready.bindings
                if binding.variant_id in {"v-1001", "v-1002"}
            ),
        )
        self.hero_rows[(product.product_key, partial.hero_version_id)] = partial

    # ---------------------------------------------------------- 只读查询

    def product(self, product_key: str) -> FixtureProduct | None:
        return self.products.get(product_key)

    def variant_shas(self, product_key: str, variant_id: str) -> list[str]:
        product = self.products.get(product_key)
        variant = product.find_variant(variant_id) if product is not None \
            else None
        return list(variant.detail_shas) if variant is not None else []

    def revision(self, product_key: str) -> tuple[str, int] | None:
        product = self.products.get(product_key)
        if product is None:
            return None
        return (product.revision_id, product.revision_number)

    def gallery_assets(self, product_key: str) -> tuple[ProductGalleryAsset, ...]:
        return tuple(self.gallery.list(product_key))

    def hero_versions(self, product_key: str) -> tuple[HeroVersion, ...]:
        return tuple(self.hero_store.list(product_key))

    def blob_bytes(self, sha256: str) -> bytes | None:
        return self.blobs.get(sha256)


# ---------------------------------------------------------------------------
# 六字段注入服务（MediaApiServices 消费面）
# ---------------------------------------------------------------------------


class FixtureWorkspaceQueryService:
    """工作区只读查询（受控实现）：内存商品 → 冻结 ``MediaWorkspaceView``。

    ``query`` 先要求 ``Capability.READ`` 并确认 Product 存在；投影只含公开事实
    （款式 / 变体 / 有序详情图 sha+filename / Revision 身份），顺序 = 商品内部
    顺序。不复制生产查询服务的 Revision 解码逻辑。
    """

    __slots__ = ("state",)

    def __init__(self, state: MediaFixtureState) -> None:
        self.state = state

    def query(self, product_key: object, context: object) -> MediaWorkspaceView:
        if not isinstance(context, ExecutionContext) \
                or not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                "actor lacks the read capability",
                details={"reason": "read_required"},
            )
        key = _clean_key(product_key)
        product = self.state.products.get(key)
        if product is None:
            raise NotFoundError(
                "the requested product does not exist",
                details={"field": "product_key", "reason": "product_not_found"},
            )
        by_sha = {asset.sha256: asset.basename
                  for asset in self.state.gallery.list(key)}
        styles = tuple(
            MediaWorkspaceStyleView(
                style_id=style.style_id,
                style_key=style.style_key,
                name=style.name,
                status=style.status,
                variants=tuple(
                    MediaWorkspaceVariantView(
                        variant_id=variant.variant_id,
                        variant_key=variant.variant_key,
                        status=variant.status,
                        dimensions={
                            k: v for k, v in (
                                ("color", variant.color),
                                ("size", variant.size),
                            ) if v is not None
                        },
                        detail_media=tuple(
                            MediaWorkspaceMediaView(
                                sha256=sha,
                                filename=by_sha.get(sha),
                            )
                            for sha in variant.detail_shas
                        ),
                    )
                    for variant in style.variants
                ),
            )
            for style in product.styles
        )
        variants = [v for s in product.styles for v in s.variants]
        active_count = sum(
            1 for s in product.styles if s.status == "active"
            for v in s.variants if v.status == "active")
        return MediaWorkspaceView(
            product_key=product.product_key,
            product_name=product.product_name,
            product_status=product.product_status,
            product_type_key=product.product_type_key,
            revision_id=product.revision_id,
            revision_number=product.revision_number,
            style_count=len(product.styles),
            variant_count=len(variants),
            active_variant_count=active_count,
            styles=styles,
        )


def _clean_key(value: object) -> str:
    """product_key 清洗（不透明 token；缺/非法 → NotFoundError 同语义由调用方定）。"""
    if not isinstance(value, str) or not value.strip():
        raise NotFoundError(
            "the requested product does not exist",
            details={"field": "product_key", "reason": "product_not_found"},
        )
    return value.strip()


class FixtureDetailMediaService:
    """详情图写服务（受控最小实现；``DetailMediaActionService`` 消费面）。

    命令 / 返回严格使用既有 ``DetailMediaCommand`` / ``DetailMediaResult`` DTO；
    门禁（Capability.PRODUCT_WRITE）、幂等（mutation_id + 语义指纹）、source
    Revision CAS、Blob 存在性与内容 no-op 语义与生产同方向（生产实现绑定文件式
    Revision Adapter，fixture 在其内存模型中提供等价可观察语义）。

    每次内容变化：variant 有序详情图更新、Revision 编号 +1、``revision_id`` 推进
    到命令携带的 ``new_revision_id`` 并记录幂等日志；随后工作区 query 返回新
    Revision 身份与顺序（刷新可观察）。
    """

    __slots__ = ("state",)

    def __init__(self, state: MediaFixtureState) -> None:
        self.state = state

    # ------------------------------------------------ execute

    def execute(self, command: DetailMediaCommand) -> DetailMediaResult:
        if not isinstance(command, DetailMediaCommand):
            raise _static_error("command must be a DetailMediaCommand",
                                field="command", reason="request_invalid")
        if not command.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        product = self.state.products.get(command.product_key)
        if product is None:
            raise NotFoundError(
                "no product found for the requested product_key",
                details={"field": "product_key",
                         "reason": "product_not_found"},
            )
        fingerprint = _detail_fingerprint(command)
        entry = self.state.journal.get(command.mutation_id)
        if entry is not None:
            if entry.kind != "detail" or entry.fingerprint != fingerprint:
                raise _idempotency_conflict()
            return self._replay_result(command, entry)
        if self.state.fail_next_detail:
            # 单次注入失败：状态零变化；自动解除武装。
            self.state.fail_next_detail = False
            raise ConflictError(
                "a fixture-injected detail write failure occurred",
                details={"reason": "fixture_fail_next"},
            )
        if product.revision_id != command.source_revision_id \
                or product.revision_number != command.source_revision_number:
            raise ConflictError(
                "the product revision drifted from the requested source "
                "revision",
                details={"field": "source_revision_id",
                         "reason": "version_mismatch"},
            )
        return self._apply(product, command, fingerprint)

    # ------------------------------------------------ 幂等回放

    @staticmethod
    def _replay_result(command: DetailMediaCommand,
                       entry: JournalRecord) -> DetailMediaResult:
        identity = entry.identity
        status = DetailMediaApplyStatus(identity["status"])
        return DetailMediaResult(
            status=status,
            action=command.action,
            product_key=command.product_key,
            source_revision_id=command.source_revision_id,
            source_revision_number=command.source_revision_number,
            mutation_id=identity["mutation_id"],
            revision_id=identity["revision_id"],
            replayed=True,
            lock_wait_seconds=0.0,
        )

    # ------------------------------------------------ 动作应用

    def _apply(self, product: FixtureProduct,
               command: DetailMediaCommand,
               fingerprint: str) -> DetailMediaResult:
        if command.action is DetailMediaAction.APPLY_SOURCE_TO_ALL:
            changed = self._apply_source_to_all(product, command)
        else:
            changed = self._apply_variant_action(product, command)
        if not changed:
            # 内容无变化：显式 NO_CHANGE（不推进 Revision / 不写日志）。
            return DetailMediaResult(
                status=DetailMediaApplyStatus.NO_CHANGE,
                action=command.action,
                product_key=command.product_key,
                source_revision_id=command.source_revision_id,
                source_revision_number=command.source_revision_number,
            )
        product.revision_id = command.new_revision_id
        product.revision_number = command.source_revision_number + 1
        identity = {
            "status": DetailMediaApplyStatus.APPLIED.value,
            "mutation_id": command.mutation_id,
            "revision_id": product.revision_id,
        }
        self.state.journal[command.mutation_id] = JournalRecord(
            kind="detail", fingerprint=fingerprint, identity=identity)
        return DetailMediaResult(
            status=DetailMediaApplyStatus.APPLIED,
            action=command.action,
            product_key=command.product_key,
            source_revision_id=command.source_revision_id,
            source_revision_number=command.source_revision_number,
            mutation_id=command.mutation_id,
            revision_id=product.revision_id,
            replayed=False,
            lock_wait_seconds=0.0,
        )

    def _require_variant(self, product: FixtureProduct,
                         variant_id: str) -> FixtureVariant:
        variant = product.find_variant(variant_id)
        if variant is None:
            raise NotFoundError(
                "the requested variant does not belong to this product",
                details={"field": "variant_id", "reason": "unknown_variant"},
            )
        return variant

    def _require_blobs(self, shas: Sequence[str]) -> None:
        for sha in shas:
            if not self.state.blob_repo.contains(sha):
                raise NotFoundError(
                    "a referenced detail media blob is missing",
                    details={"reason": "media_blob_missing"},
                )

    def _apply_variant_action(self, product: FixtureProduct,
                              command: DetailMediaCommand) -> bool:
        variant = self._require_variant(product, command.variant_id or "")
        current = list(variant.detail_shas)
        if command.action is DetailMediaAction.SET_ORDERED:
            ordered = [ref.sha256 for ref in command.media_refs]
            self._require_blobs(ordered)
            if ordered == current:
                return False
            variant.detail_shas = ordered
            return True
        if command.action is DetailMediaAction.REPLACE_AT:
            if command.index is None or command.media_ref is None:
                raise _static_error("replace_at requires index and media_ref",
                                    field="action", reason="request_invalid")
            if command.index >= len(current):
                raise _static_error("replace_at index is out of range",
                                    field="index", reason="out_of_range")
            self._require_blobs((command.media_ref.sha256,))
            if current[command.index] == command.media_ref.sha256:
                return False
            next_list = list(current)
            next_list[command.index] = command.media_ref.sha256
            variant.detail_shas = next_list
            return True
        if command.action is DetailMediaAction.MOVE:
            if command.from_index is None or command.to_index is None:
                raise _static_error("move requires from_index and to_index",
                                    field="action", reason="request_invalid")
            if command.from_index >= len(current) \
                    or command.to_index >= len(current):
                raise _static_error("move index is out of range",
                                    field="index", reason="out_of_range")
            if command.from_index == command.to_index:
                return False
            # remove-then-insert（与服务端/页面 arrayMove 语义一致）。
            next_list = list(current)
            item = next_list.pop(command.from_index)
            next_list.insert(command.to_index, item)
            if next_list == current:
                return False
            variant.detail_shas = next_list
            return True
        raise _static_error("unknown detail media action",
                            field="action", reason="unknown_action")

    def _apply_source_to_all(self, product: FixtureProduct,
                             command: DetailMediaCommand) -> bool:
        if command.source_variant_id is None:
            raise _static_error("apply_source_to_all requires a source variant",
                                field="action", reason="request_invalid")
        source = self._require_variant(product, command.source_variant_id)
        source_list = list(source.detail_shas)
        self._require_blobs(source_list)
        targets = [
            variant for style in product.styles
            if style.status == "active"
            for variant in style.variants
            if variant.status == "active"
        ]
        changed = any(list(variant.detail_shas) != source_list
                      for variant in targets)
        if changed:
            for variant in targets:
                variant.detail_shas = list(source_list)
        return changed


# ---------------------------------------------------------------------------
# 组合装配
# ---------------------------------------------------------------------------


class FixtureComposition:
    """把六个注入服务装配进 ``MediaApiServices`` 组合包（全部内存注入面）。

    组成：

    - 真实服务：``GalleryUploadService`` / ``GalleryQueryService`` /
      ``HeroQueryService`` / ``HeroMutationService``（生产语义；Port 全部为
      本模块内存 fake）。
    - 受控实现：``FixtureDetailMediaService``（详情图写，见类 docstring）与
      ``FixtureWorkspaceQueryService``（工作区只读投影）。
    """

    def __init__(self) -> None:
        self.state = MediaFixtureState()
        self.detail = FixtureDetailMediaService(self.state)
        upload_gate = FixtureWriteGate()
        self.gallery_upload = GalleryUploadService(
            image_probe=self.state.probe,
            existence=self.state.existence,
            media_blobs=self.state.blob_repo,
            submitter=FixtureGallerySubmitter(self.state),
            maintenance_gate=upload_gate,
        )
        self.gallery_query = GalleryQueryService(
            gallery=self.state.gallery,
            media_blobs=self.state.blob_repo,
            existence=self.state.existence,
        )
        self.hero_query = HeroQueryService(
            repository=self.state.hero_store,
            existence=self.state.existence,
        )
        hero_clock = FixtureClock(start=_at(3000), step_seconds=1)
        self.hero_mutation = HeroMutationService(
            versions=self.state.hero_store,
            product_contexts=self.state.hero_contexts,
            media_blobs=self.state.blob_repo,
            submitter=FixtureHeroSubmitter(self.state.hero_store,
                                           self.state),
            maintenance_gate=upload_gate,
            clock=hero_clock,
        )
        self.workspace_query = FixtureWorkspaceQueryService(self.state)

    def bundle(self) -> Any:
        """按 ``MediaApiServices`` 六字段装配组合包（冻结注入面）。"""
        from commerce_ops.web.api import MediaApiServices

        return MediaApiServices(
            detail_action=self.detail,
            gallery_upload=self.gallery_upload,
            gallery_query=self.gallery_query,
            hero_query=self.hero_query,
            hero_mutation=self.hero_mutation,
            workspace_query=self.workspace_query,
        )


def build_fixture_composition() -> FixtureComposition:
    """构造合成组合（内存状态；确定性 seed；无网络 / 文件副作用）。"""
    return FixtureComposition()


# ---------------------------------------------------------------------------
# 测试 / 演示上下文 helper
# ---------------------------------------------------------------------------


def demo_context(
    *, actor: str = "bob", idempotency_key: str = "fixture-req-0001",
    request_id: str = "fixture-rid-0001",
) -> ExecutionContext:
    """构造合成 ``ExecutionContext``（demo 用户角色能力；测试直接调服务用）。

    缺省 editor bob；viewer alice / admin dana 可按需传入。只用于测试与本地
    合成验收，不读取任何运行态。
    """
    if actor not in DEMO_USERS:
        raise ValueError("actor must be one of the demo users")

    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=capabilities_for_role(DEMO_USERS[actor]),
        request_id=request_id,
        idempotency_key=idempotency_key,
    )


# ---------------------------------------------------------------------------
# fixture 专用控制 router（只在 build_fixture_app 挂载；绝不进入 create_app）
# ---------------------------------------------------------------------------


def create_fixture_control_router(state: MediaFixtureState) -> APIRouter:
    """fixture 专用测试控制端点（受全局安全门禁 + product.write 能力保护）。

    - ``POST /api/v1/fixture/fail-next-detail``：单次武装下一次详情图写失败，
      用于真实浏览器验证乐观排序失败完整回滚（失败 = 内存零变化；自动解除）。
    """
    router = APIRouter(prefix="/api/v1/fixture")

    @router.post("/fail-next-detail", name="fixture:fail_next_detail")
    def arm_fail_next_detail(
        ctx: ExecutionContext = Depends(require_capability(Capability.PRODUCT_WRITE)),
    ) -> Response:
        state.fail_next_detail = True
        return Response(
            content=json.dumps(
                {"data": {"armed": True, "scope": "detail-write"}},
                ensure_ascii=False,
            ),
            media_type="application/json",
        )

    return router


def demo_identity_app(app: Any, *, actor: str) -> Any:
    """合成演示包装：回环 peer 且缺少 ``X-Authenticated-User`` 时注入演示 actor。

    只服务于本机真实浏览器验收（模拟 Caddy 覆盖身份头的角色）；非回环 peer 的
    请求原样透传给安全门禁（fail-closed），本包装**不做**任何授权判定。
    """
    if actor not in DEMO_USERS:
        raise ValueError("demo actor must be one of the demo users")

    async def wrapper(scope: dict[str, Any], receive: Callable,
                      send: Callable) -> None:
        if scope.get("type") == "http" and scope.get("method") in (
                "GET", "POST", "PUT", "DELETE", "PATCH"):
            client = scope.get("client")
            peer_host = client[0] if client else None
            if peer_host in ("127.0.0.1", "::1"):
                headers = scope.setdefault("headers", [])
                lowered = [key.lower() for key, _ in headers]
                if b"x-authenticated-user" not in lowered:
                    headers.append(
                        (b"x-authenticated-user", actor.encode("utf-8")))
        await app(scope, receive, send)

    return wrapper


def build_fixture_app(
    composition: FixtureComposition | None = None,
    *,
    users: dict[str, Role] | None = None,
    csrf_secret: str | bytes | None = FIXTURE_CSRF_SECRET,
    trusted_proxy_hosts: set[str] | None = None,
    allowed_hosts: set[str] | None = None,
    demo_identity: bool = False,
    demo_actor: str = "bob",
) -> Any:
    """用 ``create_app`` 显式组合装配 Media（媒体页面 + 五个媒体 API 同时注册）。

    - ``composition`` 缺省时自建（全部内存状态）。
    - ``demo_identity`` 只应用于合成演示：回环 peer 缺省身份头时注入
      ``demo_actor``（非回环不做任何注入；正式部署不经本 fixture）。
    - ``allowed_hosts`` 缺省同时含裸回环 hostname（Origin 校验）与
      ``host:port``（Host 头校验）及 TestClient 默认 ``testserver``，支持带端口
      的真实浏览器同源写请求；不加入 0.0.0.0 / 外部域名 / 通配符（fail-closed）。
    """
    composition = composition or FixtureComposition()
    users = dict(users) if users is not None else dict(DEMO_USERS)

    app = create_app(
        resolve_user_role=FixedUserAccessResolver(users),
        csrf_secret=csrf_secret,
        trusted_proxy_hosts=(
            trusted_proxy_hosts if trusted_proxy_hosts is not None
            else {"testclient", "127.0.0.1", "::1"}
        ),
        allowed_hosts=(
            allowed_hosts if allowed_hosts is not None
            else {
                # 裸回环 hostname：供 Origin hostname 校验（含 IPv6 ``::1``）。
                "127.0.0.1",
                "::1",
                "localhost",
                # Host 头精确项（含端口）：浏览器经回环访问。
                "127.0.0.1:8878",
                "[::1]:8878",
                "localhost:8878",
                # TestClient（ASGI 进程内）默认 Host。
                "testserver",
            }
        ),
        media_services=composition.bundle(),
    )
    # fixture 范围内补挂测试控制端点（非正式 create_app；受门禁保护）。
    app.include_router(create_fixture_control_router(composition.state))
    if demo_identity:
        return demo_identity_app(app, actor=demo_actor)
    return app


def run_fixture_server(
    *, host: str = "127.0.0.1", port: int = 8878, actor: str = "bob",
) -> None:
    """启动合成媒体 Web 服务（仅回环；供真实浏览器验收）。

    ``host`` 只接受 ``127.0.0.1`` / ``::1``（其它值启动前 ``ValueError``
    fail-closed；CLI 的 ``--host`` 同样受限）。用法（真实浏览器验收入口）：

    .. code-block:: console

        uv run --project commerce-ops python \\
            commerce-ops/tests/support/media_browser_fixture.py --port 8878
    """
    host = validate_loopback_host(host)
    composition = FixtureComposition()
    app = build_fixture_app(
        composition,
        # ``allowed_hosts`` 同时服务安全门禁的两处校验，二者共用同一集合：
        # - Host 头校验（gate）要求**精确项**（含端口）：``127.0.0.1:8878``。
        # - Origin 校验（gate 的 ``_check_origin``）要求 **裸 hostname**（不含
        #   端口）在集合内：浏览器写请求 Origin ``http://127.0.0.1:8878`` 取
        #   ``127.0.0.1``。集合只含回环监听地址及其端口形式，不放松生产门禁。
        allowed_hosts={
            "127.0.0.1",
            "::1",
            "localhost",
            f"127.0.0.1:{port}",
            f"[::1]:{port}",
            f"localhost:{port}",
            "testserver",
        },
        demo_identity=True,
        demo_actor=actor,
    )
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="S4-03 商品图片管理 Web 合成 fixture（内存状态；仅监听回环）"
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        choices=sorted(LOOPBACK_HOSTS),
        help="监听地址：仅允许回环 127.0.0.1 或 ::1（缺省 127.0.0.1）",
    )
    parser.add_argument("--port", type=int, default=8878)
    parser.add_argument(
        "--actor", default="bob",
        help="演示身份（DEMO_USERS：alice / bob / dana）",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    import sys
    from pathlib import Path

    # 允许直接 ``uv run --project commerce-ops python tests/support/media_browser_fixture.py``
    _src = Path(__file__).resolve().parents[2] / "src"
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
    _args = parse_args()
    run_fixture_server(host=_args.host, port=_args.port, actor=_args.actor)
