"""渠道图片准备 Application Service（S7-01g4，V2 12.3/13.x 图片准备边界）。

在已冻结 S7-01g2 纯合同（``channel.media_preparation``：``PlanMediaSelection`` /
``ChannelMediaUploadRecord`` / ``PlanMediaSelectionResolver`` /
``ChannelMediaUploadRepository`` / ``ChannelMediaUploader`` /
``compile_external_picture_mapping``）之上，为**确认前显式执行**的渠道图片准备动作
冻结唯一编排入口：``ChannelMediaPreparationService.prepare(plan)``；S7-01k 追加
同一服务的**纯只读**查询入口 ``ChannelMediaPreparationService.inspect(plan)``。
本模块只做编排，**不复制/不重写**任何冻结合同校验；状态机/编译全部调用 S7-01g2
纯函数/方法。

流程契约（本模块 docstring 即契约）：

- ``prepare(plan)`` 先做计划状态门禁（非 stale，且 DRAFT 或 CONFIRMED —— 与
  ``compile_external_picture_mapping`` 编译门禁一致的 fail-fast），再由注入的
  uploader 可选的无副作用 ``preflight`` 检查渠道配置，然后由注入的
  ``PlanMediaSelectionResolver`` 解析**完整** selection（每 member 恰好一张 hero +
  有序 detail，解析器不返回部分选择）；selection 与计划的身份/成员绑定在**任何上传
  副作用之前**复核（plan_id / source_revision_id / channel_account_key / 成员覆盖），
  漂移以冻结 reason（``selection_plan_mismatch`` / ``selection_source_mismatch`` /
  ``selection_account_mismatch`` / ``selection_unknown_sku`` /
  ``selection_missing_sku``）稳定阻断。
- 随后按 canonical 素材顺序逐**唯一** ``(channel_account_key, sha256)`` 处理：先
  ``find_ready``，命中 READY 即缓存复用（零 claim/上传）；未命中才 ``claim``。只有
  **本次 claim 新建**的 PENDING（返回记录 ``upload_id`` == 本次注入生成的
  upload_id）才允许在 claim/settle 事务之外上传**恰一次**并 ``settle`` 落终态。
  既有 PENDING（并发请求/崩溃遗留，返回记录的 upload_id ≠ 本次生成值）一律**阻断**
  不上传并原样计入记录集（编译层以 ``upload_pending`` 阻断）；既有 FAILED/UNKNOWN
  由 Repository ``claim`` 的稳定 ``ConflictError`` 表达（禁止自动重试）。**绝不盲目
  重发**。
- 上传结果归一：``MediaUploadOutcome`` 终态**精确 settle**（READY 携带外部 picture
  id；FAILED 只携带固定失败分类；UNKNOWN 无结果）。上传器**抛出任何异常**（超时/
  断线/响应丢失等不确定传输或依赖漂移）时无法可靠分类 → 安全落 ``UNKNOWN``（禁止
  自动重试，编译层以 ``upload_unknown`` 阻断）；确定性失败由上传器以 FAILED
  outcome 表达。依赖返回类型/归属漂移 fail-closed（``InvalidStateError``）；依赖抛出
  的未知（非 ``CommerceOpsError``）异常一律收敛为稳定 ``ConfigurationError``，
  不外泄原始异常内容。
- 全部素材处理完成后调用纯 ``compile_external_picture_mapping``：任一素材非 READY、
  记录缺失或漂移、计划/selection 违约 → 稳定 ``CommerceOpsError`` 阻断，**绝不返回
  部分可发布映射**；全部 READY 才返回 ``ExternalPictureMapping``。在 READY 缓存下
  重复 ``prepare`` 零 claim、零上传并返回**相同**映射（幂等）。

S7-01k ``inspect(plan)`` 只读查询契约：

- **零副作用**：只经注入 Repository 的**只读** ``find_content`` 逐唯一内容键读取
  记录并归类计数；**不 claim、不 settle、不上传、不写库**，uploader 的
  ``preflight`` / ``upload`` / clock /
  upload_id_factory 全程零调用（查询可随时刷新）。计划状态、解析和 selection 绑定
  校验仍在 Repository 读取前 fail-fast；查询不检查上传器配置。
- 返回不可变 ``ChannelMediaPreparationStatus``：五类安全计数（MISSING 未准备 /
  PENDING 进行中 / READY 已就绪 / FAILED 明确失败 / UNKNOWN 结果未知）与
  ``total`` = 素材唯一内容数；只有全部唯一内容 READY 才 ``overall_ready`` 并携带
  编译完整的 ``ExternalPictureMapping``（与 READY 缓存下 ``prepare`` 返回一致），
  否则 ``mapping`` 为 None —— **绝不返回部分映射**。FAILED/UNKNOWN 只进入安全
  计数，不回显 media id / hash / 外部 id / 路径 / 原始错误；Repository 返回漂移 /
  损坏记录 fail-closed（``InvalidStateError`` / ``ConfigurationError``）。

依赖与纪律：

- 构造只接收**已冻结**最小依赖：``resolver``（``PlanMediaSelectionResolver``）、
  ``repository``（``ChannelMediaUploadRepository``）、``uploader``
  （``ChannelMediaUploader``）、``upload_id_factory``（``Callable[[datetime], str]``，
  每次 claim 恰一次、接收注入 clock 的读取值、返回合法 upload_id token）与
  ``clock``（``Callable[[], datetime]``，每次 claim 恰一次读取 tz-aware 时间）。
  构造/``repr`` 零 IO、零环境读取，不暴露路径/凭证/账号内容；本模块不导入 SQLite /
  Files / Web / CLI / Worker / 渠道 Adapter，不访问网络，不读写 Repository 之外任何
  存储（上传由注入 ``uploader`` 完成，落账由注入 ``repository`` 完成）。
- 上传只发生在本服务 ``prepare`` 的显式调用中：**不进入确认/发布发送链**；本服务
  不创建 Job/Submission、不自动重试、不 sleep、不等待，UNKNOWN 永不重试。
- 错误纪律：message 静态或固定模板；details 只含固定 ``field`` + 稳定 ``reason``，
  不回显输入值/上传内容/异常内容。业务阻断全部复用 S7-01g2 冻结 reason 或 Repository
  稳定 ``ConflictError``；本模块只新增依赖类 reason（见下方，新增须 Codex 审核）：
  ``dependency_invalid``（构造/返回漂移）/ ``resolver_failure`` /
  ``repository_failure`` / ``clock_failure`` / ``upload_id_factory_failure``。

本模块只用 Python 标准库、既有 ``application.contracts``、同包 ``_common`` /
``plans`` / ``media_preparation``（全部纯合同）。不导入 SQLite / Files / Web / CLI /
Worker / 渠道 Adapter；不读取环境变量或任何敏感路径。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Final

from commerce_ops.application.channel._common import _invalid, clean_identity_token
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaPreparationStatus,
    ChannelMediaRetryClaim,
    ChannelMediaRetryEntry,
    ChannelMediaRetryRepository,
    ChannelMediaUploadRecord,
    ChannelMediaUploadRepository,
    ChannelMediaUploader,
    ExternalPictureMapping,
    MediaUploadOutcome,
    PlanMediaSelection,
    PlanMediaSelectionResolver,
    UploadStatus,
    compile_external_picture_mapping,
    media_retry_token,
)
from commerce_ops.application.channel.plans import ListingPlan, ListingPlanStatus
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)

__all__ = ["ChannelMediaPreparationService"]

#: 与 S7-01g2 冻结编译门禁（media_preparation._COMPILABLE_PLAN_STATUSES）一致的
#: 可准备计划状态。prepare 在解析/上传副作用之前 fail-fast；变更须 Codex 审核并
#: 同步两处。
_COMPILABLE_PLAN_STATUSES: Final[frozenset[ListingPlanStatus]] = frozenset(
    {ListingPlanStatus.DRAFT, ListingPlanStatus.CONFIRMED}
)

#: 本模块新增稳定 reason（其余阻断 reason 复用 S7-01g2 冻结清单或由 Repository
#: ConflictError 携带；新增须 Codex 审核）。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_RESOLVER_FAILURE: Final[str] = "resolver_failure"
_REASON_REPOSITORY_FAILURE: Final[str] = "repository_failure"
_REASON_CLOCK_FAILURE: Final[str] = "clock_failure"
_REASON_UPLOAD_ID_FACTORY_FAILURE: Final[str] = "upload_id_factory_failure"

_MSG_DEPENDENCY_INVALID: Final[str] = (
    "a media preparation service requires a conforming dependency"
)


def _plan_fingerprint(plan: ListingPlan) -> str:
    canonical = json.dumps(plan.to_public(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖返回类型/归属/状态违约；只含固定 field+reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


class ChannelMediaPreparationService:
    """渠道图片准备编排服务（S7-01g4 唯一消费面；确认前显式调用）。

    ``prepare(plan)`` 把所有素材推进到 READY 后返回 ``ExternalPictureMapping``；
    任何素材非 READY / 违约一律以稳定 ``CommerceOpsError`` 阻断且**不返回部分映射**
    （见模块 docstring）。``inspect(plan)``（S7-01k）为**纯只读**状态查询：不
    claim/settle/上传/写库，返回 ``ChannelMediaPreparationStatus``（全部 READY 时
    附带编译完整映射）。上传与落账只经由注入的 uploader/repository Port；本服务
    持锁语义依赖 Repository 的原子 claim/settle CAS，自身不做任何事务/锁/重试。
    """

    __slots__ = (
        "_resolver", "_repository", "_uploader", "_upload_id_factory", "_clock",
        "_plan_reader", "_write_gate", "_public_references",
    )

    def __init__(
        self,
        *,
        resolver: object,
        repository: object,
        uploader: object,
        upload_id_factory: object,
        clock: object,
        plan_reader: object | None = None,
        write_gate: object | None = None,
        public_references: object | None = None,
    ) -> None:
        """注入已冻结依赖；只做类型校验（零 IO、零环境读取，错误不回显输入值）。

        - ``resolver``：``PlanMediaSelectionResolver``（解析完整媒体选择）。
        - ``repository``：``ChannelMediaUploadRepository``（claim/settle/find_ready
          CAS）。
        - ``uploader``：``ChannelMediaUploader``（锁外上传一次，返回终态 outcome）。
        - ``upload_id_factory``：``Callable[[datetime], str]`` —— 每次 claim 恰一次，
          接收注入 clock 的读取值，返回合法 upload_id token。
        - ``clock``：``Callable[[], datetime]`` —— 每次 claim 恰一次读取 tz-aware
          时间（upload_id 的确定时间基；落账时间由 Repository 自行管理）。
        """
        if not isinstance(resolver, PlanMediaSelectionResolver):
            raise _invalid(
                "resolver", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID
            )
        if not isinstance(repository, ChannelMediaUploadRepository):
            raise _invalid(
                "repository", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID
            )
        if not isinstance(uploader, ChannelMediaUploader):
            raise _invalid(
                "uploader", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID
            )
        if not callable(upload_id_factory):
            raise _invalid(
                "upload_id_factory",
                _REASON_DEPENDENCY_INVALID,
                "upload_id_factory must be callable",
            )
        if not callable(clock):
            raise _invalid(
                "clock", _REASON_DEPENDENCY_INVALID, "clock must be callable"
            )
        self._resolver: PlanMediaSelectionResolver = resolver  # type: ignore[assignment]
        self._repository: ChannelMediaUploadRepository = repository  # type: ignore[assignment]
        self._uploader: ChannelMediaUploader = uploader  # type: ignore[assignment]
        self._upload_id_factory: Callable[[datetime], str] = upload_id_factory  # type: ignore[assignment]
        self._clock: Callable[[], datetime] = clock  # type: ignore[assignment]
        self._plan_reader = plan_reader
        self._write_gate = write_gate
        self._public_references = public_references

    # -- 公开入口 -------------------------------------------------------------

    def prepare(self, plan: ListingPlan) -> ExternalPictureMapping:
        """确认前显式执行：解析 → 逐唯一 (账号, sha) 就绪 → 编译返回映射。

        只有全部素材 READY 才返回 ``ExternalPictureMapping``；任一素材非 READY 或
        违约（见模块 docstring）→ 稳定 ``CommerceOpsError``，绝不返回部分映射。
        """
        if not isinstance(plan, ListingPlan):
            raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
        # 计划状态门禁（与编译一致）：在任何解析/上传副作用之前 fail-fast。
        if plan.stale:
            raise _state(
                "status", "plan_stale", "stale plans cannot have their media prepared"
            )
        if plan.status not in _COMPILABLE_PLAN_STATUSES:
            raise _state(
                "status",
                "plan_not_ready",
                "media preparation requires a draft or confirmed plan",
            )
        if (self._public_references is not None and plan.channel.value == "paris"
                and self._public_references.find(plan)):
            existing = self.inspect(plan)
            if existing.overall_ready:
                return existing.mapping
            from .public_media_reference import PlanPublicMediaReference
            if any(isinstance(r, PlanPublicMediaReference) for r in self._public_references.find(plan).values()):
                raise _state("media", "public_media_not_ready", "public media is blocked by an unresolved preparation")
        self._preflight_uploader(channel_account_key=plan.channel_account_key)
        selection = self._resolve_selection(plan)
        self._check_selection_binding(plan, selection)
        # 逐唯一 (channel_account_key, sha256) 处理；canonical 顺序（sku 升序、
        # hero-first、detail 按 ordinal）保证外部调用确定性与测试可复现。
        records: dict[str, ChannelMediaUploadRecord] = {}
        processed: set[tuple[str, str]] = set()
        for asset in selection.assets:
            content_key = (selection.channel_account_key, asset.sha256)
            if content_key in processed:
                continue
            processed.add(content_key)
            record = self._prepare_content(
                channel_account_key=content_key[0],
                media_id=asset.media_id,
                sha256=content_key[1],
            )
            records[content_key[1]] = record
        # 全部素材处理完成后 → 纯编译（任一非 READY/漂移 → 稳定阻断，无部分映射）。
        return compile_external_picture_mapping(
            plan=plan, selection=selection, upload_records=records
        )

    def inspect(self, plan: ListingPlan) -> ChannelMediaPreparationStatus:
        """纯只读状态查询（S7-01k）：可刷新、供 Web 展示与确认前门禁，零副作用。

        计划类型 / stale / 状态 → 解析 → selection 绑定复核均在读取前 fail-fast，随后
        按 canonical 顺序逐**唯一** ``(channel_account_key,
        sha256)`` 调用 Repository **只读** ``find_content`` 归类计数。**绝不**
        claim / settle / 上传 / 写库：uploader 的 ``preflight`` / ``upload`` / clock /
        upload_id_factory 全程零调用。只有全部唯一内容 READY 才 ``overall_ready`` 并携带
        编译完整的
        ``ExternalPictureMapping``（与 READY 缓存下 ``prepare`` 返回一致），否则
        ``mapping`` 为 None —— 绝不返回部分映射。FAILED/UNKNOWN 只进入安全计数，
        不回显 media id / hash / 外部 id / 路径 / 原始错误；Repository 返回漂移
        或损坏记录 fail-closed（``InvalidStateError`` / ``ConfigurationError``）。
        """
        if not isinstance(plan, ListingPlan):
            raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
        # 计划状态门禁（与 prepare/编译一致）：在任何读取副作用之前 fail-fast。
        if plan.stale:
            raise _state(
                "status",
                "plan_stale",
                "stale plans cannot have their media status inspected",
            )
        if plan.status not in _COMPILABLE_PLAN_STATUSES:
            raise _state(
                "status",
                "plan_not_ready",
                "media status inspection requires a draft or confirmed plan",
            )
        selection = self._resolve_selection(plan)
        self._check_selection_binding(plan, selection)
        account = selection.channel_account_key
        # 逐唯一 (账号, sha) 归类计数（canonical 顺序；跨 SKU 共享内容只计一次）。
        references = self._public_references.find(plan) if self._public_references is not None else {}
        records: dict[str, ChannelMediaUploadRecord] = {}
        retry_entries: list[ChannelMediaRetryEntry] = []
        counts: dict[UploadStatus, int] = {status: 0 for status in UploadStatus}
        missing = 0
        processed: set[tuple[str, str]] = set()
        for asset in selection.assets:
            content_key = (account, asset.sha256)
            if content_key in processed:
                continue
            processed.add(content_key)
            record = self._read_content(
                channel_account_key=content_key[0], sha256=content_key[1]
            )
            if record is not None and not isinstance(record, ChannelMediaUploadRecord):
                raise _state("repository", _REASON_DEPENDENCY_INVALID,
                             "find_content must return a ChannelMediaUploadRecord or None")
            if record is not None and (record.channel_account_key != account or record.sha256 != asset.sha256):
                raise _state("repository", _REASON_DEPENDENCY_INVALID,
                             "find_content returned a record for another content key")
            retry_entries.append(ChannelMediaRetryEntry(
                channel_account_key=content_key[0], media_id=asset.media_id,
                sha256=content_key[1], current=record,
            ))
            reference = references.get(asset.sha256)
            from .public_media_reference import PlanPublicMediaReference
            # Pending/UNKNOWN history stays blocking. A new frozen public source may
            # replace an old temporary READY URL, without changing its upload receipt.
            if reference is not None and (record is None or record.status is UploadStatus.FAILED
                    or (isinstance(reference, PlanPublicMediaReference) and record.status is UploadStatus.READY)):
                reference.require_binding(plan)
                record = reference
            if record is None:
                missing += 1
                continue
            records[record.sha256] = record
            counts[record.status] += 1
        ready = counts[UploadStatus.READY]
        pending = counts[UploadStatus.PENDING]
        failed = counts[UploadStatus.FAILED]
        unknown = counts[UploadStatus.UNKNOWN]
        total = len(processed)
        # 只有全部唯一内容 READY 才编译完整映射（compile 层对计划/selection/记录
        # 再次全量校验，任何漂移/损坏在此稳定阻断 —— 绝无部分映射）。
        mapping: ExternalPictureMapping | None = None
        if (
            missing == 0
            and pending == 0
            and failed == 0
            and unknown == 0
            and ready == total
            and total > 0
        ):
            mapping = compile_external_picture_mapping(
                plan=plan, selection=selection, upload_records=records
            )
        return ChannelMediaPreparationStatus(
            plan_id=plan.plan_id,
            source_revision_id=plan.source_revision_id,
            channel_account_key=account,
            total=total,
            missing=missing,
            pending=pending,
            ready=ready,
            failed=failed,
            unknown=unknown,
            mapping=mapping,
            **self._retry_status(plan, tuple(retry_entries), failed, pending, unknown),
        )

    @property
    def public_references(self):
        """Read-only resolver shared by publication and exact-image repair."""
        return self._public_references

    def reference_inputs(self, plan):
        """Read exact selected assets and upload history; callers authorize the plan first."""
        selection = self._resolve_selection(plan)
        self._check_selection_binding(plan, selection)
        records = {asset.sha256: self._read_content(
            channel_account_key=plan.channel_account_key, sha256=asset.sha256,
        ) for asset in selection.assets}
        for asset in selection.assets:
            record = records[asset.sha256]
            if record is not None and (not isinstance(record, ChannelMediaUploadRecord)
                    or record.channel_account_key != plan.channel_account_key
                    or record.sha256 != asset.sha256 or record.media_id != asset.media_id):
                raise _state("repository", _REASON_DEPENDENCY_INVALID,
                             "the selected upload record identity changed")
        return selection, records

    @staticmethod
    def _retry_status(
        plan: ListingPlan, entries: tuple[ChannelMediaRetryEntry, ...],
        failed: int, pending: int, unknown: int,
    ) -> dict[str, object]:
        retryable = failed if failed > 0 and pending == 0 and unknown == 0 else 0
        token = (
            media_retry_token(plan_fingerprint=_plan_fingerprint(plan), entries=entries)
            if retryable else None
        )
        return {"retry_token": token, "retryable_failed": retryable}

    def retry_failed(
        self, context: object, plan: ListingPlan, *, expected_retry_token: str
    ) -> ChannelMediaPreparationStatus:
        """Create a durable, explicit new attempt for definite FAILED content only.

        The plan is re-read through the caller-authorized query service before preflight,
        selection resolution, or media access. The repository then repeats plan/media CAS
        inside its write transaction. Existing idempotency intents replay as inspection
        only; they never invoke the uploader again.
        """
        from commerce_ops.application.contracts import Capability

        if not isinstance(plan, ListingPlan):
            raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
        if not isinstance(expected_retry_token, str) or len(expected_retry_token) != 64:
            raise _invalid("retry_token", "invalid_retry_token", "a retry token is required")
        if not getattr(context, "has_capability", lambda _cap: False)(Capability.CHANNEL_PUBLISH):
            from commerce_ops.application.contracts.errors import PermissionDeniedError
            raise PermissionDeniedError(
                "channel publish capability is required",
                details={"field": "capability", "reason": "publish_required"},
            )
        key = getattr(context, "idempotency_key", None)
        actor = getattr(context, "actor", None)
        if not isinstance(key, str) or not key or not isinstance(actor, str) or not actor:
            raise _invalid("idempotency_key", "missing", "retry requires an idempotency key")
        if self._plan_reader is None or not callable(getattr(self._plan_reader, "get_plan", None)):
            raise ConfigurationError(
                "media retry requires an authorized plan reader",
                details={"field": "plan_reader", "reason": "dependency_unavailable"},
            )
        if self._write_gate is None or not callable(getattr(self._write_gate, "require_write_allowed", None)):
            raise ConfigurationError(
                "media retry requires the production write gate",
                details={"field": "write_gate", "reason": "dependency_unavailable"},
            )
        if not callable(getattr(self._write_gate, "require_write_allowed_in_transaction", None)):
            raise ConfigurationError(
                "media retry requires a transactional write gate",
                details={"field": "write_gate", "reason": "transactional_gate_unavailable"},
            )
        self._write_gate.require_write_allowed(context, "channel.media.retry_failed")
        fresh_plan = self._plan_reader.get_plan(context, plan.plan_id)
        if not isinstance(fresh_plan, ListingPlan):
            raise _state("plan", "plan_not_found", "the current plan could not be re-read")
        fingerprint = _plan_fingerprint(fresh_plan)
        if fresh_plan.plan_id != plan.plan_id or fingerprint != _plan_fingerprint(plan):
            raise _state("plan", "plan_changed", "the plan changed; refresh before retrying")
        if self._public_references is not None:
            from .public_media_reference import PlanPublicMediaReference
            if any(isinstance(r, PlanPublicMediaReference) for r in self._public_references.find(fresh_plan).values()):
                raise _state("media", "public_media_no_upload_retry", "public media references do not use upload retries")
        if not isinstance(self._repository, ChannelMediaRetryRepository):
            raise ConfigurationError(
                "media retry is not available for this repository",
                details={"field": "repository", "reason": "retry_unavailable"},
            )
        intent_id = hashlib.sha256(
            f"{actor}\0channel.media.retry_failed\0{fresh_plan.plan_id}\0{key}".encode()
        ).hexdigest()
        request_fingerprint = hashlib.sha256(
            f"{fresh_plan.plan_id}\0{fingerprint}\0{expected_retry_token}".encode()
        ).hexdigest()
        replay = self._repository.find_retry_replay(
            actor=actor, idempotency_key=key, plan_id=fresh_plan.plan_id,
            request_fingerprint=request_fingerprint,
        )
        if replay is not None:
            return self.inspect(fresh_plan)
        if fresh_plan.stale or fresh_plan.status is not ListingPlanStatus.DRAFT:
            raise _state("plan", "plan_not_ready", "only a current draft plan can retry media")
        self._preflight_uploader(channel_account_key=fresh_plan.channel_account_key)
        selection = self._resolve_selection(fresh_plan)
        self._check_selection_binding(fresh_plan, selection)
        entries: list[ChannelMediaRetryEntry] = []
        seen: set[tuple[str, str]] = set()
        for asset in selection.assets:
            key_pair = (selection.channel_account_key, asset.sha256)
            if key_pair in seen:
                continue
            seen.add(key_pair)
            record = self._read_content(channel_account_key=key_pair[0], sha256=key_pair[1])
            if record is not None and not isinstance(record, ChannelMediaUploadRecord):
                raise _state("repository", _REASON_DEPENDENCY_INVALID,
                             "find_content must return an upload record or None")
            entries.append(ChannelMediaRetryEntry(
                channel_account_key=key_pair[0], media_id=asset.media_id,
                sha256=key_pair[1], current=record,
            ))
        snapshot = tuple(entries)
        statuses = [entry.current.status for entry in snapshot if entry.current is not None]
        if UploadStatus.UNKNOWN in statuses or UploadStatus.PENDING in statuses:
            raise _state("status", "retry_blocked_unknown_or_pending",
                         "pending or unknown media attempts cannot be retried")
        failed_entries = tuple(entry for entry in snapshot
                               if entry.current is not None and entry.current.status is UploadStatus.FAILED)
        if not failed_entries:
            raise _state("status", "retry_no_failed", "there are no failed media uploads to retry")
        current_token = media_retry_token(plan_fingerprint=fingerprint, entries=snapshot)
        if current_token != expected_retry_token:
            raise _state("retry_token", "retry_token_changed",
                         "media or plan state changed; refresh before retrying")
        new_ids = tuple(self._new_upload_id() for _ in failed_entries)
        def guard(connection: object) -> None:
            method = getattr(self._write_gate, "require_write_allowed_in_transaction", None)
            method(context, "channel.media.retry_failed", connection)
        claim = self._repository.begin_retry(
            retry_intent_id=intent_id, actor=actor, idempotency_key=key,
            request_fingerprint=request_fingerprint, plan_id=fresh_plan.plan_id,
            source_revision_id=fresh_plan.source_revision_id,
            plan_updated_at=fresh_plan.updated_at,
            plan_fingerprint=fingerprint, expected_retry_token=expected_retry_token,
            expected_entries=snapshot, new_upload_ids=new_ids, write_guard=guard,
        )
        if not isinstance(claim, ChannelMediaRetryClaim):
            raise _state("repository", _REASON_DEPENDENCY_INVALID,
                         "begin_retry must return a retry claim")
        if not claim.replayed:
            for entry, record in zip(failed_entries, claim.records, strict=True):
                outcome = self._upload_once(
                    channel_account_key=entry.channel_account_key,
                    media_id=entry.media_id, sha256=entry.sha256,
                )
                self._settle_terminal(upload_id=record.upload_id, outcome=outcome)
        return self.inspect(fresh_plan)

    # -- 单个 (账号, sha) 内容处理 ---------------------------------------------

    def _prepare_content(
        self,
        *,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> ChannelMediaUploadRecord:
        """把单个内容推进到 READY；不能推进时返回既有记录（编译层阻断）。

        顺序：``find_ready`` 命中 READY → 缓存复用（零 claim/上传）；未命中 →
        claim；claim 返回 READY（并发方已 settle）→ 缓存复用；claim 返回**本次新建**
        PENDING（``upload_id`` 相等）→ 锁外上传恰一次 → settle 终态；claim 返回
        **既有** PENDING（``upload_id`` 不等）或终端非 READY 记录 → 原样返回阻断
        （绝不盲目重发）。上传器异常/结果类型漂移 → 无法可靠分类 → 安全落 UNKNOWN。
        """
        cached = self._find_ready(
            channel_account_key=channel_account_key, sha256=sha256
        )
        if cached is not None:
            if not isinstance(cached, ChannelMediaUploadRecord):
                raise _state(
                    "repository",
                    _REASON_DEPENDENCY_INVALID,
                    "find_ready must return a ChannelMediaUploadRecord or None",
                )
            if cached.status is UploadStatus.READY:
                return cached
            # find_ready 契约违约返回非 READY（漂移）：继续走 claim 幂等收敛，
            # 由上传所有权/编译双重 fail-closed 兜底。
        upload_id = self._new_upload_id()
        claimed = self._claim(
            upload_id=upload_id,
            channel_account_key=channel_account_key,
            media_id=media_id,
            sha256=sha256,
        )
        if not isinstance(claimed, ChannelMediaUploadRecord):
            raise _state(
                "repository",
                _REASON_DEPENDENCY_INVALID,
                "claim must return a ChannelMediaUploadRecord",
            )
        if claimed.status is UploadStatus.READY:
            # find_ready 之后、claim 之前并发方已 settle 完成 → 缓存复用。
            return claimed
        if claimed.upload_id != upload_id:
            # 既有 PENDING（并发请求/崩溃遗留）或 Repository 违约返回的终端记录：
            # 非本次新建，阻断上传；由编译层按记录状态稳定阻断。
            return claimed
        # 本次 claim 新建的 PENDING → 锁外上传**恰一次**（claim/settle 之外）。
        outcome = self._upload_once(
            channel_account_key=channel_account_key,
            media_id=media_id,
            sha256=sha256,
        )
        if outcome is None:
            # 无法可靠分类（上传器抛出或返回类型漂移）→ 安全落 UNKNOWN（禁止重试）。
            settled = self._settle_terminal(upload_id=upload_id, outcome=None)
        else:
            settled = self._settle_terminal(upload_id=upload_id, outcome=outcome)
        if not isinstance(settled, ChannelMediaUploadRecord):
            raise _state(
                "repository",
                _REASON_DEPENDENCY_INVALID,
                "settle must return a ChannelMediaUploadRecord",
            )
        return settled

    def _settle_terminal(
        self,
        *,
        upload_id: str,
        outcome: MediaUploadOutcome | None,
    ) -> ChannelMediaUploadRecord:
        """把本次 claim 的 PENDING 精确 settle 为 outcome 终态（outcome=None → UNKNOWN）。"""
        if outcome is None:
            return self._settle(upload_id=upload_id, status=UploadStatus.UNKNOWN)
        if outcome.status is UploadStatus.READY:
            return self._settle(
                upload_id=upload_id,
                status=UploadStatus.READY,
                external_picture_id=outcome.external_picture_id,
            )
        if outcome.status is UploadStatus.FAILED:
            return self._settle(
                upload_id=upload_id,
                status=UploadStatus.FAILED,
                failure_kind=outcome.failure_kind,
            )
        return self._settle(upload_id=upload_id, status=UploadStatus.UNKNOWN)

    # -- selection 绑定复核（上传副作用之前） -----------------------------------

    def _preflight_uploader(self, *, channel_account_key: str) -> None:
        """调用上传器可选的本地能力检查，确保配置错误早于媒体读取/claim。

        该方法是兼容性扩展点而非 ``ChannelMediaUploader`` 必需面：现有没有
        ``preflight`` 的上传器保持原行为。实现必须只检查本地配置，不发渠道请求。
        """
        preflight = getattr(self._uploader, "preflight", None)
        if not callable(preflight):
            return
        try:
            preflight(channel_account_key=channel_account_key)
        except CommerceOpsError:
            raise
        except Exception:
            raise ConfigurationError(
                "the media uploader preflight failed",
                details={"field": "uploader", "reason": "preflight_failure"},
            ) from None

    def _check_selection_binding(
        self, plan: ListingPlan, selection: PlanMediaSelection
    ) -> None:
        """selection 与计划身份/成员绑定复核（镜像编译层冻结校验，提前到副作用前）。"""
        if selection.plan_id != plan.plan_id:
            raise _state(
                "plan_id",
                "selection_plan_mismatch",
                "the media selection belongs to another plan",
            )
        if selection.source_revision_id != plan.source_revision_id:
            raise _state(
                "source_revision_id",
                "selection_source_mismatch",
                "the media selection was resolved from another source revision",
            )
        if selection.channel_account_key != plan.channel_account_key:
            raise _state(
                "channel_account_key",
                "selection_account_mismatch",
                "the media selection belongs to another channel account",
            )
        plan_skus = {member.sale_key for member in plan.members}
        asset_skus = set(selection.sale_keys)
        unknown = asset_skus - plan_skus
        if unknown:
            raise _state(
                "assets",
                "selection_unknown_sku",
                "the media selection references skus outside the plan members",
            )
        missing = plan_skus - asset_skus
        if missing:
            raise _state(
                "assets",
                "selection_missing_sku",
                "the media selection does not cover every plan member sku",
            )

    # -- 注入依赖窄调用（稳定收敛；CommerceOpsError 原样传播） ------------------

    def _resolve_selection(self, plan: ListingPlan) -> PlanMediaSelection:
        try:
            selection = self._resolver.resolve_media_selection(plan)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "the media selection resolver failed unexpectedly",
                details={"field": "resolver", "reason": _REASON_RESOLVER_FAILURE},
            ) from exc
        if not isinstance(selection, PlanMediaSelection):
            raise _state(
                "resolver",
                _REASON_DEPENDENCY_INVALID,
                "the resolver must return a PlanMediaSelection",
            )
        return selection

    def _find_ready(
        self, *, channel_account_key: str, sha256: str
    ) -> ChannelMediaUploadRecord | None:
        try:
            return self._repository.find_ready(
                channel_account_key=channel_account_key, sha256=sha256
            )
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "the media upload repository failed unexpectedly",
                details={"field": "repository", "reason": _REASON_REPOSITORY_FAILURE},
            ) from exc

    def _read_content(
        self, *, channel_account_key: str, sha256: str
    ) -> object:
        """Repository 只读查询窄调用（S7-01k；未知异常收敛为稳定错误）。"""
        try:
            return self._repository.find_content(
                channel_account_key=channel_account_key, sha256=sha256
            )
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "the media upload repository failed unexpectedly",
                details={"field": "repository", "reason": _REASON_REPOSITORY_FAILURE},
            ) from exc

    def _claim(
        self,
        *,
        upload_id: str,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> ChannelMediaUploadRecord:
        try:
            return self._repository.claim(
                upload_id=upload_id,
                channel_account_key=channel_account_key,
                media_id=media_id,
                sha256=sha256,
            )
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "the media upload repository failed unexpectedly",
                details={"field": "repository", "reason": _REASON_REPOSITORY_FAILURE},
            ) from exc

    def _settle(
        self,
        *,
        upload_id: str,
        status: UploadStatus,
        external_picture_id: str | None = None,
        failure_kind: object = None,
    ) -> ChannelMediaUploadRecord:
        try:
            return self._repository.settle(
                upload_id=upload_id,
                status=status,
                external_picture_id=external_picture_id,
                failure_kind=failure_kind,
            )
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "the media upload repository failed unexpectedly",
                details={"field": "repository", "reason": _REASON_REPOSITORY_FAILURE},
            ) from exc

    def _upload_once(
        self,
        *,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> MediaUploadOutcome | None:
        """锁外上传一次；任何异常或返回类型漂移都归一为 None（无法可靠分类）。"""
        try:
            outcome = self._uploader.upload(
                channel_account_key=channel_account_key,
                media_id=media_id,
                sha256=sha256,
            )
        except Exception:
            return None
        if not isinstance(outcome, MediaUploadOutcome):
            return None
        return outcome

    def _new_upload_id(self) -> str:
        """每次 claim 恰一次读取 clock 并调用 upload_id_factory；产出必须为合法 token。

        clock/factory 属于注入依赖：任何异常或非法产出收敛为稳定
        ``ConfigurationError``（不透传内容；不把坏 id 送进 claim）。
        """
        try:
            now = self._clock()
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "the injected clock failed unexpectedly",
                details={"field": "clock", "reason": _REASON_CLOCK_FAILURE},
            ) from exc
        try:
            upload_id = self._upload_id_factory(now)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise ConfigurationError(
                "the upload id factory failed unexpectedly",
                details={
                    "field": "upload_id_factory",
                    "reason": _REASON_UPLOAD_ID_FACTORY_FAILURE,
                },
            ) from exc
        try:
            return clean_identity_token(upload_id, field="upload_id")
        except InvalidArgumentError as exc:
            raise ConfigurationError(
                "the upload id factory produced an invalid upload id",
                details={
                    "field": "upload_id_factory",
                    "reason": _REASON_UPLOAD_ID_FACTORY_FAILURE,
                },
            ) from exc
