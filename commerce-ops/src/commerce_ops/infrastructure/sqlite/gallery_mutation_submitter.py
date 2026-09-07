"""Gallery 上传登记的 SQLite 原子提交器（S4-02F4）。

实现 ``application.media.gallery_service.GalleryMutationSubmitter`` Port：
把一次已校验的 ``GalleryRegistrationRequest`` 原子登记为**三类一致记录**——
统一媒体终态台账（``media_mutations``，migration 10）、Product Gallery 素材
（``media_asset_facts`` + ``product_gallery_assets``，migration 9）与追加式 Audit
（``audit_events``，migration 2）——在**单个 ``BEGIN IMMEDIATE`` 事务**内提交，
任一步异常整体回滚、零半状态。物理媒体 Blob 由 Application 上传服务先行内容寻址
落盘（本模块**不读也不删除** Blob，无 delete 语义）。

与合同的关系（只读引用，不改写冻结合同/schema/公共导出）：

- 从 ``GalleryRegistrationRequest`` 以**稳定紧凑键排序 JSON + UTF-8 → SHA-256**
  派生小写 64 位十六进制 ``request_fingerprint``；语义只含固定 ``operation``、
  ``product_key``、``sha256``、``basename``、``image_format``、``width``、
  ``height``、``byte_size``——不含 mutation_id、ExecutionContext、
  request_id、idempotency_key、actor、capabilities、系统时间或存储状态。
- ``MediaMutationIdentity`` 固定 ``action=register``、``object_id=sha256``，
  其余身份（actor/source/request_id/triggered_by/idempotency_key）全部从
  ``request.context`` 派生（``MediaMutationIdentity.from_context``）。
- Audit ``event_id`` 以固定 purpose + mutation_id 的 UTF-8 SHA-256 稳定派生
  （``evt-`` + 小写 64 hex），不直接拼接动态 ID；Audit 身份全部从
  ``ExecutionContext`` 派生（``AuditEvent.from_context``），``action`` 固定
  ``media.gallery.register``、``object_type`` 固定 ``gallery.asset``、
  ``object_id = sha256``、``occurred_at`` 与 ledger/asset 的首次提交时间相同，
  ``result`` 固定 ``success``；``change_summary`` 只含 product_key / image_format /
  width / height / byte_size 等非敏感确定性事实，**不含** basename、路径、请求体、
  凭证或媒体内容。

``submit(request)`` 语义（确定性、fail-closed）：

- **严格校验 DTO**：请求必须是 ``GalleryRegistrationRequest`` 且 operation 为
  冻结的 ``GALLERY_REGISTER_OPERATION``（其余字段已在 DTO 构造期校验）。
- 打开独立连接并在**单个 ``BEGIN IMMEDIATE``** 内按固定顺序执行：
  1. ``ledger.resolve_locked`` —— 命中时只接受 ``COMPLETED`` 终态：直接返回账本
     首次 ``occurred_at``（``replayed=True``），clock/Gallery/Audit/insert 全零
     调用；``NEEDS_REVIEW`` 终态或身份违约 fail-closed（
     ``GalleryRegistrationResult`` 不表达复核状态）。request_id A→B/None 仍重放
     （Web 重试），首次 request_id 保留、不追加行；其余身份/指纹变化稳定冲突
     （透传 ledger 的 ``IdempotencyConflictError``）。
  2. resolve miss 后才**恰读一次 clock**（无参 callable；timezone-aware 并规范化
     UTC；返回非 datetime / naive / 抛错一律稳定拒绝）。
  3. 构造 ``ProductGalleryAsset``（``created_by = context.actor``，
     ``created_at`` = 同一首次时间），并在同一事务内按固定顺序
     ``insert_locked`` COMPLETED ledger → ``gallery.register_locked`` →
     ``audit.append_locked``；任一步异常整体回滚，零 ledger/Gallery/Audit 半状态。
     同 ``(product_key, sha256)`` 跨 Product 复用同一份全局事实由
     ``gallery.register_locked`` 在事务内判定。

错误与纪律：

- 稳定冲突/幂等错误（ledger/gallery/audit 抛出的既有 ``CommerceOpsError``）
  **原样透传**，不包装成未知异常；本层只把自身触达的 sqlite3 故障映射为固定
  ``ConfigurationError``（reason ``storage_failure``），clock 故障映射为固定
  ``ConfigurationError``（reason ``clock_failure``/``clock_invalid_type``/
  ``clock_naive``）。公开错误一律**不回显** SQL/路径/product/sha/basename/actor/
  底层异常正文；提交器 ``repr`` 恒为 ``SQLiteGalleryMutationSubmitter(<redacted>)``。
- 构造显式注入 ``SQLiteDatabase``、``SQLiteMediaMutationLedger``、
  ``SQLiteProductGalleryRepository``、``SQLiteAuditEventRepository`` 与无参 clock
  callable；本模块**不读取**环境变量、系统默认时钟或路径，不自行做 capability /
  尺寸 / 维护模式判断（属 Application 上层）。

本模块只使用标准库与既有 Application 合同 / 同一 sqlite 基础设施实现；不修改
migration、SQLiteDatabase、``infrastructure.sqlite`` 公共面或任何 Application 合同。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import MutationStatus
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.media.assets import ProductGalleryAsset
from commerce_ops.application.media.gallery_service import (
    GalleryMutationSubmitter,
    GalleryRegistrationRequest,
    GalleryRegistrationResult,
)

from ..audit import SQLiteAuditEventRepository
from .database import SQLiteDatabase
from .gallery_repository import SQLiteProductGalleryRepository
from .media_mutation_ledger import (
    GALLERY_REGISTER_OPERATION,
    MediaMutationIdentity,
    MediaMutationRecord,
    SQLiteMediaMutationLedger,
)

__all__ = ["SQLiteGalleryMutationSubmitter"]

#: 固定 action：gallery 登记只接受 register（与 ledger migration 10 映射一致）。
_REGISTER_ACTION = "register"
#: Audit action 固定为冻结 operation token（与 ledger operation 同值）。
_AUDIT_ACTION = GALLERY_REGISTER_OPERATION
#: Audit object_type 固定（素材登记事件的对象类别）。
_AUDIT_OBJECT_TYPE = "gallery.asset"

#: Audit event_id 的固定 purpose（派生域机器 token；追加/修改须 Codex 审核）。
_GALLERY_AUDIT_PURPOSE = "media.gallery.register.audit.v1"
#: 派生 event_id 的前缀（与既有 mutation 完成审计事件同一风格；动态值只出现在
#: sha256 输入中，绝不直接拼接）。
_AUDIT_EVENT_ID_PREFIX = "evt-"

#: 请求类型非法（submit 只接受 GalleryRegistrationRequest）。
_REASON_REQUEST_INVALID = "request_invalid"
#: operation 不在冻结集合（防御分支；DTO 构造已拒绝非法 operation）。
_REASON_UNSUPPORTED_OPERATION = "unsupported_operation"
#: ledger 命中 NEEDS_REVIEW 等不可返回终态（result 不表达复核状态 → fail-closed）。
_REASON_REPLAY_NEEDS_REVIEW = "replay_needs_review"
#: clock 读取抛错 / 返回类型非法 / naive（见 sku_repository 同一约定）。
_REASON_CLOCK_FAILURE = "clock_failure"
_REASON_CLOCK_INVALID_TYPE = "clock_invalid_type"
_REASON_CLOCK_NAIVE = "clock_naive"
#: 本层触达的 sqlite3 故障（含事务 BEGIN/COMMIT 失败）。
_REASON_STORAGE_FAILURE = "storage_failure"

_MSG_CLOCK = "the gallery mutation clock is not usable"
_MSG_STORAGE = "gallery registration storage is not available"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid_request() -> InvalidArgumentError:
    return InvalidArgumentError(
        "request must be a GalleryRegistrationRequest",
        details={"field": "request", "reason": _REASON_REQUEST_INVALID},
    )


def _unsupported_operation() -> InvalidArgumentError:
    return InvalidArgumentError(
        "unsupported gallery registration operation",
        details={"field": "operation", "reason": _REASON_UNSUPPORTED_OPERATION},
    )


def _replay_needs_review() -> InvalidStateError:
    """ledger 命中非 COMPLETED 终态：结果不表达复核状态 → 稳定 fail-closed。"""
    return InvalidStateError(
        "a replayed gallery registration is in an unsupported review state",
        details={"reason": _REASON_REPLAY_NEEDS_REVIEW},
    )


def _clock_error(reason: str) -> ConfigurationError:
    return ConfigurationError(_MSG_CLOCK, details={"reason": reason})


def _storage_error() -> ConfigurationError:
    return ConfigurationError(_MSG_STORAGE,
                              details={"reason": _REASON_STORAGE_FAILURE})


# ---------------------------------------------------------------------------
# 确定性派生（纯函数；无 IO/时钟/环境）
# ---------------------------------------------------------------------------


def _derive_request_fingerprint(request: GalleryRegistrationRequest) -> str:
    """从登记请求派生**规范请求指纹**（稳定紧凑键排序 JSON + SHA-256）。

    语义只含固定 operation / product_key / sha256 / basename / image_format /
    width / height / byte_size（同一幂等请求的所有登记事实）；**不含** mutation_id、
    ExecutionContext、request_id、idempotency_key、actor、capabilities、系统时间或
    存储状态。编码与 ``application.media.hero_service`` 同风格：
    ``json.dumps`` 键排序 + 紧凑分隔符 + ASCII 转义，UTF-8 字节 SHA-256 小写
    64 hex。任何输入在 DTO 构造期已清洗/校验，本函数不抛错、不回显。
    """
    semantic: dict[str, object] = {
        "operation": request.operation,
        "product_key": request.product_key,
        "sha256": request.sha256,
        "basename": request.basename,
        "image_format": request.image_format,
        "width": request.width,
        "height": request.height,
        "byte_size": request.byte_size,
    }
    canonical = json.dumps(semantic, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _audit_event_id(mutation_id: str) -> str:
    """Audit event_id：固定 purpose + NUL + mutation_id 的 UTF-8 SHA-256 稳定派生。

    不直接拼接动态标识：mutation_id 只作为 sha256 输入的一部分，输出固定
    ``evt-`` 前缀 + 小写 64 位十六进制摘要；同一 mutation 恒得同一事件 ID。
    UTF-8 编码保证任何合法 mutation_id（含非 ASCII）都稳定派生、不抛编码异常
    （与 ``application.mutation.audit`` 同一规则）。
    """
    digest = hashlib.sha256(
        f"{_GALLERY_AUDIT_PURPOSE}\0{mutation_id}".encode("utf-8")
    ).hexdigest()
    return f"{_AUDIT_EVENT_ID_PREFIX}{digest}"


def _build_audit_event(request: GalleryRegistrationRequest,
                       occurred_at: datetime) -> AuditEvent:
    """构造登记完成 Audit 事件（纯内存；身份全部派生自 request.context）。

    事件字段：action 固定 ``media.gallery.register``、object_type 固定
    ``gallery.asset``、object_id = sha256、result 固定 success、occurred_at =
    ledger/asset 的同一首次时间；``change_summary`` 只含 product_key 与
    格式/尺寸/字节数等非敏感确定性事实（不含 basename、路径、请求体、凭证或
    媒体内容）。
    """
    return AuditEvent.from_context(
        request.context,
        event_id=_audit_event_id(request.mutation_id),
        action=_AUDIT_ACTION,
        object_type=_AUDIT_OBJECT_TYPE,
        object_id=request.sha256,
        result=AuditResult.SUCCESS,
        change_summary={
            "product_key": request.product_key,
            "image_format": request.image_format,
            "width": request.width,
            "height": request.height,
            "byte_size": request.byte_size,
        },
        reason=None,
        occurred_at=occurred_at,
    )


def _build_identity(request: GalleryRegistrationRequest,
                    fingerprint: str) -> MediaMutationIdentity:
    """从请求构造 ledger 请求身份（审计字段取自 context；action=register、
    object_id=sha256）。"""
    return MediaMutationIdentity.from_context(
        request.context,
        mutation_id=request.mutation_id,
        operation=request.operation,
        action=_REGISTER_ACTION,
        request_fingerprint=fingerprint,
        product_key=request.product_key,
        object_id=request.sha256,
    )


# ---------------------------------------------------------------------------
# SQLiteGalleryMutationSubmitter
# ---------------------------------------------------------------------------


class SQLiteGalleryMutationSubmitter:
    """Gallery 素材登记提交器的 SQLite 实现（runtime 兼容
    ``GalleryMutationSubmitter`` Port）。

    构造显式注入五个依赖（本类不读取环境变量、不解析数据根、不自判授权/运行
    模式、不读取系统默认时钟）：``database``（``SQLiteDatabase``）、``ledger``
    （``SQLiteMediaMutationLedger``）、``gallery``
    （``SQLiteProductGalleryRepository``）、``audit``
    （``SQLiteAuditEventRepository``）与无参 clock callable（返回 timezone-aware
    datetime；首次提交且 resolve miss 后恰调用一次）。每次 ``submit`` 打开独立
    连接，在单个 ``SQLiteDatabase.transaction``（``BEGIN IMMEDIATE``）内完成
    resolve →（首提时）clock → ledger insert → gallery register → audit append，
    正常提交、异常整体回滚；公开错误不回显动态值，``repr`` 恒为
    ``SQLiteGalleryMutationSubmitter(<redacted>)``。
    """

    __slots__ = ("_database", "_ledger", "_gallery", "_audit", "_clock")

    def __init__(
        self,
        database: SQLiteDatabase,
        ledger: SQLiteMediaMutationLedger,
        gallery: SQLiteProductGalleryRepository,
        audit: SQLiteAuditEventRepository,
        clock: object,
    ) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        if not isinstance(ledger, SQLiteMediaMutationLedger):
            raise TypeError("ledger must be a SQLiteMediaMutationLedger instance")
        if not isinstance(gallery, SQLiteProductGalleryRepository):
            raise TypeError(
                "gallery must be a SQLiteProductGalleryRepository instance"
            )
        if not isinstance(audit, SQLiteAuditEventRepository):
            raise TypeError(
                "audit must be a SQLiteAuditEventRepository instance"
            )
        if not callable(clock):
            raise TypeError(
                "clock must be a callable returning a timezone-aware datetime"
            )
        self._database = database
        self._ledger = ledger
        self._gallery = gallery
        self._audit = audit
        self._clock = clock

    # ------------------------------------------------------------ submit

    def submit(self, request: object) -> GalleryRegistrationResult:
        """原子登记一次已校验的 Gallery 素材请求并返回安全结果。

        语义见模块 docstring：单个 ``BEGIN IMMEDIATE`` 内先
        ``ledger.resolve_locked``；命中 COMPLETED 终态即重放（返回账本首次
        ``occurred_at``、``replayed=True``，clock/Gallery/Audit/insert 全零调用；
        NEEDS_REVIEW / 身份违约稳定 fail-closed）；resolve miss 后恰读一次 clock，
        并在同一事务按固定顺序 ``insert_locked`` COMPLETED ledger →
        ``gallery.register_locked`` → ``audit.append_locked``，任一步异常整体回滚。
        本方法不删除 Blob、不自行做 capability/尺寸/维护模式判断。
        """
        request = self._validate_request(request)
        fingerprint = _derive_request_fingerprint(request)
        identity = _build_identity(request, fingerprint)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                resolved = self._ledger.resolve_locked(conn, identity)
                if resolved is not None:
                    return self._replay(request, resolved)
                occurred_at = self._read_clock()
                record = MediaMutationRecord(
                    identity=identity,
                    status=MutationStatus.COMPLETED,
                    needs_review_reason=None,
                    occurred_at=occurred_at,
                )
                self._ledger.insert_locked(conn, record)
                asset = ProductGalleryAsset(
                    product_key=request.product_key,
                    sha256=request.sha256,
                    basename=request.basename,
                    image_format=request.image_format,
                    width=request.width,
                    height=request.height,
                    byte_size=request.byte_size,
                    created_by=request.context.actor,
                    created_at=occurred_at,
                )
                self._gallery.register_locked(conn, asset)
                self._audit.append_locked(
                    conn, _build_audit_event(request, occurred_at)
                )
                return GalleryRegistrationResult(
                    mutation_id=request.mutation_id,
                    product_key=request.product_key,
                    sha256=request.sha256,
                    created_at=occurred_at,
                    replayed=False,
                )
        except CommerceOpsError:
            raise
        except sqlite3.Error as exc:
            # 本层触达的 sqlite3 故障（如事务 BEGIN/COMMIT 失败）：稳定映射。
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 内部

    @staticmethod
    def _validate_request(request: object) -> GalleryRegistrationRequest:
        """submit 的严格 DTO 门禁：类型 + operation 冻结集合（其余字段在 DTO
        构造期已校验；失败稳定、不回显输入值）。"""
        if not isinstance(request, GalleryRegistrationRequest):
            raise _invalid_request()
        if request.operation != GALLERY_REGISTER_OPERATION:
            raise _unsupported_operation()
        return request

    def _replay(self, request: GalleryRegistrationRequest,
                resolved: MediaMutationRecord) -> GalleryRegistrationResult:
        """resolve 命中的幂等重放：只接受 COMPLETED 终态（结果不表达复核状态）。

        返回账本**首次** ``occurred_at`` 与 ``replayed=True``；不读 clock、不触碰
        Gallery/Audit、不新增任何行。``resolve_locked`` 已保证命中行与候选请求
        语义一致（仅 request_id 允许不同，首次 request_id 由 ledger 保留）。
        """
        if resolved.status is not MutationStatus.COMPLETED:
            raise _replay_needs_review()
        return GalleryRegistrationResult(
            mutation_id=request.mutation_id,
            product_key=request.product_key,
            sha256=request.sha256,
            created_at=resolved.occurred_at,
            replayed=True,
        )

    def _read_clock(self) -> datetime:
        """显式时钟读取：非 datetime / naive / 抛错一律稳定 fail-closed。

        返回规范化 UTC 的 timezone-aware datetime（与 ledger/asset/audit 存储
        时间约定一致）。错误不回显底层异常正文。
        """
        try:
            value = self._clock()
        except Exception as exc:  # noqa: BLE001
            raise _clock_error(_REASON_CLOCK_FAILURE) from exc
        if not isinstance(value, datetime):
            raise _clock_error(_REASON_CLOCK_INVALID_TYPE)
        if value.tzinfo is None or value.utcoffset() is None:
            raise _clock_error(_REASON_CLOCK_NAIVE)
        return value.astimezone(timezone.utc)

    def __repr__(self) -> str:
        return _redacted_repr(self)
