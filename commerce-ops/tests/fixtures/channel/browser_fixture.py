"""S6-05C 渠道运营 Web 合成 fixture（仅供测试 / 真实浏览器验收）。

本模块把「渠道运营」三级页面（S6-05B 页面壳）与全部冻结渠道 API
（``web.api.channel.create_channel_router``）装配成可运行的 FastAPI 应用。与
普通内存演示 fixture 不同，本 fixture **全部业务状态持久化在真实 SQLite**：

- **真实基础设施链**：显式临时目录中的 ``SQLiteDatabase`` 经权威 migration 全套
  （migration 13 channel 存储）迁移；真实 ``SQLiteChannelStore``（账号/售价/计划/
  Listing/Submission/Job/Attempt 的原子事务与幂等）、真实
  ``SQLiteObservedSnapshotRepository``（Listing 最近成功观测）为唯一持久化面。
- **真实 Application 链**：``ChannelQueryService`` / ``ChannelCommandService`` 直接
  注入 ``web.api.channel.ChannelApiServices``（不再有内存镜像服务）；``create_app``
  构造本身仍零线程/网络/Worker 副作用。
- **真实 Worker 链**：确认后产生的 PENDING Job 由**真实 ``ChannelWorker``** 领取并
  经发送前安全门禁执行；外部渠道写由 fake marketplace ChannelAdapter 双实现
  （成功 / 已分类失败 → FAILED / 不确定传输 → UNKNOWN），发送前库存经真实
  ``SQLiteInventoryLedgerRepository`` + ``SQLiteChannelAllocationRepository`` 推导
  的 ``InventoryAvailabilityPort`` 判定（SKU_NEG 0 件 → BLOCKED「库存不足」）。
- **真实只读/校验/AI concrete service**（S6-05D/E/F）：``ChannelReadServices``
  （账号检查 / Listing 实时查询 / 官方类目，经真实 ``ChannelAdapterBridge`` 接
  fake marketplace）、``ChannelPlanChecksService``、``ChannelAiSuggestionService``
  （fake provider 只回搜索词文本）。payload 编译器为 fixture 专用确定性实现且
  **不从 variant_key 猜测颜色/尺码/图片**；生产默认装配不引用它。
- **seed 走真实面**：商品/Revision/SKU/库存台账经权威目录插入与真实 ledger
  ``commit_adjustment`` 建立；账号经 ``store.save_account``、售价经真实命令服务、
  计划/Listing/Submission/Job 全部由真实 ``ChannelCommandService`` 确认 +
  真实 ``ChannelWorker`` 执行产生（SUCCEEDED / FAILED / UNKNOWN / BLOCKED 历史
  都是真实执行结果，浏览器刷新读回同一 SQLite 证明持久化）。

fixture 只监听回环；身份由 ``demo_identity`` 在回环 peer 且缺少
``X-Authenticated-User`` 时注入（alice viewer / bob editor / peter publisher /
dana admin）；非回环不做注入、走安全门禁 fail-closed。临时数据目录生命周期由
``composition.close()`` 清理并在进程退出时兜底；守卫拒绝非临时数据根环境。
``--with-fake-worker`` 后台线程循环真实 ``ChannelWorker.run_once``。

启动入口（真实浏览器验收；uvicorn 仅监听回环）：

.. code-block:: console

    uv run --project commerce-ops python \\
        commerce-ops/tests/fixtures/channel/browser_fixture.py --port 8879

测试使用（低层，不启动真实网络；全部合成数据）：

.. code-block:: python

    from fixtures.channel.browser_fixture import build_fixture_composition
    composition = build_fixture_composition()   # 建真实临时 SQLite + seed
    app = fixture.build_fixture_app(composition)  # TestClient 可用
    composition.close()                          # 删除临时目录
"""

from __future__ import annotations

import argparse
import atexit
import hashlib
import os
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# 允许直接运行（uv run …或任意 python）：把本文件所属 checkout 的 ``src`` 置于
# sys.path 首位（幂等；pytest 下已存在），避免落到其它已安装副本。
_SRC_ROOT = Path(__file__).resolve().parents[3] / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from commerce_ops.application.ai import (  # noqa: E402
    AiCapability,
    AiRunResult,
    AiRunStatus,
    ProfileSnapshot,
    ProviderKind,
)
from commerce_ops.application.channel import (  # noqa: E402
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
    ChannelListing,
    ChannelPriceRecord,
    ComposedPlanPayloads,
    ListingContent,
    ListingLifecycleStatus,
    ListingMode,
    ListingPlan,
    PlanCheck,
    PlanMember,
    PlanValidation,
)
from commerce_ops.application.channel.plans import (  # noqa: E402
    ParisClassification,
    ParisPricing,
)
from commerce_ops.application.channel.adapter import (  # noqa: E402
    ChannelAdapter,
    ListingPublishResult,
    ListingUpdateResult,
    PreflightItemResult,
    PreflightResult,
)
from commerce_ops.application.channel.ai_suggestions import ChannelAiSuggestionService  # noqa: E402
from commerce_ops.application.channel.inventory_port import InventoryAvailability  # noqa: E402
from commerce_ops.application.channel.plan_checks import (  # noqa: E402
    ChannelPlanChecksService,
    HeroCheckResult,
)
from commerce_ops.application.channel.media_preparation import (  # noqa: E402
    ChannelMediaUploadRecord,
    MediaRole,
    MediaUploadOutcome,
    PlanMediaAssetRef,
    PlanMediaSelection,
    UploadStatus,
    build_media_selection,
)
from commerce_ops.application.channel.media_preparation_service import (  # noqa: E402
    ChannelMediaPreparationService,
)
from commerce_ops.application.channel.plan_drafts import ChannelPlanDraftService  # noqa: E402
from commerce_ops.application.channel.paris_publish_recovery import ParisPublishRecoveryService  # noqa: E402
from commerce_ops.application.channel.services import (  # noqa: E402
    ChannelCommandService,
    ChannelQueryService,
    PlanConfirmResult,
)
from commerce_ops.application.contracts import (  # noqa: E402
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    Role,
    Source,
)
from commerce_ops.application.contracts.capabilities import capabilities_for_role  # noqa: E402
from commerce_ops.application.product.size_measurements import SizeMeasurementsCommand  # noqa: E402
from commerce_ops.application.inventory.contracts import (  # noqa: E402
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    MovementType,
)
from commerce_ops.application.media.hero import HeroVersionStatus  # noqa: E402
from commerce_ops.application.media.hero_query_service import HeroVersionView  # noqa: E402
from commerce_ops.application.media.workspace_query_service import (  # noqa: E402
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
)
from commerce_ops.application.product.catalog import (  # noqa: E402
    CatalogListing,
    CatalogProductDetail,
    CatalogProductSummary,
    CatalogStyleView,
    CatalogVariantView,
)
from commerce_ops.adapters.channel import ChannelAdapterBridge, ChannelReadServices  # noqa: E402
from commerce_ops.infrastructure.sqlite import (  # noqa: E402
    SQLiteChannelStore,
    SQLiteObservedSnapshotRepository,
)
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase  # noqa: E402
from commerce_ops.infrastructure.sqlite.channel_plan_drafts import SQLiteChannelPlanDraftStore  # noqa: E402
from commerce_ops.infrastructure.sqlite.inventory_repository import (  # noqa: E402
    SQLiteInventoryLedgerRepository,
)
from commerce_ops.infrastructure.sqlite.allocation_repository import (  # noqa: E402
    SQLiteChannelAllocationRepository,
)
from commerce_ops.web import FixedUserAccessResolver, create_app  # noqa: E402
from commerce_ops.web.api import ChannelApiServices, MediaApiServices  # noqa: E402
from commerce_ops.worker import ChannelWorker  # noqa: E402

# ---------------------------------------------------------------------------
# 冻结合成常量（全部为明确标注的合成值；不含真实店铺 / 凭证 / 生产数据）
# ---------------------------------------------------------------------------

DEMO_USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "peter": Role.PUBLISHER,
    "dana": Role.ADMIN,
}

#: 演示账号（Mercado / Paris 各一启用 + 一个停用 Mercado 账号）。
ACCOUNT_ML = "ml-account-01"
# ``ml-account-02`` 保留为浏览器验收可直接使用的第二个启用账号；停用账号使用
# 明确的 disabled token，避免验收误选停用账号导致商品请求根本不发出。
ACCOUNT_ML_MULTI = "ml-account-02"
ACCOUNT_ML_OFF = "ml-account-disabled"
ACCOUNT_PARIS = "paris-account-01"

#: 演示商品 / SKU（目录与台账 key；合成西语内容；无真实店铺）。
PRODUCT_ROJAS = "calzas-rojas"
PRODUCT_NEGRA = "polera-negra"
REVISION_ROJAS = "rev-rojas"
REVISION_NEGRA = "rev-negra"
SKU_STD = "CAL-0001-STD"
SKU_ROJ = "CAL-0001-ROJ"
SKU_RECOVERY = "CAL-0001-RECOVERY"
SKU_RECOVERY_QUEUED = "ZZZ-CAL-0001-RECOVERY-QUEUED"
SKU_NEG = "POL-0001-NEG"
CATEGORY_ML = "MLC1051"
CATEGORY_ML_2 = "MLC1900"
CATEGORY_ML_BUNDLE = "MLC9001"  # synthetic accessory category without size-chart requirements
CATEGORY_PARIS = "PSC-0140"
CATEGORY_PARIS_RECOVERY = "PSC-0141"
CATEGORY_PARIS_ALT_FAMILY = "PSC-0200"
CATEGORY_PARIS_ALT_LEAF = "PSC-0201"

ML_VERSION = ("mercado.adapter.v1", "rules.v3", "mercado.publish.v1")
PARIS_VERSION = ("paris.adapter.v1", "rules.v3", "paris.publish.v1")
PARIS_RECOVERY_VERSION = ("paris.adapter.v1", "rules.v3", "paris.publish.v2")

#: 种子计划身份（确认经真实命令服务；Listing 派生 lst-{plan_id}）。
PLAN_ML_OK = "pln-ml-ok"
PLAN_ML_LIVEFAIL = "pln-ml-livefail"   # 发布成功但后续实时读取失败（stale 演示）
PLAN_ML_FAIL = "pln-ml-fail"
PLAN_ML_UNKNOWN = "pln-ml-unknown"
PLAN_ML_BLOCKED = "pln-ml-blocked"     # SKU_NEG 可用 0 → worker 门禁 BLOCKED
PLAN_ML_DRAFT = "pln-ml-draft"         # 供向导恢复 / 确认演示
PLAN_NEGRA_DRAFT = "pln-ml-negra-draft"  # 供「库存不足」checks_failed 演示
PLAN_PARIS_OK = "pln-paris-ok"
PLAN_PARIS_DRAFT = "pln-paris-draft"
PLAN_PARIS_RECOVERY = "pln-paris-recovery-v2"
PLAN_PARIS_RECOVERY_QUEUED = "pln-paris-recovery-queued"

HERO_ML_1 = "hero-ml-0001"
HERO_ML_2 = "hero-ml-0002"
HERO_PARIS_1 = "hero-paris-0001"

FIXTURE_CSRF_SECRET = "s6-05c-channel-browser-fixture-secret-0123456789abcdef"
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})

_T0 = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)
_TEMP_ROOT_PREFIXES: tuple[str, ...] = (
    "/private/tmp/",
    "/tmp/",
    "/private/var/folders/",
)


def t(seconds: int = 0) -> datetime:
    return _T0 + timedelta(seconds=seconds)


def validate_fixture_environment() -> None:
    """纯临时数据根守卫：若数据根环境变量已设置，必须都指向临时路径。

    fixture 自建临时目录（不经数据根环境变量）；该守卫只防止在带有正式/非临时
    数据根环境的进程里误启动合成验收服务（fail-closed）。两边都设置或都不设置；
    任一值缺失、非绝对、或不在允许的临时前缀内 → ``ValueError``（错误不含值）。
    """
    data_root = os.environ.get("COMMERCE_OPS_DATA_ROOT")
    secrets_root = os.environ.get("COMMERCE_OPS_SECRETS_ROOT")
    if data_root is None and secrets_root is None:
        return
    if data_root is None or secrets_root is None:
        raise ValueError("COMMERCE_OPS_DATA_ROOT and COMMERCE_OPS_SECRETS_ROOT must be set together")
    for label, raw in (("COMMERCE_OPS_DATA_ROOT", data_root),
                       ("COMMERCE_OPS_SECRETS_ROOT", secrets_root)):
        if not isinstance(raw, str) or not raw or not os.path.isabs(raw):
            raise ValueError(f"{label} must be an absolute path for the fixture environment")
        resolved = os.path.realpath(raw)
        if not resolved.startswith(_TEMP_ROOT_PREFIXES):
            raise ValueError(f"{label} must point at a throwaway temporary root for the fixture")


