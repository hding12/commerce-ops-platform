"""渠道图片准备纯 Application 合同（S7-01g2，V2 12.3/13.x 图片准备边界）。

定位与数据纪律：

- ``ListingPlan``（``plans.py``）仍只冻结 ``source_revision_id``、
  ``hero_version_refs`` 与素材顺序（经由源 Revision 的媒体清单解析），**本模块
  不修改 Plan，也不新增任何可变字段**（确认流程与固定四行 ``PlanValidation``
  不变）。
- 渠道发布需要把本地**不可变媒体**（``media_id`` + 内容 SHA-256）在**确认前**
  上传到目标渠道账号并解析为**外部 picture id**。解析以**账号级**内容哈希上传
  记录为载体：``ChannelMediaUploadRecord`` 以 ``channel_account_key + sha256``
  作为 READY 缓存键；只有 ``READY`` 记录可被编译为后续 payload composer 消费的
  按 SKU 外部 picture id 映射。
- 本模块只冻结**纯 DTO / 状态机 / 校验 / 窄 Port / 纯编译函数**：不用 IO/SQLite/
  Web/CLI/渠道 SDK，不读取路径或媒体 bytes，不做自动重试，不承载凭证或渠道原始
  响应；所有公开输出与 ``repr`` 只含安全 token/哈希。

覆盖符号（由 ``channel/__init__.py`` 显式导出）：

- ``MediaRole``（hero/detail）与严格不可变素材引用 ``PlanMediaAssetRef``：
  ``internal_sku`` + ``media_id`` + 64 位小写 sha256 + role + 非负 ``ordinal``；
  同 (SKU, role) 的 ordinal 不重复，每个 SKU 恰好一张 hero、至少一张 detail。
- ``PlanMediaSelection``：与一个 Listing Plan 绑定的媒体选择快照（plan_id /
  source_revision_id / channel_account_key + canonical 顺序 assets，构造即校验，
  覆盖计划每个 member）；``build_media_selection`` 从 plan + assets 派生，
  ``PlanMediaSelectionResolver`` Port 负责从 hero 版本与源 Revision 媒体解析。
- ``ChannelMediaUploadRecord``：账号级上传记录（``upload_id`` /
  ``channel_account_key`` / ``media_id`` / ``sha256``）；状态固定
  ``PENDING``/``READY``/``FAILED``/``UNKNOWN``。**只有 READY 可含安全
  ``external_picture_id``**；PENDING 不含结果；FAILED 只含**固定失败分类**
  （``UploadFailureKind``，闭合集合）；UNKNOWN 表示渠道可能已收到图片，**禁止
  自动重试**。
- 状态机：只允许 ``PENDING → READY | FAILED | UNKNOWN``；终态不可改写；等内容
  重复落终态幂等（返回原实例），任何内容漂移 fail-closed（``ConflictError``）。
- Port（全部 ``runtime_checkable``，最小区面）：``PlanMediaSelectionResolver``、
  ``ChannelMediaUploadRepository``（IO 前原子 ``claim`` CAS、上传后 ``settle``
  CAS 落终态、``find_ready`` READY 缓存查询、S7-01k 只读 ``find_content``
  任意状态读取）、``ChannelMediaUploader``（锁外上传一次，返回
  ``MediaUploadOutcome``）。后续服务流程：READY 命中缓存复用 → 否则 claim
  拿到唯一 PENDING → 锁外上传一次 → settle CAS 落终态。
- ``ChannelMediaPreparationStatus``（S7-01k 新增，纯只读查询结果 DTO）：Plan
  绑定身份 + ``total``（素材**唯一内容数**）+ 五类**安全计数**（
  ``missing``/``pending``/``ready``/``failed``/``unknown``，分别对应未准备 /
  进行中 / 明确失败 / 结果未知 / 已就绪）+ ``overall_ready`` 布尔 + 可选
  ``mapping``（仅当全部 READY 携带编译完整的 ``ExternalPictureMapping``，否则
  恒为 None）。计数不区分具体素材：FAILED/UNKNOWN 永不回显 media id / hash /
  外部 id / 路径 / 原始错误。本 DTO 由 ``media_preparation_service`` 的
  ``inspect`` 只读入口产生（不 claim/settle/上传/写库）；是否加入
  ``channel/__init__.py`` 公共面导出由 Codex 接线审核。
- ``compile_external_picture_mapping``：纯确定性编译 —— 把 plan selection 与
  READY 记录编译为按 SKU（hero-first，detail 按 ordinal 升序）的外部 picture id
  映射。缺失 / PENDING / FAILED / UNKNOWN / 账号 / 哈希 / 媒体漂移一律以稳定
  ``CommerceOpsError`` 阻断，**绝不返回部分可发布映射**。

稳定错误约定（details 只含固定 ``field`` + ``reason``，不回显业务值；reason 追加
须 Codex 审核）：

- 构造：``empty`` / ``invalid_type`` / ``invalid_asset`` / ``invalid_plan`` /
  ``duplicate_ordinal`` / ``duplicate_hero`` / ``missing_hero`` /
  ``missing_detail`` / ``unknown_sku`` / ``missing_sku_media`` /
  ``invalid_sha256`` / ``ready_missing_external_id`` / ``ready_with_failure_kind`` /
  ``failed_without_kind`` / ``failed_with_external_id`` /
  ``result_without_ready`` / ``outcome_not_terminal`` / ``timeline_reversed`` /
  ``sku_not_covered``；S7-01k 汇总 DTO 追加：``count_mismatch`` /
  ``mapping_without_ready`` / ``ready_without_mapping`` /
  ``mapping_identity_mismatch``。
- 迁移/编译阻断：``illegal_transition`` / ``terminal_immutable`` /
  ``content_drift`` / ``plan_stale`` / ``plan_not_ready`` /
  ``selection_plan_mismatch`` / ``selection_source_mismatch`` /
  ``selection_account_mismatch`` / ``selection_unknown_sku`` /
  ``selection_missing_sku`` / ``upload_record_not_found`` /
  ``upload_pending`` / ``upload_failed`` / ``upload_unknown`` /
  ``account_drift`` / ``hash_drift`` / ``media_drift`` / ``record_invalid``。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)

from ._common import _invalid, clean_identity_token, validate_nonnegative_int
from .plans import ListingPlan, ListingPlanStatus

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

# ---------------------------------------------------------------------------
# 角色与上传状态（机器值固定；新增须 Codex 审核）
# ---------------------------------------------------------------------------


class MediaRole(StrEnum):
    """素材角色：主图（hero，每 SKU 恰好一张）或详情图（detail，可多张有序）。"""

    HERO = "hero"
    DETAIL = "detail"


def parse_media_role(token: Any) -> MediaRole:
    """解析素材角色 token；**精确匹配**（不 strip/不归一），未知值拒绝。"""
    if isinstance(token, MediaRole):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "media role must be a string",
            details={"field": "role", "reason": "invalid_type"},
        )
    try:
        return MediaRole(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown media role",
            details={"field": "role", "reason": "unknown_role"},
        ) from exc


class UploadStatus(StrEnum):
    """账号级媒体上传记录状态（四值，只增不改）。

    - ``PENDING``：已原子 claim、尚未落终态（不含任何结果字段）。
    - ``READY``：渠道已确认图片，持有安全 ``external_picture_id``，可被编译消费。
    - ``FAILED``：明确失败，只携带**固定** ``UploadFailureKind`` 分类。
    - ``UNKNOWN``：不确定（渠道可能已收到图片），**禁止自动重试**。
    """

    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    UNKNOWN = "unknown"


def parse_upload_status(token: Any) -> UploadStatus:
    """解析上传状态 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, UploadStatus):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "upload status must be a string",
            details={"field": "status", "reason": "invalid_type"},
        )
    try:
        return UploadStatus(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown upload status",
            details={"field": "status", "reason": "unknown_status"},
        ) from exc


