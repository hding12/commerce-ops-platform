"""渠道图片准备 Application Service 测试（S7-01g4；纯 Application，无 IO/网络）。

覆盖（代表性正反例，不做 fuzz；只用内存 fake Ports，不访问网络/文件）：

- 导出/纯度与构造：模块只导入 stdlib + 既有纯合同；构造校验三个 Port 与
  upload_id_factory/clock 的类型；默认 repr 不暴露路径/凭证/内容。
- ``prepare`` 输入与计划状态门禁：非 Plan → ``invalid_plan``；stale →
  ``plan_stale``；非 DRAFT/CONFIRMED → ``plan_not_ready``（均在任何副作用之前）。
- 多 SKU 主链路：逐唯一 (账号, sha) find_ready → claim → 锁外上传恰一次 → settle
  终态；顺序断言（find_ready/claim 先于 upload、upload 先于 settle）；返回按 SKU
  hero-first + detail ordinal 的外部 picture id 映射。
- 同 hash 去重（跨 SKU 共享媒体只上传一次）与 READY 缓存复用（零 claim/上传）；
  重复 prepare 幂等返回相同映射。
- 双请求竞争/既有 PENDING 阻断：非本次新建的 PENDING 绝不上传，编译层以
  ``upload_pending`` 阻断；owner settle 后重跑零上传并复用其 external id。
- 既有 FAILED/UNKNOWN 阻断（Repository ``claim`` ConflictError 传播）且绝不盲目
  重发/自动重试。
- 上传 READY/FAILED/UNKNOWN/异常/返回漂移：终态精确 settle（FAILED 固定分类、
  异常无法分类 → 安全 UNKNOWN）；任一非 READY → 稳定阻断，**绝不返回部分映射**；
  UNKNOWN/FAILED 后再次 prepare 不重试。
- settle 冲突（Repository ``ConflictError``）稳定传播且不返回映射。
- ``inspect``（S7-01k 只读）：计划门禁/解析/selection 绑定与 prepare 同序；按唯一
  内容键归类 MISSING/PENDING/READY/FAILED/UNKNOWN 计数，total = 唯一内容数；
  全程零 claim/settle/上传/写库（uploader/clock 零调用）；全部 READY →
  overall_ready 且携带与 READY 缓存下 prepare 相同的编译映射；否则 mapping None。
- ``inspect`` fail-closed：非 Plan/stale/非可编译计划在任何读取前阻断；selection
  漂移阻断；Repository ``find_content`` 返回漂移 → ``InvalidStateError``、未知
  异常 → 稳定 ``ConfigurationError``；FAILED/UNKNOWN 公开输出只含安全计数。
- 依赖漂移/未知异常 fail-closed：resolver/repository 返回类型或归属漂移 →
  ``InvalidStateError``；resolver/repository/clock/factory 未知异常或非法 upload_id
  → 稳定 ``ConfigurationError``；selection 与计划身份/成员漂移在**任何上传之前**
  稳定阻断。
"""

from __future__ import annotations

import datetime as dt
import hashlib

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.media_preparation_service import (
    ChannelMediaPreparationService,
)
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaRetryClaim, ChannelMediaRetryEntry,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.contracts import (
    Capability, ExecutionContext, Role, Source, capabilities_for_role,
)

ACCOUNT = "ml-main-01"
SOURCE_REVISION = "rev-9"
UTC = dt.timezone.utc


def t(seconds: int = 0) -> dt.datetime:
    """固定 aware UTC 时间（测试确定性；远早于真实时钟）。"""
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    return base + dt.timedelta(seconds=seconds)


def sha_of(media_id: str) -> str:
    """由 media 标识派生稳定 64 位小写 hex（合成，非真实内容哈希）。"""
    return hashlib.sha256(f"img:{media_id}".encode("utf-8")).hexdigest()


def make_content(**overrides: object) -> ch.ListingContent:
    defaults: dict[str, object] = {
        "category_id": "MLU465187",
        "title": "Polerón Niño Azul",
        "description": "Polerón de algodón para niños",
        "attributes": {"color": "azul", "size": "10"},
    }
    defaults.update(overrides)
    return ch.ListingContent(**defaults)  # type: ignore[arg-type]


def make_member(sku: str = "sku-a", **overrides: object) -> ch.PlanMember:
    defaults: dict[str, object] = {
        "internal_sku": sku,
        "variant_key": f"var-{sku}",
        "price_clp": 10990,
        "publish_quantity": 1,
        "units_per_sale": 1,
    }
    defaults.update(overrides)
    return ch.PlanMember(**defaults)  # type: ignore[arg-type]


def make_plan(
    *skus: str,
    plan_id: str = "plan-1",
    account: str = ACCOUNT,
    source_revision_id: str = SOURCE_REVISION,
    **overrides: object,
) -> ch.ListingPlan:
    """构造 DRAFT Listing Plan（默认 sku-a + sku-b 两个 member）。"""
    member_skus = skus or ("sku-a", "sku-b")
    defaults: dict[str, object] = {
        "plan_id": plan_id,
        "channel": ch.Channel.MERCADO_LIBRE,
        "channel_account_key": account,
        "product_key": "prod-1",
        "source_revision_id": source_revision_id,
        "listing_mode": ch.ListingMode.ONE_LISTING_PER_SKU,
        "members": tuple(make_member(sku) for sku in member_skus),
        "content": make_content(),
        "hero_version_refs": ("hero-v1",),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": "mercado.publish.v1",
        "created_by": "alice",
        "created_at": t(1),
    }
    defaults.update(overrides)
    return ch.ListingPlan(**defaults)  # type: ignore[arg-type]


def asset(
    sku: str = "sku-a",
    media_id: str | None = None,
    role: ch.MediaRole = ch.MediaRole.HERO,
    ordinal: int = 0,
    sha256: str | None = None,
) -> ch.PlanMediaAssetRef:
    """单个素材引用（media/sha 未给时按 sku/role/ordinal 派生）。"""
    if media_id is None:
        role_token = role.value if isinstance(role, ch.MediaRole) else str(role)
        media_id = f"m-{sku}-{role_token}-{ordinal}"
    return ch.PlanMediaAssetRef(
        internal_sku=sku,
        media_id=media_id,
        sha256=sha256 or sha_of(media_id),
        role=role,
        ordinal=ordinal,
    )


def assets_for_skus(*skus: str, details: int = 2) -> list[ch.PlanMediaAssetRef]:
    """每个 SKU 一张 hero + ``details`` 张 detail（ordinal 0..n-1）。"""
    result: list[ch.PlanMediaAssetRef] = []
    for sku in skus:
        result.append(asset(sku, role=ch.MediaRole.HERO, ordinal=0))
        for index in range(details):
            result.append(asset(sku, role=ch.MediaRole.DETAIL, ordinal=index))
    return result


def selection_for(
    plan: ch.ListingPlan, assets: list[ch.PlanMediaAssetRef]
) -> ch.PlanMediaSelection:
    return ch.build_media_selection(plan=plan, assets=assets)


def single_sku_assets() -> list[ch.PlanMediaAssetRef]:
    """单 SKU（sku-a）：一张 hero + 一张 detail。"""
    return [
        asset("sku-a", role=ch.MediaRole.HERO, ordinal=0),
        asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=0),
    ]


def shared_hero_assets() -> list[ch.PlanMediaAssetRef]:
    """sku-a/sku-b 共享同一张 hero 媒体 + 各自一张独立 detail。"""
    shared = asset("sku-a", role=ch.MediaRole.HERO, ordinal=0)
    return [
        shared,
        asset("sku-b", media_id=shared.media_id, role=ch.MediaRole.HERO, ordinal=0),
        asset("sku-a", role=ch.MediaRole.DETAIL, ordinal=0),
        asset("sku-b", role=ch.MediaRole.DETAIL, ordinal=0),
    ]


# ---------------------------------------------------------------------------
# 内存 fake Ports（测试专用；语义镜像 contracts 测试的最小实现 + 故障注入）
# ---------------------------------------------------------------------------