def validate_loopback_host(host: str) -> str:
    if host not in LOOPBACK_HOSTS:
        raise ValueError("the fixture server host must be loopback-only (127.0.0.1 or ::1)")
    return host


# ---------------------------------------------------------------------------
# fake marketplace 异常（同时满足 Bridge 的 to_public 形态与 Worker 的鸭子属性）
# ---------------------------------------------------------------------------


class FakeChannelFailure(Exception):
    """fake 已分类渠道失败：携带 kind/message/code/details/occurred_at 属性（Worker
    鸭子解码）与 ``to_public`` 文档（Bridge 重建平台 ChannelError）。"""

    def __init__(
        self, *, kind: str, message: str, code: str | None = None,
        details: dict[str, Any] | None = None,
        no_remote_side_effect: bool = False,
    ) -> None:
        self.kind = kind
        self.message = message
        self.code = code
        self.details = details
        self.no_remote_side_effect = no_remote_side_effect
        self.occurred_at = datetime.now(timezone.utc)
        super().__init__("opaque classified channel failure")

    def to_public(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": self.message,
            "code": self.code,
            "details": dict(self.details) if self.details else None,
            "occurred_at": self.occurred_at.isoformat(),
            "no_remote_side_effect": self.no_remote_side_effect,
        }


class FakeTransportError(Exception):
    """fake 不确定传输失败（携带 reason；Worker 鸭子解码 + Bridge doc）。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.uncertain_reason = reason
        super().__init__("opaque transport failure")

    def to_public(self) -> dict[str, Any]:
        return {"reason": self.reason}


class ChannelResult:
    """fake 渠道只读成功结果镜像（带 ``to_public``；Bridge 重建为平台 DTO）。"""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = doc

    def to_public(self) -> dict[str, Any]:
        return dict(self._doc)


# ---------------------------------------------------------------------------
# fake marketplace ChannelAdapter（真实 ChannelAdapter 八方法面；确定性行为表）
# ---------------------------------------------------------------------------

_OFFICIAL_CATEGORIES: dict[Channel, dict[str, str]] = {
    Channel.MERCADO_LIBRE: {
        CATEGORY_ML: "Calzas y Leggings", CATEGORY_ML_2: "Polerones",
        CATEGORY_ML_BUNDLE: "Accesorios sintéticos sin tabla de tallas",
    },
    Channel.PARIS: {
        CATEGORY_PARIS: "Calzas y Leggings",
        CATEGORY_PARIS_RECOVERY: "Leggings deportivos",
        CATEGORY_PARIS_ALT_FAMILY: "Leggings de invierno",
        CATEGORY_PARIS_ALT_LEAF: "Leggings térmicos",
    },
}


def _ext_id(listing: ChannelListing) -> str:
    return f"EXT-{listing.channel.value.upper()}-{listing.listing_key}"


class FakeMarketplaceAdapter:
    """确定性 fake 渠道 Adapter（真实 Worker 与真实 Bridge 的同一注入实例）。

    - ``check_account`` / ``search_categories`` / ``get_attribute_schema`` /
      ``read_listing`` / ``sync_status`` 返回只读镜像 doc（Bridge 消费；read_listing
      可按 ``read_behavior`` 注入已分类 / 传输失败——供 Listing 实时查询失败 +
      stale 快照演示）。
    - ``preflight`` 返回平台 ``PreflightResult``（真实计划校验服务消费；官方类目
      只来自本表）。
    - ``publish`` / ``update`` 返回**平台 DTO**（真实 Worker 消费）；``publish`` 按
      ``publish_behavior`` 注入成功 / 已分类失败（FAILED）/ 传输失败（UNKNOWN）。
    - 全部失败按稳定分类抛 ``FakeChannelFailure`` / ``FakeTransportError``；无网络。
    """

    def __init__(self, channel: Channel) -> None:
        self.channel = channel
        self.calls: list[str] = []
        # listing_key → publish 行为；未登记一律 "ok"（浏览器向导新建默认成功）。
        self.publish_behavior: dict[str, str] = {}
        # external_listing_id → read_listing 行为；未登记一律 "ok"。
        self.read_behavior: dict[str, str] = {}

    # -- 只读面（Bridge） ----------------------------------------------------

    def check_account(self, account: ChannelAccount) -> ChannelResult:
        self.calls.append("check_account")
        return ChannelResult({
            "ok": True, "authorized": True,
            "publishing_model": "user_product"
            if account.channel_account_key == ACCOUNT_ML_MULTI else "legacy",
            "credential_expires_at": t(3600).isoformat(), "message": None,
        })

    def search_categories(self, account: ChannelAccount, search_term: str) -> ChannelResult:
        self.calls.append("search_categories")
        official = _OFFICIAL_CATEGORIES[self.channel]
        lowered = search_term.strip().lower()
        candidates = [
            {"category_id": cid, "name": name}
            for cid, name in official.items()
            if not lowered or lowered in name.lower() or lowered in cid.lower()
        ]
        return ChannelResult({
            "search_term": search_term.strip(), "candidates": candidates,
            "searched_at": t(3600).isoformat(),
        })

    def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> ChannelResult:
        self.calls.append("get_attribute_schema")
        if category_id not in _OFFICIAL_CATEGORIES[self.channel]:
            raise FakeChannelFailure(
                kind="listing", code="category_not_found",
                message="the requested official category does not exist",
            )
        if category_id == CATEGORY_ML_BUNDLE:
            return ChannelResult({
                "category_id": category_id,
                "attributes": [],
                "retrieved_at": t(3600).isoformat(),
            })
        if self.channel is Channel.PARIS:
            # Paris schema fixture models product-level fields separately from
            # variation dimensions. The source plan must be a valid recoverable
            # listing, including its official description-text mapping.
            return ChannelResult({
                "category_id": category_id,
                "attributes": [
                    {"attribute_id": "BRAND", "name": "Marca", "required": True,
                     "conditional_required": False, "allow_variations": False,
                     "value_type": "string", "allow_custom_value": True, "domain": None},
                    {"attribute_id": "MODEL", "name": "Modelo", "required": True,
                     "conditional_required": False, "allow_variations": False,
                     "value_type": "string", "allow_custom_value": True, "domain": None},
                    {"attribute_id": "DESCRIPTION_LONG", "name": "Descripción larga",
                     "required": False, "conditional_required": False,
                     "allow_variations": False, "value_type": "text",
                     "allow_custom_value": True, "domain": None},
                ],
                "retrieved_at": t(3600).isoformat(),
            })
        return ChannelResult({
            "category_id": category_id,
            "attributes": [
                {"attribute_id": "COLOR", "required": True,
                 "conditional_required": False, "allow_variations": True,
                 "value_type": "string", "allow_custom_value": True,
                 "domain": ["rojo", "azul", "negro"]},
                {"attribute_id": "SIZE", "required": True,
                 "conditional_required": False, "allow_variations": True,
                 "value_type": "enum", "allow_custom_value": False,
                 "domain": ["S", "M", "L"]},
                # 适用服饰类目的尺码表：Grid 在商品级选择，行 ID 在每个 SKU 映射。
                {"attribute_id": "SIZE_GRID_ID", "required": True,
                 "conditional_required": False, "allow_variations": False,
                 "value_type": "string", "allow_custom_value": False,
                 "domain": None},
                {"attribute_id": "SIZE_GRID_ROW_ID", "required": True,
                 "conditional_required": False, "allow_variations": False,
                 "read_only": True, "value_type": "string",
                 "allow_custom_value": False, "domain": None},
                {"attribute_id": "MARCA", "required": False, "domain": None},
                # 合成内容预填验收：BRAND 有官方值域（缺省 Genérica 需重音不敏感匹配），
                # MODEL 无值域（商品已有型号优先，否则商品编码/SKU 编码）。
                {"attribute_id": "BRAND", "required": True,
                 "conditional_required": False, "allow_variations": False,
                 "value_type": "string", "allow_custom_value": True,
                 "domain": ["Genérica", "ACME", "Sporty"]},
                {"attribute_id": "MODEL", "required": True, "domain": None},
            ],
            "retrieved_at": t(3600).isoformat(),
        })

    def get_size_grid_schema(
        self, account: ChannelAccount, category_id: str,
        gender: str | None = None, grid_id: str | None = None,
    ) -> ChannelResult:
        """返回新版 field-rules 尺码表 Schema 与真实行。"""
        self.calls.append("get_size_grid_schema")
        if category_id not in _OFFICIAL_CATEGORIES[self.channel]:
            raise FakeChannelFailure(
                kind="listing", code="category_not_found",
                message="the requested official category does not exist",
            )
        if category_id == CATEGORY_ML_BUNDLE:
            return ChannelResult({
                "category_id": category_id, "domain_id": None,
                "enabled": False, "required": False,
                "static_required_attribute_ids": [], "grids": [],
                "retrieved_at": t(3600).isoformat(),
            })
        if grid_id and grid_id != "8174398":
            return ChannelResult({
                "category_id": category_id, "domain_id": "WOMEN",
                "enabled": True, "required": True,
                "static_required_attribute_ids": ["SIZE_GRID_ID", "SIZE_GRID_ROW_ID"],
                "grids": [], "retrieved_at": t(3600).isoformat(),
            })
        rows = [
            {"row_id": "8174398:1", "size": "S", "filtrable_size": "S",
             "measurements": {"chest_from_cm": "81", "chest_to_cm": "86"}},
            {"row_id": "8174398:2", "size": "M", "filtrable_size": "M",
             "measurements": {"chest_from_cm": "87", "chest_to_cm": "92"}},
            {"row_id": "8174398:3", "size": "L", "filtrable_size": "L",
             "measurements": {"chest_from_cm": "93", "chest_to_cm": "98"}},
        ]
        return ChannelResult({
            "category_id": category_id, "domain_id": "WOMEN",
            "enabled": True, "required": True,
            "static_required_attribute_ids": ["SIZE_GRID_ID", "SIZE_GRID_ROW_ID"],
            "grids": [{
                "grid_id": "8174398", "name": "Camisola mujer",
                "domain_id": "WOMEN", "site_id": "MLC",
                "measure_type": "BODY_MEASURE",
                "filters": {"GENDER": gender or "FEMALE"},
                "rows": rows,
            }],
            "retrieved_at": t(3600).isoformat(),
        })

    def get_size_grid(self, account: ChannelAccount, category_id: str) -> ChannelResult:
        """合成尺码表查询面，供浏览器验收的 row 选择器使用。"""
        self.calls.append("get_size_grid")
        if category_id not in _OFFICIAL_CATEGORIES[self.channel]:
            raise FakeChannelFailure(
                kind="listing", code="category_not_found",
                message="the requested official category does not exist",
            )
        return ChannelResult({
            "category_id": category_id,
            "domain": "WOMEN",
            "grid_id": "8174398",
            "name": "Camisola mujer",
            "rows": [
                {"row_id": "8174398:1", "size": "S", "filterable_size": "S"},
                {"row_id": "8174398:2", "size": "M", "filterable_size": "M"},
                {"row_id": "8174398:3", "size": "L", "filterable_size": "L"},
            ],
            "retrieved_at": t(3600).isoformat(),
        })

    def get_category_tree(self, account: ChannelAccount, family_id: str) -> ChannelResult:
        self.calls.append("get_category_tree")
        if self.channel is not Channel.PARIS or family_id not in (CATEGORY_PARIS, CATEGORY_PARIS_ALT_FAMILY):
            raise FakeChannelFailure(kind="listing", code="family_not_found",
                                     message="the requested synthetic family does not exist")
        if family_id == CATEGORY_PARIS_ALT_FAMILY:
            return ChannelResult({
                "family_id": family_id,
                "categories": [
                    {"category_id": CATEGORY_PARIS_ALT_LEAF, "name": "Leggings térmicos",
                     "path": "Mujer / Invierno / Leggings térmicos", "is_selectable": True},
                ],
                "retrieved_at": t(3600).isoformat(),
            })
        return ChannelResult({
            "family_id": family_id,
            "categories": [
                {"category_id": CATEGORY_PARIS, "name": "Calzas y Leggings",
                 "path": "Mujer / Ropa / Calzas y Leggings", "is_selectable": True},
                {"category_id": CATEGORY_PARIS_RECOVERY, "name": "Leggings deportivos",
                 "path": "Mujer / Deportivo / Leggings deportivos", "is_selectable": True},
            ],
            "retrieved_at": t(3600).isoformat(),
        })

    def get_variant_attribute_schema(self, account: ChannelAccount, family_id: str) -> ChannelResult:
        self.calls.append("get_variant_attribute_schema")
        if self.channel is not Channel.PARIS or family_id not in (CATEGORY_PARIS, CATEGORY_PARIS_ALT_FAMILY):
            raise FakeChannelFailure(kind="listing", code="family_not_found",
                                     message="the requested synthetic family does not exist")
        attributes = [
            {"attribute_id": "COLOR", "name": "Color", "required": True,
             "conditional_required": False, "allow_variations": True,
             "value_type": "enum", "allow_custom_value": False,
             "domain": ["COLOR_RED", "COLOR_BLUE", "COLOR_BLACK"],
             "value_labels": [
                 {"value_id": "COLOR_RED", "label": "Rojo"},
                 {"value_id": "COLOR_BLUE", "label": "Azul"},
                 {"value_id": "COLOR_BLACK", "label": "Negro"},
             ]},
            {"attribute_id": "SIZE", "name": "Talla", "required": True,
             "conditional_required": False, "allow_variations": True,
             "value_type": "enum", "allow_custom_value": False,
             "domain": ["SIZE_S", "SIZE_M", "SIZE_L", "SIZE_XL"],
             "value_labels": [
                 {"value_id": "SIZE_S", "label": "S"},
                 {"value_id": "SIZE_M", "label": "M"},
                 {"value_id": "SIZE_L", "label": "L"},
                 {"value_id": "SIZE_XL", "label": "XL"},
             ]},
            {"attribute_id": "MATERIAL", "name": "Material", "required": False,
             "conditional_required": False, "allow_variations": True,
             "value_type": "enum", "allow_custom_value": False,
             "domain": ["MATERIAL_COTTON", "MATERIAL_POLYESTER"],
             "value_labels": [
                 {"value_id": "MATERIAL_COTTON", "label": "Algodón"},
                 {"value_id": "MATERIAL_POLYESTER", "label": "Poliéster"},
             ]},
        ]
        return ChannelResult({
            "category_id": family_id,
            "attributes": attributes,
            "retrieved_at": t(3600).isoformat(),
        })

    def get_pricing_options(self, account: ChannelAccount, category_id: str | None = None) -> ChannelResult:
        self.calls.append("get_pricing_options")
        if self.channel is not Channel.PARIS:
            raise FakeChannelFailure(kind="listing", code="unsupported_channel",
                                     message="pricing options are only available for Paris")
        result = {
            "stores": [{"id": "paris-store-main", "name": "Tienda principal",
                        "channel_id": "paris-site-main", "channel_name": "Paris Chile"}],
            "price_types": [{"id": "paris-price-standard", "name": "Precio normal"}],
            "retrieved_at": t(3600).isoformat(),
        }
        if category_id:
            result.update({"category_id": category_id, "eligible_channel_ids": ["paris-site-main"],
                           "eligibility_source": "official_default_paris"})
        return ChannelResult(result)

    def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
        self.calls.append("read_listing")
        behavior = self.read_behavior.get(str(listing.external_listing_id), "ok")
        if behavior == "transport":
            raise FakeTransportError("connection_dropped")
        if behavior == "classified":
            raise FakeChannelFailure(
                kind="channel_unavailable", code="channel_unavailable",
                message="el canal no está disponible en este momento",
            )
        return ChannelResult({
            "found": True,
            "external_listing_id": listing.external_listing_id,
            "observed_at": t(3600).isoformat(),
            "values": {
                "channel_status": "active"
                if listing.lifecycle_status is ListingLifecycleStatus.ACTIVE else "stopping",
                "available_units": 10,
            },
        })

    def sync_status(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
        return self.read_listing(account, listing)

    # -- 写执行面（真实 Worker） ---------------------------------------------

    def preflight(self, account: ChannelAccount, plan: ListingPlan) -> PreflightResult:
        self.calls.append("preflight")
        official = _OFFICIAL_CATEGORIES[self.channel]
        if plan.content.category_id in official:
            items = (PreflightItemResult(check="category_schema", ok=True),)
        else:
            items = (PreflightItemResult(
                check="category_schema", ok=False,
                message="该类目不在官方候选内"),)
        return PreflightResult(items=items, performed_at=t(3600))

    def publish(
        self, account: ChannelAccount, listing: ChannelListing,
        payload: Any,
    ) -> ListingPublishResult:
        self.calls.append("publish")
        behavior = self.publish_behavior.get(listing.listing_key, "ok")
        if behavior == "category_invalid":
            raise FakeChannelFailure(
                kind="listing", code="category_invalid",
                message="la configuración de categoría no es válida",
                details={"cause_codes": ["category_invalid"],
                         "validation_errors": [{"type": "category", "message": "categoría no válida"}]},
                no_remote_side_effect=True,
            )
        if behavior in ("classified", "classified_no_remote_side_effect"):
            raise FakeChannelFailure(
                kind="account", code="seller_error",
                message="el vendedor rechazó la publicación",
                no_remote_side_effect=behavior == "classified_no_remote_side_effect",
            )
        if behavior == "transport":
            raise FakeTransportError("response_lost")
        return ListingPublishResult(
            external_listing_id=_ext_id(listing),
            external_variant_ids={
                member.member_key: f"{_ext_id(listing)}-{member.internal_sku}"
                for member in listing.members
            },
            platform_status="active",
        )

    def update(
        self, account: ChannelAccount, listing: ChannelListing, payload: Any,
    ) -> ListingUpdateResult:
        self.calls.append("update")
        return ListingUpdateResult(
            external_listing_id=list(listing.external_listing_id or (_ext_id(listing),))[0]
        )


# ---------------------------------------------------------------------------
# 测试维护/写门禁（test gate；维护期拒绝 Worker 领取与全部命令写）
# ---------------------------------------------------------------------------


class FixtureWriteGate:
    """结构 conform ``ChannelWriteGate``：记录 operation token；维护期拒绝写。

    只做测试门禁（不持久化运行模式）——生产运行模式门禁在组合根 CLI/Infrastructure
    装配；本 fixture 用它演示「维护只读期间确认/Worker 不产生新 Job」。
    """

    def __init__(self) -> None:
        self.maintenance = False
        self.operations: list[str] = []

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self.operations.append(operation)
        if self.maintenance:
            raise PermissionDeniedError(
                "operation is not allowed while the system is in maintenance read-only mode",
                details={"reason": "maintenance_read_only"},
            )

    def require_write_allowed_in_transaction(self, context: ExecutionContext, operation: str, conn: object) -> None:
        self.require_write_allowed(context, operation)


class _MonotonicClock:
    """确定性单调时钟（Worker/快照/读数共用；每秒推进）。

    起始点取相对 ``_T0`` 的小偏移（``_T0`` 早于真实时钟），保证 seed 全部发生在
    真实时钟之前；Web 路径未显式传时的默认 ``utc_now`` 晚于 seed，时间线一致。
    """

    def __init__(self, start: int = 100) -> None:
        self._next = t(start)

    def __call__(self) -> datetime:
        now = self._next
        self._next = now + timedelta(seconds=1)
        return now

    def now(self) -> datetime:
        return self.__call__()


class FixtureClock(_MonotonicClock):
    """Web ``ChannelClock`` / plan checks ``Clock`` 兼容别名（每次读取推进一次）。"""


# ---------------------------------------------------------------------------
# 真实 SQLite Availability Port（发送前 / 计划校验共享；读真实台账 − 占用）
# ---------------------------------------------------------------------------


class FixtureSkuEligibility:
    """与合成商品目录一致的当前版本及 SKU 归属。"""
    def require_product_skus(self, product_key, source_revision_id, sku_set):
        active = {
            (PRODUCT_ROJAS, REVISION_ROJAS): {SKU_STD, SKU_ROJ, SKU_RECOVERY, SKU_RECOVERY_QUEUED},
            (PRODUCT_NEGRA, REVISION_NEGRA): {SKU_NEG},
        }
        if not sku_set or not set(sku_set) <= active.get((product_key, source_revision_id), set()):
            raise NotFoundError("SKU outside fixture revision")


class SqliteAvailabilityPort:
    """实现 ``InventoryAvailabilityPort``：on_hand − 该 SKU 全部账号占用合计。

    读取与 store 同一数据库的真实 ``SQLiteInventoryLedgerRepository`` 与
    ``SQLiteChannelAllocationRepository``（真实只读推导；不写任何状态）。
    """

    def __init__(self, db: SQLiteDatabase) -> None:
        self._ledger = SQLiteInventoryLedgerRepository(db)
        self._allocations = SQLiteChannelAllocationRepository(db)

    def check_available_units(self, internal_sku: str) -> InventoryAvailability:
        balance = self._ledger.get_balance(internal_sku)
        if balance is None:
            raise NotFoundError(
                "the requested sku has no recorded availability",
                details={"field": "internal_sku", "reason": "not_found"},
            )
        exposure = sum(
            row.total_exposure_quantity
            for row in self._allocations.get_allocations(internal_sku)
        )
        return InventoryAvailability(
            internal_sku=internal_sku,
            available_base_units=max(balance.on_hand - exposure, 0),
            checked_at=t(9),
        )


# ---------------------------------------------------------------------------
# 真实计划校验服务 / AI 建议的 fixture 依赖
# ---------------------------------------------------------------------------


class FixturePlanChecksDeps:
    """真实 ``ChannelPlanChecksService`` 的窄 Port（账号/售价读真实 store）。"""

    def __init__(self, store: SQLiteChannelStore, availability: SqliteAvailabilityPort,
                 hero_coverage: Mapping[str, tuple[str, ...]]) -> None:
        self._store = store
        self._availability = availability
        self._hero_coverage = dict(hero_coverage)

    def get_account(self, channel_account_key: str) -> ChannelAccount | None:
        return self._store.get_account(channel_account_key)

    def current_price(
        self, channel_account_key: str, internal_sku: str,
        packaging_id: str | None = None,
    ) -> ChannelPriceRecord | None:
        records = tuple(
            self._store.list_price_records(
                channel_account_key, internal_sku, packaging_id=packaging_id,
            )
        )
        # ChannelPlanChecksService scopes current prices by the sale packaging.
        # Older records do not carry the field; treat them as single-piece prices
        # so they cannot satisfy a packaged plan by fallback.
        records = tuple(
            record for record in records
            if getattr(record, "packaging_id", None) == packaging_id
        )
        return records[-1] if records else None

    def check_members(
        self, members: Sequence[PlanMember], hero_version_refs: Sequence[str],
    ) -> HeroCheckResult:
        if not hero_version_refs:
            return HeroCheckResult(ok=False)
        missing: list[str] = []
        for member in members:
            covered = any(
                member.internal_sku in self._hero_coverage.get(ref, ())
                for ref in hero_version_refs
            )
            if not covered:
                missing.append(member.internal_sku)
        return HeroCheckResult(ok=not missing, missing_internal_skus=tuple(missing))

    def check_available_units(self, internal_sku: str) -> InventoryAvailability:
        return self._availability.check_available_units(internal_sku)


class FixtureAiProvider:
    """fake 统一 ``AiService``：不调用任何 Provider，只返回固定搜索词文本。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.reject = False

    def run(self, request: object, *, timeout_seconds: float) -> AiRunResult:
        self.calls.append(str(timeout_seconds))
        profile = getattr(request, "profile", None)
        assert isinstance(profile, ProfileSnapshot)
        now = datetime.now(timezone.utc)
        if self.reject:
            raise InvalidArgumentError(
                "ai suggestion failed",
                details={"field": "ai", "reason": "provider_unavailable"},
            )
        return AiRunResult(
            run_id=getattr(request, "run_id"),
            profile=profile,
            status=AiRunStatus.SUCCESS,
            raw_text='{"terms": ["calzas deportivas mujer", "calzas running compresion"]}',
            proposal={"terms": ["calzas deportivas mujer", "calzas running compresion"]},
            started_at=now,
            finished_at=now,
        )