class UploadFailureKind(StrEnum):
    """FAILED 的**固定**失败分类（闭合集合；新增须 Codex 审核）。

    不确定传输（超时/断线/解析失败/响应丢失）不属于 FAILED，统一走 UNKNOWN。
    """

    INVALID_MEDIA = "invalid_media"  # 本地媒体无法上传（内容/格式确定性问题）
    REJECTED = "rejected"  # 渠道拒绝了该图片内容
    CHANNEL_ERROR = "channel_error"  # 渠道账号/服务侧明确失败


def parse_upload_failure_kind(token: Any) -> UploadFailureKind:
    """解析失败分类 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, UploadFailureKind):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "upload failure kind must be a string",
            details={"field": "failure_kind", "reason": "invalid_type"},
        )
    try:
        return UploadFailureKind(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown upload failure kind",
            details={"field": "failure_kind", "reason": "unknown_failure_kind"},
        ) from exc


# ---------------------------------------------------------------------------
# 素材引用与 Plan 媒体选择
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlanMediaAssetRef:
    """一个销售身份的本地不可变媒体引用（严格不可变；构造即校验）。

    ``internal_sku``/``media_id`` 为清洗后身份 token；``sha256`` 为小写 64 位
    hex（内容寻址，构造时归一）；``role`` 只允许 hero/detail；``ordinal`` 为
    非负整数（同 SKU+role 内的顺序，唯一性由 ``PlanMediaSelection`` 校验）。
    本 DTO 不读取路径/bytes，不承载渠道返回的任何原始内容。
    """

    internal_sku: str | None
    media_id: str
    sha256: str
    role: MediaRole
    ordinal: int
    sale_key: str | None = None

    def __post_init__(self) -> None:
        if self.internal_sku is None:
            if self.sale_key is None:
                raise _invalid("sale_key", "missing", "media assets require a sale identity")
            object.__setattr__(self, "sale_key", clean_identity_token(self.sale_key, field="sale_key"))
        else:
            object.__setattr__(self, "internal_sku", clean_identity_token(self.internal_sku, field="internal_sku"))
            if self.sale_key is not None:
                raise _invalid("sale_key", "ambiguous", "media assets must carry either an SKU or a sale identity")
        object.__setattr__(self, "media_id", clean_identity_token(self.media_id, field="media_id"))
        sha = clean_identity_token(self.sha256, field="sha256").lower()
        if _SHA256_RE.fullmatch(sha) is None:
            raise _invalid("sha256", "invalid_sha256", "sha256 must be 64 lowercase hex characters")
        object.__setattr__(self, "sha256", sha)
        object.__setattr__(self, "role", parse_media_role(self.role))
        object.__setattr__(
            self, "ordinal", validate_nonnegative_int(self.ordinal, field="ordinal")
        )

    @property
    def identity_key(self) -> str:
        return self.sale_key if self.sale_key is not None else self.internal_sku  # type: ignore[return-value]


_ROLE_ORDER: Final[dict[MediaRole, int]] = {MediaRole.HERO: 0, MediaRole.DETAIL: 1}


def _canonical_assets(value: Any) -> tuple[PlanMediaAssetRef, ...]:
    """校验 assets 并归一为确定性顺序（sku 升序、hero 优先、detail 按 ordinal）。

    结构不变量（与计划成员无关的部分）：非空；同一 (SKU, role) 的 ordinal 不重复；
    每个 SKU 恰好一张 hero；每个 SKU 至少一张 detail。成员覆盖由
    ``build_media_selection``/编译层对照 ``ListingPlan.members`` 校验。
    """
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise _invalid("assets", "invalid_type", "assets must be a non-empty sequence")
    assets = tuple(value)
    if not assets:
        raise _invalid("assets", "empty", "assets must not be empty")
    for item in assets:
        if not isinstance(item, PlanMediaAssetRef):
            raise _invalid("assets", "invalid_asset", "assets must be PlanMediaAssetRef")
    # 同 (SKU, role) ordinal 唯一 + hero 每 SKU 恰好一张 + detail 每 SKU 至少一张。
    hero_ordinals: dict[str, set[int]] = {}
    detail_ordinals: dict[str, set[int]] = {}
    for asset in assets:
        table = hero_ordinals if asset.role is MediaRole.HERO else detail_ordinals
        ordinal_set = table.setdefault(asset.identity_key, set())
        if asset.ordinal in ordinal_set:
            raise _invalid(
                "assets",
                "duplicate_ordinal",
                "ordinal must not repeat within the same sku and role",
            )
        ordinal_set.add(asset.ordinal)
    for sku, ordinals in hero_ordinals.items():
        if len(ordinals) > 1:
            raise _invalid(
                "assets",
                "duplicate_hero",
                "each sku must have exactly one hero media asset",
            )
    for sku in hero_ordinals:
        if sku not in detail_ordinals or not detail_ordinals[sku]:
            raise _invalid(
                "assets",
                "missing_detail",
                "each sku must have at least one detail media asset",
            )
    for sku in detail_ordinals:
        if sku not in hero_ordinals:
            raise _invalid(
                "assets",
                "missing_hero",
                "each sku must have exactly one hero media asset",
            )
    canonical = sorted(
        assets,
        key=lambda a: (a.identity_key, _ROLE_ORDER[a.role], a.ordinal),
    )
    return tuple(canonical)


@dataclass(frozen=True, slots=True)
class PlanMediaSelection:
    """与一个 Listing Plan 绑定的媒体选择快照（不可变；构造即校验）。

    身份字段（``plan_id``/``source_revision_id``/``channel_account_key``）与计划
    绑定并在编译时复核；``assets`` 保存 canonical 顺序（sku 升序、hero-first、
    detail 按 ordinal 升序）。素材顺序来源（``hero_version_refs`` → hero 版本
    绑定；源 Revision 媒体清单 → detail 顺序）由 ``PlanMediaSelectionResolver``
    在解析期确定，本 DTO 只做确定性校验与承载。
    """

    plan_id: str
    source_revision_id: str
    channel_account_key: str
    assets: tuple[PlanMediaAssetRef, ...]

    def __post_init__(self) -> None:
        plan_id = clean_identity_token(self.plan_id, field="plan_id")
        source_revision_id = clean_identity_token(
            self.source_revision_id, field="source_revision_id"
        )
        channel_account_key = clean_identity_token(
            self.channel_account_key, field="channel_account_key"
        )
        assets = _canonical_assets(self.assets)
        object.__setattr__(self, "plan_id", plan_id)
        object.__setattr__(self, "source_revision_id", source_revision_id)
        object.__setattr__(self, "channel_account_key", channel_account_key)
        object.__setattr__(self, "assets", assets)

    @property
    def skus(self) -> tuple[str, ...]:
        """本选择覆盖的 SKU（canonical：按 assets 首次出现顺序去重，即 sku 升序）。"""
        seen: list[str] = []
        for asset in self.assets:
            if asset.internal_sku is not None and asset.internal_sku not in seen:
                seen.append(asset.internal_sku)
        return tuple(seen)

    @property
    def sale_keys(self) -> tuple[str, ...]:
        """Media identity keys in canonical order; uniform identities remain their SKU."""
        seen: list[str] = []
        for asset in self.assets:
            if asset.identity_key not in seen:
                seen.append(asset.identity_key)
        return tuple(seen)


def build_media_selection(
    *,
    plan: ListingPlan,
    assets: Sequence[PlanMediaAssetRef],
) -> PlanMediaSelection:
    """从计划与其素材派生媒体选择（身份取自计划，成员覆盖当场校验）。

    每个 ``plan.members`` 的 SKU 都必须被 assets 覆盖（hero + detail），且 assets
    不得引用计划外 SKU；违反即 ``InvalidArgumentError``（reason 稳定）。返回不可变
    ``PlanMediaSelection``。本函数不做任何存储/渠道读取。
    """
    if not isinstance(plan, ListingPlan):
        raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
    selection = PlanMediaSelection(
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        assets=tuple(assets),
    )
    plan_skus = {member.sale_key for member in plan.members}
    asset_skus = set(selection.sale_keys)
    unknown = asset_skus - plan_skus
    if unknown:
        raise _invalid(
            "assets",
            "unknown_sku",
            "media assets must not reference sale identities outside the plan members",
        )
    missing = plan_skus - asset_skus
    if missing:
        raise _invalid(
            "assets",
            "missing_sku_media",
            "every plan member requires one hero and at least one detail media asset",
        )
    return selection


# ---------------------------------------------------------------------------
# 账号级上传记录与状态机
# ---------------------------------------------------------------------------

_UPLOAD_ALLOWED_TRANSITIONS: Final[frozenset[tuple[UploadStatus, UploadStatus]]] = frozenset(
    {
        (UploadStatus.PENDING, UploadStatus.READY),
        (UploadStatus.PENDING, UploadStatus.FAILED),
        (UploadStatus.PENDING, UploadStatus.UNKNOWN),
    }
)

_UPLOAD_TERMINAL_STATUSES: Final[frozenset[UploadStatus]] = frozenset(
    {UploadStatus.READY, UploadStatus.FAILED, UploadStatus.UNKNOWN}
)


def upload_can_transition(source: Any, target: Any) -> bool:
    """上传记录状态迁移判定：只允许 ``PENDING → READY | FAILED | UNKNOWN``。

    终态不可改写（等内容重复落终态属幂等返回，由 ``mark_*`` 方法处理，不属于
    迁移）。未知 token 一律拒绝（fail-closed）。
    """
    source_status = parse_upload_status(source)
    target_status = parse_upload_status(target)
    return (source_status, target_status) in _UPLOAD_ALLOWED_TRANSITIONS


@dataclass(frozen=True, slots=True)
class ChannelMediaUploadRecord:
    """账号级媒体上传记录（不可变；构造即校验跨字段不变量）。

    身份：``upload_id``（记录唯一）+ ``channel_account_key`` + ``media_id`` +
    ``sha256``。READY 缓存键 = ``(channel_account_key, sha256)``（同内容复用由
    Repository 保证，本 DTO 不承载唯一性约束）。

    跨字段不变量：

    - ``READY`` 必须携带清洗后安全 ``external_picture_id``，不得携带失败分类；
    - ``PENDING``/``UNKNOWN`` 不得携带外部 id 或失败分类（UNKNOWN = 渠道可能已
      收到，禁止自动重试，无结果可写）；
    - ``FAILED`` 必须携带固定 ``UploadFailureKind``，不得携带外部 id。
    """

    upload_id: str
    channel_account_key: str
    media_id: str
    sha256: str
    status: UploadStatus
    created_at: datetime
    updated_at: datetime
    external_picture_id: str | None = None
    failure_kind: UploadFailureKind | None = None

    def __post_init__(self) -> None:
        upload_id = clean_identity_token(self.upload_id, field="upload_id")
        channel_account_key = clean_identity_token(
            self.channel_account_key, field="channel_account_key"
        )
        media_id = clean_identity_token(self.media_id, field="media_id")
        sha = clean_identity_token(self.sha256, field="sha256").lower()
        if _SHA256_RE.fullmatch(sha) is None:
            raise _invalid("sha256", "invalid_sha256", "sha256 must be 64 lowercase hex characters")
        status = parse_upload_status(self.status)
        external = (
            clean_identity_token(self.external_picture_id, field="external_picture_id")
            if self.external_picture_id is not None
            else None
        )
        failure_kind = (
            parse_upload_failure_kind(self.failure_kind)
            if self.failure_kind is not None
            else None
        )
        if status is UploadStatus.READY:
            if external is None:
                raise _invalid(
                    "external_picture_id",
                    "ready_missing_external_id",
                    "a READY upload record requires an external picture id",
                )
            if failure_kind is not None:
                raise _invalid(
                    "failure_kind",
                    "ready_with_failure_kind",
                    "a READY upload record must not carry a failure kind",
                )
        elif status is UploadStatus.FAILED:
            if failure_kind is None:
                raise _invalid(
                    "failure_kind",
                    "failed_without_kind",
                    "a FAILED upload record requires a fixed failure kind",
                )
            if external is not None:
                raise _invalid(
                    "external_picture_id",
                    "failed_with_external_id",
                    "a FAILED upload record must not carry an external picture id",
                )
        elif external is not None or failure_kind is not None:
            # PENDING / UNKNOWN：都不得携带任何结果（UNKNOWN = 可能已发送）。
            raise _invalid(
                "status",
                "result_without_ready",
                "pending and unknown upload records must not carry a result",
            )
        created_at = ensure_aware_datetime(self.created_at, field="created_at")
        updated_at = ensure_aware_datetime(self.updated_at, field="updated_at")
        if updated_at < created_at:
            raise InvalidArgumentError(
                "updated_at must not be before created_at",
                details={"field": "updated_at", "reason": "timeline_reversed"},
            )
        object.__setattr__(self, "upload_id", upload_id)
        object.__setattr__(self, "channel_account_key", channel_account_key)
        object.__setattr__(self, "media_id", media_id)
        object.__setattr__(self, "sha256", sha)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "external_picture_id", external)
        object.__setattr__(self, "failure_kind", failure_kind)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)


    @property
    def is_terminal(self) -> bool:
        """是否终态（READY/FAILED/UNKNOWN；终态不可改写）。"""
        return self.status in _UPLOAD_TERMINAL_STATUSES

    # -- 落终态（CAS settle 语义；一律返回新不可变实例或原实例） -------------

    def _settle_terminal(
        self,
        target: UploadStatus,
        *,
        external_picture_id: str | None,
        failure_kind: UploadFailureKind | None,
        at: datetime | None,
    ) -> ChannelMediaUploadRecord:
        target_status = parse_upload_status(target)
        if target_status not in _UPLOAD_TERMINAL_STATUSES:
            raise InvalidStateError(
                "settle requires a terminal upload status",
                details={"field": "status", "reason": "illegal_transition"},
            )
        external = (
            clean_identity_token(external_picture_id, field="external_picture_id")
            if external_picture_id is not None
            else None
        )
        kind = (
            parse_upload_failure_kind(failure_kind)
            if failure_kind is not None
            else None
        )
        # 终态等内容的重复落账幂等：返回原实例（不产生新记录、不改写时间）。
        if self.status is target_status:
            if (
                self.external_picture_id == external
                and self.failure_kind is kind
            ):
                return self
            raise ConflictError(
                "a terminal upload record cannot be rewritten with different content",
                details={"field": "status", "reason": "content_drift"},
            )
        if self.is_terminal:
            raise ConflictError(
                "a terminal upload record cannot be rewritten",
                details={"field": "status", "reason": "terminal_immutable"},
            )
        if not upload_can_transition(self.status, target_status):
            raise InvalidStateError(
                "illegal upload record state transition",
                details={
                    "field": "status",
                    "reason": "illegal_transition",
                    "from": self.status.value,
                    "to": target_status.value,
                },
            )
        at_aware = ensure_aware_datetime(at, field="at") if at is not None else utc_now()
        return dataclasses.replace(
            self,
            status=target_status,
            external_picture_id=external,
            failure_kind=kind,
            updated_at=at_aware,
        )

    def mark_ready(
        self,
        *,
        external_picture_id: str,
        at: datetime | None = None,
    ) -> ChannelMediaUploadRecord:
        """``PENDING → READY``：携带安全外部 picture id 落终态。

        已 READY 且内容完全相等时幂等返回**原实例**；任何内容漂移/终态改写
        fail-closed（``ConflictError``）。
        """
        return self._settle_terminal(
            UploadStatus.READY,
            external_picture_id=external_picture_id,
            failure_kind=None,
            at=at,
        )

    def mark_failed(
        self,
        *,
        kind: UploadFailureKind,
        at: datetime | None = None,
    ) -> ChannelMediaUploadRecord:
        """``PENDING → FAILED``：只携带**固定**失败分类；不允许自动重试改写。"""
        return self._settle_terminal(
            UploadStatus.FAILED,
            external_picture_id=None,
            failure_kind=kind,
            at=at,
        )

    def mark_unknown(self, *, at: datetime | None = None) -> ChannelMediaUploadRecord:
        """``PENDING → UNKNOWN``：渠道可能已收到图片；终态禁止自动重试。"""
        return self._settle_terminal(
            UploadStatus.UNKNOWN,
            external_picture_id=None,
            failure_kind=None,
            at=at,
        )

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（只含安全 token/哈希/分类/时间）。"""
        return {
            "upload_id": self.upload_id,
            "channel_account_key": self.channel_account_key,
            "media_id": self.media_id,
            "sha256": self.sha256,
            "status": self.status.value,
            "external_picture_id": self.external_picture_id,
            "failure_kind": self.failure_kind.value if self.failure_kind is not None else None,
            "created_at": to_iso8601(self.created_at),
            "updated_at": to_iso8601(self.updated_at),
        }