class FakeSelectionResolver:
    """返回固定 selection；可注入异常/漂移返回。"""

    def __init__(self, selection: ch.PlanMediaSelection) -> None:
        self._selection = selection
        self.calls = 0
        self.error: Exception | None = None
        self.drift: object = None  # 非 None 时返回该漂移值

    def resolve_media_selection(self, plan: ch.ListingPlan) -> object:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.drift is not None:
            return self.drift
        return self._selection


class FakeMediaUploader:
    """上传 fake：默认 READY；可按 sha 脚本化 outcome/异常/漂移；记录调用。"""

    def __init__(self, order: list[tuple[str, str]] | None = None) -> None:
        self.order = order
        self.calls: list[tuple[str, str, str]] = []
        self._outcomes: dict[str, ch.MediaUploadOutcome] = {}
        self._raises: dict[str, Exception] = {}
        self._default: ch.MediaUploadOutcome | None = None
        self._drift_shas: set[str] = set()
        self.raise_all: Exception | None = None

    def default(self, outcome: ch.MediaUploadOutcome) -> FakeMediaUploader:
        self._default = outcome
        return self

    def for_sha(self, sha256: str, outcome: ch.MediaUploadOutcome) -> FakeMediaUploader:
        self._outcomes[sha256] = outcome
        return self

    def raise_for(self, sha256: str, error: Exception) -> FakeMediaUploader:
        self._raises[sha256] = error
        return self

    def drift_for_sha(self, sha256: str) -> FakeMediaUploader:
        self._drift_shas.add(sha256)
        return self

    @property
    def uploaded_shas(self) -> list[str]:
        return [item[2] for item in self.calls]

    def upload(
        self,
        *,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> object:
        self.calls.append((channel_account_key, media_id, sha256))
        if self.order is not None:
            self.order.append(("upload", sha256))
        if self.raise_all is not None:
            raise self.raise_all
        if sha256 in self._raises:
            raise self._raises[sha256]
        if sha256 in self._drift_shas:
            return "not-an-outcome"
        if sha256 in self._outcomes:
            return self._outcomes[sha256]
        if self._default is not None:
            return self._default
        return ch.MediaUploadOutcome(
            status=ch.UploadStatus.READY, external_picture_id=f"PIC-{media_id}"
        )


class PreflightFailureUploader(FakeMediaUploader):
    """具有可选本地 preflight 的 fake；用于确认配置错误早于媒体 IO。"""

    def __init__(self) -> None:
        super().__init__()
        self.preflight_calls: list[str] = []

    def preflight(self, *, channel_account_key: str) -> None:
        self.preflight_calls.append(channel_account_key)
        raise ConfigurationError(
            "Paris media upload requires a configured bff_base_url and PIM BFF credential",
            details={"field": "bff", "reason": "not_configured"},
        )


def _upload_record(
    media_id: str,
    upload_id: str,
    account: str = ACCOUNT,
    sha256: str | None = None,
    status: ch.UploadStatus = ch.UploadStatus.PENDING,
    external_picture_id: str | None = None,
    failure_kind: ch.UploadFailureKind | None = None,
    created_at: dt.datetime | None = None,
    updated_at: dt.datetime | None = None,
) -> ch.ChannelMediaUploadRecord:
    return ch.ChannelMediaUploadRecord(
        upload_id=upload_id,
        channel_account_key=account,
        media_id=media_id,
        sha256=sha256 or sha_of(media_id),
        status=status,
        external_picture_id=external_picture_id,
        failure_kind=failure_kind,
        created_at=created_at if created_at is not None else t(1),
        updated_at=updated_at if updated_at is not None else t(1),
    )


class FakeUploadRepository:
    """``ChannelMediaUploadRepository`` 最小内存实现（+ 故障/漂移注入与事件记录）。

    ``claim`` 语义镜像 S7-01g2 合同：不存在 → 创建 PENDING；既有同内容 PENDING/
    READY → 幂等返回既有记录（READY 即缓存复用）；media 漂移或既有 FAILED/UNKNOWN
    （禁止自动重试）→ ``ConflictError``。``settle`` 只从 PENDING 落终态（等内容
    幂等、漂移/终态改写 fail-closed）。``find_ready`` 只返回 READY。S7-01k 追加
    ``find_content``（只读）：按内容键返回**任意状态**记录或 None。
    """

    def __init__(self, order: list[tuple[str, str]] | None = None) -> None:
        self._by_upload: dict[str, ch.ChannelMediaUploadRecord] = {}
        self._by_content: dict[tuple[str, str], ch.ChannelMediaUploadRecord] = {}
        # (tag, sha256) 顺序事件（tag ∈ find_ready/find_content/claim/settle/upload）。
        # 可传入共享 order（与 uploader 共用）以做跨依赖顺序断言。
        self.order: list[tuple[str, str]] = order if order is not None else []
        # 故障注入（None = 正常）。
        self.find_ready_error: Exception | None = None
        self.find_content_error: Exception | None = None
        self.claim_error: Exception | None = None
        self.settle_error: Exception | None = None
        self.settle_error_upload_ids: set[str] = set()
        self.find_ready_drift: bool = False
        self.find_content_drift: bool = False
        self.claim_drift: bool = False
        self.settle_drift: bool = False

    def _event(self, tag: str, sha256: str) -> None:
        self.order.append((tag, sha256))

    def _store(self, item: ch.ChannelMediaUploadRecord) -> ch.ChannelMediaUploadRecord:
        self._by_upload[item.upload_id] = item
        self._by_content[(item.channel_account_key, item.sha256)] = item
        return item

    def get_by_content(self, account: str, sha256: str) -> ch.ChannelMediaUploadRecord | None:
        return self._by_content.get((account, sha256))

    def content_upload_id(self, sha256: str) -> str | None:
        item = self._by_content.get((ACCOUNT, sha256))
        return item.upload_id if item is not None else None

    def seed_pending(
        self, *, upload_id: str, account: str, media_id: str, sha256: str
    ) -> ch.ChannelMediaUploadRecord:
        """直接 claim 一行 PENDING（模拟其他请求已 claim / 历史遗留）。"""
        return self._store(
            _upload_record(media_id=media_id, upload_id=upload_id, account=account, sha256=sha256)
        )

    def seed_terminal(
        self,
        *,
        upload_id: str,
        account: str,
        media_id: str,
        sha256: str,
        status: ch.UploadStatus,
        external_picture_id: str | None = None,
        failure_kind: ch.UploadFailureKind | None = None,
    ) -> ch.ChannelMediaUploadRecord:
        """落一行既有终态记录（模拟历史 READY/FAILED/UNKNOWN，不产生事件）。"""
        return self._store(
            _upload_record(
                media_id=media_id,
                upload_id=upload_id,
                account=account,
                sha256=sha256,
                status=status,
                external_picture_id=external_picture_id,
                failure_kind=failure_kind,
                created_at=t(1),
                updated_at=t(9),
            )
        )

    # -- Port 实现 -------------------------------------------------------------

    def claim(
        self,
        *,
        upload_id: str,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> object:
        self._event("claim", sha256)
        if self.claim_error is not None:
            raise self.claim_error
        if self.claim_drift:
            return object()
        existing = self._by_content.get((channel_account_key, sha256))
        if existing is None:
            return self._store(
                _upload_record(
                    media_id=media_id,
                    upload_id=upload_id,
                    account=channel_account_key,
                    sha256=sha256,
                )
            )
        if existing.media_id != media_id:
            raise ConflictError(
                "claim content drift",
                details={"field": "media_id", "reason": "claim_content_drift"},
            )
        if existing.is_terminal and existing.status is not ch.UploadStatus.READY:
            # FAILED/UNKNOWN：可能已尝试/已发送，禁止自动重试。
            raise ConflictError(
                "automatic retry is forbidden after a failed or unknown upload",
                details={"field": "status", "reason": "terminal_blocks_retry"},
            )
        return existing  # PENDING（幂等）或 READY（缓存复用）

    def settle(
        self,
        *,
        upload_id: str,
        status: ch.UploadStatus,
        external_picture_id: str | None = None,
        failure_kind: ch.UploadFailureKind | None = None,
    ) -> object:
        if self.settle_error is not None:
            raise self.settle_error
        if upload_id in self.settle_error_upload_ids:
            raise ConflictError(
                "settle conflict",
                details={"field": "status", "reason": "terminal_immutable"},
            )
        current = self._by_upload[upload_id]
        self._event("settle", current.sha256)
        if self.settle_drift:
            return object()
        if status is ch.UploadStatus.READY:
            updated = current.mark_ready(external_picture_id=external_picture_id, at=t(9))
        elif status is ch.UploadStatus.FAILED:
            updated = current.mark_failed(kind=failure_kind, at=t(9))  # type: ignore[arg-type]
        else:
            updated = current.mark_unknown(at=t(9))
        return self._store(updated)

    def find_ready(
        self,
        *,
        channel_account_key: str,
        sha256: str,
    ) -> object:
        self._event("find_ready", sha256)
        if self.find_ready_error is not None:
            raise self.find_ready_error
        if self.find_ready_drift:
            return object()
        item = self._by_content.get((channel_account_key, sha256))
        if item is not None and item.status is ch.UploadStatus.READY:
            return item
        return None

    def find_content(
        self,
        *,
        channel_account_key: str,
        sha256: str,
    ) -> object:
        """S7-01k 只读：按内容键读取任意状态记录；无记录 → None。"""
        self._event("find_content", sha256)
        if self.find_content_error is not None:
            raise self.find_content_error
        if self.find_content_drift:
            return object()
        return self._by_content.get((channel_account_key, sha256))


class FakeRetryRepository(FakeUploadRepository):
    """In-memory retry intent port used to exercise Application orchestration/replay."""

    def __init__(self) -> None:
        super().__init__()
        self.intents: dict[tuple[str, str, str], tuple[str, tuple[str, ...]]] = {}

    def find_retry_replay(self, *, actor: str, idempotency_key: str, plan_id: str,
                          request_fingerprint: str):
        intent = self.intents.get((actor, idempotency_key, plan_id))
        if intent is None:
            return None
        if intent[0] != request_fingerprint:
            raise ConflictError("idempotency conflict", details={"reason": "idempotency_conflict"})
        return ChannelMediaRetryClaim(
            True, tuple(self._by_upload[item] for item in intent[1])
        )

    def begin_retry(self, *, retry_intent_id: str, actor: str, idempotency_key: str,
                    request_fingerprint: str, plan_id: str, source_revision_id: str,
                    plan_updated_at: dt.datetime, plan_fingerprint: str,
                    expected_retry_token: str, expected_entries: tuple,
                    new_upload_ids: tuple[str, ...], write_guard=None):
        replay = self.find_retry_replay(
            actor=actor, idempotency_key=idempotency_key, plan_id=plan_id,
            request_fingerprint=request_fingerprint,
        )
        if replay is not None:
            return replay
        if write_guard is not None:
            write_guard(object())
        from commerce_ops.application.channel.media_preparation import media_retry_token
        current = tuple(
            ChannelMediaRetryEntry(
                entry.channel_account_key, entry.media_id, entry.sha256,
                self.get_by_content(entry.channel_account_key, entry.sha256),
            ) for entry in expected_entries
        )
        if media_retry_token(plan_fingerprint=plan_fingerprint, entries=current) != expected_retry_token:
            raise ConflictError("retry CAS", details={"reason": "retry_token_changed"})
        failed = [entry for entry in current if entry.current is not None
                  and entry.current.status is ch.UploadStatus.FAILED]
        records = tuple(_upload_record(
            media_id=entry.media_id, upload_id=upload_id,
            account=entry.channel_account_key, sha256=entry.sha256,
        ) for entry, upload_id in zip(failed, new_upload_ids, strict=True))
        for record in records:
            self._store(record)
        self.intents[(actor, idempotency_key, plan_id)] = (
            request_fingerprint, tuple(record.upload_id for record in records)
        )
        return ChannelMediaRetryClaim(False, records)


class _RetryWriteGate:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def require_write_allowed(self, _context: ExecutionContext, operation: str) -> None:
        self.calls.append(operation)

    def require_write_allowed_in_transaction(self, _context: ExecutionContext,
                                            operation: str, _connection: object) -> None:
        self.calls.append(f"tx:{operation}")


def _retry_context(key: str) -> ExecutionContext:
    return ExecutionContext(
        actor="publisher-test", source=Source.WEB,
        capabilities=capabilities_for_role(Role.PUBLISHER), idempotency_key=key,
    )


def _retry_service(repo: FakeRetryRepository, uploader: FakeMediaUploader,
                   plan: ch.ListingPlan, assets: list[ch.PlanMediaAssetRef]):
    resolver = FakeSelectionResolver(selection_for(plan, assets))
    clock = CountingClock()
    serial = 0
    def make_id(_at: dt.datetime) -> str:
        nonlocal serial
        serial += 1
        return f"retry-upload-{serial}"
    class Reader:
        def get_plan(self, _context: ExecutionContext, plan_id: str):
            assert plan_id == plan.plan_id
            return plan
    gate = _RetryWriteGate()
    service = ChannelMediaPreparationService(
        resolver=resolver, repository=repo, uploader=uploader,
        upload_id_factory=make_id, clock=clock,
        plan_reader=Reader(), write_gate=gate,
    )
    return service, gate


def test_retry_failed_preserves_history_and_same_key_replay_never_uploads_again() -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    repo = FakeRetryRepository()
    failed_asset, ready_asset = assets
    old_failed = repo.seed_terminal(
        upload_id="old-failed", account=ACCOUNT, media_id=failed_asset.media_id,
        sha256=failed_asset.sha256, status=ch.UploadStatus.FAILED,
        failure_kind=ch.UploadFailureKind.CHANNEL_ERROR,
    )
    repo.seed_terminal(
        upload_id="existing-ready", account=ACCOUNT, media_id=ready_asset.media_id,
        sha256=ready_asset.sha256, status=ch.UploadStatus.READY,
        external_picture_id="PIC-existing",
    )
    uploader = FakeMediaUploader()
    service, gate = _retry_service(repo, uploader, plan, assets)
    initial = service.inspect(plan)
    assert initial.retryable_failed == 1 and initial.retry_token is not None
    context = _retry_context(f"media-retry-{initial.retry_token}")

    done = service.retry_failed(context, plan, expected_retry_token=initial.retry_token)
    assert done.overall_ready is True and done.retryable_failed == 0
    assert len(uploader.calls) == 1
    assert repo._by_upload[old_failed.upload_id] is old_failed
    assert old_failed.status is ch.UploadStatus.FAILED
    latest = repo.get_by_content(ACCOUNT, failed_asset.sha256)
    assert latest is not None and latest.upload_id != old_failed.upload_id
    assert latest.status is ch.UploadStatus.READY

    # The same request replays against its durable intent even though current media is READY
    # and the GET retry token has disappeared. A different token under that key conflicts.
    replay = service.retry_failed(context, plan, expected_retry_token=initial.retry_token)
    assert replay.overall_ready is True
    assert len(uploader.calls) == 1
    with pytest.raises(ConflictError) as exc:
        service.retry_failed(context, plan, expected_retry_token="0" * 64)
    assert exc.value.details["reason"] == "idempotency_conflict"
    assert len(uploader.calls) == 1
    assert gate.calls == [
        "channel.media.retry_failed", "tx:channel.media.retry_failed",
        "channel.media.retry_failed", "channel.media.retry_failed",
    ]


@pytest.mark.parametrize("second_status", [ch.UploadStatus.FAILED, ch.UploadStatus.UNKNOWN])
def test_retry_batch_partial_outcomes_are_preserved_and_same_intent_never_resends(
    second_status: ch.UploadStatus,
) -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    repo = FakeRetryRepository()
    previous = []
    for index, asset in enumerate(assets):
        previous.append(repo.seed_terminal(
            upload_id=f"old-failed-{index}", account=ACCOUNT, media_id=asset.media_id,
            sha256=asset.sha256, status=ch.UploadStatus.FAILED,
            failure_kind=ch.UploadFailureKind.CHANNEL_ERROR,
        ))
    uploader = FakeMediaUploader()
    uploader.for_sha(assets[0].sha256, ch.MediaUploadOutcome(
        status=ch.UploadStatus.READY, external_picture_id="PIC-retried",
    ))
    if second_status is ch.UploadStatus.FAILED:
        uploader.for_sha(assets[1].sha256, ch.MediaUploadOutcome(
            status=second_status, failure_kind=ch.UploadFailureKind.REJECTED,
        ))
    else:
        uploader.for_sha(assets[1].sha256, ch.MediaUploadOutcome(status=second_status))
    service, _ = _retry_service(repo, uploader, plan, assets)
    initial = service.inspect(plan)
    assert initial.retryable_failed == 2 and initial.retry_token is not None
    context = _retry_context(f"media-retry-{initial.retry_token}")

    result = service.retry_failed(context, plan, expected_retry_token=initial.retry_token)
    first_latest = repo.get_by_content(ACCOUNT, assets[0].sha256)
    second_latest = repo.get_by_content(ACCOUNT, assets[1].sha256)
    assert first_latest is not None and first_latest.status is ch.UploadStatus.READY
    assert second_latest is not None and second_latest.status is second_status
    assert result.ready == 1
    assert result.failed == (1 if second_status is ch.UploadStatus.FAILED else 0)
    assert result.unknown == (1 if second_status is ch.UploadStatus.UNKNOWN else 0)
    assert len(uploader.calls) == 2
    assert all(record.status is ch.UploadStatus.FAILED for record in previous)

    replay = service.retry_failed(context, plan, expected_retry_token=initial.retry_token)
    assert replay.ready == result.ready and replay.failed == result.failed and replay.unknown == result.unknown
    assert len(uploader.calls) == 2


@pytest.mark.parametrize("blocked", [ch.UploadStatus.PENDING, ch.UploadStatus.UNKNOWN])
def test_retry_failed_never_retries_pending_or_unknown(blocked: ch.UploadStatus) -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    repo = FakeRetryRepository()
    repo.seed_terminal(
        upload_id="known-failed", account=ACCOUNT, media_id=assets[0].media_id,
        sha256=assets[0].sha256, status=ch.UploadStatus.FAILED,
        failure_kind=ch.UploadFailureKind.REJECTED,
    )
    if blocked is ch.UploadStatus.PENDING:
        repo.seed_pending(upload_id="blocked", account=ACCOUNT,
                          media_id=assets[1].media_id, sha256=assets[1].sha256)
    else:
        repo.seed_terminal(upload_id="blocked", account=ACCOUNT,
                           media_id=assets[1].media_id, sha256=assets[1].sha256,
                           status=blocked)
    uploader = FakeMediaUploader()
    service, _ = _retry_service(repo, uploader, plan, assets)
    state = service.inspect(plan)
    assert state.retry_token is None and state.retryable_failed == 0
    with pytest.raises(InvalidStateError) as exc:
        service.retry_failed(_retry_context("media-retry-" + "a" * 64), plan,
                             expected_retry_token="a" * 64)
    assert exc.value.details["reason"] == "retry_blocked_unknown_or_pending"
    assert uploader.calls == []


def test_retry_failed_re_reads_and_rejects_plan_change_before_media_or_upload() -> None:
    from dataclasses import replace

    plan = make_plan("sku-a")
    changed = replace(plan, content=make_content(title="edited at same timestamp"))
    repo = FakeRetryRepository()
    uploader = FakeMediaUploader()
    resolver = FakeSelectionResolver(selection_for(plan, single_sku_assets()))
    class Reader:
        def get_plan(self, _context: ExecutionContext, _plan_id: str):
            return changed
    gate = _RetryWriteGate()
    service = ChannelMediaPreparationService(
        resolver=resolver, repository=repo, uploader=uploader,
        upload_id_factory=lambda _at: "retry-id", clock=lambda: t(12),
        plan_reader=Reader(), write_gate=gate,
    )
    with pytest.raises(InvalidStateError) as exc:
        service.retry_failed(_retry_context("media-retry-" + "a" * 64), plan,
                             expected_retry_token="a" * 64)
    assert exc.value.details["reason"] == "plan_changed"
    assert resolver.calls == 0 and uploader.calls == []


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------


class CountingClock:
    """可计数 clock：返回固定递增 aware 时间；可注入异常。"""

    def __init__(self) -> None:
        self.reads = 0
        self.error: Exception | None = None

    def __call__(self) -> dt.datetime:
        self.reads += 1
        if self.error is not None:
            raise self.error
        return t(100 + self.reads)


def make_service(
    *,
    repo: FakeUploadRepository,
    uploader: FakeMediaUploader,
    selection: ch.PlanMediaSelection | None = None,
    plan: ch.ListingPlan | None = None,
    resolver: FakeSelectionResolver | None = None,
    clock: CountingClock | None = None,
    factory_error: Exception | None = None,
    bad_factory_token: bool = False,
) -> tuple[ChannelMediaPreparationService, FakeSelectionResolver, CountingClock]:
    """构造被测服务；upload_id 由内部计数器确定性生成（upl-svc-N）。"""
    if resolver is None:
        if selection is None:
            if plan is None:
                raise AssertionError("selection, plan or resolver is required")
            selection = selection_for(plan, single_sku_assets())
        resolver = FakeSelectionResolver(selection)
    clock_obj = clock if clock is not None else CountingClock()
    produced: list[str] = []

    def factory(now: dt.datetime) -> str:
        if factory_error is not None:
            raise factory_error
        if bad_factory_token:
            return "bad id with spaces"
        produced.append("")
        token = f"upl-svc-{len(produced)}"
        produced[-1] = token
        return token

    service = ChannelMediaPreparationService(
        resolver=resolver,
        repository=repo,
        uploader=uploader,
        upload_id_factory=factory,
        clock=clock_obj,
    )
    return service, resolver, clock_obj


# ---------------------------------------------------------------------------
# 1. 模块纯度、构造与 repr
# ---------------------------------------------------------------------------


def test_service_module_imports_only_stdlib_and_contracts() -> None:
    import importlib
    import sys

    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.channel.media_preparation_service")
    newly_loaded = sorted(set(sys.modules) - before)
    third_party = [
        name
        for name in newly_loaded
        if not name.startswith("commerce_ops")
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    ]
    assert third_party == []


def test_constructor_validates_dependencies_and_repr_is_safe() -> None:
    plan = make_plan("sku-a")
    selection = selection_for(plan, single_sku_assets())
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    resolver = FakeSelectionResolver(selection)
    service = ChannelMediaPreparationService(
        resolver=resolver,
        repository=repo,
        uploader=uploader,
        upload_id_factory=lambda _now: "upl-1",
        clock=lambda: t(5),
    )

    class _MissingUpload:
        pass

    # 依赖违约 → 稳定 InvalidArgumentError（不回显输入值）。
    for bad in (
        lambda: ChannelMediaPreparationService(  # type: ignore[arg-type]
            resolver=object(),
            repository=repo,
            uploader=uploader,
            upload_id_factory=lambda _now: "upl-1",
            clock=lambda: t(5),
        ),
        lambda: ChannelMediaPreparationService(  # type: ignore[arg-type]
            resolver=resolver,
            repository=object(),
            uploader=uploader,
            upload_id_factory=lambda _now: "upl-1",
            clock=lambda: t(5),
        ),
        lambda: ChannelMediaPreparationService(  # type: ignore[arg-type]
            resolver=resolver,
            repository=repo,
            uploader=_MissingUpload(),  # type: ignore[arg-type]
            upload_id_factory=lambda _now: "upl-1",
            clock=lambda: t(5),
        ),
        lambda: ChannelMediaPreparationService(  # type: ignore[arg-type]
            resolver=resolver,
            repository=repo,
            uploader=uploader,
            upload_id_factory="not-callable",
            clock=lambda: t(5),
        ),
        lambda: ChannelMediaPreparationService(  # type: ignore[arg-type]
            resolver=resolver,
            repository=repo,
            uploader=uploader,
            upload_id_factory=lambda _now: "upl-1",
            clock=None,
        ),
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            bad()
        assert exc.value.details["reason"] == "dependency_invalid"
    # 默认 repr 零 IO、不暴露路径/凭证/依赖内容。
    text = repr(service)
    assert "secret" not in text and "credential" not in text and "token" not in text
    assert "/" not in text and "path" not in text
    assert ACCOUNT not in text
    assert "sku" not in text and "media_id" not in text
    assert "uploader" not in text and "repository" not in text and "resolver" not in text


# ---------------------------------------------------------------------------
# 2. prepare 输入校验与计划状态门禁
# ---------------------------------------------------------------------------


def test_prepare_rejects_non_plan() -> None:
    plan = make_plan("sku-a")
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    service, resolver, _ = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, single_sku_assets())
    )
    with pytest.raises(InvalidArgumentError) as exc:
        service.prepare("not-a-plan")  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "invalid_plan"
    assert resolver.calls == 0
    assert uploader.calls == []
    assert repo.order == []


def test_prepare_blocks_stale_and_non_compilable_plans_before_any_side_effect() -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    stale = plan.mark_stale(reason="source_media_changed", at=t(2))
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    service, resolver, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    with pytest.raises(InvalidStateError) as exc:
        service.prepare(stale)
    assert exc.value.details["reason"] == "plan_stale"
    # 终态计划（canceled）不可准备。
    payload = ch.freeze_payload(
        {"title": "x"}, payload_schema_version="mercado.publish.v1", frozen_at=t(2)
    )
    canceled = make_plan(
        "sku-a",
        status=ch.ListingPlanStatus.CANCELED,
        frozen_payload=payload,
        canceled_reason="duplicate",
        canceled_by="alice",
        canceled_at=t(2),
        updated_at=t(2),
    )
    with pytest.raises(InvalidStateError) as exc:
        service.prepare(canceled)
    assert exc.value.details["reason"] == "plan_not_ready"
    # 两个失败都发生在任何解析/上传/落账副作用之前。
    assert resolver.calls == 0
    assert uploader.calls == []
    assert repo.order == []


def test_prepare_preflight_failure_precedes_selection_and_media_claim() -> None:
    plan = make_plan("sku-a", channel=ch.Channel.PARIS)
    assets = single_sku_assets()
    repo = FakeUploadRepository()
    uploader = PreflightFailureUploader()
    service, resolver, clock = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, assets)
    )

    with pytest.raises(ConfigurationError) as exc:
        service.prepare(plan)

    assert exc.value.details == {"field": "bff", "reason": "not_configured"}
    assert uploader.preflight_calls == [ACCOUNT]
    assert uploader.calls == []
    assert resolver.calls == 0
    assert repo.order == []
    assert clock.reads == 0