class FixtureCategoryRecommendation:
    """Deterministic category-card responses for browser demos; never calls a provider."""

    MODES = frozenset({"success", "no-recommendation", "failure"})

    def __init__(self, mode: str = "success") -> None:
        if mode not in self.MODES:
            raise ValueError("unsupported fixture category recommendation mode")
        self.mode = mode

    def recommend(
        self, account: ChannelAccount, context: ExecutionContext, *, product_key: str,
        source_revision_id: str, search_term: str | None = None,
        search_terms: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        terms = list(search_terms or ([search_term] if search_term else []))
        if self.mode == "failure":
            raise InvalidArgumentError(
                "synthetic category recommendation failure",
                details={"field": "category_recommendation", "reason": "fixture_failure"},
            )
        if account.channel is Channel.PARIS:
            paris_candidates = [
                {
                    "family_id": CATEGORY_PARIS_ALT_FAMILY,
                    "family_name": "Leggings de invierno",
                    "category_id": CATEGORY_PARIS_ALT_LEAF,
                    "category_name": "Leggings térmicos",
                    "official_path": "Mujer / Invierno / Leggings de invierno / Leggings térmicos",
                    "path_status": "verified",
                    "source_search_terms": list(terms),
                },
                {
                    "family_id": CATEGORY_PARIS,
                    "family_name": "Calzas y Leggings",
                    "category_id": CATEGORY_PARIS,
                    "category_name": "Calzas y Leggings",
                    "official_path": "Mujer / Ropa / Calzas y Leggings",
                    "path_status": "verified",
                    "source_search_terms": list(terms),
                },
            ]
            recommended = CATEGORY_PARIS_ALT_LEAF if self.mode == "success" else None
            return {
                "source_revision_id": source_revision_id,
                "candidates": paris_candidates,
                "search_results": [{"search_term": term, "status": "success"} for term in terms],
                "family_selection": {
                    "status": "success", "selected_count": 2,
                    "selected_family_ids": [CATEGORY_PARIS_ALT_FAMILY, CATEGORY_PARIS],
                },
                "family_selection_batches": [],
                "family_tree_results": [
                    {"family_id": CATEGORY_PARIS_ALT_FAMILY, "status": "success", "candidate_count": 1},
                    {"family_id": CATEGORY_PARIS, "status": "success", "candidate_count": 2},
                ],
                "omissions": {
                    "family_catalog_limit": 500, "family_catalog_truncated": False,
                    "family_selection_limit": 6, "family_selection_truncated": False,
                    "leaf_limit": 96, "leaf_limit_reached": False,
                    "tree_failures": 0, "family_selection_failed": False,
                },
                "recommendation": {
                    "recommended_family_id": CATEGORY_PARIS_ALT_FAMILY if self.mode == "success" else None,
                    "recommended_category_id": recommended,
                    "reason": "推荐理由：标题与商品图片呈现冬季保暖 leggings；仍需人工核对类目路径。",
                    "uncertainties": ["候选站点资格在确认家族与类目后读取。"],
                },
                "ai_run": {"run_id": "fixture-paris-category-run", "profile_key": "fixture-category"}
                if self.mode == "success" else None,
            }
        candidates = [
            {
                "category_id": CATEGORY_ML,
                "name": "Calzas y Leggings",
                "path_from_root": [
                    {"id": "MLC1000", "name": "Ropa"},
                    {"id": CATEGORY_ML, "name": "Calzas y Leggings"},
                ],
                "path_status": "verified",
                "source_search_terms": list(terms),
            },
            {
                "category_id": CATEGORY_ML_2,
                "name": "Polerones",
                "path_from_root": [
                    {"id": "MLC1000", "name": "Ropa"},
                    {"id": CATEGORY_ML_2, "name": "Polerones"},
                ],
                "path_status": "verified",
                "source_search_terms": list(terms),
            },
        ]
        recommendation = {
            "recommended_category_id": CATEGORY_ML if self.mode == "success" else None,
            "reason": "合成演示：推荐一个官方候选，仍需人工确认。" if self.mode == "success"
            else "合成演示：现有候选不足以区分，暂不推荐。",
            "uncertainties": [] if self.mode == "success" else ["请展开候选列表并按完整路径人工核对。"],
        }
        return {
            "source_revision_id": source_revision_id,
            "candidates": candidates,
            "search_results": [{"search_term": term, "status": "success"} for term in terms],
            "recommendation": recommendation,
            "ai_run": {"run_id": "fixture-category-run", "profile_key": "fixture-category"}
            if self.mode == "success" else None,
        }


class FixturePayloadComposer:
    """fixture 专用确定性 payload 编译器（测试专用；生产默认装配不引用）。

    只从计划**显式字段**派生正式发布文档（content title/category/description +
    member price/publish_quantity/units_per_sale/internal_sku）；**不**从
    ``variant_key`` 猜测颜色 / 尺码 / 图片映射，也不携带任何内部身份或凭证内容。

    严格返回 ``ComposedPlanPayloads``（V2 整组逐 Listing payload）：
    ``one_listing_with_variations`` → 无 SKU 归属的恰好一项（单 Listing，保持既有
    冻结 hash 语义不变）；``one_listing_per_sku`` → 每个 member 恰一项、SKU 按
    ``plan.members`` 顺序归属。
    """

    def compose(self, plan: ListingPlan) -> ComposedPlanPayloads:
        if not isinstance(plan, ListingPlan):
            raise InvalidArgumentError(
                "plan must be a ListingPlan",
                details={"field": "plan", "reason": "invalid_plan"},
            )
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
            return ComposedPlanPayloads.single(self._single_document(plan))
        return ComposedPlanPayloads.per_sku(
            tuple(
                (member.internal_sku, self._sku_document(plan, member))
                for member in plan.members
            )
        )

    def _single_document(self, plan: ListingPlan) -> dict[str, Any]:
        """单 Listing（one_listing_with_variations）：整计划一个 Listing 携带全部
        member 变体。保持既有 fixture 派生文档逐字节不变（单 Listing 冻结 hash
        语义不变）。"""
        return {
            "schema_version": plan.schema_version,
            "title": plan.content.title,
            "category_id": plan.content.category_id,
            "description": plan.content.description,
            "members": [
                {
                    "internal_sku": member.internal_sku,
                    "price_clp": member.price_clp,
                    "publish_quantity": member.publish_quantity,
                    "units_per_sale": member.units_per_sale,
                }
                for member in plan.members
            ],
        }

    def _sku_document(self, plan: ListingPlan, member: PlanMember) -> dict[str, Any]:
        """one_listing_per_sku：每 member 独立的单 SKU 发布文档（SKU 归属使各组
        payload 内容互不相同、冻结 hash 各异）。"""
        return {
            "schema_version": plan.schema_version,
            "title": plan.content.title,
            "category_id": plan.content.category_id,
            "description": plan.content.description,
            "internal_sku": member.internal_sku,
            "price_clp": member.price_clp,
            "publish_quantity": member.publish_quantity,
            "units_per_sale": member.units_per_sale,
        }


# ---------------------------------------------------------------------------
# S7-01o 渠道图片准备真实链（真实 ChannelMediaPreparationService + 内存 repo）
# ---------------------------------------------------------------------------
# （仅供测试 / 真实浏览器验收；不读取文件、不联网、不访问凭证。）
#
# ``ChannelFixtureComposition`` 注入**真实** ``ChannelMediaPreparationService``
# （S7-01g4），后端携带：
#   - ``FixtureMediaSelectionResolver``（PlanMediaSelectionResolver）：从每个
#     ListingPlan.members 确定性派生完整媒体选择（每 SKU 一张 hero + 一张
#     detail），不读取磁盘媒体 / hero 版本清单；
#   - ``FixtureMediaUploadRepository``（ChannelMediaUploadRepository）：确定性的
#     内存 claim/settle/find_ready/find_content 实现（(channel_account_key,
#     sha256) 内容键；FAILED/UNKNOWN 命中 claim → ``ConflictError`` 禁止自动重试）；
#   - ``FixtureMediaUploader``（ChannelMediaUploader）：合成 fake，把每个媒体
#     直接推进 READY（不读文件 / 不联网 / 无凭证）。
# 确认前 Web ``POST .../media/actions {prepare}`` 的显式上传走真实服务；seed 的
# confirmed 计划以**预置 READY 状态**继续创建（不绕过 Web / 编译硬门禁 ——
# confirm 的只读 inspect 与编译层照常读取本 repo 判定 overall_ready）。


def _media_content_sha256(media_id: str) -> str:
    """内容寻址 sha256（确定性；只由合成 media_id 派生，不读取任何文件）。"""
    return hashlib.sha256(media_id.encode("utf-8")).hexdigest()


def _media_ref(
    owner: str, sku: str, role: MediaRole, ordinal: int,
) -> PlanMediaAssetRef:
    """单个 SKU 的确定性素材引用（media_id/sha256 全合成）。

    ``owner`` = 计划 ``plan_id``：每个计划的素材内容键 (account, sha256) 相互独立
    （同一 SKU 不跨计划共享 READY），使 seed 的每个 draft 都以 MISSING 起始、可被
    单独显式 prepare / 配置为 UNKNOWN —— fixture 仅作 UI 状态演示，不做跨计划内容
    去重。
    """
    media_id = f"fxm-{owner}-{sku}-{role.value}-{ordinal}"
    return PlanMediaAssetRef(
        internal_sku=sku,
        media_id=media_id,
        sha256=_media_content_sha256(media_id),
        role=role,
        ordinal=ordinal,
    )


def _selection_assets(plan: ListingPlan) -> tuple[PlanMediaAssetRef, ...]:
    """为计划生成 canonical 选择（每 SKU 一张 hero[0] + 一张 detail[0]，按计划隔离）。"""
    return tuple(
        _media_ref(plan.plan_id, member.internal_sku, role, ordinal)
        for member in plan.members
        for role, ordinal in ((MediaRole.HERO, 0), (MediaRole.DETAIL, 0))
    )


def _media_external_picture_id(media_id: str) -> str:
    """合成安全外部 picture id（READY 记录/uploader 共用；只含合成 token）。"""
    return f"fxm-pic-{media_id}"


class FixtureMediaSelectionResolver:
    """确定性 PlanMediaSelectionResolver：从计划 members 派生完整媒体选择。

    不读取 hero / Revision 媒体清单或任何文件；只按成员 SKU 生成一张 hero + 一张
    detail 引用（media_id / sha256 全为合成、确定性、与计划身份无关）。返回的选择
    覆盖每个 member（缺失/覆盖漂移由 ``build_media_selection`` 稳定阻断），供真实
    ``ChannelMediaPreparationService`` 消费。
    """

    def resolve_media_selection(self, plan: ListingPlan) -> PlanMediaSelection:
        if not isinstance(plan, ListingPlan):
            raise InvalidArgumentError(
                "plan must be a ListingPlan",
                details={"field": "plan", "reason": "invalid_type"},
            )
        return build_media_selection(
            plan=plan, assets=_selection_assets(plan),
        )


class FixtureMediaUploadRepository:
    """确定性内存 ChannelMediaUploadRepository（仅测试；零文件 / 零 SQLite）。

    内容键 = ``(channel_account_key, sha256)``；claim 原子 CAS、settle CAS 落终态、
    find_ready READY 特化、find_content 任意状态只读。语义与 S7-01g2 冻结合同一致：
    FAILED / UNKNOWN 命中 claim → ``ConflictError``（禁止自动重试）。时间取自注入
    时钟（每次读取推进一次，保持 seed 确定性）。
    """

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        self._records: dict[tuple[str, str], ChannelMediaUploadRecord] = {}
        self._by_upload_id: dict[str, tuple[str, str]] = {}

    # -- 只读 -------------------------------------------------------------

    def find_ready(
        self, *, channel_account_key: str, sha256: str,
    ) -> ChannelMediaUploadRecord | None:
        record = self.find_content(
            channel_account_key=channel_account_key, sha256=sha256,
        )
        if record is not None and record.status is UploadStatus.READY:
            return record
        return None

    def find_content(
        self, *, channel_account_key: str, sha256: str,
    ) -> ChannelMediaUploadRecord | None:
        return self._records.get((channel_account_key, sha256))

    # -- claim（IO 前原子 CAS；内容键去重 / 复用 / 自动重试拒绝） -------------

    def claim(
        self, *, upload_id: str, channel_account_key: str,
        media_id: str, sha256: str,
    ) -> ChannelMediaUploadRecord:
        key = (channel_account_key, sha256)
        existing = self._records.get(key)
        if existing is None:
            record = ChannelMediaUploadRecord(
                upload_id=upload_id,
                channel_account_key=channel_account_key,
                media_id=media_id,
                sha256=sha256,
                status=UploadStatus.PENDING,
                created_at=self._clock(),
                updated_at=self._clock(),
            )
            self._records[key] = record
            self._by_upload_id[upload_id] = key
            return record
        if existing.status in (UploadStatus.FAILED, UploadStatus.UNKNOWN):
            # 可能已尝试 / 已发送：禁止自动重试，须显式人工对账后以新意图处理。
            raise ConflictError(
                "a channel media upload already reached a terminal non-ready state; "
                "automatic retry is not allowed",
                details={"field": "status", "reason": "automatic_retry_forbidden"},
            )
        if (
            existing.channel_account_key != channel_account_key
            or existing.media_id != media_id
            or existing.sha256 != sha256
        ):
            raise ConflictError(
                "a channel media upload record drifted for the same content key",
                details={"field": "status", "reason": "content_drift"},
            )
        return existing  # PENDING 幂等复用；READY 缓存复用（内容相等已复核）。

    # -- settle（CAS 落终态；终态等内容幂等返回原记录） -----------------------

    def settle(
        self, *, upload_id: str, status: UploadStatus,
        external_picture_id: str | None = None, failure_kind: object = None,
    ) -> ChannelMediaUploadRecord:
        key = self._by_upload_id.get(upload_id)
        if key is None:
            raise NotFoundError(
                "a channel media upload record was not found for settle",
                details={"field": "upload_id", "reason": "upload_record_not_found"},
            )
        existing = self._records[key]
        if status is UploadStatus.READY:
            updated = existing.mark_ready(
                external_picture_id=external_picture_id, at=self._clock(),
            )
        elif status is UploadStatus.FAILED:
            updated = existing.mark_failed(kind=failure_kind, at=self._clock())
        elif status is UploadStatus.UNKNOWN:
            updated = existing.mark_unknown(at=self._clock())
        else:
            raise InvalidStateError(
                "settle requires a terminal upload status",
                details={"field": "status", "reason": "illegal_transition"},
            )
        self._records[key] = updated
        return updated


class FixtureMediaUploader:
    """合成 ChannelMediaUploader：把每个媒体直接推进 READY（不读文件 / 不联网）。

    ``upload`` 只返回 READY ``MediaUploadOutcome``（external_picture_id 为合成
    token）；``uploads`` 记录每次调用（测试可复核显式 prepare 触发的上传次数）。
    """

    def __init__(self) -> None:
        self.uploads: list[tuple[str, str, str]] = []

    def upload(
        self, *, channel_account_key: str, media_id: str, sha256: str,
    ) -> MediaUploadOutcome:
        self.uploads.append((channel_account_key, media_id, sha256))
        return MediaUploadOutcome(
            status=UploadStatus.READY,
            external_picture_id=_media_external_picture_id(media_id),
        )


# ---------------------------------------------------------------------------
# 媒体组受控实现（向导第 2 步：工作区 + Hero 只读；其余媒体端点拒绝）
# ---------------------------------------------------------------------------


class FixtureMediaWorkspaceQuery:
    def __init__(self, products: Mapping[str, dict[str, Any]]) -> None:
        self._products = products

    def query(self, product_key: object, context: object) -> MediaWorkspaceView:
        _require_read(context)
        return media_workspace_view(self._products, str(product_key))


class FixtureProductCatalogQuery:
    """全局商品目录只读投影；供新建渠道计划的商品下拉使用。"""

    def __init__(self, products: Mapping[str, dict[str, Any]]) -> None:
        self._products = products

    def _summary(self, key: str, product: Mapping[str, Any]) -> CatalogProductSummary:
        skus = tuple(product.get("skus") or ())
        return CatalogProductSummary(
            product_key=key, name=str(product["name"]),
            product_type_key=str(product["type_key"]), status="active",
            revision_id=str(product["revision_id"]),
            revision_number=int(product.get("revision_number", 1)),
            style_count=1, variant_count=len(skus),
            active_variant_count=len(skus), thumbnail_sha256=None,
        )

    def list_products(self, context: object) -> CatalogListing:
        _require_read(context)
        return CatalogListing(tuple(
            self._summary(key, self._products[key])
            for key in sorted(self._products)
        ))

    def get_product(self, product_key: object, context: object) -> CatalogProductDetail:
        _require_read(context)
        key = str(product_key)
        product = self._products.get(key)
        if product is None:
            raise NotFoundError(
                "the requested product does not exist",
                details={"field": "product_key", "reason": "not_found"},
            )
        variants = tuple(
            CatalogVariantView(
                variant_id=f"v-{key}-{index}",
                variant_key=str(product["variants"][sku][0]),
                status="active",
                color=product["variants"][sku][1].get("color"),
                size=product["variants"][sku][1].get("size"),
                media_count=0, thumbnail_sha256=None,
            )
            for index, sku in enumerate(product["skus"], start=1)
        )
        style = CatalogStyleView(
            style_id=f"s-{key}", style_key="DEFAULT", name=str(product["name"]),
            status="active", variant_count=len(variants),
            active_variant_count=len(variants), variants=variants,
        )
        summary = self._summary(key, product)
        return CatalogProductDetail(
            product_key=summary.product_key, name=summary.name,
            product_type_key=summary.product_type_key, status=summary.status,
            revision_id=summary.revision_id, revision_number=summary.revision_number,
            style_count=1, variant_count=summary.variant_count,
            active_variant_count=summary.active_variant_count,
            thumbnail_sha256=None, styles=(style,),
        )


class FixtureHeroQuery:
    def __init__(self, heroes: Mapping[str, tuple[str, tuple[str, ...]]]) -> None:
        self._heroes = dict(heroes)

    def list(self, product_key: object, context: object) -> Sequence[HeroVersionView]:
        _require_read(context)
        key = str(product_key)
        rows = [
            _hero_view(hero_id, key)
            for hero_id, (owner, _skus) in sorted(self._heroes.items())
            if owner == key
        ]
        if not rows:
            raise NotFoundError(
                "the requested product does not exist",
                details={"field": "product_key", "reason": "not_found"},
            )
        return tuple(rows)

    def get(self, product_key: object, hero_version_id: object, context: object) -> HeroVersionView:
        _require_read(context)
        key = str(product_key)
        row = self._heroes.get(str(hero_version_id))
        if row is None or row[0] != key:
            raise NotFoundError(
                "the requested hero version does not exist",
                details={"field": "hero_version_id", "reason": "not_found"},
            )
        return _hero_view(str(hero_version_id), key)


class _DenyMediaService:
    """媒体组里渠道验收不触达的写/查询服务：结构 conform 且 fail-closed。"""

    def _deny(self, *_args: Any, **_kwargs: Any) -> Any:
        raise InvalidArgumentError(
            "this media service is not enabled in the channel browser fixture",
            details={"field": "service", "reason": "dependency_invalid"},
        )

    execute = _deny
    list = _deny
    read = _deny
    upload = _deny


def _hero_view(hero_id: str, product_key: str) -> HeroVersionView:
    return HeroVersionView(
        hero_version_id=hero_id,
        product_key=product_key,
        version_name=f"主图版本 {hero_id}",
        status=HeroVersionStatus.READY,
        created_by="system:media",
        created_at=t(1),
        updated_at=t(2),
    )


def media_workspace_view(
    products: Mapping[str, dict[str, Any]], product_key: str,
) -> MediaWorkspaceView:
    """按目录 key 返回合成媒体工作区视图（真实 ``MediaWorkspaceView`` DTO）。"""
    product = products.get(product_key)
    if product is None:
        raise NotFoundError(
            "the requested product does not exist",
            details={"field": "product_key", "reason": "not_found"},
        )
    variants: list[MediaWorkspaceVariantView] = []
    for index, sku in enumerate(product["skus"], start=1):
        variant_key, dimensions = product["variants"][sku]
        variants.append(
            MediaWorkspaceVariantView(
                variant_id=f"v-{product_key}-{index}",
                variant_key=variant_key,
                status="active",
                dimensions=dimensions,
                internal_sku=sku,
                detail_media=(),
            )
        )
    style = MediaWorkspaceStyleView(
        style_id=f"s-{product_key}",
        style_key="DEFAULT",
        name=product["name"],
        status="active",
        variants=tuple(variants),
    )
    return MediaWorkspaceView(
        product_key=product_key,
        product_name=product["name"],
        product_status="active",
        product_type_key=product["type_key"],
        revision_id=product["revision_id"],
        revision_number=product["revision_number"],
        style_count=1,
        variant_count=len(variants),
        active_variant_count=len(variants),
        styles=(style,),
        # 合成商品事实（仅测试数据；不读真实数据）：供发布第 2 步语义别名映射验收。
        product_facts=tuple(sorted(product.get("facts", {}).items())),
    )


def _require_read(context: object) -> ExecutionContext:
    if not isinstance(context, ExecutionContext):
        raise InvalidArgumentError(
            "context must be an ExecutionContext",
            details={"field": "context", "reason": "request_invalid"},
        )
    from commerce_ops.application.contracts import Capability
    if not context.has_capability(Capability.READ):
        raise PermissionDeniedError(
            "actor lacks the read capability",
            details={"reason": "read_required"},
        )
    return context


# ---------------------------------------------------------------------------
# 权威目录/台账 seed（product/revision/sku 行 + ledger on_hand；channel 实体不在此）
# ---------------------------------------------------------------------------


def _seed_catalog_graph(db: SQLiteDatabase) -> None:
    """权威 FK 链：mutation → product → revision → 每 SKU（v11 trigger 开户 0）。

    与仓库既有权威 seed 同构（test_channel_store_sqlite.seed_graph）；只建立目录
    管道行（渠道实体一律经真实 store / 命令服务写入）。
    """
    import sqlite3

    conn = sqlite3.connect(db.path, autocommit=True)
    conn.execute("PRAGMA foreign_keys = ON")
    fixed = "2026-09-01T12:00:00.000000+00:00"
    hex64 = "a" * 64
    catalog = {
        PRODUCT_ROJAS: (REVISION_ROJAS, (SKU_STD, SKU_ROJ, SKU_RECOVERY, SKU_RECOVERY_QUEUED)),
        PRODUCT_NEGRA: (REVISION_NEGRA, (SKU_NEG,)),
    }
    try:
        with conn:
            conn.execute(
                "INSERT INTO mutation_journal (mutation_id, operation, status,"
                " idempotency_key, payload_ref, created_at, updated_at,"
                " completed_at, needs_review_reason)"
                " VALUES ('mut-cat', 'product.apply', 'completed', 'idem-cat',"
                " NULL, ?, ?, ?, NULL)",
                (fixed, fixed, fixed),
            )
            for number, (product_key, (revision_id, skus)) in enumerate(catalog.items(), start=1):
                conn.execute(
                    "INSERT INTO sku_product_allocations (product_id, product_key,"
                    " product_type_key, category_code, product_number, legacy_key,"
                    " created_at) VALUES (?, ?, 'chal', 'CHA', ?, 0, ?)",
                    (product_key, product_key, number, fixed),
                )
                conn.execute(
                    "INSERT INTO product_revisions (revision_id, product_key,"
                    " revision_number, parent_revision_id, product_sha256,"
                    " media_manifest_sha256, mutation_id, changed_by, change_reason,"
                    " restored_from_revision_id, created_at)"
                    " VALUES (?, ?, 1, NULL, ?, ?, 'mut-cat', 'alice', NULL, NULL, ?)",
                    (revision_id, product_key, hex64, hex64, fixed),
                )
                for sku in skus:
                    conn.execute(
                        "INSERT INTO sku_assignments (internal_sku, product_id,"
                        " variant_id, variant_key, variant_legacy_key, basis_json,"
                        " created_at) VALUES (?, ?, ?, ?, 0, '{}', ?)",
                        (sku, product_key, f"var-{sku}", f"vk-{sku}", fixed),
                    )
    finally:
        conn.close()


def _set_on_hand(db: SQLiteDatabase, sku: str, value: int, suffix: str) -> None:
    """把 SKU 余额设到目标值（真实 ledger ``commit_adjustment``；0 差额跳过）。"""
    ledger = SQLiteInventoryLedgerRepository(db)
    balance = ledger.get_balance(sku)
    if balance is None:
        raise AssertionError(f"sku {sku} has no ledger account")
    delta = value - balance.on_hand
    if delta == 0:
        return
    ledger.commit_adjustment(
        InventoryAdjustmentRequest(
            operation_id=f"op-onhand-{suffix}",
            actor_id="bob",
            reason="fixture sets on hand",
            idempotency_key=f"idem-onhand-{suffix}",
            occurred_at=t(1),
            lines=(
                InventoryAdjustmentLine(
                    internal_sku=sku,
                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                    quantity_delta=delta,
                ),
            ),
        )
    )


def _ctx(actor: str, *, idempotency_key: str | None = None) -> ExecutionContext:
    if actor not in DEMO_USERS:
        raise ValueError("actor must be one of the demo users")
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=capabilities_for_role(DEMO_USERS[actor]),
        request_id="fixture-rid",
        idempotency_key=idempotency_key,
    )


