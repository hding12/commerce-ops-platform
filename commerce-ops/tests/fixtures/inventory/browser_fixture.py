"""S5-03C 商品「库存与成本」Web 合成 fixture（仅供测试 / 真实浏览器验收）。

本模块把「库存与成本」页（S5-03B 页面壳 + S5-03A 库存/成本/占用 API）装配成可
运行的 FastAPI 应用，并为缩略图展示同时装配 S4 媒体 Gallery 组（受控读取）。TestClient
默认模式使用内存状态；真实浏览器模式使用进程独占、自动清理的临时 SQLite 文件，以
验证真实库存 ledger、allocation、revision 与占用下限语义。两种模式均不读取/写入
COMMERCE_OPS_DATA_ROOT 中的业务文件、不使用正式商品库、真实凭证或真实媒体；图片为
确定性合成 PNG bytes；商品内容使用合成西语（es-CL），界面为中文。

装配原则（与既有 Intake / Media 浏览器 fixture 同一纪律；只使用临时数据根语义，
见 ``validate_fixture_environment``）：

- **Web 层一律使用正式合入的真实代码**：``create_app``（S5-03C 起库存页面 router
  与全部库存 API Router 绑定同一整组开关 ``InventoryApiServices``）+ 库存页面 +
  全部冻结 ``web.api.inventory`` Router + 媒体 Gallery 组（``MediaApiServices``，
  供 ``GET .../gallery/{sha256}`` 受控缩略图读取，复用真实 ``media_gallery``
  Router 的 MIME/ETag 白名单路径）。fixture 只注入结构 conform 各 Router 注入
  Protocol 的受控实现，不复制 Web 路由或生产 Application 代码。
- **业务语义与 S5-03A 同向**：fixture 服务以冻结 DTO（``SkuInventoryView`` /
  ``InventoryAdjustmentResult`` / ``StocktakeResult`` / ``PurchaseCostRecord`` /
  ``InventoryMovement`` / ``MediaWorkspaceView`` / ``ReallocationPlan`` /
  ``ReallocationBlockedResult`` …）返回，经真实纯函数 ``derive_availability_snapshot``
  推导可用量六值；能力（READ / product.write / pricing.write）、维护只读门禁
  operation token、身份/幂等键一致性、SKU 归属与幂等重放语义按冻结 Application
  服务顺序镜像，保证页面主链路（查询、入库、出库、盘点、成本录入、历史、重分配、
  BLOCKED）可被真实浏览器完整走通并在**刷新后保持持久化状态**（默认内存模式下跨请求
  存活；浏览器模式由临时 SQLite 状态跨请求持久化）。

fixture 只监听回环；身份由 ``demo_identity`` 包装在回环 peer 且缺少
``X-Authenticated-User`` 时注入演示 actor（viewer alice / editor bob /
admin dana）；非回环 peer 不做任何注入，仍走安全门禁 fail-closed。
``allowed_hosts`` / Origin / CSRF 支持带端口的真实浏览器同源写请求。

环境守卫（fail-closed）：本 fixture 使用合成状态，**不读取**配置的数据根。若
``COMMERCE_OPS_DATA_ROOT`` / ``COMMERCE_OPS_SECRETS_ROOT`` 已被设置，则二者必须
同时指向**临时/可丢弃**绝对路径（``/private/tmp`` / ``/tmp`` / macOS pytest
``/private/var/folders`` 前缀），任何指向正式数据根形态的值都会在启动/装配前被
拒绝——fixture 绝不读取、复制或写入正式 workspace/state、媒体或凭证。

启动入口（真实浏览器验收；uvicorn 仅监听回环）：

.. code-block:: console

    uv run --project commerce-ops python \\
        commerce-ops/tests/fixtures/inventory/browser_fixture.py --port 8878

然后浏览器打开 ``http://127.0.0.1:8878/products/calzas-rojas/inventory``
（demo 身份缺省 bob=editor；Viewer 只读可用 ``--actor alice`` 复验）。

测试使用（低层，不启动真实网络；全部合成数据）：

.. code-block:: python

    from fixtures.inventory.browser_fixture import build_fixture_composition
    composition = build_fixture_composition()
    inventory = composition.inventory_bundle()      # InventoryApiServices
    media = composition.media_bundle()              # MediaApiServices
    app = build_fixture_app(composition)            # TestClient 可用
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    Role,
    Source,
)
from commerce_ops.application.contracts.capabilities import capabilities_for_role
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    ChannelMutationOutcome,
    derive_availability_snapshot,
    OccupancyChange,
    OccupancyChangeStatus,
    ReallocationPlan,
    ReallocationStatus,
    ReallocationStep,
    apply_outcome,
    transition_change,
)
from commerce_ops.application.inventory.allocation_service import (
    ALLOCATION_WRITE_OPERATION,
    ReallocationBlockedResult,
    SkuAllocationDetailView,
    SkuAllocationView,
)
from commerce_ops.application.inventory.contracts import (
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    InventoryAdjustmentResult,
    InventoryBalance,
    InventoryMovement,
    MovementType,
    PurchaseCostRecord,
    StocktakeResult,
)
from commerce_ops.application.inventory.service import (
    INVENTORY_COST_RECORD_OPERATION,
    INVENTORY_ISSUE_OPERATION,
    INVENTORY_RECEIVE_OPERATION,
    INVENTORY_STOCKTAKE_OPERATION,
    SkuInventoryView,
)
from commerce_ops.application.media.gallery_service import MediaContent
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceMediaView,
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
)
from commerce_ops.web import FixedUserAccessResolver, create_app
from commerce_ops.web.api import InventoryApiServices
from commerce_ops.web.api.media import MediaApiServices
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.allocation_repository import (
    SQLiteChannelAllocationRepository,
)
from commerce_ops.infrastructure.sqlite.inventory_repository import (
    SQLiteInventoryLedgerRepository,
)

# ---------------------------------------------------------------------------
# 冻结合成常量（全部为明确标注的合成值；不含真实店铺 / 凭证 / 生产数据）
# ---------------------------------------------------------------------------

#: 演示 Product（商品内容为合成西语；界面仍为中文）。
FIXTURE_PRODUCT_KEY = "calzas-rojas"
FIXTURE_PRODUCT_NAME = "Calzas rojas de compresión"
FIXTURE_PRODUCT_TYPE_KEY = "calzas-deportivas"
FIXTURE_PRODUCT_STATUS = "active"

#: 注册 SKU（Registry 分配顺序 = 页面展示顺序）。
SKU_STD = "CAL-0001-STD"
SKU_ROJ = "CAL-0001-ROJ"
SKU_NEG = "CAL-0002-STD"
REGISTRY_SKUS: tuple[str, ...] = (SKU_STD, SKU_ROJ, SKU_NEG)

#: 演示渠道账号（占用行归属；合成账号键）。
CHANNEL_ML = "ml-account-01"
CHANNEL_ML2 = "ml-account-02"
CHANNEL_PARIS = "paris-account-01"

#: 演示用户（viewer alice / editor bob / admin dana）。
DEMO_USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "dana": Role.ADMIN,
}

#: 合成 CSRF secret（仅本 fixture 进程内有效）。
FIXTURE_CSRF_SECRET = "s5-03c-inventory-browser-fixture-secret-0123456789abcdef"

#: fixture 服务只允许监听回环地址（拒绝 0.0.0.0 / localhost 主机名等；fail-closed）。
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})

#: 确定性的合成起始时钟。
_T0 = datetime(2026, 6, 1, 9, 0, 0, tzinfo=timezone.utc)

#: 允许的临时数据根前缀（仅用于环境守卫；fixture 本身不读任何数据根）。
_TEMP_ROOT_PREFIXES: tuple[str, ...] = (
    "/private/tmp/",
    "/tmp/",
    "/private/var/folders/",
)

_REASON_PRODUCT_WRITE = "product_write_required"
_REASON_PRICING_WRITE = "pricing_write_required"
_REASON_READ_REQUIRED = "read_required"
_REASON_MAINTENANCE = "maintenance_read_only"


# ---------------------------------------------------------------------------
# 环境守卫（fail-closed；只校验不读写）
# ---------------------------------------------------------------------------


def validate_fixture_environment() -> None:
    """纯内存 fixture 的环境守卫：若数据根环境变量已设置，必须都指向临时路径。

    本 fixture 不读取任何数据根内容；该守卫只防止在**带有正式/非临时数据根环境**
    的进程里误启动合成验收服务（fail-closed）。两边都必须设置或都不设置；任一值
    缺失、非绝对、或不在允许的临时前缀内 → ``ValueError``。错误消息不含环境值。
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