# ---------------------------------------------------------------------------
# 3. 主链路：多 SKU、恰好一次上传、顺序与映射
# ---------------------------------------------------------------------------


def test_prepare_multi_sku_uploads_each_uncached_content_once_and_returns_mapping() -> None:
    order: list[tuple[str, str]] = []
    repo = FakeUploadRepository(order=order)
    uploader = FakeMediaUploader(order=order)
    plan = make_plan("sku-a", "sku-b")
    assets = assets_for_skus("sku-a", "sku-b", details=2)
    service, resolver, clock = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, assets)
    )
    mapping = service.prepare(plan)
    # 每唯一内容恰上传一次；6 = 2 SKU × (1 hero + 2 detail)。
    assert resolver.calls == 1
    assert len(uploader.calls) == 6
    assert len(set(uploader.uploaded_shas)) == 6
    # 每 sha：find_ready/claim 先于 upload、upload 先于 settle（跨依赖顺序断言）。
    for sha in set(uploader.uploaded_shas):
        assert repo.order.index(("find_ready", sha)) < repo.order.index(("claim", sha))
        assert repo.order.index(("claim", sha)) < repo.order.index(("upload", sha))
        assert repo.order.index(("upload", sha)) < repo.order.index(("settle", sha))
    # clock / upload_id_factory 每 claim 恰一次（6 个 claim → 6 次读取）。
    assert clock.reads == 6
    # 全部落 READY；返回映射按 SKU hero-first + detail ordinal。
    for item in assets:
        rec = repo.get_by_content(ACCOUNT, item.sha256)
        assert rec is not None
        assert rec.status is ch.UploadStatus.READY
        assert rec.external_picture_id == f"PIC-{item.media_id}"
    assert mapping.plan_id == "plan-1"
    assert mapping.channel_account_key == ACCOUNT
    assert mapping.source_revision_id == SOURCE_REVISION
    assert list(mapping.pictures_by_sku) == ["sku-a", "sku-b"]
    assert mapping.pictures_for("sku-a") == (
        "PIC-m-sku-a-hero-0",
        "PIC-m-sku-a-detail-0",
        "PIC-m-sku-a-detail-1",
    )
    assert mapping.pictures_for("sku-b") == (
        "PIC-m-sku-b-hero-0",
        "PIC-m-sku-b-detail-0",
        "PIC-m-sku-b-detail-1",
    )