# ---------------------------------------------------------------------------
# 真实服务/Worker 驱动的确定性 seed
# ---------------------------------------------------------------------------


def _content(channel: Channel, category_id: str, title: str) -> ListingContent:
    return ListingContent(
        category_id=category_id, title=title,
        description="Calzas deportivas de alta compresión",
        attributes={"COLOR": "rojo", "MARCA": "Sporty"},
    )


def _member(
    sku: str, price: int, quantity: int = 2, units: int = 1,
    variant_key: str | None = None,
) -> PlanMember:
    return PlanMember(
        internal_sku=sku, variant_key=variant_key or f"var-{sku}", price_clp=price,
        publish_quantity=quantity, units_per_sale=units, seller_sku=None,
    )


class _SeedDriver:
    """seed 编排：账号 / 售价 / 计划 / 确认 / 真实 Worker 执行（确定性顺序）。"""

    def __init__(
        self,
        store: SQLiteChannelStore,
        commands: ChannelCommandService,
        worker: ChannelWorker,
        adapters: Mapping[Channel, FakeMarketplaceAdapter],
        clock: FixtureClock,
    ) -> None:
        self._store = store
        self._commands = commands
        self._worker = worker
        self._adapters = dict(adapters)
        self._clock = clock
        self._publisher = _ctx("peter", idempotency_key=None)

    def save_account(self, account: ChannelAccount) -> None:
        self._store.save_account(account)

    def price(self, account_key: str, sku: str, amount: int) -> None:
        self._commands.set_channel_price(
            _ctx("bob", idempotency_key=f"seed-price-{account_key}-{sku}-{amount}"),
            channel_account_key=account_key, internal_sku=sku, amount=amount,
            note="开售定价",
        )

    def plan_draft(
        self, plan_id: str, account_key: str, product_key: str, revision_id: str,
        channel: Channel, members: tuple[PlanMember, ...], content: ListingContent,
        hero_refs: tuple[str, ...], version: tuple[str, str, str],
        listing_mode: ListingMode = ListingMode.ONE_LISTING_WITH_VARIATIONS,
    ) -> ListingPlan:
        # 两个旧计划保留历史本地库存门禁，其余样例走新建直接刊登流程。
        if plan_id in (PLAN_ML_BLOCKED, PLAN_NEGRA_DRAFT):
            from commerce_ops.application.channel.plans import InventoryPolicy
            legacy = ListingPlan(
                plan_id=plan_id, channel=channel, channel_account_key=account_key,
                product_key=product_key, source_revision_id=revision_id,
                listing_mode=listing_mode, members=members, content=content,
                account_config_snapshot=self._store.get_account(account_key).config_profile,
                adapter_version=version[0], rules_version=version[1], schema_version=version[2],
                created_by="bob", created_at=self._clock.now(), hero_version_refs=hero_refs,
                inventory_policy=InventoryPolicy.LEGACY_LOCAL)
            self._store.save_plan(legacy)
            return legacy
        draft = self._commands.create_plan_draft(
            _ctx("bob", idempotency_key=f"seed-plan-{plan_id}"),
            plan_id=plan_id, channel_account_key=account_key,
            product_key=product_key, source_revision_id=revision_id,
            listing_mode=listing_mode, members=members,
            content=content, hero_version_refs=hero_refs,
            adapter_version=version[0], rules_version=version[1],
            schema_version=version[2], created_at=self._clock.now(),
        )
        return draft

    def plan_checked(self, plan_id: str) -> None:
        """把 DRAFT 附上全绿校验行（等价真实确认前 checks 全过的持久化结果）。"""
        validation = PlanValidation()
        for check in ("category_schema", "prices_set", "hero_selected", "final_preflight"):
            validation = validation.append(
                PlanCheck(check=check, ok=True, checked_at=self._clock.now()))
        self._commands.update_plan_draft(
            _ctx("peter", idempotency_key=f"seed-check-{plan_id}"),
            plan_id=plan_id, validation=validation, at=self._clock.now(),
        )

    def confirm(self, plan_id: str) -> PlanConfirmResult:
        plan = self._store.get_plan(plan_id)
        assert plan is not None
        self.plan_checked(plan_id)
        doc = {
            "schema_version": plan.schema_version,
            "title": plan.content.title,
            "category_id": plan.content.category_id,
            "members": [
                {"internal_sku": m.internal_sku, "price_clp": m.price_clp,
                 "publish_quantity": m.publish_quantity,
                 "units_per_sale": m.units_per_sale}
                for m in plan.members
            ],
        }
        context = _ctx("peter", idempotency_key=f"seed-confirm-{plan_id}")
        if plan.listing_mode is ListingMode.ONE_LISTING_PER_SKU:
            payloads = ComposedPlanPayloads.per_sku([
                (member.internal_sku, {
                    "schema_version": plan.schema_version,
                    "title": plan.content.title,
                    "category_id": plan.content.category_id,
                    "description": plan.content.description,
                    "internal_sku": member.internal_sku,
                    "price_clp": member.price_clp,
                    "publish_quantity": member.publish_quantity,
                    "units_per_sale": member.units_per_sale,
                }) for member in plan.members
            ])
            return self._commands.confirm_plan(
                context, plan_id=plan_id, payloads=payloads, at=self._clock.now(),
            )
        return self._commands.confirm_plan(
            context, plan_id=plan_id, payload_document=doc, at=self._clock.now(),
        )

    def worker_drain(self, expected: int) -> int:
        """循环真实 ``ChannelWorker.run_once`` 直到空闲；返回处理 Job 数。"""
        processed = 0
        while processed < expected and self._worker.run_once(at=self._clock.now()):
            processed += 1
        return processed

    def register_publish_behavior(
        self, plan_id: str, behavior: str, internal_skus: Sequence[str] | None = None,
    ) -> None:
        """按确认派生 listing_key 配置 publish 行为（worker 执行用）。"""
        listing_keys = ([f"lst-{plan_id}-{sku}" for sku in internal_skus]
                        if internal_skus else [f"lst-{plan_id}"])
        for adapter in self._adapters.values():
            for listing_key in listing_keys:
                adapter.publish_behavior[listing_key] = behavior