# ---------------------------------------------------------------------------
# Uploader 结果与 Port（后续服务据此编排：claim → 锁外上传一次 → settle）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChannelMediaRetryEntry:
    """CAS snapshot for one selected unique media content during an explicit retry."""

    channel_account_key: str
    media_id: str
    sha256: str
    current: ChannelMediaUploadRecord | None

    def __post_init__(self) -> None:
        account = clean_identity_token(self.channel_account_key, field="channel_account_key")
        media_id = clean_identity_token(self.media_id, field="media_id")
        sha256 = clean_identity_token(self.sha256, field="sha256").lower()
        if _SHA256_RE.fullmatch(sha256) is None:
            raise _invalid("sha256", "invalid_sha256", "sha256 must be 64 lowercase hex characters")
        current = self.current
        if current is not None and not isinstance(current, ChannelMediaUploadRecord):
            raise _invalid("current", "invalid_type", "current must be an upload record or None")
        if current is not None and (
            current.channel_account_key != account or current.media_id != media_id
            or current.sha256 != sha256
        ):
            raise _invalid("current", "content_drift", "the retry snapshot does not match its media content")
        object.__setattr__(self, "channel_account_key", account)
        object.__setattr__(self, "media_id", media_id)
        object.__setattr__(self, "sha256", sha256)