def test_prepare_deduplicates_same_hash_across_skus() -> None:
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    plan = make_plan("sku-a", "sku-b")
    assets = shared_hero_assets()
    service, _, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    mapping = service.prepare(plan)
    shared_sha = assets[0].sha256
    # 共享 hero 只上传一次；总上传 = 共享 hero + 2 张独立 detail = 3。
    assert uploader.uploaded_shas.count(shared_sha) == 1
    assert len(uploader.calls) == 3
    # 两个 SKU 的 hero 复用同一 READY 记录 → 同一外部 picture id。
    assert mapping.pictures_for("sku-a")[0] == "PIC-m-sku-a-hero-0"
    assert mapping.pictures_for("sku-b")[0] == "PIC-m-sku-a-hero-0"
    assert mapping.pictures_for("sku-a")[1] == "PIC-m-sku-a-detail-0"
    assert mapping.pictures_for("sku-b")[1] == "PIC-m-sku-b-detail-0"


def test_prepare_reuses_ready_cache_zero_uploads_and_repeat_is_idempotent() -> None:
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    service, _, clock = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    # 预置全部 READY（模拟此前已完成的上传）。
    for index, item in enumerate(assets):
        repo.seed_terminal(
            upload_id=f"upl-seed-{index}",
            account=ACCOUNT,
            media_id=item.media_id,
            sha256=item.sha256,
            status=ch.UploadStatus.READY,
            external_picture_id=f"PIC-{item.media_id}",
        )
    first = service.prepare(plan)
    # READY 缓存：零 claim、零上传、零 settle；clock/factory 一次都不读。
    assert uploader.calls == []
    assert repo.order == [("find_ready", item.sha256) for item in assets]
    assert clock.reads == 0
    assert first.pictures_for("sku-a") == (
        "PIC-m-sku-a-hero-0",
        "PIC-m-sku-a-detail-0",
    )
    # 重复 prepare：零上传并返回相同映射（幂等）。
    second = service.prepare(plan)
    assert uploader.calls == []
    assert repo.order == [("find_ready", item.sha256) for item in assets] * 2
    assert second == first
    assert dict(second.pictures_by_sku) == dict(first.pictures_by_sku)