# ---------------------------------------------------------------------------
# 组合容器
# ---------------------------------------------------------------------------


class FixtureParisSizeMeasurements:
    """Synthetic, read-only Revision projection required by the Paris wizard.

    The fixture catalog does not contain confirmed measurement facts, so this
    service truthfully returns an empty record set while preserving the current
    synthetic Revision and active SKU identities. It never mutates product data.
    """

    def __init__(self, products: Mapping[str, Mapping[str, Any]]) -> None:
        self._products = products

    def get(self, product_key: str, context: ExecutionContext) -> dict[str, object]:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("read capability is required", details={"reason": "read_required"})
        product = self._products.get(product_key)
        if product is None:
            raise NotFoundError("the synthetic product was not found", details={"reason": "product_missing"})
        variants = product.get("variants", {})
        sku_options = [
            {"internal_sku": sku, "variant_key": variants.get(sku, ("", {}))[0], "active": True}
            for sku in product.get("skus", ())
        ]
        return {"revision_id": product["revision_id"], "records": [], "sku_options": sku_options}

    def update(self, command: SizeMeasurementsCommand, context: ExecutionContext) -> None:
        raise PermissionDeniedError(
            "synthetic browser fixture measurements are read only",
            details={"reason": "fixture_read_only"},
        )


@dataclass
class ChannelFixtureComposition:
    """S6-05C 浏览器 fixture 组合：真实临时 SQLite + 真实服务/Worker/只读服务。

    ``close()`` 删除临时数据目录（幂等；进程退出 atexit 兜底）。测试可用
    ``store`` / ``database`` 直接复核持久化状态（浏览器刷新等价于重读同一 SQLite）。
    """

    base_dir: str | None = None
    category_recommendation_mode: str = "success"

    def __post_init__(self) -> None:
        validate_fixture_environment()
        base_dir = self.base_dir or tempfile.mkdtemp(prefix="pi-s6-05c-channel-")
        db_dir = os.path.join(base_dir, "db")
        os.makedirs(db_dir, exist_ok=True)
        self.base_dir = base_dir
        db_path = os.path.join(db_dir, "commerce-ops.sqlite3")
        database = SQLiteDatabase(db_path)
        applied = database.migrate()
        assert applied, "migration must apply at least one version on a fresh root"
        self.database = database
        self.db_path = db_path

        # 目录 / 台账管道（product/revision/sku/ledger）。
        _seed_catalog_graph(database)
        _set_on_hand(database, SKU_STD, 500, "std")
        _set_on_hand(database, SKU_ROJ, 300, "roj")
        _set_on_hand(database, SKU_RECOVERY, 300, "recovery")
        _set_on_hand(database, SKU_RECOVERY_QUEUED, 300, "recovery-queued")
        _set_on_hand(database, SKU_NEG, 0, "neg")

        # 真实存储面。
        self.store = SQLiteChannelStore(database)
        self.snapshot_repo = SQLiteObservedSnapshotRepository(database)

        # 门禁 / 时钟 / 可用性（真实只读推导）。
        self.gate = FixtureWriteGate()
        self.clock = FixtureClock()
        self.availability = SqliteAvailabilityPort(database)

        # 真实 Application 服务。
        self.query = ChannelQueryService(store=self.store)
        self.commands = ChannelCommandService(store=self.store, write_gate=self.gate)

        # fake marketplace + 真实 Bridge → 真实只读服务。
        self.adapters: dict[Channel, FakeMarketplaceAdapter] = {
            Channel.MERCADO_LIBRE: FakeMarketplaceAdapter(Channel.MERCADO_LIBRE),
            Channel.PARIS: FakeMarketplaceAdapter(Channel.PARIS),
        }
        self.bridges: dict[Channel, ChannelAdapterBridge] = {
            channel: ChannelAdapterBridge(
                adapter=adapter, channel=channel,
                failure_types=(FakeChannelFailure,),
                transport_types=(FakeTransportError,),
            )
            for channel, adapter in self.adapters.items()
        }
        self.read_services = ChannelReadServices(
            adapters=self.bridges,
            snapshot_store=self.snapshot_repo,
            now=self.clock.now,
        )

        # 真实 Worker（store + fake adapters + 真实可用性 Port + 测试门禁）。
        self.worker = ChannelWorker(
            store=self.store,
            adapters={channel: adapter for channel, adapter in self.adapters.items()},
            availability=self.availability, sku_eligibility=FixtureSkuEligibility(),
            write_gate=self.gate,
            clock=self.clock.now,
        )
        self.seed_driver = _SeedDriver(
            self.store, self.commands, self.worker, self.adapters, self.clock,
        )
        # 真实校验 / AI 建议。
        self.hero_coverage: dict[str, tuple[str, ...]] = {
            HERO_ML_1: (SKU_STD, SKU_ROJ), HERO_ML_2: (SKU_NEG,),
            HERO_PARIS_1: (SKU_STD, SKU_ROJ, SKU_RECOVERY, SKU_RECOVERY_QUEUED),
        }
        checks_deps = FixturePlanChecksDeps(
            self.store, self.availability, self.hero_coverage,
        )
        self.plan_checks = ChannelPlanChecksService(
            accounts=checks_deps, prices=checks_deps, heroes=checks_deps,
            inventory=checks_deps, sku_eligibility=FixtureSkuEligibility(),
            resolver=_Resolver(self.adapters), clock=self.clock,
        )
        provider = FixtureAiProvider()
        self.ai_provider = provider
        self.ai = ChannelAiSuggestionService(
            ai=provider, profile=self._ai_profile(),
            run_id_factory=lambda now: f"run-{now.strftime('%Y%m%d%H%M%S%f')}",
            clock=self.clock.now, timeout_seconds=5.0,
        )
        self.category_recommendation = FixtureCategoryRecommendation(self.category_recommendation_mode)
        self.composer = FixturePayloadComposer()

        # ---- S7-01o 真实渠道图片准备链（确定性内存 repo + 合成 fake uploader）----
        self.media_repo = FixtureMediaUploadRepository(clock=self.clock.now)
        self.media_resolver = FixtureMediaSelectionResolver()
        self.media_uploader = FixtureMediaUploader()
        self.media_preparation = ChannelMediaPreparationService(
            resolver=self.media_resolver,
            repository=self.media_repo,
            uploader=self.media_uploader,
            upload_id_factory=self._upload_id_factory,
            clock=self.clock.now,
        )

        # 媒体/向导只读（商品目录内存视图；channel 实体不在媒体侧）。
        self.products = _products_view()
        self.product_catalog = FixtureProductCatalogQuery(self.products)
        self.heroes = {
            HERO_ML_1: (PRODUCT_ROJAS, (SKU_STD, SKU_ROJ)),
            HERO_ML_2: (PRODUCT_NEGRA, (SKU_NEG,)),
            HERO_PARIS_1: (PRODUCT_ROJAS, (SKU_STD, SKU_ROJ, SKU_RECOVERY, SKU_RECOVERY_QUEUED)),
        }
        self.media_workspace_query = FixtureMediaWorkspaceQuery(self.products)
        self.hero_query = FixtureHeroQuery(self.heroes)
        self.unused_media = _DenyMediaService()

        self._seed()

    # ---- 真实 seed（账号经 store；售价/计划/执行经真实命令 + 真实 Worker） ------

    def _seed(self) -> None:
        driver = self.seed_driver
        store = self.store
        # 账号。
        driver.save_account(_account(
            ACCOUNT_ML, Channel.MERCADO_LIBRE,
            config={"listing_type_id": "gold_pro"},
        ))
        driver.save_account(_account(
            ACCOUNT_ML_MULTI, Channel.MERCADO_LIBRE,
            config={"listing_type_id": "gold_pro", "fixture_profile": "multi_size"},
        ))
        driver.save_account(_account(
            ACCOUNT_ML_OFF, Channel.MERCADO_LIBRE,
            status=ChannelAccountStatus.DISABLED,
        ))
        driver.save_account(_account(
            ACCOUNT_PARIS, Channel.PARIS,
            config={"delivery_mode": "cencosud"},
        ))
        # 售价（真实命令服务追加；金额 = 计划 member 确认价）。
        driver.price(ACCOUNT_ML, SKU_STD, 15990)
        driver.price(ACCOUNT_ML, SKU_ROJ, 16990)
        driver.price(ACCOUNT_ML, SKU_NEG, 9900)
        driver.price(ACCOUNT_ML_MULTI, SKU_STD, 15990)
        driver.price(ACCOUNT_ML_MULTI, SKU_ROJ, 16990)
        driver.price(ACCOUNT_PARIS, SKU_STD, 15990)
        driver.price(ACCOUNT_PARIS, SKU_ROJ, 16990)
        driver.price(ACCOUNT_PARIS, SKU_RECOVERY, 14990)
        driver.price(ACCOUNT_PARIS, SKU_RECOVERY_QUEUED, 13990)

        ml_calzas = _content(Channel.MERCADO_LIBRE, CATEGORY_ML, "Calzas rojas de compresión")
        ml_polera = _content(Channel.MERCADO_LIBRE, CATEGORY_ML_2, "Polera negra deportiva")
        paris_calzas = _content(Channel.PARIS, CATEGORY_PARIS, "Calzas rojas de compresión")

        def mk(
            plan_id: str, product_key: str, revision_id: str, content: ListingContent,
            members: tuple[PlanMember, ...], hero: tuple[str, ...],
        ) -> None:
            driver.plan_draft(
                plan_id, ACCOUNT_ML, product_key, revision_id,
                Channel.MERCADO_LIBRE, members, content, hero, ML_VERSION,
            )

        # P1 ok（Mercado calzas）：确认 + Worker 成功 → ACTIVE + SUCCEEDED 历史。
        mk(PLAN_ML_OK, PRODUCT_ROJAS, REVISION_ROJAS, ml_calzas,
           (_member(SKU_STD, 15990), _member(SKU_ROJ, 16990, 1)), (HERO_ML_1,))
        driver.register_publish_behavior(PLAN_ML_OK, "ok")
        self._confirm_seed(PLAN_ML_OK)
        assert driver.worker_drain(1) == 1
        # P2 live-fail：发布成功（外部 ID 已回填）但随后实时读取失败 → stale 演示。
        mk(PLAN_ML_LIVEFAIL, PRODUCT_ROJAS, REVISION_ROJAS, ml_calzas,
           (_member(SKU_STD, 15990),), (HERO_ML_1,))
        driver.register_publish_behavior(PLAN_ML_LIVEFAIL, "ok")
        self._confirm_seed(PLAN_ML_LIVEFAIL)
        assert driver.worker_drain(1) == 1
        livefail_listing = store.get_listing(ACCOUNT_ML, f"lst-{PLAN_ML_LIVEFAIL}")
        assert livefail_listing is not None and livefail_listing.external_listing_id
        # 真实快照仓库预置最近成功观测（随后失败时 stale 展示；不伪装实时）。
        from commerce_ops.application.channel import ObservedSnapshot
        self.snapshot_repo.put(ObservedSnapshot(
            listing_key=livefail_listing.listing_key,
            channel=livefail_listing.channel,
            channel_account_key=ACCOUNT_ML,
            observed_at=t(300),
            external_listing_id=livefail_listing.external_listing_id,
            values={"channel_status": "active", "available_units": 10},
        ))
        self.adapters[Channel.MERCADO_LIBRE].read_behavior[
            str(livefail_listing.external_listing_id)] = "classified"
        # P3 fail：Worker 已分类失败 → Submission FAILED（无外部 ID）。
        mk(PLAN_ML_FAIL, PRODUCT_ROJAS, REVISION_ROJAS, ml_calzas,
           (_member(SKU_ROJ, 16990, 1),), (HERO_ML_1,))
        # This fixture failure is explicitly known to happen before any remote write,
        # so it is the one safe FAILED seed eligible for explicit resubmission.
        driver.register_publish_behavior(PLAN_ML_FAIL, "classified_no_remote_side_effect")
        self._confirm_seed(PLAN_ML_FAIL)
        assert driver.worker_drain(1) == 1
        # P4 unknown：Worker 不确定传输 → Submission UNKNOWN（只读对账入口）。
        mk(PLAN_ML_UNKNOWN, PRODUCT_ROJAS, REVISION_ROJAS, ml_calzas,
           (_member(SKU_STD, 15990),), (HERO_ML_1,))
        driver.register_publish_behavior(PLAN_ML_UNKNOWN, "transport")
        self._confirm_seed(PLAN_ML_UNKNOWN)
        assert driver.worker_drain(1) == 1
        # P5 blocked（polera；SKU_NEG 可用 0）：Worker 发送前门禁 → BLOCKED 库存不足。
        mk(PLAN_ML_BLOCKED, PRODUCT_NEGRA, REVISION_NEGRA, ml_polera,
           (_member(SKU_NEG, 9900, 1),), (HERO_ML_2,))
        driver.register_publish_behavior(PLAN_ML_BLOCKED, "ok")  # 门禁应拦截、不发
        self._confirm_seed(PLAN_ML_BLOCKED)
        assert driver.worker_drain(1) == 1
        # P6 draft（向导恢复）+ negra draft（确认时 checks_failed 演示）。
        mk(PLAN_ML_DRAFT, PRODUCT_ROJAS, REVISION_ROJAS, ml_calzas,
           (_member(SKU_STD, 15990),), (HERO_ML_1,))
        mk(PLAN_NEGRA_DRAFT, PRODUCT_NEGRA, REVISION_NEGRA, ml_polera,
           (_member(SKU_NEG, 9900, 1),), (HERO_ML_2,))

        # Paris：确认 + Worker 成功。
        driver.plan_draft(
            PLAN_PARIS_OK, ACCOUNT_PARIS, PRODUCT_ROJAS, REVISION_ROJAS,
            Channel.PARIS, (_member(SKU_STD, 15990),), paris_calzas,
            (HERO_PARIS_1,), PARIS_VERSION,
        )
        driver.register_publish_behavior(PLAN_PARIS_OK, "ok")
        self._confirm_seed(PLAN_PARIS_OK)
        assert driver.worker_drain(1) == 1
        driver.plan_draft(
            PLAN_PARIS_DRAFT, ACCOUNT_PARIS, PRODUCT_ROJAS, REVISION_ROJAS,
            Channel.PARIS, (_member(SKU_STD, 15990),), paris_calzas,
            (HERO_PARIS_1,), PARIS_VERSION,
        )
        recovery_members = (
            _member(SKU_STD, 15990, variant_key="STD"),
            _member(SKU_ROJ, 16990, variant_key="ROJ"),
            _member(SKU_RECOVERY, 14990, variant_key="RECOVERY"),
            _member(SKU_RECOVERY_QUEUED, 13990, variant_key="RECOVERY-QUEUED"),
        )
        driver.plan_draft(
            PLAN_PARIS_RECOVERY, ACCOUNT_PARIS, PRODUCT_ROJAS, REVISION_ROJAS,
            Channel.PARIS, recovery_members,
            ListingContent(
                category_id=CATEGORY_PARIS,
                title="Calzas rojas para recuperación",
                description="Contenido original retenido para revisar la recuperación.",
                attributes={"BRAND": "Sporty", "MODEL": "CR-2026"},
                variation_attributes={
                    SKU_STD: {"COLOR": "COLOR_RED", "SIZE": "SIZE_M"},
                    SKU_ROJ: {"COLOR": "COLOR_RED", "SIZE": "SIZE_L"},
                    SKU_RECOVERY: {"COLOR": "COLOR_RED", "SIZE": "SIZE_S"},
                    SKU_RECOVERY_QUEUED: {"COLOR": "COLOR_RED", "SIZE": "SIZE_XL"},
                },
                paris_description_attribute_id="DESCRIPTION_LONG",
                paris_classification=ParisClassification(
                    family_id=CATEGORY_PARIS, category_id=CATEGORY_PARIS,
                ),
                paris_pricing=ParisPricing(
                    store_price_id="paris-store-main",
                    price_type_id="paris-price-standard",
                ),
            ),
            (HERO_PARIS_1,), PARIS_RECOVERY_VERSION,
            listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        )
        driver.register_publish_behavior(PLAN_PARIS_RECOVERY, "ok", (SKU_STD,))
        driver.register_publish_behavior(PLAN_PARIS_RECOVERY, "category_invalid", (SKU_ROJ, SKU_RECOVERY))
        self._confirm_seed(PLAN_PARIS_RECOVERY)
        assert driver.worker_drain(3) == 3  # 留下一项 PENDING/QUEUED，供同计划恢复范围选择。
        driver.plan_draft(
            PLAN_PARIS_RECOVERY_QUEUED, ACCOUNT_PARIS, PRODUCT_ROJAS, REVISION_ROJAS,
            Channel.PARIS, (_member(SKU_STD, 15990),), paris_calzas,
            (HERO_PARIS_1,), PARIS_VERSION,
        )
        self._confirm_seed(PLAN_PARIS_RECOVERY_QUEUED)  # 留在 QUEUED，供未发送资格选择。

    # ---- Web 组合注入包 ------------------------------------------------

    def channel_bundle(self) -> ChannelApiServices:
        """渠道整组注入：查询/命令为真实 Application 服务；只读/校验/AI 真实。"""
        return ChannelApiServices(
            query=self.query,
            commands=self.commands,
            account_checks=self.read_services,
            live_queries=self.read_services,
            catalog=self.read_services,
            plan_checks=self.plan_checks,
            payload_composer=self.composer,
            ai=self.ai,
            category_recommendation=self.category_recommendation,
            media_preparation=self.media_preparation,
            clock=self.clock,
            publish_recovery=ParisPublishRecoveryService(
                store=self.store, write_gate=self.gate, clock=self.clock,
            ),
            plan_drafts=ChannelPlanDraftService(
                SQLiteChannelPlanDraftStore(self.database), self.gate, query=self.query,
                current_revision=lambda product_key: {
                    PRODUCT_ROJAS: REVISION_ROJAS,
                    PRODUCT_NEGRA: REVISION_NEGRA,
                }.get(product_key, ""),
                clock=self.clock,
            ),
        )

    def seed_paris_variant_recovery_draft(self) -> dict[str, Any]:
        """Seed a synthetic saved Paris draft with official per-SKU values and dimensions."""
        draft_service = ChannelPlanDraftService(
            SQLiteChannelPlanDraftStore(self.database), self.gate, query=self.query,
            current_revision=lambda product_key: {
                PRODUCT_ROJAS: REVISION_ROJAS,
                PRODUCT_NEGRA: REVISION_NEGRA,
            }.get(product_key, ""),
            clock=self.clock,
        )
        variants = (
            (SKU_STD, "COLOR_RED", "SIZE_M"),
            (SKU_ROJ, "COLOR_BLUE", "SIZE_L"),
            (SKU_RECOVERY, "COLOR_BLACK", "SIZE_S"),
            (SKU_RECOVERY_QUEUED, "COLOR_RED", "SIZE_XL"),
        )
        return draft_service.create(
            demo_context(actor="peter", idempotency_key="browser-paris-required-variant-recovery"),
            account_key=ACCOUNT_PARIS,
            product_key=PRODUCT_ROJAS,
            snapshot={
                "version": 1,
                "accountKey": ACCOUNT_PARIS,
                "productKey": PRODUCT_ROJAS,
                "revisionId": REVISION_ROJAS,
                "category": {"category_id": CATEGORY_PARIS, "name": "Calzas y Leggings"},
                "parisClassification": {"category_id": CATEGORY_PARIS, "name": "Calzas y Leggings",
                                        "path": "Mujer / Ropa / Calzas y Leggings"},
                "selected": [{"internal_sku": sku, "variant_key": sku, "price": "15990", "qty": "1"}
                             for sku, _, _ in variants],
                "modeValue": "one_listing_per_sku",
                "categoryAttributes": {"BRAND": "Sporty", "MODEL": "CR-2026"},
                "attributeSources": {"BRAND": "manual", "MODEL": "manual"},
                "variationAttributes": {sku: {"COLOR": color, "SIZE": size,
                                               "MATERIAL": "MATERIAL_COTTON"}
                                        for sku, color, size in variants},
                "variationAttributeSources": {sku: {"COLOR": "ai", "SIZE": "ai", "MATERIAL": "manual"}
                                              for sku, _, _ in variants},
                # Correct saved dimensions reproduce the failure when the shared
                # variationCapableAttrs predicate filters Paris required fields.
                "variationDims": ["SIZE", "COLOR"],
                "heroRef": HERO_PARIS_1,
                "parisDescriptionAttributeId": "DESCRIPTION_LONG",
                "parisPricing": {"storePriceId": "paris-store-main",
                                 "priceTypeId": "paris-price-standard",
                                 "selectedStorePriceIds": ["paris-store-main"],
                                 "siteSelectionInitialized": True, "samePrice": True,
                                 "priceOverrides": {}},
                "reviewRequiredAttributes": [],
                "reviewRequiredVariantAttributes": {},
                "title": "Calzas sintéticas para recuperación",
                "description": "Contenido sintético para verificar la recuperación.",
                "step": 2,
                "modelCleared": False,
                "aiTaskIds": {},
            },
        )

    def media_bundle(self) -> MediaApiServices:
        """媒体整组注入包（workspace + hero 只读可用；其余媒体端点拒绝）。"""
        return MediaApiServices(
            detail_action=self.unused_media,
            gallery_upload=self.unused_media,
            gallery_query=self.unused_media,
            hero_query=self.hero_query,
            hero_mutation=self.unused_media,
            workspace_query=self.media_workspace_query,
        )

    # ---- S7-01o 媒体准备 helper（seed 预置 / 测试专用 UNKNOWN） -------------

    def ensure_media_ready(self, plan_id: str) -> None:
        """把指定计划的全部素材内容预置为 READY（幂等；只落合法终态）。

        供 seed 的 confirmed 计划继续创建与浏览器验收复用；等价一个合法上传已把
        媒体推进 READY（不经确认链、不绕过 Web/编译硬门禁 —— inspect/compile
        仍照常读回本内存 repo 判定 overall_ready）。
        """
        self._provision_media(plan_id, UploadStatus.READY)

    def set_media_unknown(self, plan_id: str) -> None:
        """**仅测试专用**：把一个草稿计划的全部素材内容显式配置为 UNKNOWN。

        供真实浏览器验证固定中文人工对账提示与「禁止自动重试」：此后 confirm 被
        只读 inspect 的 ``media_not_ready``/unknown 稳定阻断；Web ``prepare`` 经
        真实服务 claim 命中 UNKNOWN → ``ConflictError`` 拒绝（零自动重试）。本
        方法不属于任何 Web/CLI/Worker 入口，只能由测试/验收脚本显式调用，不得用
        于绕过门禁。
        """
        self._provision_media(plan_id, UploadStatus.UNKNOWN)

    def _provision_media(self, plan_id: str, status: UploadStatus) -> None:
        """把计划 media selection 的每个唯一内容经 repo claim → settle 落为终态。

        只操作注入内存 repository（零文件/网络/凭证），不调用
        ``ChannelMediaPreparationService``。共享内容已 READY 时幂等跳过；试图把
        已 READY 内容改写为 UNKNOWN、或命中 FAILED/UNKNOWN 一律由 repo 的稳定
        ``ConflictError`` 阻断（禁止自动重试）。
        """
        plan = self.store.get_plan(plan_id)
        if plan is None:
            raise NotFoundError(
                "the requested plan does not exist",
                details={"field": "plan_id", "reason": "not_found"},
            )
        selection = self.media_resolver.resolve_media_selection(plan)
        account = selection.channel_account_key
        for index, asset in enumerate(selection.assets):
            uid = f"fxm-seed-{plan_id}-{index}"
            claimed = self.media_repo.claim(
                upload_id=uid, channel_account_key=account,
                media_id=asset.media_id, sha256=asset.sha256,
            )
            if claimed.status is UploadStatus.READY:
                if status is UploadStatus.READY:
                    continue  # 内容已 READY：幂等跳过（不再重复落账）。
                raise ConflictError(
                    "a media content is already READY and cannot become unknown",
                    details={"field": "status", "reason": "terminal_immutable"},
                )
            if claimed.upload_id != uid:
                continue  # 既有 PENDING（非本次 claim）：不盲目改写，交由编译层稳定阻断。
            if status is UploadStatus.READY:
                self.media_repo.settle(
                    upload_id=uid, status=UploadStatus.READY,
                    external_picture_id=_media_external_picture_id(asset.media_id),
                )
            elif status is UploadStatus.UNKNOWN:
                self.media_repo.settle(upload_id=uid, status=UploadStatus.UNKNOWN)
            else:
                raise ValueError("provisioning requires READY or UNKNOWN terminal state")

    def _confirm_seed(self, plan_id: str) -> PlanConfirmResult:
        """seed 确认封装：先预置媒体 READY（等价合法上传已就绪）再真实命令确认。

        不绕过生产硬门禁 —— confirmed 种子计划以 READY 状态存在，后续经 Web confirm
        的只读 inspect 照常通过；draft 计划不预置，供浏览器演示「未准备 → 显式
        prepare → READY」闭环。
        """
        self.ensure_media_ready(plan_id)
        return self.seed_driver.confirm(plan_id)

    @staticmethod
    def _upload_id_factory(now: datetime) -> str:
        return f"fxm-up-{now.strftime('%Y%m%d%H%M%S%f')}"

    @staticmethod
    def _ai_profile() -> ProfileSnapshot:
        return ProfileSnapshot(
            profile_key="channel_suggest",
            task_type="channel",
            provider_kind=ProviderKind.OPENAI_COMPATIBLE,
            base_url="https://api.example.com/v1",
            model="fixture-model",
            prompt_version="2026-09-07",
            schema_version="2026-09-07",
            capabilities=(AiCapability.TEXT,),
            parameters={"temperature": 0.2},
            credential_ref="fixture-openai-ref",
        )

    def close(self) -> None:
        """删除临时数据目录（幂等；进程退出 atexit 兜底）。"""
        if getattr(self, "_closed", False):
            return
        self._closed = True
        try:
            self.database.close()
        except Exception:  # noqa: BLE001
            pass
        base = getattr(self, "base_dir", None)
        if base:
            shutil.rmtree(base, ignore_errors=True)

    def __del__(self) -> None:  # pragma: no cover - 兜底清理
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass


class _Resolver:
    """把计划渠道解析为 fake marketplace Adapter（真实计划校验服务 preflight）。"""

    def __init__(self, adapters: Mapping[Channel, FakeMarketplaceAdapter]) -> None:
        self._adapters = dict(adapters)

    def adapter_for(self, channel: Channel) -> ChannelAdapter | None:
        return self._adapters.get(channel)


def _account(
    key: str,
    channel: Channel,
    *,
    status: ChannelAccountStatus = ChannelAccountStatus.ENABLED,
    config: Mapping[str, Any] | None = None,
) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key=key,
        display_name=f"Tienda {key}",
        credential_ref=f"cred-{key}",
        status=status,
        config_profile=dict(config or {}),
        created_at=t(0),
    )


def _products_view() -> dict[str, dict[str, Any]]:
    return {
        PRODUCT_ROJAS: {
            "name": "Calzas rojas de compresión",
            "type_key": "calzas-deportivas",
            "revision_id": REVISION_ROJAS,
            "revision_number": 1,
            "skus": (SKU_STD, SKU_ROJ, SKU_RECOVERY, SKU_RECOVERY_QUEUED),
            "variants": {
                SKU_STD: ("STD", {"color": "rojo", "size": "M"}),
                SKU_ROJ: ("ROJ", {"color": "rojo", "size": "L"}),
                SKU_RECOVERY: ("RECOVERY", {"color": "rojo", "size": "S"}),
                SKU_RECOVERY_QUEUED: ("RECOVERY-QUEUED", {"color": "rojo", "size": "XL"}),
            },
            # 合成商品事实：无 marca → BRAND 走缺省 Genérica；modelo → MODEL 已有型号优先。
            # ``material`` 为显式成分事实（应映射 MATERIAL）；``material_visual`` 是
            # 从图片推断的视觉材质，**不得**映射为成分 MATERIAL（用于反向验收）。
            # ``descripcion_factual`` 含换行，验证描述整段带入（空白归一，不丢弃）。
            "facts": {
                "modelo": "CR-2026",
                "material": "Poliéster",
                "material_visual": "Tejido suave",
                "medidas": "M / L",
                "descripcion_factual": "Calzas rojas de compresión.\nSegunda línea de descripción.",
            },
        },
        PRODUCT_NEGRA: {
            "name": "Polera negra deportiva",
            "type_key": "poleras-deportivas",
            "revision_id": REVISION_NEGRA,
            "revision_number": 1,
            "skus": (SKU_NEG,),
            "variants": {SKU_NEG: ("NEG", {"color": "negro", "size": "M"})},
            # 合成商品事实：有 marca → BRAND 用商品库值（覆盖缺省）。
            "facts": {
                "marca": "ACME",
                "modelo": "PN-2026",
            },
        },
    }