# ---------------------------------------------------------------------------
# 确定性合成图片（缩略图 bytes；内容寻址 sha256 = 内容哈希）
# ---------------------------------------------------------------------------


def _synthetic_png_bytes(tag: str) -> bytes:
    """生成确定性合成 PNG（96x96；tag 决定颜色/图案；不读取任何真实媒体）。"""
    digest = hashlib.sha256(tag.encode("utf-8")).digest()
    color = (int(digest[0]), int(digest[1]), int(digest[2]))
    image = Image.new("RGB", (96, 96), color)
    for y in range(0, 96, 8):
        for x in range(0, 96, 8):
            if ((x // 8) + (y // 8)) % 2 == 0:
                image.paste((255, 255, 255), (x, y, x + 8, y + 8))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


#: 每个 SKU 的确定性缩略图（bytes + 内容寻址 sha256）。
def _build_thumbnail_map() -> dict[str, tuple[bytes, str]]:
    result: dict[str, tuple[bytes, str]] = {}
    for sku in REGISTRY_SKUS:
        content = _synthetic_png_bytes(f"fixture-thumb:{sku}")
        result[sku] = (content, hashlib.sha256(content).hexdigest())
    return result


# ---------------------------------------------------------------------------
# 共享内存状态（一个 fixture 组合 = 一个状态实例；零文件副作用）
# ---------------------------------------------------------------------------


def _same_business_request(a: object, b: object) -> bool:
    """业务内容一致性判定（幂等重放用）：忽略时钟派生时间戳字段。

    请求/记录 DTO 均为 frozen dataclass；时间戳（occurred_at / created_at /
    effective_at）由注入时钟派生、随重试自然变化，不参与“内容漂移”判定——同
    (kind, actor, Idempotency-Key) 下只要业务字段一致即视为幂等重放。
    """
    import dataclasses

    if type(a) is not type(b):
        return False
    try:
        fields_a = dataclasses.fields(a)
    except TypeError:
        return a == b
    time_fields = frozenset(("occurred_at", "created_at", "effective_at"))
    left = {f.name: getattr(a, f.name) for f in fields_a
            if f.name not in time_fields}
    right = {f.name: getattr(b, f.name) for f in dataclasses.fields(b)
             if f.name not in time_fields}
    return left == right


@dataclass
class FixtureState:
    """fixture 全部内存状态：商品媒体视图 + 余额/流水 + 成本 + 占用 + 幂等簿记。

    所有写入都同步更新内存状态，跨请求存活 → 浏览器「刷新」后可观察到持久化后的
    结果（等价于生产侧 SQLite 提交后的可读状态）。只使用合成数据。
    """

    product_key: str = FIXTURE_PRODUCT_KEY
    product_name: str = FIXTURE_PRODUCT_NAME
    product_type_key: str = FIXTURE_PRODUCT_TYPE_KEY
    product_status: str = FIXTURE_PRODUCT_STATUS
    revision_id: str = "rev-0057"
    revision_number: int = 3
    balances: dict[str, InventoryBalance] = field(default_factory=dict)
    movements: dict[str, list[InventoryMovement]] = field(default_factory=dict)
    costs: list[PurchaseCostRecord] = field(default_factory=list)
    rows: dict[str, list[ChannelAllocation]] = field(default_factory=dict)
    plans: dict[str, ReallocationPlan] = field(default_factory=dict)
    operations: dict[str, object] = field(default_factory=dict)
    key_operations: dict[str, str] = field(default_factory=dict)
    gate_operations: list[str] = field(default_factory=list)
    maintenance: bool = False
    thumbnail_bytes: dict[str, bytes] = field(default_factory=dict)
    thumbnail_sha: dict[str, str] = field(default_factory=dict)
    clock_step: int = field(default=0)

    # ---- 读取助手 ----

    def on_hand(self, sku: str) -> int:
        balance = self.balances.get(sku)
        return balance.on_hand if balance is not None else 0

    def allocation_rows(self, sku: str) -> tuple[ChannelAllocation, ...]:
        return tuple(self.rows.get(sku, ()))

    def cost_history(self, sku: str) -> tuple[PurchaseCostRecord, ...]:
        return tuple(record for record in self.costs if record.internal_sku == sku)

    def cost_current(self, sku: str) -> PurchaseCostRecord | None:
        marked = [r for r in self.costs if r.internal_sku == sku and r.set_as_current]
        if not marked:
            return None
        return max(marked, key=lambda r: (r.created_at, r.cost_record_id))

    def movements_for(self, sku: str) -> tuple[InventoryMovement, ...]:
        return tuple(self.movements.get(sku, ()))

    def snapshot(self, sku: str) -> Any:
        return derive_availability_snapshot(
            sku, self.on_hand(sku), self.allocation_rows(sku)
        )

    # ---- 写簿记（镜像 Repository 幂等/冲突约定） ----

    def begin_operation(self, request: object) -> str | None:
        """幂等/身份簿记（失败路径零登记）。同 operation_id 且**业务内容**一致
        的重放 → None（调用方返回既有结果）；同 operation_id 但业务内容漂移 →
        ConflictError；idempotency_key 已被其它 operation 占用 →
        IdempotencyConflictError。时间戳（occurred_at / created_at /
        effective_at）由时钟派生、随重试变化，不参与内容漂移判定（与生产侧
        以业务内容判定的重放语义同向）。"""
        operation_id = str(getattr(request, "operation_id"))
        idem = getattr(request, "idempotency_key")
        prior_op = self.key_operations.get(idem)
        if prior_op is not None and prior_op != operation_id:
            raise IdempotencyConflictError(
                "the idempotency key is already used by a different operation",
                details={"field": "idempotency_key", "reason": "idempotency_conflict"},
            )
        existing = self.operations.get(operation_id)
        if existing is not None:
            if _same_business_request(existing, request):
                return None  # 幂等重放：业务内容一致，返回既有结果
            raise ConflictError(
                "the operation is already committed with different content",
                details={"field": "operation_id", "reason": "content_drift"},
            )
        return operation_id

    def confirm_operation(self, request: object) -> None:
        operation_id = str(getattr(request, "operation_id"))
        self.operations[operation_id] = request
        self.key_operations.setdefault(str(getattr(request, "idempotency_key")), operation_id)

    def record_movement(self, movement: InventoryMovement) -> None:
        self.movements.setdefault(movement.internal_sku, []).append(movement)


class FixtureMaintenanceGate:
    """维护只读门禁等价 Port（fixture 不持久化运行模式；维护时拒绝全部写）。"""

    def __init__(self, state: FixtureState) -> None:
        self._state = state

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self._state.gate_operations.append(operation)
        if self._state.maintenance:
            raise PermissionDeniedError(
                "operation is not allowed while the system is in maintenance read-only mode",
                details={"reason": _REASON_MAINTENANCE},
            )


class FixtureClock:
    """确定性的固定时钟（每次调用前进一步；测试可断言时间推进）。"""

    def __init__(self, state: FixtureState) -> None:
        self._state = state

    def now(self) -> datetime:
        self._state.clock_step += 1
        return _T0 + timedelta(seconds=self._state.clock_step)


# ---------------------------------------------------------------------------
# fixture 合成种子（全部合成值；不读取正式商品库/媒体/凭证）
# ---------------------------------------------------------------------------


def _seed_state(state: FixtureState) -> None:
    """确定性 seed：开户余额 + 流水历史 + 成本 + 渠道占用行 + 缩略图。

    数字与文案均为合成；流水与余额链自洽（每条流水的 ``resulting_balance`` 与
    该 SKU 余额缓存的演进一致）。``CAL-0002-STD`` 的确认占用（8）> 总库存（5）
    → 确定性进入 BLOCKED（shortage = 3），供页面/浏览器验收 BLOCKED 展示与修复
    主链路。
    """
    for sku in REGISTRY_SKUS:
        content, sha = _build_thumbnail_map()[sku]
        state.thumbnail_bytes[sku] = content
        state.thumbnail_sha[sku] = sha

    def balance(sku: str, on_hand: int, revision: int, when: datetime) -> InventoryBalance:
        return InventoryBalance(
            internal_sku=sku, on_hand=on_hand, revision=revision, updated_at=when
        )

    def movement(
        sku: str, mtype: MovementType, delta: int, resulting: int,
        reason: str, actor: str, when: datetime, operation: str, index: int,
    ) -> InventoryMovement:
        return InventoryMovement(
            movement_id=f"seed-{operation}.m{index}",
            operation_id=f"seed-{operation}",
            internal_sku=sku,
            movement_type=mtype,
            quantity_delta=delta,
            resulting_balance=resulting,
            reason=reason,
            actor_id=actor,
            idempotency_key=f"seed-{operation}",
            occurred_at=when,
        )

    t0 = _T0
    # --- CAL-0001-STD：开户 → 收货 +20 → 出库 −2（余额 18） ---
    state.balances[SKU_STD] = balance(SKU_STD, 18, 4, t0 + timedelta(minutes=2))
    state.record_movement(movement(SKU_STD, MovementType.INITIAL, 0, 0,
                                   "Apertura de libro", "bob", t0, "std-open", 0))
    state.record_movement(movement(SKU_STD, MovementType.RECEIPT, 20, 20,
                                   "Recepción compra", "bob", t0 + timedelta(minutes=1),
                                   "std-recv", 1))
    state.record_movement(movement(SKU_STD, MovementType.MANUAL_ADJUSTMENT, -2, 18,
                                   "Salida por muestra", "bob", t0 + timedelta(minutes=2),
                                   "std-issue", 2))
    # --- CAL-0001-ROJ：开户 → 收货 +8 → 出库 −2（余额 6） ---
    state.balances[SKU_ROJ] = balance(SKU_ROJ, 6, 3, t0 + timedelta(minutes=4))
    state.record_movement(movement(SKU_ROJ, MovementType.INITIAL, 0, 0,
                                   "Apertura de libro", "bob", t0 + timedelta(minutes=3),
                                   "roj-open", 0))
    state.record_movement(movement(SKU_ROJ, MovementType.RECEIPT, 8, 8,
                                   "Recepción compra", "bob", t0 + timedelta(minutes=3, seconds=30),
                                   "roj-recv", 1))
    state.record_movement(movement(SKU_ROJ, MovementType.MANUAL_ADJUSTMENT, -2, 6,
                                   "Ajuste por daño", "bob", t0 + timedelta(minutes=4),
                                   "roj-issue", 2))
    # --- CAL-0002-STD：开户 → 收货 +5（余额 5；占用 8 → BLOCKED） ---
    state.balances[SKU_NEG] = balance(SKU_NEG, 5, 2, t0 + timedelta(minutes=5))
    state.record_movement(movement(SKU_NEG, MovementType.INITIAL, 0, 0,
                                   "Apertura de libro", "bob", t0 + timedelta(minutes=4, seconds=30),
                                   "neg-open", 0))
    state.record_movement(movement(SKU_NEG, MovementType.RECEIPT, 5, 5,
                                   "Recepción compra", "bob", t0 + timedelta(minutes=5),
                                   "neg-recv", 1))

    # --- 成本（CLP）：STD 有两段历史且当前标记 7990；ROJ 一段；NEG 无成本 ---
    def cost(sku: str, amount: int, current: bool, when: datetime, ref: str | None,
             reason: str = "Registro de costo") -> PurchaseCostRecord:
        return PurchaseCostRecord(
            cost_record_id=f"seed-cost-{sku}-{amount}",
            internal_sku=sku,
            amount=amount,
            currency="CLP",
            effective_at=when,
            recorded_by="bob",
            reason=reason,
            created_at=when,
            receipt_reference=ref,
            set_as_current=current,
        )

    state.costs.append(cost(SKU_STD, 6500, False, t0 + timedelta(days=-2), "OC-2026-0110"))
    state.costs.append(cost(SKU_STD, 7990, True, t0 + timedelta(days=-1), "OC-2026-0142"))
    state.costs.append(cost(SKU_ROJ, 7450, True, t0 + timedelta(days=-1), None))

    # --- 渠道占用行 ---
    state.rows[SKU_STD] = [
        ChannelAllocation(internal_sku=SKU_STD, channel_account_key=CHANNEL_ML,
                          confirmed_quantity=12, unknown_exposure_quantity=0),
        ChannelAllocation(internal_sku=SKU_STD, channel_account_key=CHANNEL_PARIS,
                          confirmed_quantity=3, unknown_exposure_quantity=0),
    ]
    state.rows[SKU_ROJ] = [
        ChannelAllocation(internal_sku=SKU_ROJ, channel_account_key=CHANNEL_ML,
                          confirmed_quantity=4, unknown_exposure_quantity=1),
    ]
    # 占用 8 > 总库存 5 → BLOCKED（shortage 3）。
    state.rows[SKU_NEG] = [
        ChannelAllocation(internal_sku=SKU_NEG, channel_account_key=CHANNEL_ML,
                          confirmed_quantity=8, unknown_exposure_quantity=0),
    ]

    # 让 seed 时钟消费与流水一致的刻度（后续写动作从该时间点推进）。
    state.clock_step = 5 * 60


def _media_view(state: FixtureState) -> MediaWorkspaceView:
    """按 registry SKU 顺序构造合成媒体工作区视图（1 个活动 Style / 3 个变体）。

    每个变体携带该 SKU 的 ``internal_sku`` 与有序 detail_media（首项 sha =
    该 SKU 确定性缩略图的内容寻址 sha256）→ 与 inventory-workspace 严格对齐且
    Gallery 受控读取可按 sha 返回 bytes。
    """
    variants = []
    details = {
        SKU_STD: ("Rojo", "M"),
        SKU_ROJ: ("Rojo", "L"),
        SKU_NEG: ("Negro", "M"),
    }
    for index, sku in enumerate(REGISTRY_SKUS, start=1):
        color, size = details[sku]
        variants.append(
            MediaWorkspaceVariantView(
                variant_id=f"v-{index}",
                variant_key=sku.split("-")[-1],
                status="active",
                dimensions={"color": color, "size": size},
                internal_sku=sku,
                detail_media=(
                    MediaWorkspaceMediaView(
                        sha256=state.thumbnail_sha[sku], filename=f"thumb-{sku}.png"
                    ),
                ),
            )
        )
    style = MediaWorkspaceStyleView(
        style_id="s-1",
        style_key="DEFAULT",
        name=state.product_name,
        status="active",
        variants=tuple(variants),
    )
    return MediaWorkspaceView(
        product_key=state.product_key,
        product_name=state.product_name,
        product_status=state.product_status,
        product_type_key=state.product_type_key,
        revision_id=state.revision_id,
        revision_number=state.revision_number,
        style_count=1,
        variant_count=len(REGISTRY_SKUS),
        active_variant_count=len(REGISTRY_SKUS),
        styles=(style,),
    )


# ---------------------------------------------------------------------------
# 只读/写受控实现（结构 conform 各 Router 注入 Protocol；行为镜像冻结服务顺序）
# ---------------------------------------------------------------------------

_MSG_PRODUCT_WRITE = "actor lacks the product.write capability"
_MSG_PRICING_WRITE = "actor lacks the pricing.write capability"
_MSG_READ = "actor lacks the read capability"
_REASON_SKU_NOT_FOUND = "sku_not_found"
_REASON_SKU_PRODUCT_MISMATCH = "sku_product_mismatch"
_REASON_PRODUCT_MISSING = "product_missing"


def _require_read(ctx: object) -> ExecutionContext:
    if not isinstance(ctx, ExecutionContext):
        raise InvalidArgumentError(
            "context must be an ExecutionContext",
            details={"field": "context", "reason": "request_invalid"},
        )
    if not ctx.has_capability(Capability.READ):
        raise PermissionDeniedError(_MSG_READ, details={"reason": _REASON_READ_REQUIRED})
    return ctx


class FixtureInventoryQuery:
    """结构 conform ``InventoryQueryProtocol``；镜像 InventoryQueryService
    （含 ``get_sku_movements`` 只读窄面）。"""

    def __init__(
        self, state: FixtureState, *, ledger: SQLiteInventoryLedgerRepository | None = None,
    ) -> None:
        self._state = state
        self._ledger = ledger

    def _product_skus(self, key: str) -> list[str]:
        if key != self._state.product_key:
            raise NotFoundError(
                "the requested product has no sku allocation",
                details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
            )
        return list(REGISTRY_SKUS)

    def get_product_inventory(
        self, product_key: object, context: object,
    ) -> tuple[SkuInventoryView, ...]:
        _require_read(context)
        key = str(product_key)
        views = []
        for sku in self._product_skus(key):
            views.append(
                SkuInventoryView(
                    internal_sku=sku,
                    balance=(self._ledger.get_balance(sku) if self._ledger is not None
                             else self._state.balances.get(sku)),
                    cost_current=self._state.cost_current(sku),
                    cost_history=self._state.cost_history(sku),
                )
            )
        return tuple(views)

    def get_sku_movements(
        self, product_key: object, internal_sku: object, context: object, limit: int,
    ) -> tuple[InventoryMovement, ...]:
        _require_read(context)
        key = str(product_key)
        sku = str(internal_sku)
        self._product_skus(key)
        if sku not in REGISTRY_SKUS:
            raise NotFoundError(
                "the requested internal sku is not registered",
                details={"field": "internal_sku", "reason": _REASON_SKU_NOT_FOUND},
            )
        items = (self._ledger.list_movements(sku) if self._ledger is not None
                 else self._state.movements_for(sku))
        if limit is not None and items:
            items = items[-int(limit):]
        return tuple(items)


class FixtureInventoryCommands:
    """结构 conform ``InventoryCommandProtocol``；镜像 InventoryCommandService：
    能力 → 维护门禁 → 身份边界 → SKU 归属 → 恰一次提交（幂等重放返回既有结果）。"""

    def __init__(
        self,
        state: FixtureState,
        gate: FixtureMaintenanceGate,
        *,
        ledger: SQLiteInventoryLedgerRepository | None = None,
    ) -> None:
        self._state = state
        self._gate = gate
        self._ledger = ledger
        self.results: dict[str, Any] = {}

    def _require_capability(self, ctx: ExecutionContext, cap: Capability) -> None:
        if not ctx.has_capability(cap):
            raise PermissionDeniedError(
                _MSG_PRODUCT_WRITE if cap is Capability.PRODUCT_WRITE else _MSG_PRICING_WRITE,
                details={"reason": _REASON_PRODUCT_WRITE
                         if cap is Capability.PRODUCT_WRITE else _REASON_PRICING_WRITE},
            )

    def _require_identity(self, ctx: ExecutionContext, request: object) -> None:
        if ctx.actor != getattr(request, "actor_id"):
            raise PermissionDeniedError(
                "the request actor must match the execution context actor",
                details={"field": "actor_id", "reason": "actor_mismatch"},
            )
        if ctx.idempotency_key is None or ctx.idempotency_key != getattr(request, "idempotency_key"):
            raise InvalidArgumentError(
                "the request idempotency key must match the execution context idempotency key",
                details={"field": "idempotency_key", "reason": "idempotency_key_mismatch"},
            )

    def _require_product_skus(self, product_key: str, internal_skus: list[str]) -> None:
        if product_key != self._state.product_key:
            raise NotFoundError(
                "the requested product has no sku allocation",
                details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
            )
        for sku in internal_skus:
            if sku not in REGISTRY_SKUS:
                raise NotFoundError(
                    "the requested internal sku is not registered",
                    details={"field": "internal_sku", "reason": _REASON_SKU_NOT_FOUND},
                )

    def _guard(self, ctx: object, product_key: object, request: object,
               capability: Capability, operation: str) -> tuple[ExecutionContext, str]:
        if not isinstance(ctx, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        self._require_capability(ctx, capability)
        self._gate.require_write_allowed(ctx, operation)
        self._require_identity(ctx, request)
        key = str(product_key)
        self._require_product_skus(key, [line.internal_sku for line in request.lines])  # type: ignore[attr-defined]
        return ctx, key

    # ---- 通用批量调整（receive / issue 共用） ----

    def _commit_adjustment(self, request: Any) -> Any:
        if self._ledger is not None:
            return self._ledger.commit_adjustment(request)
        state = self._state
        operation_id = state.begin_operation(request)
        if operation_id is None:
            return self.results[str(request.operation_id)]
        resulting_by_sku: dict[str, int] = {}
        for line in request.lines:
            prior = state.balances.get(line.internal_sku)
            if prior is None:
                raise InvalidStateError(
                    "a balance transition requires an existing balance",
                    details={"field": "prior_on_hand", "reason": "prior_balance_required"},
                )
            resulting = prior.on_hand + line.quantity_delta
            if resulting < 0:
                raise InvalidStateError(
                    "a balance transition must not drive the balance negative",
                    details={"field": "resulting_balance", "reason": "negative_balance"},
                )
            resulting_by_sku[line.internal_sku] = resulting
        movements = []
        balances = []
        for index, line in enumerate(request.lines):
            resulting = resulting_by_sku[line.internal_sku]
            movement = InventoryMovement(
                movement_id=f"{request.operation_id}.m{index + 1}",
                operation_id=request.operation_id,
                internal_sku=line.internal_sku,
                movement_type=line.movement_type,
                quantity_delta=line.quantity_delta,
                resulting_balance=resulting,
                reason=request.reason,
                actor_id=request.actor_id,
                idempotency_key=request.idempotency_key,
                occurred_at=request.occurred_at,
            )
            prior = state.balances[line.internal_sku]
            balance = InventoryBalance(
                internal_sku=line.internal_sku,
                on_hand=resulting,
                revision=prior.revision + 1,
                updated_at=request.occurred_at,
            )
            state.balances[line.internal_sku] = balance
            movements.append(movement)
            balances.append(balance)
            state.record_movement(movement)
        result = InventoryAdjustmentResult(
            request=request, movements=movements, balances=balances
        )
        state.confirm_operation(request)
        self.results[str(request.operation_id)] = result
        return result

    def _commit_stocktake(self, request: Any) -> Any:
        if self._ledger is not None:
            return self._ledger.commit_stocktake(request)
        state = self._state
        operation_id = state.begin_operation(request)
        if operation_id is None:
            return self.results[str(request.operation_id)]
        for line in request.lines:
            if state.balances.get(line.internal_sku) is None:
                raise InvalidStateError(
                    "a balance transition requires an existing balance",
                    details={"field": "prior_on_hand", "reason": "prior_balance_required"},
                )
        movements = []
        balances = []
        for index, line in enumerate(request.lines):
            prior = state.balances[line.internal_sku]
            delta = line.counted_on_hand - prior.on_hand
            movement = InventoryMovement(
                movement_id=f"{request.operation_id}.m{index + 1}",
                operation_id=request.operation_id,
                internal_sku=line.internal_sku,
                movement_type=MovementType.STOCKTAKE_ADJUSTMENT,
                quantity_delta=delta,
                resulting_balance=line.counted_on_hand,
                reason=request.reason,
                actor_id=request.actor_id,
                idempotency_key=request.idempotency_key,
                occurred_at=request.occurred_at,
            )
            balance = InventoryBalance(
                internal_sku=line.internal_sku,
                on_hand=line.counted_on_hand,
                revision=prior.revision + 1,
                updated_at=request.occurred_at,
            )
            state.balances[line.internal_sku] = balance
            movements.append(movement)
            balances.append(balance)
            state.record_movement(movement)
        result = StocktakeResult(request=request, movements=movements, balances=balances)
        state.confirm_operation(request)
        self.results[str(request.operation_id)] = result
        return result

    # ---- 命令面 ----

    def receive(self, context: object, product_key: object, request: object) -> Any:
        ctx, key = self._guard(
            context, product_key, request,
            Capability.PRODUCT_WRITE, INVENTORY_RECEIVE_OPERATION)
        return self._commit_adjustment(request)

    def issue(self, context: object, product_key: object, request: object) -> Any:
        ctx, key = self._guard(
            context, product_key, request,
            Capability.PRODUCT_WRITE, INVENTORY_ISSUE_OPERATION)
        return self._commit_adjustment(request)

    def stocktake(self, context: object, product_key: object, request: object) -> Any:
        ctx, key = self._guard(
            context, product_key, request,
            Capability.PRODUCT_WRITE, INVENTORY_STOCKTAKE_OPERATION)
        return self._commit_stocktake(request)

    def record_cost(self, context: object, product_key: object, record: object) -> Any:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        self._require_capability(context, Capability.PRICING_WRITE)
        self._gate.require_write_allowed(context, INVENTORY_COST_RECORD_OPERATION)
        if context.actor != getattr(record, "recorded_by"):
            raise PermissionDeniedError(
                "the request actor must match the execution context actor",
                details={"field": "recorded_by", "reason": "actor_mismatch"},
            )
        key = str(product_key)
        self._require_product_skus(key, [getattr(record, "internal_sku")])
        existing = next(
            (r for r in self._state.costs if r.cost_record_id == getattr(record, "cost_record_id")),
            None,
        )
        if existing is not None:
            if _same_business_request(existing, record):
                return existing  # 幂等重放
            raise ConflictError(
                "the cost record id is already used with different content",
                details={"field": "cost_record_id", "reason": "content_drift"},
            )
        self._state.costs.append(record)
        return record


class FixtureAllocationQuery:
    """结构 conform ``AllocationQueryProtocol``；镜像 AllocationQueryService
    （实时读取占用行 + 总库存 → 真实 ``derive_availability_snapshot`` 推导）。"""

    def __init__(
        self,
        state: FixtureState,
        *,
        ledger: SQLiteInventoryLedgerRepository | None = None,
        allocations: SQLiteChannelAllocationRepository | None = None,
    ) -> None:
        self._state = state
        self._ledger = ledger
        self._allocations = allocations

    def _rows(self, sku: str) -> tuple[ChannelAllocation, ...]:
        if self._allocations is not None:
            return tuple(self._allocations.get_allocations(sku))
        return self._state.allocation_rows(sku)

    def _on_hand(self, sku: str) -> int:
        balance = self._ledger.get_balance(sku) if self._ledger is not None else None
        return balance.on_hand if balance is not None else self._state.on_hand(sku)

    def _require_product(self, key: str) -> None:
        if key != self._state.product_key:
            raise NotFoundError(
                "the requested product has no sku allocation",
                details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
            )

    def get_product_availability(
        self, product_key: object, context: object,
    ) -> tuple[SkuAllocationView, ...]:
        _require_read(context)
        key = str(product_key)
        self._require_product(key)
        views = []
        for sku in REGISTRY_SKUS:
            rows = self._rows(sku)
            snapshot = derive_availability_snapshot(sku, self._on_hand(sku), rows)
            views.append(SkuAllocationView(internal_sku=sku, snapshot=snapshot, accounts=rows))
        return tuple(views)

    def get_sku_availability(
        self, product_key: object, internal_sku: object, context: object,
    ) -> SkuAllocationDetailView:
        _require_read(context)
        key = str(product_key)
        sku = str(internal_sku)
        self._require_product(key)
        if sku not in REGISTRY_SKUS:
            raise NotFoundError(
                "the requested internal sku is not registered",
                details={"field": "internal_sku", "reason": _REASON_SKU_NOT_FOUND},
            )
        rows = self._rows(sku)
        snapshot = derive_availability_snapshot(sku, self._on_hand(sku), rows)
        return SkuAllocationDetailView(
            internal_sku=sku, snapshot=snapshot, accounts=rows, history=()
        )


class FixtureAllocationCommands:
    """结构 conform ``AllocationCommandProtocol``；镜像 AllocationCommandService
    ``create_reallocation``：能力/门禁/身份/SKU 归属 → 幂等重放 → 当前占用与总库存
    可行性 → BLOCKED 结构化结果（非异常）或 DRAFT 计划落库。"""

    def __init__(
        self,
        state: FixtureState,
        gate: FixtureMaintenanceGate,
        *,
        ledger: SQLiteInventoryLedgerRepository | None = None,
        allocations: SQLiteChannelAllocationRepository | None = None,
    ) -> None:
        self._state = state
        self._gate = gate
        self._ledger = ledger
        self._allocations = allocations

    def create_reallocation(
        self, context: object, product_key: object, request: object,
    ) -> ReallocationPlan | ReallocationBlockedResult:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        self._require_capability(context)
        self._gate.require_write_allowed(context, ALLOCATION_WRITE_OPERATION)
        if context.actor != getattr(request, "actor_id"):
            raise PermissionDeniedError(
                "the request actor must match the execution context actor",
                details={"field": "actor_id", "reason": "actor_mismatch"},
            )
        if context.idempotency_key is None or context.idempotency_key != getattr(request, "idempotency_key"):
            raise InvalidArgumentError(
                "the request idempotency key must match the execution context idempotency key",
                details={"field": "idempotency_key", "reason": "idempotency_key_mismatch"},
            )
        key = str(product_key)
        if key != self._state.product_key:
            raise NotFoundError(
                "the requested product has no sku allocation",
                details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
            )
        sku = getattr(request, "internal_sku")
        if sku not in REGISTRY_SKUS:
            raise NotFoundError(
                "the requested internal sku is not registered",
                details={"field": "internal_sku", "reason": _REASON_SKU_NOT_FOUND},
            )
        plan = ReallocationPlan(
            plan_id=getattr(request, "plan_id"),
            operation_id=getattr(request, "operation_id"),
            internal_sku=sku,
            steps=tuple(getattr(request, "steps")),
            status=ReallocationStatus.DRAFT,
            step_index=0,
        )
        existing = self._state.plans.get(plan.plan_id)
        if existing is not None:
            if existing == plan:
                return existing  # 幂等重放
            raise ConflictError(
                "the plan id is already used with different content",
                details={"field": "plan_id", "reason": "content_drift"},
            )
        rows = (tuple(self._allocations.get_allocations(sku)) if self._allocations is not None
                else self._state.allocation_rows(sku))
        balance = self._ledger.get_balance(sku) if self._ledger is not None else None
        on_hand = balance.on_hand if balance is not None else self._state.on_hand(sku)
        current_total = sum(row.total_exposure_quantity for row in rows)
        net_delta = sum(step.quantity_delta for step in plan.steps)
        projected_total = current_total + net_delta
        if projected_total > on_hand:
            snapshot = derive_availability_snapshot(sku, on_hand, rows)
            return ReallocationBlockedResult(
                plan_id=plan.plan_id,
                operation_id=plan.operation_id,
                internal_sku=sku,
                snapshot=snapshot,
                requested_net_delta=net_delta,
                projected_total=projected_total,
                required_additional=projected_total - on_hand,
            )
        self._state.plans[plan.plan_id] = plan
        self._state.operations[plan.plan_id] = plan
        return plan

    def _require_capability(self, ctx: ExecutionContext) -> None:
        if not ctx.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                _MSG_PRODUCT_WRITE,
                details={"reason": _REASON_PRODUCT_WRITE},
            )


class FixtureWorkspaceQuery:
    """结构 conform ``ProductWorkspaceQueryProtocol``（商品工作区只读查询）。"""

    def __init__(self, state: FixtureState) -> None:
        self._state = state

    def query(self, product_key: object, context: object) -> MediaWorkspaceView:
        _require_read(context)
        key = str(product_key)
        if key != self._state.product_key:
            raise NotFoundError(
                "no product revision is available for the requested product_key",
                details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
            )
        return _media_view(self._state)


# ---------------------------------------------------------------------------
# 媒体 Gallery 组受控实现（只服务缩略图读取；其余媒体端点不参与库存验收）
# ---------------------------------------------------------------------------


class FixtureGalleryQuery:
    """结构 conform 媒体 ``GalleryQueryService``：list 空；read 按内容寻址返回
    合成 PNG bytes（``MediaContent``），未知产品/素材稳定 NotFound。"""

    def __init__(self, state: FixtureState) -> None:
        self._state = state

    def list(self, product_key: object, context: object) -> tuple[Any, ...]:
        _require_read(context)
        return ()

    def read(self, product_key: object, sha256: object, context: object) -> MediaContent:
        _require_read(context)
        key = str(product_key)
        if key != self._state.product_key:
            raise NotFoundError(
                "the requested product does not exist",
                details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
            )
        sha = str(sha256)
        for content in self._state.thumbnail_bytes.values():
            if hashlib.sha256(content).hexdigest() == sha:
                return MediaContent(sha256=sha, image_format="png", content=content)
        raise NotFoundError(
            "the requested product has no gallery asset with that identifier",
            details={"field": "sha256", "reason": "asset_not_found"},
        )


class _UnusedMediaService:
    """媒体组里库存验收不触达的写/查询服务：结构 conform 且 fail-closed。

    缩略图只走 ``GalleryQueryService.read``；detail/hero/上传等端点在本 fixture 中
    不应被调用，若被误调用则以稳定错误拒绝（不产生 500 / 不回显输入）。
    """

    def _deny(self, *_args: Any, **_kwargs: Any) -> Any:
        raise InvalidArgumentError(
            "this media service is not enabled in the inventory browser fixture",
            details={"field": "service", "reason": "dependency_invalid"},
        )

    # detail action / hero mutation
    execute = _deny
    # hero query（list / get）
    list = _deny
    get = _deny
    # gallery upload
    upload = _deny


class FixtureMediaWorkspaceQuery:
    """结构 conform 媒体 ``WorkspaceQueryProtocol``（只读；返回同一合成视图）。"""

    def __init__(self, state: FixtureState) -> None:
        self._state = state

    def query(self, product_key: object, context: object) -> MediaWorkspaceView:
        return FixtureWorkspaceQuery(self._state).query(product_key, context)


# ---------------------------------------------------------------------------
# 组合容器
# ---------------------------------------------------------------------------


def _seed_sqlite_inventory_fixture(
    database: SQLiteDatabase,
    state: FixtureState,
) -> tuple[SQLiteInventoryLedgerRepository, SQLiteChannelAllocationRepository]:
    """装入真实 SQLite 所需的合成商品、库存流水和渠道占用。"""
    fixed = _T0.isoformat(timespec="microseconds")
    conn = database.connect()
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO sku_product_allocations (product_id, product_key,"
                " product_type_key, category_code, product_number, legacy_key, created_at)"
                " VALUES ('fixture-product', ?, ?, 'ZZZZ', 1, 0, ?)",
                (state.product_key, state.product_type_key, fixed),
            )
            for index, sku in enumerate(REGISTRY_SKUS, start=1):
                conn.execute(
                    "INSERT INTO sku_assignments (internal_sku, product_id, variant_id,"
                    " variant_key, variant_legacy_key, basis_json, created_at)"
                    " VALUES (?, 'fixture-product', ?, ?, 0, '{}', ?)",
                    (sku, f"fixture-variant-{index}", f"fixture-variant-{index}", fixed),
                )
    finally:
        conn.close()

    ledger = SQLiteInventoryLedgerRepository(database)
    allocations = SQLiteChannelAllocationRepository(database)
    # ROJ starts with 6 units and confirmed+UNKNOWN occupancy 5.
    for index, (sku, quantity) in enumerate(
        ((SKU_STD, 18), (SKU_ROJ, 6), (SKU_NEG, 8)), start=1
    ):
        ledger.commit_adjustment(InventoryAdjustmentRequest(
            operation_id=f"inventory-fixture-seed-{index}",
            actor_id="browser-fixture",
            reason="Synthetic inventory browser seed",
            idempotency_key=f"inventory-fixture-seed-{index}",
            occurred_at=_T0 + timedelta(seconds=index),
            lines=(InventoryAdjustmentLine(
                internal_sku=sku,
                movement_type=MovementType.RECEIPT,
                quantity_delta=quantity,
            ),),
        ))

    sequence = 0

    def seed_occupancy(sku: str, channel: str, confirmed: int, unknown: int = 0) -> None:
        nonlocal sequence
        for quantity, outcome in (
            (confirmed, ChannelMutationOutcome.CONFIRMED),
            (unknown, ChannelMutationOutcome.UNKNOWN),
        ):
            if quantity == 0:
                continue
            sequence += 1
            base = allocations.get_allocation(sku, channel) or ChannelAllocation(
                internal_sku=sku,
                channel_account_key=channel,
                confirmed_quantity=0,
                unknown_exposure_quantity=0,
            )
            change = OccupancyChange(
                change_id=f"allocation-fixture-seed-{sequence}",
                operation_id=f"allocation-fixture-seed-{sequence}",
                internal_sku=sku,
                channel_account_key=channel,
                quantity_delta=quantity,
            )
            allocations.commit_change(change, base)
            change = transition_change(change, OccupancyChangeStatus.CONFIRMED)
            allocations.commit_change(change, base)
            change = transition_change(change, OccupancyChangeStatus.QUEUED)
            allocations.commit_change(change, base)
            change, resulting = apply_outcome(change, base, outcome)
            allocations.commit_change(change, resulting)

    seed_occupancy(SKU_STD, CHANNEL_ML, 12)
    seed_occupancy(SKU_STD, CHANNEL_PARIS, 3)
    seed_occupancy(SKU_ROJ, CHANNEL_ML, 4, unknown=1)
    seed_occupancy(SKU_NEG, CHANNEL_ML, 8)
    return ledger, allocations


@dataclass
class InventoryFixtureComposition:
    """S5-03C fixture：默认内存态；浏览器入口可选合成 SQLite。

    ``use_sqlite`` 模式让库存账本与渠道占用共用临时 SQLite，库存动作经正式
    SQLite repository 验证 revision、幂等和原子占用下限。
    """

    state: FixtureState = field(default_factory=FixtureState)
    use_sqlite: bool = False

    def __post_init__(self) -> None:
        self.clock = FixtureClock(self.state)
        _seed_state(self.state)
        self.gate = FixtureMaintenanceGate(self.state)
        self._temporary_root: Any | None = None
        self.database: SQLiteDatabase | None = None
        self.ledger: SQLiteInventoryLedgerRepository | None = None
        self.allocations: SQLiteChannelAllocationRepository | None = None
        if self.use_sqlite:
            temp_parent = "/private/tmp" if os.path.isdir("/private/tmp") else "/tmp"
            self._temporary_root = tempfile.TemporaryDirectory(
                prefix="inventory-browser-", dir=temp_parent
            )
            self.database = SQLiteDatabase(
                str(Path(self._temporary_root.name) / "commerce-ops.sqlite3")
            )
            self.database.migrate()
            self.ledger, self.allocations = _seed_sqlite_inventory_fixture(
                self.database, self.state
            )
        self.inventory_query = FixtureInventoryQuery(self.state, ledger=self.ledger)
        self.inventory_commands = FixtureInventoryCommands(
            self.state, self.gate, ledger=self.ledger
        )
        self.allocation_query = FixtureAllocationQuery(
            self.state, ledger=self.ledger, allocations=self.allocations
        )
        self.allocation_commands = FixtureAllocationCommands(
            self.state, self.gate, ledger=self.ledger, allocations=self.allocations
        )
        self.workspace_query = FixtureWorkspaceQuery(self.state)
        self.gallery_query = FixtureGalleryQuery(self.state)
        self.unused = _UnusedMediaService()
        self.media_workspace_query = FixtureMediaWorkspaceQuery(self.state)

    def close(self) -> None:
        """删除合成 fixture 自建的临时 SQLite 根（幂等）。"""
        if self._temporary_root is not None:
            self._temporary_root.cleanup()
            self._temporary_root = None

    def inventory_bundle(self) -> InventoryApiServices:
        return InventoryApiServices(
            inventory_query=self.inventory_query,
            inventory_commands=self.inventory_commands,
            allocation_query=self.allocation_query,
            allocation_commands=self.allocation_commands,
            product_workspace_query=self.workspace_query,
            clock=self.clock,
        )

    def media_bundle(self) -> MediaApiServices:
        return MediaApiServices(
            detail_action=self.unused,
            gallery_upload=self.unused,
            gallery_query=self.gallery_query,
            hero_query=self.unused,
            hero_mutation=self.unused,
            workspace_query=self.media_workspace_query,
        )


def build_fixture_composition(*, use_sqlite: bool = False) -> InventoryFixtureComposition:
    """构造合成组合；默认内存模式，SQLite 模式仅写独立临时目录。"""
    return InventoryFixtureComposition(use_sqlite=use_sqlite)


# ---------------------------------------------------------------------------
# 测试 / 演示上下文 helper
# ---------------------------------------------------------------------------


def demo_context(
    *, actor: str = "bob", idempotency_key: str = "fixture-inv-0001",
    request_id: str = "fixture-rid-0001",
) -> ExecutionContext:
    """构造合成 ``ExecutionContext``（demo 用户角色能力；测试直接调服务用）。"""
    if actor not in DEMO_USERS:
        raise ValueError("actor must be one of the demo users")
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=capabilities_for_role(DEMO_USERS[actor]),
        request_id=request_id,
        idempotency_key=idempotency_key,
    )


def validate_loopback_host(host: str) -> str:
    """回环只允许 127.0.0.1 / ::1（其它值 fail-closed 拒绝）。"""
    if host not in LOOPBACK_HOSTS:
        raise ValueError("the fixture server host must be loopback-only (127.0.0.1 or ::1)")
    return host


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
    composition: InventoryFixtureComposition | None = None,
    *,
    users: dict[str, Role] | None = None,
    csrf_secret: str | bytes | None = FIXTURE_CSRF_SECRET,
    trusted_proxy_hosts: set[str] | None = None,
    allowed_hosts: set[str] | None = None,
    demo_identity: bool = False,
    demo_actor: str = "bob",
    with_media: bool = True,
) -> Any:
    """用 ``create_app`` 显式组合装配 Inventory（页面 + 全部库存 API 同时注册）。

    - ``composition`` 缺省时自建（全部内存状态）。
    - ``with_media`` 缺省 True：同时注册媒体 Gallery 组，使 ``inventory.js`` 的
      受控缩略图读取（``GET .../gallery/{sha256}``）可用（生产页面同依赖该组）。
    - ``demo_identity`` 只应用于合成演示：回环 peer 缺省身份头时注入
      ``demo_actor``（非回环不做任何注入；正式部署不经本 fixture）。
    - ``allowed_hosts`` 缺省同时含裸回环 hostname（Origin 校验）与
      ``host:port``（Host 头校验）及 TestClient 默认 ``testserver``；不加入
      0.0.0.0 / 外部域名 / 通配符（fail-closed）。
    """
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
                "127.0.0.1",
                "::1",
                "localhost",
                "127.0.0.1:8878",
                "[::1]:8878",
                "localhost:8878",
                "testserver",
            }
        ),
        inventory_services=composition.inventory_bundle(),
        media_services=composition.media_bundle() if with_media else None,
    )
    if demo_identity:
        return demo_identity_app(app, actor=demo_actor)
    return app