# ---------------------------------------------------------------------------
# 4. 双请求竞争 / 既有 PENDING 阻断
# ---------------------------------------------------------------------------


def test_existing_pending_blocks_without_upload_then_resolves_via_owner_settle() -> None:
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    hero, detail = assets
    service, _, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    # 其他请求已 claim hero（PENDING、尚未 settle）——双请求竞争窗口。
    foreign = repo.seed_pending(
        upload_id="upl-foreign", account=ACCOUNT, media_id=hero.media_id, sha256=hero.sha256
    )
    with pytest.raises(InvalidStateError) as exc:
        service.prepare(plan)
    # 竞争方只处理其余内容（detail 被上传并 READY）；hero 绝不被盲目重发。
    assert exc.value.details["reason"] == "upload_pending"
    assert uploader.uploaded_shas == [detail.sha256]
    detail_rec = repo.get_by_content(ACCOUNT, detail.sha256)
    assert detail_rec is not None and detail_rec.status is ch.UploadStatus.READY
    hero_rec = repo.get_by_content(ACCOUNT, hero.sha256)
    assert hero_rec is foreign and hero_rec.status is ch.UploadStatus.PENDING
    # owner 完成 settle → 重跑：零上传、复用 owner 的 external id。
    repo.settle(
        upload_id="upl-foreign",
        status=ch.UploadStatus.READY,
        external_picture_id="PIC-owner",
    )
    mapping = service.prepare(plan)
    assert uploader.uploaded_shas == [detail.sha256]
    assert mapping.pictures_for("sku-a") == ("PIC-owner", "PIC-m-sku-a-detail-0")