def build_fixture_composition(
    *, base_dir: str | None = None, category_recommendation_mode: str = "success",
) -> ChannelFixtureComposition:
    """构造合成组合：真实临时 SQLite（迁移）→ 真实服务/Worker → 确定性 seed。"""
    composition = ChannelFixtureComposition(
        base_dir=base_dir, category_recommendation_mode=category_recommendation_mode,
    )
    atexit.register(composition.close)
    return composition


# ---------------------------------------------------------------------------
# 演示 helper（真实浏览器 / TestClient）
# ---------------------------------------------------------------------------


def demo_context(
    *, actor: str = "peter", idempotency_key: str | None = None,
) -> ExecutionContext:
    return _ctx(actor, idempotency_key=idempotency_key)


def demo_identity_app(app: Any, *, actor: str) -> Any:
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
    composition: ChannelFixtureComposition | None = None,
    *,
    users: dict[str, Role] | None = None,
    csrf_secret: str | bytes | None = FIXTURE_CSRF_SECRET,
    trusted_proxy_hosts: set[str] | None = None,
    allowed_hosts: set[str] | None = None,
    demo_identity: bool = False,
    demo_actor: str = "peter",
    with_media: bool = True,
) -> Any:
    """用 ``create_app`` 显式组合装配渠道（页面 + 全部渠道 API 同时注册）。"""
    composition = composition or build_fixture_composition()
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
                "127.0.0.1", "::1", "localhost",
                "127.0.0.1:8879", "[::1]:8879", "localhost:8879", "testserver",
            }
        ),
        channel_services=composition.channel_bundle(),
        product_catalog=composition.product_catalog,
        media_services=composition.media_bundle() if with_media else None,
        size_measurements=FixtureParisSizeMeasurements(composition.products),
    )
    if demo_identity:
        return demo_identity_app(app, actor=demo_actor)
    return app