def run_fixture_server(
    *, host: str = "127.0.0.1", port: int = 8878, actor: str = "bob",
) -> None:
    """启动合成库存/成本 Web 服务（仅回环；供真实浏览器验收）。

    启动前执行 ``validate_fixture_environment`` 环境守卫（fail-closed）。用法
    （真实浏览器验收入口）：

    .. code-block:: console

        uv run --project commerce-ops python \\
            commerce-ops/tests/fixtures/inventory/browser_fixture.py --port 8878
    """
    validate_fixture_environment()
    host = validate_loopback_host(host)
    composition = build_fixture_composition(use_sqlite=True)
    app = build_fixture_app(
        composition,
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

    print("真实 SQLite 合成库存 fixture：CAL-0001-ROJ 库存 6；ml-account-01 confirmed=4、UNKNOWN=1。")
    print("旧版本并发场景：一个页面收货 +1；另一个页面用旧预览出库 1，应报版本冲突。")
    print("占用下限场景：刷新后出库 2 或盘点到 4，应拒绝；出库 1 到 5 应允许。")
    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    finally:
        composition.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="S5-03 库存与成本 Web 合成 fixture（合成状态；仅监听回环）"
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

    # 允许直接 ``uv run --project commerce-ops python \\
    #   commerce-ops/tests/fixtures/inventory/browser_fixture.py`` 运行。
    _src = Path(__file__).resolve().parents[3] / "src"
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
    _args = parse_args()
    run_fixture_server(host=_args.host, port=_args.port, actor=_args.actor)
