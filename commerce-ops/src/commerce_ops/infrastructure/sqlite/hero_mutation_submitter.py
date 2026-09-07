"""``SQLiteHeroMutationSubmitter``（S4-02F4A，migration 10 之上）。

``application.media.hero_service.HeroMutationSubmitter`` Port 的 SQLite 实现：
把 Hero 八动作的原子提交收敛到**单个 ``BEGIN IMMEDIATE`` 事务**内 —— 统一媒体
账本（``media_mutations``）、Hero CAS 写入（``hero_versions`` /
``hero_version_bindings``）与追加式 Audit（``audit_events``）同事务提交/回滚，并
支持门禁后幂等预检（``resolve_replay``）与事务内最终重放（``execute`` 内的第二次
``ledger.resolve_locked``，关闭预检到提交之间的并发窗口）。

设计要点：

- **构造显式依赖注入**：``SQLiteDatabase`` + ``SQLiteMediaMutationLedger`` +
  ``SQLiteHeroVersionRepository`` + ``SQLiteAuditEventRepository`` + 无参 clock
  callable；不读环境变量、不解析数据根、不读系统默认时钟/路径，不自判
  capability 或维护写模式（门禁属 Application/服务层，提交器不复制）。
- **同一身份构造**：probe（``HeroMutationReplayRequest``）与 request
  （``HeroMutationRequest``）各自先做严格类型/形状校验，再从各自字段构造**同一**
  ``MediaMutationIdentity``（``operation = media.hero.mutate``、action 为冻结
  Hero 八动作的机器值、``object_id = hero_version_id``）；幂等/重放判定只认该
  身份（与 ledger ``same_request_semantics`` 一致，忽略 request_id 差异）。
- **预检只读**：``resolve_replay`` 在独立 ``BEGIN IMMEDIATE`` 内**恰一次**调用
  ``ledger.resolve_locked``；未命中返回 None；命中只接受终态记录并返回
  ``replayed=True`` 的 ``HeroSubmitResult``（保留原状态与身份）。本路径不读
  clock、不写 Hero/Audit/ledger，也未命中时同样零写入。
- **execute 关窗重放**：``execute`` 在单个 ``BEGIN IMMEDIATE`` 内先**再次**
  ``ledger.resolve_locked``；命中直接返回原终态重放（clock/Hero/Audit/insert
  全零调用）；未命中后才**恰读一次** clock（timezone-aware，规范化 UTC）。
- **首次提交固定顺序**：``insert_locked`` 一条 **COMPLETED**
  ``MediaMutationRecord``（``occurred_at`` = 首次时钟）→ 按请求形状调用**恰一个**
  locked Hero 原语（create/clone → ``create_draft_locked`` 且
  ``source_hero_mutation_id = mutation_id``；改名/set/remove/promote/archive →
  ``save_locked``；delete → ``delete_draft_locked``）→ ``append_locked`` 一条
  **SUCCESS** ``AuditEvent``。**先插 ledger 是 create/clone 的来源 FK 前提**
  （版本行经 ``source_hero_mutation_id`` 引用本 mutation 的 completed
  create_draft/clone_draft 台账行）。任一步异常 → 事务整体回滚，零
  ledger/Hero/Audit 半状态。
- **Audit 事件**：event_id 以固定 purpose + mutation_id 的 UTF-8 SHA-256 稳定
  派生（**不直接拼接动态 ID**）；身份全部从 ``ExecutionContext`` 派生；action
  使用合法稳定机器 token ``media.hero.<action>``；object_type 固定
  ``hero.version``；object_id = hero_version_id；occurred_at 与 ledger 记录相同；
  change_summary 只含 action/status 等非敏感机器事实，不含名称、SHA、绑定、
  路径、请求体或凭证。
- **状态纪律**：首次提交只产生 COMPLETED，不发明 NEEDS_REVIEW；重放忠实投影
  账本已有 COMPLETED / NEEDS_REVIEW 终态。
- **错误纪律**：稳定业务/CAS/幂等错误（``ConflictError`` / ``NotFoundError`` /
  ``IdempotencyConflictError`` / ``InvalidStateError`` / ``InvalidArgumentError``
  等）原样透传、不包装成未知异常；sqlite3 / clock 故障映射为既有安全稳定
  ``ConfigurationError`` 且不回显 SQL、路径、ID、actor、名称、SHA、底层异常
  正文。提交器 ``repr`` 不泄漏动态值（恒为 ``<redacted>``）。

本模块只依赖标准库 ``sqlite3``/``hashlib``/``datetime`` 与既有 Application
合同/DTO（``application.contracts`` / ``application.audit`` /
``application.media.hero_service``）以及 ``sqlite`` 包内 ledger/hero Repository、
``infrastructure.audit`` 追加 Repository；不修改 migration、SQLiteDatabase、
公共导出、既有 Repository 或任何 Application 合同。
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from typing import Callable, Final

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    ConfigurationError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MutationStatus,
)
from commerce_ops.application.media.hero_service import (
    HeroMutationAction,
    HeroMutationRequest,
    HeroMutationReplayRequest,
    HeroSubmitResult,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository

from .database import SQLiteDatabase
from .hero_repository import SQLiteHeroVersionRepository
from .media_mutation_ledger import (
    MediaMutationIdentity,
    MediaMutationRecord,
    SQLiteMediaMutationLedger,
)

__all__ = [
    "HERO_AUDIT_PURPOSE",
    "SQLiteHeroMutationSubmitter",
    "derive_hero_audit_event_id",
]

#: Audit event_id 稳定派生的**固定 purpose**（不携带任何动态值）。
HERO_AUDIT_PURPOSE: Final[str] = "media.hero.mutation.submit"

#: Audit object_type 固定 token（V2 18.4 机器 token；本提交器只审计 Hero 版本行）。
_AUDIT_OBJECT_TYPE: Final[str] = "hero.version"

#: 稳定 details.reason（错误不回显输入正文；message 一律静态文本）。
_REASON_INVALID_TYPE: Final[str] = "invalid_type"
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
_REASON_STORAGE_FAILURE: Final[str] = "storage_failure"
_REASON_CLOCK_FAILURE: Final[str] = "clock_failure"
_REASON_CLOCK_INVALID_TYPE: Final[str] = "clock_invalid_type"
_REASON_CLOCK_NAIVE: Final[str] = "clock_naive"

#: 稳定公开 message。
_MSG_PROBE_TYPE: Final[str] = "probe must be a HeroMutationReplayRequest"
_MSG_REQUEST_TYPE: Final[str] = "request must be a HeroMutationRequest"
_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_CREATE_SHAPE: Final[str] = \
    "a create request must carry only the new draft version"
_MSG_DELETE_SHAPE: Final[str] = \
    "a delete request must carry only the draft to delete"
_MSG_SAVE_SHAPE: Final[str] = \
    "a save request must carry previous and current snapshots"
_MSG_SAVE_IDENTITY: Final[str] = \
    "a save request must keep the hero version identity unchanged"
_MSG_CLOCK_FAILED: Final[str] = "the hero mutation clock failed"
_MSG_CLOCK_TYPE: Final[str] = \
    "the hero mutation clock must return a datetime"
_MSG_CLOCK_NAIVE: Final[str] = \
    "the hero mutation clock must return a timezone-aware datetime"
_MSG_STORAGE: Final[str] = \
    "hero mutation submitter storage is not available"


def derive_hero_audit_event_id(mutation_id: object) -> str:
    """稳定派生一次 Hero 提交的 Audit ``event_id``。

    固定 purpose + mutation_id 的 UTF-8 SHA-256（小写 64 位十六进制）；**不直接
    拼接动态 ID**，event_id 不回显 mutation_id 正文。mutation_id 非字符串按稳定
    ``InvalidArgumentError`` fail-closed（不回显输入值）。
    """
    if not isinstance(mutation_id, str):
        raise InvalidArgumentError(
            "mutation_id must be a string",
            details={"field": "mutation_id", "reason": _REASON_INVALID_TYPE},
        )
    material = f"{HERO_AUDIT_PURPOSE}:{mutation_id}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 稳定错误


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field,
                                                   "reason": reason})


def _invalid_state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（details 只含 field + reason，不回显输入值）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _storage_error() -> ConfigurationError:
    """存储层故障（sqlite3 非冲突错误）：固定 ConfigurationError。"""
    return ConfigurationError(
        _MSG_STORAGE,
        details={"reason": _REASON_STORAGE_FAILURE},
    )


def _redacted_repr(value: object) -> str:
    """统一脱敏 repr：不回显任何实例/依赖动态值。"""
    return f"{type(value).__name__}(<redacted>)"


# ---------------------------------------------------------------- 形状校验


def _request_target(
    request: HeroMutationRequest,
) -> tuple[str, str]:
    """从请求形状严格派生 ``(product_key, hero_version_id)``（fail-closed）。

    与 ``HeroMutationRequest`` 的三种原子写入形状一致（防御复核；构造已保证，但
    提交器作为运行边界不信任外部对象内容）：

    - create（``CREATE_DRAFT`` / ``CLONE_DRAFT``）：``previous=None``，
      ``current`` 为新 DRAFT；
    - save（rename/set/remove/promote/archive）：``previous``/``current`` 齐备且
      身份（hero_version_id / product_key）一致；
    - delete（``DELETE_DRAFT``）：``previous`` = 待删 DRAFT，``current=None``。

    形状违约以稳定错误 fail-closed，不回显快照正文/名称/ID 值。
    """
    action = request.action
    previous = request.previous
    current = request.current
    if action in (HeroMutationAction.CREATE_DRAFT,
                  HeroMutationAction.CLONE_DRAFT):
        if previous is not None or current is None:
            raise _invalid_state("request", _REASON_REQUEST_INVALID,
                                 _MSG_CREATE_SHAPE)
        return current.product_key, current.hero_version_id
    if action is HeroMutationAction.DELETE_DRAFT:
        if previous is None or current is not None:
            raise _invalid_state("request", _REASON_REQUEST_INVALID,
                                 _MSG_DELETE_SHAPE)
        return previous.product_key, previous.hero_version_id
    if previous is None or current is None:
        raise _invalid_state("request", _REASON_REQUEST_INVALID,
                             _MSG_SAVE_SHAPE)
    if previous.hero_version_id != current.hero_version_id \
            or previous.product_key != current.product_key:
        raise _invalid_state("request", _REASON_REQUEST_INVALID,
                             _MSG_SAVE_IDENTITY)
    return previous.product_key, previous.hero_version_id


# ---------------------------------------------------------------- 提交器


class SQLiteHeroMutationSubmitter:
    """``HeroMutationSubmitter`` 的 SQLite 实现（S4-02F4A）。

    依赖注入：``SQLiteDatabase``（连接/事务）、``SQLiteMediaMutationLedger``
    （``media_mutations`` 终态幂等台账）、``SQLiteHeroVersionRepository``（三个
    locked Hero 原语）、``SQLiteAuditEventRepository``（``append_locked``）与无参
    clock callable。本实现不读取环境变量/数据根/系统默认时钟/路径，不自判
    capability 或维护写模式。

    并发纪律：所有写路径都在调用方经 ``SQLiteDatabase.transaction`` 打开的单个
    ``BEGIN IMMEDIATE`` 内完成；``execute`` 先再次 ``resolve_locked`` 关闭
    「预检 → 提交」窗口，命中即重放（零写入/零 clock），未命中才插入 ledger →
    Hero locked 原语 → Audit 追加；任一步失败整体回滚，零半状态。稳定业务/CAS/
    幂等错误原样透传；sqlite3/clock 故障映射为固定 ``ConfigurationError`` 且
    不回显 SQL/路径/ID/actor/名称/SHA/底层异常正文。
    """

    def __init__(
        self,
        *,
        database: SQLiteDatabase,
        ledger: SQLiteMediaMutationLedger,
        hero: SQLiteHeroVersionRepository,
        audit: SQLiteAuditEventRepository,
        clock: Callable[[], datetime],
    ) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        if not isinstance(ledger, SQLiteMediaMutationLedger):
            raise TypeError("ledger must be a SQLiteMediaMutationLedger instance")
        if not isinstance(hero, SQLiteHeroVersionRepository):
            raise TypeError("hero must be a SQLiteHeroVersionRepository instance")
        if not isinstance(audit, SQLiteAuditEventRepository):
            raise TypeError("audit must be a SQLiteAuditEventRepository instance")
        if not callable(clock):
            raise TypeError("clock must be a callable")
        self._database = database
        self._ledger = ledger
        self._hero = hero
        self._audit = audit
        self._clock = clock

    def __repr__(self) -> str:
        # 恒为静态脱敏标记：不泄漏数据库路径或任何依赖/请求动态值。
        return _redacted_repr(self)

    # ------------------------------------------------------------ resolve_replay

    def resolve_replay(
        self, probe: HeroMutationReplayRequest,
    ) -> HeroSubmitResult | None:
        """门禁后幂等预检（独立 ``BEGIN IMMEDIATE``，只读不写）。

        严格校验 probe 类型后按 probe 的 context/action/request_fingerprint 构造
        ``MediaMutationIdentity``（``operation=media.hero.mutate``，``object_id``
        = ``hero_version_id``），在独立 ``BEGIN IMMEDIATE`` 内**恰一次**调用
        ``ledger.resolve_locked``：

        - 未命中 → 返回 None（零写入、零 clock 读取）；
        - 命中 → 只接受终态记录并返回 ``replayed=True`` 的 ``HeroSubmitResult``
          （保留原状态与身份）。

        本路径不读 clock、不写 Hero/Audit/ledger；ledger 的稳定冲突/损坏/存储
        错误原样透传（sqlite3 故障在此统一映射为固定 ``ConfigurationError``）。
        """
        identity = self._derive_identity_from_probe(probe)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                existing = self._ledger.resolve_locked(conn, identity)
                if existing is None:
                    return None
                return self._project_replay(existing)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ execute

    def execute(self, request: HeroMutationRequest) -> HeroSubmitResult:
        """执行一次已校验的 ``HeroMutationRequest``；返回终态提交结果。

        严格校验 request 类型/形状并构造与预检同一身份；单个 ``BEGIN IMMEDIATE``
        内**再次** ``ledger.resolve_locked`` 关闭预检到提交的并发窗口：

        - 命中 → 直接返回原终态重放（clock/Hero/Audit/insert 全零调用）；
        - 未命中 → 恰读一次 clock（timezone-aware 并规范化 UTC），随后按固定顺序
          首次提交：``insert_locked`` 一条 COMPLETED 记录（occurred_at = 首次
          时钟）→ 按请求形状调用恰一个 locked Hero 原语（create/clone →
          ``create_draft_locked``（``source_hero_mutation_id=mutation_id``）；
          改名/set/remove/promote/archive → ``save_locked``；delete →
          ``delete_draft_locked``）→ ``append_locked`` 一条 SUCCESS AuditEvent。

        任一步异常由事务整体回滚，零 ledger/Hero/Audit 半状态。稳定业务/CAS/幂等
        错误原样透传；sqlite3/clock 故障映射为固定 ``ConfigurationError``（不回显
        SQL/路径/ID/actor/名称/SHA/底层异常正文）。
        """
        identity = self._derive_identity_from_request(request)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                existing = self._ledger.resolve_locked(conn, identity)
                if existing is not None:
                    return self._project_replay(existing)
                occurred_at = self._clock_now_utc()
                record = MediaMutationRecord(
                    identity=identity,
                    status=MutationStatus.COMPLETED,
                    needs_review_reason=None,
                    occurred_at=occurred_at,
                )
                # 先插 ledger：create/clone 的版本来源 FK（source_hero_mutation_id
                # 引用本 mutation 的 completed 台账行）以它为前提。
                self._ledger.insert_locked(conn, record)
                self._apply_hero_locked_write(conn, request)
                event = self._build_audit_event(request, identity, occurred_at)
                self._audit.append_locked(conn, event)
            return HeroSubmitResult(
                mutation_id=identity.mutation_id,
                product_key=identity.product_key,
                hero_version_id=identity.object_id,
                status=MutationStatus.COMPLETED,
                replayed=False,
            )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 身份派生

    def _derive_identity_from_probe(
        self, probe: object,
    ) -> MediaMutationIdentity:
        """严格校验 probe 并按身份字段构造 ledger 身份（operation 固定 hero）。"""
        if not isinstance(probe, HeroMutationReplayRequest):
            raise _invalid("probe", _REASON_INVALID_TYPE, _MSG_PROBE_TYPE)
        if not isinstance(probe.context, ExecutionContext):
            raise _invalid("context", _REASON_INVALID_TYPE, _MSG_CONTEXT_TYPE)
        return MediaMutationIdentity.from_context(
            probe.context,
            mutation_id=probe.mutation_id,
            operation=probe.operation,
            action=probe.action.value,
            request_fingerprint=probe.request_fingerprint,
            product_key=probe.product_key,
            object_id=probe.hero_version_id,
        )

    def _derive_identity_from_request(
        self, request: object,
    ) -> MediaMutationIdentity:
        """严格校验 request 类型/形状并构造与预检同一 ledger 身份。

        ``operation`` 取自 request（DTO 构造已保证严格等于冻结 token），身份对象
        构造器再做 operation/action 映射、fingerprint 与 worker 规则复核。
        """
        if not isinstance(request, HeroMutationRequest):
            raise _invalid("request", _REASON_INVALID_TYPE, _MSG_REQUEST_TYPE)
        if not isinstance(request.context, ExecutionContext):
            raise _invalid("context", _REASON_INVALID_TYPE, _MSG_CONTEXT_TYPE)
        product_key, hero_version_id = _request_target(request)
        return MediaMutationIdentity.from_context(
            request.context,
            mutation_id=request.mutation_id,
            operation=request.operation,
            action=request.action.value,
            request_fingerprint=request.request_fingerprint,
            product_key=product_key,
            object_id=hero_version_id,
        )

    # ------------------------------------------------------------ 时钟

    def _clock_now_utc(self) -> datetime:
        """恰读一次注入时钟并规范化 UTC；非法/故障稳定 fail-closed。

        时钟返回非 datetime / naive / 抛错一律映射为固定 ``ConfigurationError``
        （不回显异常正文或任何输入值）；成功后 ``astimezone(timezone.utc)``
        规范化（与 ledger/Audit 存储约定一致）。
        """
        try:
            value = self._clock()
        except Exception as exc:
            raise ConfigurationError(
                _MSG_CLOCK_FAILED,
                details={"reason": _REASON_CLOCK_FAILURE},
            ) from exc
        if not isinstance(value, datetime):
            raise ConfigurationError(
                _MSG_CLOCK_TYPE,
                details={"reason": _REASON_CLOCK_INVALID_TYPE},
            )
        if value.tzinfo is None or value.utcoffset() is None:
            raise ConfigurationError(
                _MSG_CLOCK_NAIVE,
                details={"reason": _REASON_CLOCK_NAIVE},
            )
        return value.astimezone(timezone.utc)

    # ------------------------------------------------------------ Hero 写入

    def _apply_hero_locked_write(
        self, conn: sqlite3.Connection, request: HeroMutationRequest,
    ) -> None:
        """按请求形状在事务内调用**恰一个** locked Hero 原语。

        - create / clone → ``create_draft_locked``（``source_hero_mutation_id`` =
          ``request.mutation_id``；ledger 行已先插入，来源 FK/身份约束可满足）；
        - 改名 / set / remove / promote / archive → ``save_locked``（完整 CAS）；
        - delete → ``delete_draft_locked``（CAS 删除）。

        Hero 原语自身抛出的稳定 CAS/缺失/冲突错误原样透传，由调用方事务回滚。
        """
        action = request.action
        if action in (HeroMutationAction.CREATE_DRAFT,
                      HeroMutationAction.CLONE_DRAFT):
            if request.current is None:
                raise _invalid_state("request", _REASON_REQUEST_INVALID,
                                     _MSG_CREATE_SHAPE)
            self._hero.create_draft_locked(
                conn, request.current,
                source_hero_mutation_id=request.mutation_id,
            )
            return
        if action is HeroMutationAction.DELETE_DRAFT:
            if request.previous is None:
                raise _invalid_state("request", _REASON_REQUEST_INVALID,
                                     _MSG_DELETE_SHAPE)
            self._hero.delete_draft_locked(conn, request.previous)
            return
        if request.previous is None or request.current is None:
            raise _invalid_state("request", _REASON_REQUEST_INVALID,
                                 _MSG_SAVE_SHAPE)
        self._hero.save_locked(conn, request.previous, request.current)

    # ------------------------------------------------------------ Audit

    def _build_audit_event(
        self,
        request: HeroMutationRequest,
        identity: MediaMutationIdentity,
        occurred_at: datetime,
    ) -> AuditEvent:
        """构造一次首次提交的 SUCCESS AuditEvent（身份全部来自 context）。

        - event_id：固定 purpose + mutation_id 的 UTF-8 SHA-256 稳定派生（不拼接
          动态 ID）；
        - action：稳定机器 token ``media.hero.<action>``；object_type 固定
          ``hero.version``；object_id = ``hero_version_id``；
        - occurred_at 与 ledger 记录相同（同一首次时钟）；
        - change_summary 只含 action/status 非敏感机器事实（不含名称、SHA、
          绑定、路径、请求体或凭证）。
        """
        action_token = f"media.hero.{request.action.value}"
        return AuditEvent.from_context(
            request.context,
            event_id=derive_hero_audit_event_id(identity.mutation_id),
            action=action_token,
            object_type=_AUDIT_OBJECT_TYPE,
            object_id=identity.object_id,
            result=AuditResult.SUCCESS,
            change_summary={
                "action": action_token,
                "status": MutationStatus.COMPLETED.value,
            },
            occurred_at=occurred_at,
        )

    # ------------------------------------------------------------ 结果投影

    @staticmethod
    def _project_replay(record: MediaMutationRecord) -> HeroSubmitResult:
        """把命中记录投影为 ``replayed=True`` 的终态结果（保留原状态与身份）。

        只接受 ledger 的终态记录（COMPLETED / NEEDS_REVIEW，ledger 构造已保证）；
        首次提交只写 COMPLETED，重放忠实投影账本既有终态，不发明新状态。
        """
        return HeroSubmitResult(
            mutation_id=record.identity.mutation_id,
            product_key=record.identity.product_key,
            hero_version_id=record.identity.object_id,
            status=record.status,
            replayed=True,
        )