# ---------------------------------------------------------------------------
# 5. 既有 FAILED / UNKNOWN 阻断（绝不盲目重发/自动重试）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("terminal_status", "kind"),
    [
        (ch.UploadStatus.FAILED, ch.UploadFailureKind.REJECTED),
        (ch.UploadStatus.UNKNOWN, None),
    ],
)
def test_existing_terminal_non_ready_blocks_claim_and_never_retries(
    terminal_status: ch.UploadStatus,
    kind: ch.UploadFailureKind | None,
) -> None:
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    service, _, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    target = assets[0]
    repo.seed_terminal(
        upload_id="upl-hist",
        account=ACCOUNT,
        media_id=target.media_id,
        sha256=target.sha256,
        status=terminal_status,
        failure_kind=kind,
    )
    # 第一次与第二次 prepare 都以 Repository claim 的 ConflictError 稳定阻断；
    # 上传器零调用（绝不盲目重发）；历史记录未被改写。
    for _ in range(2):
        with pytest.raises(ConflictError) as exc:
            service.prepare(plan)
        assert exc.value.details["reason"] == "terminal_blocks_retry"
        assert uploader.calls == []
        rec = repo.get_by_content(ACCOUNT, target.sha256)
        assert rec is not None and rec.status is terminal_status
        assert rec.failure_kind is kind


# ---------------------------------------------------------------------------
# 6. 上传 READY / FAILED / UNKNOWN / 异常 / 返回漂移
# ---------------------------------------------------------------------------


def test_upload_ready_outcome_settles_ready() -> None:
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    service, _, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    mapping = service.prepare(plan)
    hero = assets[0]
    hero_rec = repo.get_by_content(ACCOUNT, hero.sha256)
    assert hero_rec is not None and hero_rec.status is ch.UploadStatus.READY
    assert hero_rec.external_picture_id == f"PIC-{hero.media_id}"
    assert mapping.pictures_for("sku-a")[0] == f"PIC-{hero.media_id}"


def test_upload_failed_outcome_settles_failed_and_blocks_partial_mapping() -> None:
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    plan = make_plan("sku-a", "sku-b")
    assets = assets_for_skus("sku-a", "sku-b", details=1)
    target = assets[0]
    uploader.for_sha(
        target.sha256,
        ch.MediaUploadOutcome(
            status=ch.UploadStatus.FAILED, failure_kind=ch.UploadFailureKind.CHANNEL_ERROR
        ),
    )
    service, _, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    with pytest.raises(InvalidStateError) as exc:
        service.prepare(plan)
    # FAILED 记录按固定分类落账；编译以 upload_failed 阻断，绝不返回部分映射。
    assert exc.value.details["reason"] == "upload_failed"
    failed_rec = repo.get_by_content(ACCOUNT, target.sha256)
    assert failed_rec is not None
    assert failed_rec.status is ch.UploadStatus.FAILED
    assert failed_rec.failure_kind is ch.UploadFailureKind.CHANNEL_ERROR
    # 全部素材仍被完整处理（每个内容恰上传一次，含 FAILED 内容）。
    assert len(uploader.calls) == len(assets)
    assert all(uploader.uploaded_shas.count(item.sha256) == 1 for item in assets)
    # 不自动重试：再次 prepare 以 claim ConflictError 阻断，上传器不再被调用。
    with pytest.raises(ConflictError):
        service.prepare(plan)
    assert len(uploader.calls) == len(assets)


@pytest.mark.parametrize("mode", ["unknown_outcome", "raises_runtime", "raises_stable"])
def test_upload_unknown_or_raised_settles_unknown_and_never_retries(mode: str) -> None:
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    if mode == "unknown_outcome":
        uploader.default(ch.MediaUploadOutcome(status=ch.UploadStatus.UNKNOWN))
    elif mode == "raises_runtime":
        uploader.raise_all = RuntimeError("transport lost")
    else:
        uploader.raise_all = InvalidArgumentError(
            "boom", details={"field": "media", "reason": "invalid_type"}
        )
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    service, _, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    with pytest.raises(InvalidStateError) as exc:
        service.prepare(plan)
    # 无法可靠分类 → 安全落 UNKNOWN；编译以 upload_unknown 阻断。
    assert exc.value.details["reason"] == "upload_unknown"
    target = assets[0]
    rec = repo.get_by_content(ACCOUNT, target.sha256)
    assert rec is not None and rec.status is ch.UploadStatus.UNKNOWN
    assert rec.external_picture_id is None and rec.failure_kind is None
    # 上传确实只发生一次（异常后不重复调用上传器）。
    assert uploader.uploaded_shas.count(target.sha256) == 1
    # UNKNOWN 禁止自动重试：再次 prepare 以 claim ConflictError 阻断，上传器仍一次。
    with pytest.raises(ConflictError):
        service.prepare(plan)
    assert uploader.uploaded_shas.count(target.sha256) == 1


def test_uploader_drift_return_type_settles_unknown() -> None:
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    uploader.drift_for_sha(assets[0].sha256)
    service, _, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    with pytest.raises(InvalidStateError) as exc:
        service.prepare(plan)
    assert exc.value.details["reason"] == "upload_unknown"
    rec = repo.get_by_content(ACCOUNT, assets[0].sha256)
    assert rec is not None and rec.status is ch.UploadStatus.UNKNOWN


# ---------------------------------------------------------------------------
# 7. settle 冲突与 Repository 故障传播
# ---------------------------------------------------------------------------


def test_settle_conflict_propagates_without_mapping() -> None:
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    service, _, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    # 上传已发生一次；settle 时 Repository 报终态冲突（并发改写防护）。
    repo.settle_error_upload_ids.add("upl-svc-1")
    with pytest.raises(ConflictError) as exc:
        service.prepare(plan)
    assert exc.value.details["reason"] == "terminal_immutable"
    assert uploader.uploaded_shas.count(assets[0].sha256) == 1
    # 没有部分映射返回；行保持 PENDING（未伪造终态）。
    rec = repo.get_by_content(ACCOUNT, assets[0].sha256)
    assert rec is not None and rec.status is ch.UploadStatus.PENDING


def test_repository_unknown_exception_is_wrapped_stable() -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    # find_ready 抛未知异常 → ConfigurationError（repository_failure）。
    repo = FakeUploadRepository()
    repo.find_ready_error = RuntimeError("repo boom")
    uploader = FakeMediaUploader()
    service, _, _ = make_service(repo=repo, uploader=uploader, selection=selection_for(plan, assets))
    with pytest.raises(ConfigurationError) as exc:
        service.prepare(plan)
    assert exc.value.details["reason"] == "repository_failure"
    assert uploader.calls == []
    # claim 抛未知异常 → ConfigurationError（repository_failure）。
    repo2 = FakeUploadRepository()
    repo2.claim_error = RuntimeError("repo boom")
    service2, _, _ = make_service(repo=repo2, uploader=uploader, selection=selection_for(plan, assets))
    with pytest.raises(ConfigurationError) as exc:
        service2.prepare(plan)
    assert exc.value.details["reason"] == "repository_failure"
    assert uploader.calls == []


# ---------------------------------------------------------------------------
# 8. 依赖漂移 / selection 绑定（任何上传之前 fail-closed）
# ---------------------------------------------------------------------------