def start_fake_worker_thread(
    composition: ChannelFixtureComposition,
) -> tuple[threading.Thread, threading.Event]:
    """后台线程循环真实 ``ChannelWorker.run_once``（uvicorn ``--with-fake-worker``）。

    Worker 执行时间取真实时钟稍后时刻（Web 默认 utc_now 创建的 Job 晚于 seed
    时钟；worker 时间必须 >= Job created_at）。
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(0.2):
            try:
                composition.worker.run_once(at=_dt.now(_tz.utc) + _td(seconds=2))
            except Exception:  # pragma: no cover - 演示线程不因单步异常退出
                continue

    thread = threading.Thread(target=loop, name="channel-fake-worker", daemon=True)
    thread.start()
    return thread, stop


def run_fixture_server(
    *, host: str = "127.0.0.1", port: int = 8879, actor: str = "peter",
    with_fake_worker: bool = False, category_recommendation_mode: str = "success",
    paris_variant_recovery: bool = False,
) -> None:
    """启动合成渠道运营 Web 服务（仅回环；真实临时 SQLite；真实 Worker 可选）。"""
    validate_fixture_environment()
    host = validate_loopback_host(host)
    composition = build_fixture_composition(category_recommendation_mode=category_recommendation_mode)
    if paris_variant_recovery:
        draft = composition.seed_paris_variant_recovery_draft()
        print(f"[channel-fixture] synthetic Paris recovery URL: /channel/plans/new?channel_account_key={ACCOUNT_PARIS}&product_key={PRODUCT_ROJAS}&draft_id={draft['draft_id']}")
    app = build_fixture_app(
        composition,
        allowed_hosts={
            "127.0.0.1", "::1", "localhost",
            f"127.0.0.1:{port}", f"[::1]:{port}", f"localhost:{port}", "testserver",
        },
        demo_identity=True,
        demo_actor=actor,
    )
    if with_fake_worker:
        thread, stop = start_fake_worker_thread(composition)
        print(f"[channel-fixture] real-worker thread started ({thread.name})")
    import uvicorn

    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    finally:
        composition.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="S6-05 渠道运营 Web 合成 fixture（真实临时 SQLite；仅监听回环）"
    )
    parser.add_argument("--host", default="127.0.0.1", choices=sorted(LOOPBACK_HOSTS))
    parser.add_argument("--port", type=int, default=8879)
    parser.add_argument(
        "--actor", default="peter",
        help="演示身份（alice / bob / peter / dana）",
    )
    parser.add_argument(
        "--with-fake-worker", action="store_true",
        help="后台线程循环真实 ChannelWorker.run_once（确认后的 Job 被真实执行）",
    )
    parser.add_argument(
        "--category-recommendation-mode", choices=sorted(FixtureCategoryRecommendation.MODES),
        default="success", help="类目卡片演示：推荐成功、无可靠推荐或服务失败",
    )
    parser.add_argument(
        "--paris-variant-recovery", action="store_true",
        help="seed a synthetic Paris draft with saved required and optional per-SKU values",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    _args = parse_args()
    run_fixture_server(
        host=_args.host, port=_args.port, actor=_args.actor,
        with_fake_worker=_args.with_fake_worker,
        category_recommendation_mode=_args.category_recommendation_mode,
        paris_variant_recovery=_args.paris_variant_recovery,
    )