@dataclass(frozen=True, slots=True)
class ChannelMediaRetryClaim:
    """Atomic retry-intent claim; replayed claims must never trigger another upload."""

    replayed: bool
    records: tuple[ChannelMediaUploadRecord, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.replayed, bool) or not isinstance(self.records, tuple) or any(
            not isinstance(record, ChannelMediaUploadRecord) for record in self.records
        ):
            raise _invalid("records", "invalid_type", "retry claim records are invalid")


def media_retry_token(
    *, plan_fingerprint: str, entries: tuple[ChannelMediaRetryEntry, ...]
) -> str:
    """Return the opaque CAS token over current plan and unique-media-attempt snapshot."""
    if not isinstance(plan_fingerprint, str) or _SHA256_RE.fullmatch(plan_fingerprint) is None:
        raise _invalid("plan_fingerprint", "invalid_fingerprint", "plan fingerprint must be SHA-256")
    if not isinstance(entries, tuple) or any(not isinstance(entry, ChannelMediaRetryEntry) for entry in entries):
        raise _invalid("entries", "invalid_type", "entries must be a tuple of retry entries")
    payload = {
        "plan_fingerprint": plan_fingerprint,
        "media": [{
            "channel_account_key": entry.channel_account_key,
            "media_id": entry.media_id,
            "sha256": entry.sha256,
            "current": None if entry.current is None else {
                "upload_id": entry.current.upload_id,
                "status": entry.current.status.value,
                "updated_at": to_iso8601(entry.current.updated_at),
            },
        } for entry in entries],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class MediaUploadOutcome:
    """``ChannelMediaUploader`` 的单次上传结果（只描述**终态**，无 PENDING）。

    READY 携带安全 ``external_picture_id``；FAILED 只携带固定失败分类；UNKNOWN
    表示不确定（渠道可能已收到）；不承载任何路径、凭证或渠道原始响应。
    """

    status: UploadStatus
    external_picture_id: str | None = None
    failure_kind: UploadFailureKind | None = None

    def __post_init__(self) -> None:
        status = parse_upload_status(self.status)
        if status is UploadStatus.PENDING:
            raise _invalid("status", "outcome_not_terminal", "an upload outcome must be terminal")
        external = (
            clean_identity_token(self.external_picture_id, field="external_picture_id")
            if self.external_picture_id is not None
            else None
        )
        failure_kind = (
            parse_upload_failure_kind(self.failure_kind)
            if self.failure_kind is not None
            else None
        )
        if status is UploadStatus.READY and external is None:
            raise _invalid(
                "external_picture_id",
                "ready_missing_external_id",
                "a READY upload outcome requires an external picture id",
            )
        if status is UploadStatus.READY and failure_kind is not None:
            raise _invalid(
                "failure_kind",
                "ready_with_failure_kind",
                "a READY upload outcome must not carry a failure kind",
            )
        if status is UploadStatus.FAILED and failure_kind is None:
            raise _invalid(
                "failure_kind",
                "failed_without_kind",
                "a FAILED upload outcome requires a fixed failure kind",
            )
        if status is UploadStatus.FAILED and external is not None:
            raise _invalid(
                "external_picture_id",
                "failed_with_external_id",
                "a FAILED upload outcome must not carry an external picture id",
            )
        if status is UploadStatus.UNKNOWN and (external is not None or failure_kind is not None):
            raise _invalid(
                "status",
                "result_without_ready",
                "an UNKNOWN upload outcome must not carry a result",
            )
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "external_picture_id", external)
        object.__setattr__(self, "failure_kind", failure_kind)