def test_resolver_unknown_exception_and_drift_fail_closed() -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    # resolver 抛未知异常 → ConfigurationError（resolver_failure）。
    resolver = FakeSelectionResolver(selection_for(plan, assets))
    resolver.error = RuntimeError("resolver boom")
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    service, _, _ = make_service(repo=repo, uploader=uploader, resolver=resolver)
    with pytest.raises(ConfigurationError) as exc:
        service.prepare(plan)
    assert exc.value.details["reason"] == "resolver_failure"
    # resolver 返回类型漂移 → InvalidStateError（dependency_invalid），零副作用。
    resolver2 = FakeSelectionResolver(selection_for(plan, assets))
    resolver2.drift = "garbage"
    repo2 = FakeUploadRepository()
    service2, _, _ = make_service(repo=repo2, uploader=uploader, resolver=resolver2)
    with pytest.raises(InvalidStateError) as exc:
        service2.prepare(plan)
    assert exc.value.details["reason"] == "dependency_invalid"
    assert repo2.order == []
    # Repository 返回类型漂移（find_ready/claim）→ InvalidStateError。
    repo3 = FakeUploadRepository()
    repo3.find_ready_drift = True
    service3, _, _ = make_service(repo=repo3, uploader=uploader, selection=selection_for(plan, assets))
    with pytest.raises(InvalidStateError) as exc:
        service3.prepare(plan)
    assert exc.value.details["reason"] == "dependency_invalid"
    repo4 = FakeUploadRepository()
    repo4.claim_drift = True
    service4, _, _ = make_service(repo=repo4, uploader=uploader, selection=selection_for(plan, assets))
    with pytest.raises(InvalidStateError) as exc:
        service4.prepare(plan)
    assert exc.value.details["reason"] == "dependency_invalid"
    assert uploader.calls == []


def test_selection_identity_drift_blocks_before_any_upload() -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    cases = [
        ({"plan_id": "plan-9"}, "selection_plan_mismatch"),
        ({"source_revision_id": "rev-other"}, "selection_source_mismatch"),
        ({"channel_account_key": "ml-main-02"}, "selection_account_mismatch"),
    ]
    for overrides, reason in cases:
        repo = FakeUploadRepository()
        uploader = FakeMediaUploader()
        selection = ch.PlanMediaSelection(
            plan_id=str(overrides.get("plan_id", plan.plan_id)),
            source_revision_id=str(overrides.get("source_revision_id", plan.source_revision_id)),
            channel_account_key=str(
                overrides.get("channel_account_key", plan.channel_account_key)
            ),
            assets=tuple(assets),
        )
        service, _, _ = make_service(repo=repo, uploader=uploader, resolver=FakeSelectionResolver(selection))
        with pytest.raises(InvalidStateError) as exc:
            service.prepare(plan)
        assert exc.value.details["reason"] == reason
        assert uploader.calls == []
        assert repo.order == []


def test_selection_member_drift_blocks_before_any_upload() -> None:
    plan = make_plan("sku-a", "sku-b")
    assets = single_sku_assets()
    partial = ch.PlanMediaSelection(
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        assets=tuple(single_sku_assets()),
    )
    extra = ch.PlanMediaSelection(
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        assets=tuple(assets_for_skus("sku-a", "sku-b", "sku-zz", details=1)),
    )
    for selection, reason in (
        (partial, "selection_missing_sku"),
        (extra, "selection_unknown_sku"),
    ):
        repo = FakeUploadRepository()
        uploader = FakeMediaUploader()
        service, _, _ = make_service(repo=repo, uploader=uploader, resolver=FakeSelectionResolver(selection))
        with pytest.raises(InvalidStateError) as exc:
            service.prepare(plan)
        assert exc.value.details["reason"] == reason
        assert uploader.calls == []
        assert repo.order == []


def test_clock_and_upload_id_factory_failures_are_stable() -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    uploader = FakeMediaUploader()
    # clock 抛未知异常 → ConfigurationError（clock_failure），claim 前阻断。
    clock = CountingClock()
    clock.error = RuntimeError("clock boom")
    repo = FakeUploadRepository()
    service, _, _ = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, assets), clock=clock
    )
    with pytest.raises(ConfigurationError) as exc:
        service.prepare(plan)
    assert exc.value.details["reason"] == "clock_failure"
    assert uploader.calls == []
    assert repo.order == [("find_ready", assets[0].sha256)]
    # factory 抛未知异常 → ConfigurationError（upload_id_factory_failure）。
    repo2 = FakeUploadRepository()
    service2, _, _ = make_service(
        repo=repo2,
        uploader=uploader,
        selection=selection_for(plan, assets),
        factory_error=RuntimeError("factory boom"),
    )
    with pytest.raises(ConfigurationError) as exc:
        service2.prepare(plan)
    assert exc.value.details["reason"] == "upload_id_factory_failure"
    assert uploader.calls == []
    # factory 产出非法 token → ConfigurationError（绝不把坏 id 送进 claim/上传）。
    repo3 = FakeUploadRepository()
    service3, _, _ = make_service(
        repo=repo3,
        uploader=uploader,
        selection=selection_for(plan, assets),
        bad_factory_token=True,
    )
    with pytest.raises(ConfigurationError) as exc:
        service3.prepare(plan)
    assert exc.value.details["reason"] == "upload_id_factory_failure"
    assert uploader.calls == []
    assert all(tag != "claim" for tag, _ in repo3.order)


# ---------------------------------------------------------------------------
# 9. inspect（S7-01k 纯只读状态查询；零 claim/settle/上传/写库）
# ---------------------------------------------------------------------------


def _unique_content_shas(assets: list[ch.PlanMediaAssetRef]) -> list[str]:
    """assets canonical 顺序下唯一内容 sha（与 inspect/上传去重键一致）。"""
    seen: list[str] = []
    for item in assets:
        if item.sha256 not in seen:
            seen.append(item.sha256)
    return seen


def test_inspect_counts_each_state_zero_side_effects_and_is_refreshable() -> None:
    plan = make_plan("sku-a", "sku-b")
    assets = assets_for_skus("sku-a", "sku-b")  # 6 个唯一内容
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    service, resolver, clock = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, assets)
    )
    # 五类状态各就位：READY/PENDING/FAILED/UNKNOWN 各一，其余 MISSING。
    repo.seed_terminal(
        upload_id="upl-ready",
        account=ACCOUNT,
        media_id=assets[0].media_id,
        sha256=assets[0].sha256,
        status=ch.UploadStatus.READY,
        external_picture_id=f"PIC-{assets[0].media_id}",
    )
    repo.seed_pending(
        upload_id="upl-pending",
        account=ACCOUNT,
        media_id=assets[1].media_id,
        sha256=assets[1].sha256,
    )
    repo.seed_terminal(
        upload_id="upl-failed",
        account=ACCOUNT,
        media_id=assets[2].media_id,
        sha256=assets[2].sha256,
        status=ch.UploadStatus.FAILED,
        failure_kind=ch.UploadFailureKind.REJECTED,
    )
    repo.seed_terminal(
        upload_id="upl-unknown",
        account=ACCOUNT,
        media_id=assets[3].media_id,
        sha256=assets[3].sha256,
        status=ch.UploadStatus.UNKNOWN,
    )
    status = service.inspect(plan)
    assert resolver.calls == 1
    # 只读：只发 find_content 查询事件，无 claim/settle；uploader/clock 零调用。
    assert repo.order == [
        ("find_content", sha) for sha in _unique_content_shas(assets)
    ]
    assert uploader.calls == []
    assert clock.reads == 0
    assert status.total == 6
    assert status.missing == 2
    assert status.pending == 1
    assert status.ready == 1
    assert status.failed == 1
    assert status.unknown == 1
    assert status.overall_ready is False
    assert status.mapping is None
    # 可刷新：重复查询返回相等汇总，仍零副作用。
    again = service.inspect(plan)
    assert again == status
    assert resolver.calls == 2
    assert uploader.calls == []
    assert clock.reads == 0
    assert all(tag == "find_content" for tag, _ in repo.order)