@runtime_checkable
class PlanMediaSelectionResolver(Protocol):
    """媒体选择解析 Port（只读；真实对象 = 组合绑定的 hero/Revision 媒体读取）。

    输入 Listing Plan（``source_revision_id`` + ``hero_version_refs`` + members），
    输出**覆盖每个 member** 的 ``PlanMediaSelection``：每 SKU 的 hero 来自已选
    hero 版本绑定、detail 来自源 Revision 媒体清单（顺序确定）。数据源损坏/归属
    漂移抛稳定 ``CommerceOpsError``（fail-closed）；业务缺失（如某 SKU 无主图）
    同样以稳定错误阻断 —— 解析器不返回部分/不完整选择。
    """

    def resolve_media_selection(self, plan: ListingPlan) -> PlanMediaSelection:
        """把计划解析为媒体选择（只读；不执行任何上传/存储）。"""


@runtime_checkable
class ChannelMediaUploadRepository(Protocol):
    """账号级上传记录的持久化 Port（后续 Infrastructure/SQLite 实现）。

    语义契约（实现必须遵守，漂移一律 fail-closed）：

    - ``claim``：**IO 前原子 CAS**。以 ``(channel_account_key, sha256)`` 为唯一键：
      不存在 → 创建并返回 PENDING；已存在 **PENDING 且内容完全相等** → 幂等返回
      现有记录（不产生第二行）；已存在 **READY 且内容相等** → 返回该 READY
      （缓存复用）；已存在 PENDING/READY 但 ``media_id``/账号漂移 → 抛
      ``ConflictError``；已存在 FAILED/UNKNOWN（可能已尝试/已发送）→ 抛
      ``ConflictError``（禁止自动重试，须显式人工对账后以新意图处理）。
    - ``settle``：上传完成后 **CAS 落终态** —— 仅当记录仍为 PENDING 时写入
      READY/FAILED/UNKNOWN；若已为终态且内容完全相等 → 幂等返回现有记录；内容
      漂移 → ``ConflictError``（并发/崩溃后重试安全）。
    - ``find_ready``：READY 缓存查询（``channel_account_key + sha256`` 复用键）；
      无 READY 记录返回 None。
    - ``find_content``（S7-01k 新增，只读）：按同一 ``channel_account_key + sha256``
      复用键读取**任意状态**记录 —— 无记录返回 None；存在则逐字段严格解码并原样
      返回（PENDING/READY/FAILED/UNKNOWN 不筛选）。**只读**：不 claim、不
      settle、不写库。``find_ready`` 是该查询的 READY 特化。
    """

    def claim(
        self,
        *,
        upload_id: str,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> ChannelMediaUploadRecord:
        """IO 前原子 claim；返回 PENDING（新/既有幂等）或可复用的 READY。"""

    def settle(
        self,
        *,
        upload_id: str,
        status: UploadStatus,
        external_picture_id: str | None = None,
        failure_kind: UploadFailureKind | None = None,
    ) -> ChannelMediaUploadRecord:
        """CAS 落终态；等内容重试幂等，漂移 fail-closed（``ConflictError``）。"""

    def find_ready(
        self,
        *,
        channel_account_key: str,
        sha256: str,
    ) -> ChannelMediaUploadRecord | None:
        """按 READY 缓存键查询；不存在/非 READY 一律返回 None。"""

    def find_content(
        self,
        *,
        channel_account_key: str,
        sha256: str,
    ) -> ChannelMediaUploadRecord | None:
        """按内容键读取任意状态记录（只读）；无记录 → None，存在 → 严格解码返回。"""


@runtime_checkable
class ChannelMediaRetryRepository(Protocol):
    """Append-only explicit retry-intent/attempt transaction; UNKNOWN is never retryable."""

    def find_retry_replay(
        self, *, actor: str, idempotency_key: str, plan_id: str,
        request_fingerprint: str,
    ) -> ChannelMediaRetryClaim | None:
        """Read an existing intent; same key with different request is a conflict."""

    def begin_retry(
        self,
        *,
        retry_intent_id: str,
        actor: str,
        idempotency_key: str,
        request_fingerprint: str,
        plan_id: str,
        source_revision_id: str,
        plan_updated_at: datetime,
        plan_fingerprint: str,
        expected_retry_token: str,
        expected_entries: tuple[ChannelMediaRetryEntry, ...],
        new_upload_ids: tuple[str, ...],
        write_guard: Callable[[Any], None] | None = None,
    ) -> ChannelMediaRetryClaim:
        """Atomically replay/claim a fixed set of FAILED attempts and persist the audit intent."""


@runtime_checkable
class ChannelMediaUploader(Protocol):
    """渠道图片上传 Port（真实对象：Mercado/Paris 渠道 SDK 上传适配）。

    上传一次并把结果归一为 ``MediaUploadOutcome``（终态）；超时/断线/响应丢失等
    不确定情形 → ``UNKNOWN``（禁止自动重试）。上传器不读 Repository、不做状态
    落账（由调用方 claim 后锁外上传一次、再 settle CAS）。返回 DTO 或抛出的
    错误**永不携带**路径、凭证或渠道原始响应。
    """

    def upload(
        self,
        *,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> MediaUploadOutcome:
        """把本地不可变媒体（media_id + sha256）上传到账号，返回终态结果。"""


# ---------------------------------------------------------------------------
# 编译：plan selection + READY 记录 → 按 SKU 外部 picture id 映射
# ---------------------------------------------------------------------------

# 编译允许的计划状态：草稿（非 stale，供确认前就绪检查）或已确认（payload
# composer 消费路径）。取消/价格变更阻塞/部分取消等状态不得编译。
_COMPILABLE_PLAN_STATUSES: Final[frozenset[ListingPlanStatus]] = frozenset(
    {ListingPlanStatus.DRAFT, ListingPlanStatus.CONFIRMED}
)


def _compile_state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（只含固定 field+reason；不回显业务值）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


@dataclass(frozen=True, slots=True)
class ExternalPictureMapping:
    """按 SKU 编译完成的外部 picture id 映射（不可变；仅供 payload composer）。

    ``pictures_by_sku`` 为只读映射：键 = 清洗后 ``internal_sku``（覆盖计划每个
    member，顺序 = 计划 member 顺序），值 = 该 SKU 的**完整**外部 picture id
    序列（hero-first，detail 按 ordinal 升序）。映射只能由
    ``compile_external_picture_mapping`` 从全部 READY 记录产出，绝不部分。
    """

    plan_id: str
    channel_account_key: str
    source_revision_id: str
    pictures_by_sku: Mapping[str, tuple[str, ...]]

    def __post_init__(self) -> None:
        plan_id = clean_identity_token(self.plan_id, field="plan_id")
        channel_account_key = clean_identity_token(
            self.channel_account_key, field="channel_account_key"
        )
        source_revision_id = clean_identity_token(
            self.source_revision_id, field="source_revision_id"
        )
        if not isinstance(self.pictures_by_sku, Mapping):
            raise _invalid("pictures_by_sku", "invalid_type", "pictures_by_sku must be a mapping")
        normalized: dict[str, tuple[str, ...]] = {}
        for raw_sku, pictures in self.pictures_by_sku.items():
            sku = clean_identity_token(raw_sku, field="pictures_by_sku")
            if isinstance(pictures, str) or not isinstance(pictures, Sequence):
                raise _invalid(
                    "pictures_by_sku", "invalid_type", "each sku requires a picture sequence"
                )
            cleaned = tuple(
                clean_identity_token(picture, field="pictures_by_sku") for picture in pictures
            )
            if not cleaned:
                raise _invalid(
                    "pictures_by_sku", "empty", "each sku requires at least one picture"
                )
            if sku in normalized:
                raise _invalid(
                    "pictures_by_sku", "duplicate_sku", "pictures_by_sku keys must be unique"
                )
            normalized[sku] = cleaned
        if not normalized:
            raise _invalid("pictures_by_sku", "empty", "pictures_by_sku must not be empty")
        object.__setattr__(self, "plan_id", plan_id)
        object.__setattr__(self, "channel_account_key", channel_account_key)
        object.__setattr__(self, "source_revision_id", source_revision_id)
        object.__setattr__(self, "pictures_by_sku", MappingProxyType(normalized))

    def pictures_for(self, internal_sku: str) -> tuple[str, ...]:
        """读取旧调用方按 SKU 查询的外部 picture id 序列。"""
        sku = clean_identity_token(internal_sku, field="internal_sku")
        try:
            return self.pictures_by_sku[sku]
        except KeyError as exc:
            raise NotFoundError(
                "the picture mapping does not cover this sku",
                details={"field": "internal_sku", "reason": "sku_not_covered"},
            ) from exc

    def pictures_for_sale_key(self, sale_key: str) -> tuple[str, ...]:
        """读取一个销售身份的外部 picture id 序列（不存在抛 ``NotFoundError``）。"""
        sku = clean_identity_token(sale_key, field="sale_key")
        try:
            return self.pictures_by_sku[sku]
        except KeyError as exc:
            raise NotFoundError(
                "the picture mapping does not cover this sku",
                details={"field": "sale_key", "reason": "sale_key_not_covered"},
            ) from exc


def compile_external_picture_mapping(
    *,
    plan: ListingPlan,
    selection: PlanMediaSelection,
    upload_records: Mapping[str, ChannelMediaUploadRecord],
) -> ExternalPictureMapping:
    """把 plan selection 与 READY 记录编译为按 SKU 的外部 picture id 映射。

    纯确定性（无 IO/存储/网络）。顺序：每个 member SKU 的 hero 图片在最前，detail
    按 ordinal 升序；SKU 顺序 = 计划 member 顺序。任何以下情形都以稳定
    ``CommerceOpsError`` 阻断（**绝不返回部分可发布映射**）：

    - 计划状态不允许（非 DRAFT/CONFIRMED 或 stale）、selection 与计划身份/成员
      漂移（``InvalidStateError``）；
    - 某选中素材没有上传记录（``NotFoundError`` / ``upload_record_not_found``）；
    - 记录不是 READY（PENDING/FAILED/UNKNOWN，``InvalidStateError``）；
    - 账号 / 哈希 / 媒体身份漂移、READY 记录缺外部 id 或值类型非法
      （``InvalidStateError``）。
    """
    if not isinstance(plan, ListingPlan):
        raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
    if not isinstance(selection, PlanMediaSelection):
        raise _invalid("selection", "invalid_type", "selection must be a PlanMediaSelection")
    if not isinstance(upload_records, Mapping):
        raise _invalid(
            "upload_records", "invalid_type", "upload_records must be a mapping by sha256"
        )
    # 计划状态门禁（fail-closed；本函数不修改计划与确认流程）。
    if plan.stale:
        raise _compile_state(
            "status", "plan_stale", "stale plans cannot be compiled into picture mappings"
        )
    if plan.status not in _COMPILABLE_PLAN_STATUSES:
        raise _compile_state(
            "status",
            "plan_not_ready",
            "picture mapping requires a draft or confirmed plan",
        )
    # selection 与计划身份绑定复核（防止调用方张冠李戴）。
    if selection.plan_id != plan.plan_id:
        raise _compile_state(
            "plan_id", "selection_plan_mismatch", "the media selection belongs to another plan"
        )
    if selection.source_revision_id != plan.source_revision_id:
        raise _compile_state(
            "source_revision_id",
            "selection_source_mismatch",
            "the media selection was resolved from another source revision",
        )
    if selection.channel_account_key != plan.channel_account_key:
        raise _compile_state(
            "channel_account_key",
            "selection_account_mismatch",
            "the media selection belongs to another channel account",
        )
    plan_skus = {member.sale_key for member in plan.members}
    asset_skus = set(selection.sale_keys)
    unknown = asset_skus - plan_skus
    if unknown:
        raise _compile_state(
            "assets",
            "selection_unknown_sku",
            "the media selection references identities outside the plan members",
        )
    missing = plan_skus - asset_skus
    if missing:
        raise _compile_state(
            "assets",
            "selection_missing_sku",
            "the media selection does not cover every plan member identity",
        )

    from .public_media_reference import ExistingPublicMediaReference

    pictures_by_sku: dict[str, list[str]] = {}
    for member in plan.members:
        sku_assets = [asset for asset in selection.assets if asset.identity_key == member.sale_key]
        sku_pictures: list[str] = []
        for asset in sku_assets:
            record = upload_records.get(asset.sha256)
            if record is None or not isinstance(record, (ChannelMediaUploadRecord, ExistingPublicMediaReference)):
                raise NotFoundError(
                    "a channel media upload record was not found for a selected asset",
                    details={"field": "upload_record", "reason": "upload_record_not_found"},
                )
            if isinstance(record, ExistingPublicMediaReference):
                record.require_binding(plan)
            if record.status is not UploadStatus.READY:
                reason = {
                    UploadStatus.PENDING: "upload_pending",
                    UploadStatus.FAILED: "upload_failed",
                    UploadStatus.UNKNOWN: "upload_unknown",
                }[record.status]
                raise _compile_state(
                    "status",
                    reason,
                    "channel media upload must be READY before compiling pictures",
                )
            if record.channel_account_key != plan.channel_account_key:
                raise _compile_state(
                    "channel_account_key",
                    "account_drift",
                    "the upload record belongs to a different channel account",
                )
            if record.sha256 != asset.sha256:
                raise _compile_state(
                    "sha256", "hash_drift", "the upload record content hash drifted"
                )
            if record.media_id != asset.media_id:
                raise _compile_state(
                    "media_id", "media_drift", "the upload record references different media"
                )
            if record.external_picture_id is None:
                raise _compile_state(
                    "external_picture_id",
                    "record_invalid",
                    "a READY upload record must carry an external picture id",
                )
            sku_pictures.append(record.external_picture_id)
        pictures_by_sku[member.sale_key] = sku_pictures

    return ExternalPictureMapping(
        plan_id=plan.plan_id,
        channel_account_key=plan.channel_account_key,
        source_revision_id=plan.source_revision_id,
        pictures_by_sku={sku: tuple(pictures) for sku, pictures in pictures_by_sku.items()},
    )


# ---------------------------------------------------------------------------
# S7-01k：渠道图片准备只读状态汇总 DTO（查询结果；不触发任何上传）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChannelMediaPreparationStatus:
    """渠道图片准备**只读状态汇总**（S7-01k；不可变、构造即校验）。

    由 ``ChannelMediaPreparationService.inspect(plan)`` 产生（**不 claim、不
    settle、不上传、不写库**），供 Web 展示与确认前门禁使用。语义：

    - 身份字段与计划绑定；``total`` = 素材**唯一内容数**（同一
      ``(channel_account_key, sha256)`` 只计一次，与 claim/settle/编译去重键
      一致）；``missing``/``pending``/``ready``/``failed``/``unknown`` 为五类
      安全计数（分别对应未准备 / 进行中 / 已就绪 / 明确失败 / 结果未知）。
    - ``overall_ready`` 当且仅当 ``total > 0`` 且全部唯一内容均已 READY
      （其余四类计数为 0）；只有此时 ``mapping`` 才携带编译完整的
      ``ExternalPictureMapping``（与 ``compile_external_picture_mapping`` 输出
      完全一致），否则恒为 None —— 门禁可直接依赖「mapping is None ⟺ 未全部
      就绪」，绝无部分映射。
    - **公开纪律**：计数与汇总不区分具体素材 —— FAILED/UNKNOWN 永不回显
      media id / hash / 外部 id / 路径 / 原始错误；``to_public`` 只含身份、
      计数与 ``overall_ready``，不含 ``mapping``（映射仅供 Application 层
      composer 消费，不由本 DTO 直接公开序列化）。损坏/漂移记录由读取侧
      fail-closed，本 DTO 不承载损坏值。
    """

    plan_id: str
    source_revision_id: str
    channel_account_key: str
    total: int
    missing: int
    pending: int
    ready: int
    failed: int
    unknown: int
    mapping: ExternalPictureMapping | None = None
    retry_token: str | None = None
    retryable_failed: int = 0

    def __post_init__(self) -> None:
        plan_id = clean_identity_token(self.plan_id, field="plan_id")
        source_revision_id = clean_identity_token(
            self.source_revision_id, field="source_revision_id"
        )
        channel_account_key = clean_identity_token(
            self.channel_account_key, field="channel_account_key"
        )
        total = validate_nonnegative_int(self.total, field="total")
        missing = validate_nonnegative_int(self.missing, field="missing")
        pending = validate_nonnegative_int(self.pending, field="pending")
        ready = validate_nonnegative_int(self.ready, field="ready")
        failed = validate_nonnegative_int(self.failed, field="failed")
        unknown = validate_nonnegative_int(self.unknown, field="unknown")
        retryable_failed = validate_nonnegative_int(
            self.retryable_failed, field="retryable_failed"
        )
        retry_token = self.retry_token
        if retryable_failed > failed or (retryable_failed and (pending or unknown)):
            raise InvalidArgumentError(
                "retryable failed count is inconsistent with media status",
                details={"field": "retryable_failed", "reason": "count_mismatch"},
            )
        if retryable_failed == 0:
            if retry_token is not None:
                raise InvalidArgumentError(
                    "a retry token requires retryable failed uploads",
                    details={"field": "retry_token", "reason": "retry_token_without_failed"},
                )
        elif (
            not isinstance(retry_token, str)
            or _SHA256_RE.fullmatch(retry_token) is None
        ):
            raise _invalid(
                "retry_token", "invalid_retry_token", "retry_token must be a lowercase SHA-256 token"
            )
        mapping = self.mapping
        if mapping is not None and not isinstance(mapping, ExternalPictureMapping):
            raise _invalid(
                "mapping", "invalid_type", "mapping must be an ExternalPictureMapping or None"
            )
        if total != missing + pending + ready + failed + unknown:
            raise InvalidArgumentError(
                "the status total must equal the sum of the per-state counts",
                details={"field": "counts", "reason": "count_mismatch"},
            )
        if mapping is not None:
            # 只有全部 READY 才允许携带编译映射（门禁绝不暴露部分映射）。
            if not (
                missing == 0
                and pending == 0
                and failed == 0
                and unknown == 0
                and ready > 0
                and ready == total
            ):
                raise InvalidArgumentError(
                    "a compiled picture mapping requires every content to be READY",
                    details={"field": "mapping", "reason": "mapping_without_ready"},
                )
            if (
                mapping.plan_id != plan_id
                or mapping.channel_account_key != channel_account_key
                or mapping.source_revision_id != source_revision_id
            ):
                raise InvalidArgumentError(
                    "the compiled picture mapping belongs to another plan identity",
                    details={"field": "mapping", "reason": "mapping_identity_mismatch"},
                )
        elif (
            missing == 0
            and pending == 0
            and failed == 0
            and unknown == 0
            and ready > 0
            and ready == total
        ):
            raise InvalidArgumentError(
                "an overall ready status requires its compiled picture mapping",
                details={"field": "mapping", "reason": "ready_without_mapping"},
            )
        object.__setattr__(self, "plan_id", plan_id)
        object.__setattr__(self, "source_revision_id", source_revision_id)
        object.__setattr__(self, "channel_account_key", channel_account_key)
        object.__setattr__(self, "total", total)
        object.__setattr__(self, "missing", missing)
        object.__setattr__(self, "pending", pending)
        object.__setattr__(self, "ready", ready)
        object.__setattr__(self, "failed", failed)
        object.__setattr__(self, "unknown", unknown)
        object.__setattr__(self, "mapping", mapping)
        object.__setattr__(self, "retry_token", retry_token)
        object.__setattr__(self, "retryable_failed", retryable_failed)

    @property
    def overall_ready(self) -> bool:
        """是否全部唯一内容均已 READY（``total > 0`` 且其余四类计数为 0）。"""
        return (
            self.missing == 0
            and self.pending == 0
            and self.failed == 0
            and self.unknown == 0
            and self.ready > 0
            and self.ready == self.total
        )

    @property
    def counts(self) -> Mapping[str, int]:
        """五类状态计数（稳定顺序；只读映射；不暴露具体素材身份）。"""
        return MappingProxyType(
            {
                "missing": self.missing,
                "pending": self.pending,
                "ready": self.ready,
                "failed": self.failed,
                "unknown": self.unknown,
            }
        )

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构：身份 + total + 五类计数 + overall_ready。

        **不含** ``mapping``（外部 picture id 属 Application composer 消费值，
        由确认/发送链经编译层传递，不经本公开面回显）。
        """
        result: dict[str, Any] = {
            "plan_id": self.plan_id,
            "source_revision_id": self.source_revision_id,
            "channel_account_key": self.channel_account_key,
            "total": self.total,
            "overall_ready": self.overall_ready,
        }
        result.update(self.counts)
        result["retry_token"] = self.retry_token
        result["retryable_failed"] = self.retryable_failed
        return result