def test_inspect_does_not_run_uploader_preflight_and_keeps_status_readable() -> None:
    plan = make_plan("sku-a", channel=ch.Channel.PARIS)
    repo = FakeUploadRepository()
    uploader = PreflightFailureUploader()
    service, resolver, clock = make_service(
        repo=repo,
        uploader=uploader,
        selection=selection_for(plan, single_sku_assets()),
    )

    status = service.inspect(plan)
    unique_shas = _unique_content_shas(single_sku_assets())

    assert uploader.preflight_calls == []
    assert uploader.calls == []
    assert resolver.calls == 1
    assert repo.order == [("find_content", sha) for sha in unique_shas]
    assert status.total == len(unique_shas)
    assert status.missing == status.total
    assert status.overall_ready is False
    assert clock.reads == 0


def test_inspect_all_ready_overall_ready_mapping_equals_prepare_cache() -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()  # hero + detail
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    service, resolver, clock = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, assets)
    )
    for index, item in enumerate(assets):
        repo.seed_terminal(
            upload_id=f"upl-seed-{index}",
            account=ACCOUNT,
            media_id=item.media_id,
            sha256=item.sha256,
            status=ch.UploadStatus.READY,
            external_picture_id=f"PIC-{item.media_id}",
        )
    status = service.inspect(plan)
    assert status.overall_ready is True
    assert status.mapping is not None
    assert status.total == 2
    assert status.ready == 2
    assert status.missing == status.pending == status.failed == status.unknown == 0
    assert repo.order == [("find_content", item.sha256) for item in assets]
    assert uploader.calls == [] and clock.reads == 0
    # 全部 READY 时携带的映射 = READY 缓存下 prepare 的返回值（幂等、零上传）。
    assert service.prepare(plan) == status.mapping
    assert uploader.calls == []
    assert dict(status.mapping.pictures_by_sku)["sku-a"] == (
        "PIC-m-sku-a-hero-0",
        "PIC-m-sku-a-detail-0",
    )


def test_inspect_counts_shared_media_once_per_unique_content() -> None:
    plan = make_plan("sku-a", "sku-b")
    assets = shared_hero_assets()  # 4 个素材、3 个唯一内容（共享 hero）
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    service, _, _ = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, assets)
    )
    unique = _unique_content_shas(assets)
    assert len(unique) == 3 and len(assets) == 4
    # 共享 hero 与 detail-b READY；detail-a 未准备。
    ready_items = [assets[0], assets[3]]
    for index, item in enumerate(ready_items):
        repo.seed_terminal(
            upload_id=f"upl-s-{index}",
            account=ACCOUNT,
            media_id=item.media_id,
            sha256=item.sha256,
            status=ch.UploadStatus.READY,
            external_picture_id=f"PIC-{item.media_id}",
        )
    status = service.inspect(plan)
    assert status.total == 3
    assert status.ready == 2
    assert status.missing == 1
    assert status.overall_ready is False and status.mapping is None
    # 补齐 detail-a → 全部 READY：共享内容只计一次仍 overall ready，映射完整。
    repo.seed_terminal(
        upload_id="upl-s-detail-a",
        account=ACCOUNT,
        media_id=assets[2].media_id,
        sha256=assets[2].sha256,
        status=ch.UploadStatus.READY,
        external_picture_id=f"PIC-{assets[2].media_id}",
    )
    status = service.inspect(plan)
    assert status.overall_ready is True
    assert status.mapping is not None
    assert status.mapping.pictures_for("sku-a")[0] == "PIC-m-sku-a-hero-0"
    assert status.mapping.pictures_for("sku-b")[0] == "PIC-m-sku-a-hero-0"
    assert uploader.calls == []


def test_inspect_rejects_garbage_and_uncompilable_plans_before_any_read() -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    service, resolver, _ = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, assets)
    )
    with pytest.raises(InvalidArgumentError) as exc:
        service.inspect("not-a-plan")  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "invalid_plan"
    stale = plan.mark_stale(reason="source_media_changed", at=t(2))
    with pytest.raises(InvalidStateError) as exc:
        service.inspect(stale)
    assert exc.value.details["reason"] == "plan_stale"
    payload = ch.freeze_payload(
        {"title": "x"}, payload_schema_version="mercado.publish.v1", frozen_at=t(2)
    )
    canceled = make_plan(
        "sku-a",
        status=ch.ListingPlanStatus.CANCELED,
        frozen_payload=payload,
        canceled_reason="duplicate",
        canceled_by="alice",
        canceled_at=t(2),
        updated_at=t(2),
    )
    with pytest.raises(InvalidStateError) as exc:
        service.inspect(canceled)
    assert exc.value.details["reason"] == "plan_not_ready"
    # 所有阻断都发生在任何解析/读取副作用之前。
    assert resolver.calls == 0
    assert repo.order == []
    assert uploader.calls == []


def test_inspect_selection_drift_blocks_before_any_read() -> None:
    plan = make_plan("sku-a", "sku-b")
    assets = assets_for_skus("sku-a", "sku-b")
    drifted_plan_id = ch.PlanMediaSelection(
        plan_id="plan-9",
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        assets=tuple(assets),
    )
    partial = ch.PlanMediaSelection(
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
        channel_account_key=plan.channel_account_key,
        assets=tuple(single_sku_assets()),
    )
    for selection, reason in (
        (drifted_plan_id, "selection_plan_mismatch"),
        (partial, "selection_missing_sku"),
    ):
        repo = FakeUploadRepository()
        uploader = FakeMediaUploader()
        service, _, _ = make_service(
            repo=repo, uploader=uploader, resolver=FakeSelectionResolver(selection)
        )
        with pytest.raises(InvalidStateError) as exc:
            service.inspect(plan)
        assert exc.value.details["reason"] == reason
        assert repo.order == []
        assert uploader.calls == []


def test_inspect_repository_read_error_and_drift_fail_closed() -> None:
    plan = make_plan("sku-a")
    assets = single_sku_assets()
    uploader = FakeMediaUploader()
    # find_content 未知异常 → ConfigurationError（repository_failure），零副作用。
    repo = FakeUploadRepository()
    repo.find_content_error = RuntimeError("repo boom")
    service, _, _ = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, assets)
    )
    with pytest.raises(ConfigurationError) as exc:
        service.inspect(plan)
    assert exc.value.details["reason"] == "repository_failure"
    assert uploader.calls == []
    # find_content 返回类型/内容键漂移 → InvalidStateError（dependency_invalid）。
    repo2 = FakeUploadRepository()
    repo2.find_content_drift = True
    service2, _, _ = make_service(
        repo=repo2, uploader=uploader, selection=selection_for(plan, assets)
    )
    with pytest.raises(InvalidStateError) as exc:
        service2.inspect(plan)
    assert exc.value.details["reason"] == "dependency_invalid"
    assert uploader.calls == []


def test_inspect_public_output_hides_failed_unknown_content_identity() -> None:
    plan = make_plan("sku-a", "sku-b")
    assets = assets_for_skus("sku-a", "sku-b", details=1)  # 4 个唯一内容
    repo = FakeUploadRepository()
    uploader = FakeMediaUploader()
    service, _, _ = make_service(
        repo=repo, uploader=uploader, selection=selection_for(plan, assets)
    )
    repo.seed_terminal(
        upload_id="upl-f",
        account=ACCOUNT,
        media_id=assets[0].media_id,
        sha256=assets[0].sha256,
        status=ch.UploadStatus.FAILED,
        failure_kind=ch.UploadFailureKind.CHANNEL_ERROR,
    )
    repo.seed_terminal(
        upload_id="upl-u",
        account=ACCOUNT,
        media_id=assets[1].media_id,
        sha256=assets[1].sha256,
        status=ch.UploadStatus.UNKNOWN,
    )
    status = service.inspect(plan)
    public = status.to_public()
    # 公开结构只含固定键（计数/布尔/身份），回显文本不含素材/外部身份。
    assert set(public) == {
        "plan_id",
        "source_revision_id",
        "channel_account_key",
        "total",
        "missing",
        "pending",
        "ready",
        "failed",
        "unknown",
        "overall_ready",
        "retry_token",
        "retryable_failed",
    }
    text = str(public)
    for item in assets:
        assert item.media_id not in text
        assert item.sha256 not in text
    assert "m-sku" not in text
    assert "rejected" not in text and "channel_error" not in text
    assert "external" not in text and "picture_id" not in text
    assert status.overall_ready is False and status.mapping is None
