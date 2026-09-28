"""Intake 确定性校验组合服务（S3-04；Web「检查并入库」/ 刷新问题码入口）。

本模块在已冻结 S3-03A ``review`` 状态机之上提供**受控的 Application 侧确定性
校验服务**：Web 用 ``IntakeValidationService`` 对一次 Session 刷新 Proposal 级
问题码（errors / warnings），供「检查并入库」展示阻断项与警示。该服务**不在
Web 侧由浏览器提交问题码**，而是服务端可靠地运行一次 Product Type 感知的
``IntakeProposalValidationPort`` 与纯结构诊断 ``review.diagnose_structure``，
再经 ``review.refresh_validation`` 恰好一次 CAS 落库。

职责边界与纪律：

- **不复制状态机**：版本 / Proposal 状态 / 字段清理等语义由 ``review`` /
  ``contracts`` 判定并抛稳定错误；本层只编排一次校验并单次 CAS 持久化，零保存
  转发（校验 / 门禁 / 版本 / 能力失败均在持久化前抛错）。
- **服务端确定性权威**：本服务不接收客户端传入的问题码；errors/warnings 由
  ``IntakeProposalValidationPort``（Product Type 感知确定性校验器）输出 +
  ``review.diagnose_structure`` 结构诊断合并而来。低置信度是**警示**（warnings），
  **不得**被自动提升为 error（阻断 Apply 的 error 由确定性校验 / 结构诊断给出）。
- **验证器 Port 恰好一次**：只调用 ``IntakeProposalValidationPort.validate``
  一次；Port 抛未知异常 → 稳定 ``ConfigurationError``（不透传未知 repr / 异常
  内容）；已冻结的稳定 ``CommerceOpsError`` 原样透传；返回类型非
  ``ValidationFindings`` → 稳定 ``ConfigurationError``。
- **结构问题并入且去重**：``review.diagnose_structure`` 的机器问题码（主图 /
  详情图缺失等，为阻断 error）按确定性顺序并入 errors 并去重（同一 code 多个
  Variant 命中只保留首现）；保证传给 ``review.refresh_validation`` 的
  errors / warnings 有序且不含重复（``ProposalDraft`` 要求有序唯一）。
- **一次 CAS**：``execute`` 在 Session IO 之前判定 ``product.write`` 能力
  （Viewer 拒绝），读取 Session 并核对 ``expected_version``，校验 Proposal 状态
  门禁，随后只调用一次 Port、一次 ``review.refresh_validation``（得到 version+1
  的新 Session），再**只调用一次** ``IntakeSessionRepository.save``（线性化
  CAS）。能力不足 / Session 缺失 / 版本漂移 / 状态门禁失败 / Port 失败 / 校验
  刷新失败一律零保存；并发 CAS 冲突原样抛回（不覆盖并发状态、无重试猜测）。

错误约定：缺 ``product.write`` → ``PermissionDeniedError``；Session 缺失 →
``NotFoundError``；版本漂移 → ``ConflictError``；Proposal 缺失 / 状态不允许 →
``InvalidStateError``；上下文 / 参数形状非法 / 验证器 Port 返回非法类型 →
``InvalidArgumentError`` / ``ConfigurationError``。公开错误 details 只含稳定
``field`` / ``reason``，绝不回显业务值、正文、repr 或路径。

冻结取舍（Codex 验收时可复核）：

- 校验状态门禁沿用 ``review.refresh_validation`` 的可编辑状态
  （``REVIEW`` / ``NEEDS_REGENERATION``）—— 与审核动作白名单
  ``REFRESH_VALIDATION`` 一致；``APPLYING`` / ``APPLIED`` / ``ABANDONED`` /
  ``DRAFT``（无 Proposal 等）一律拒绝。
- errors 合并顺序：先按 ``review.diagnose_structure`` 返回的确定性遍历顺序放置
  结构问题码，再把验证器 Port 的其余 error 追加（去重保留首现），使结构与内容
  两组问题码均保持各自稳定顺序。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.contracts.errors import CommerceOpsError

from . import review
from .contracts import (
    IntakeSession,
    IntakeSessionRepository,
    IntakeSessionStatus,
    _clean_machine,
    _clean_non_negative_int,
    _clean_opaque,
)

__all__ = [
    "ValidationFindings",
    "SkuPreflightDiagnostic",
    "IntakeProposalValidationPort",
    "IntakeValidationService",
]

# ---------------------------------------------------------------------------
# 稳定 reason（本模块私有；追加须 Codex 审核，错误不回显业务值）
# ---------------------------------------------------------------------------

#: 上下文 / 参数形状非法
_REASON_REQUEST_INVALID = "request_invalid"
#: 缺少 product.write 能力（Viewer）
_REASON_PRODUCT_WRITE_REQUIRED = "product_write_required"
#: Session 不存在
_REASON_SESSION_NOT_FOUND = "session_not_found"
#: 乐观版本漂移（expected_version 与当前存储版本不一致）
_REASON_VERSION_MISMATCH = "version_mismatch"
#: Proposal 缺失（无审核稿可校验）
_REASON_NO_PROPOSAL = "no_proposal"
#: Session 状态不允许校验（非可编辑状态）
_REASON_INVALID_STATUS = "invalid_status"
#: 验证器 Port 抛未知异常
_REASON_VALIDATION_PORT_FAILED = "validation_port_failed"
#: 验证器 Port 返回类型非法
_REASON_VALIDATION_RESULT_INVALID = "validation_result_invalid"

#: 可执行校验刷新的状态（与 review.refresh_validation 的可编辑状态一致）。
_VALIDATABLE_STATUSES = frozenset(
    {IntakeSessionStatus.REVIEW, IntakeSessionStatus.NEEDS_REGENERATION}
)


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _config(field: str, reason: str, message: str) -> ConfigurationError:
    """稳定 ConfigurationError（details 只含 field + reason）。"""
    return ConfigurationError(message, details={"field": field, "reason": reason})


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _require_dependency(value: object, protocol: type, field: str) -> None:
    """构造期依赖契约检查（与既有 review/compile/apply 服务一致）。"""
    if not isinstance(value, protocol):
        raise InvalidArgumentError(
            f"{field} does not satisfy the required contract",
            details={"field": field, "reason": _REASON_REQUEST_INVALID},
        )


def _clean_finding_codes(value: object, *, field: str) -> tuple[str, ...]:
    """清洗 / 去重机器问题码列表（保持首次出现顺序）。

    每个码必须是稳定小写机器 token（``contracts`` 的 ``_clean_machine``：非空、
    无空白 / 路径分隔符 / 控制字符）；重复（含 strip 后归一相等）只保留首现，
    返回**有序唯一**元组。``None`` → 空元组；非可迭代 → 稳定拒绝。
    """
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise _invalid(field, _REASON_REQUEST_INVALID, f"{field} must be an iterable of machine tokens")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        token = _clean_machine(item, field=field)  # 非法 token → InvalidArgumentError
        if token not in seen:
            seen.add(token)
            result.append(token)
    return tuple(result)


def _ordered_dedup(values: Iterable[str]) -> tuple[str, ...]:
    """按首次出现顺序去重（保持原相对顺序；等价于 find-first）。"""
    result: list[str] = []
    seen: set[str] = set()
    for token in values:
        if token not in seen:
            seen.add(token)
            result.append(token)
    return tuple(result)


# ---------------------------------------------------------------------------
# ValidationFindings
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ValidationFindings:
    """一次确定性校验的不可变结果：``errors`` / ``warnings`` 机器问题码。

    ``errors``（阻断项）与 ``warnings``（警示）均为**有序唯一**机器问题码元组：
    构造即对每条码做稳定清洗（非空、小写机器 token、无空白 / 路径分隔符 / 控制
    字符）并按首次出现顺序去重；任何非法码 fail-closed（抛稳定错误，不回显输入）。
    ``repr`` 恒为 ``ValidationFindings(<redacted>)``，不泄漏内容。
    """

    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    def __init__(self, *, errors: object = (), warnings: object = ()) -> None:
        object.__setattr__(self, "errors", _clean_finding_codes(errors, field="errors"))
        object.__setattr__(self, "warnings", _clean_finding_codes(warnings, field="warnings"))

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True)
class SkuPreflightDiagnostic:
    """Read-only SKU collision projection for a stable set of Variant IDs."""

    code: str
    variant_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _clean_machine(self.code, field="code"))
        if isinstance(self.variant_ids, (str, bytes)):
            raise InvalidArgumentError(
                "variant_ids must be a sequence of opaque IDs",
                details={"field": "variant_ids", "reason": _REASON_REQUEST_INVALID},
            )
        try:
            ids = tuple(self.variant_ids)
        except TypeError:
            raise InvalidArgumentError(
                "variant_ids must be a sequence of opaque IDs",
                details={"field": "variant_ids", "reason": _REASON_REQUEST_INVALID},
            ) from None
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in ids:
            token = _clean_opaque(item, field="variant_ids")
            if token not in seen:
                seen.add(token)
                cleaned.append(token)
        if len(cleaned) < 2:
            raise InvalidArgumentError(
                "a SKU preflight diagnostic must identify at least two variants",
                details={"field": "variant_ids", "reason": _REASON_REQUEST_INVALID},
            )
        object.__setattr__(self, "variant_ids", tuple(cleaned))

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# IntakeProposalValidationPort
# ---------------------------------------------------------------------------


@runtime_checkable
class IntakeProposalValidationPort(Protocol):
    """Product Type 感知确定性校验器 Port（S3-04；本层无实现）。

    输入一次 ``IntakeSession``，返回 ``ValidationFindings``（errors / warnings
    为机器问题码）。实现负责按 Product Type 判定字段必填、取值合法性等并产出
    稳定问题码；低置信度只作为 warning，绝不作为阻断 error。本层不实现 Product
    Type 细节；生产实现由后续组合任务落地，阶段测试用固定合成实现。
    """

    def validate(self, session: IntakeSession) -> ValidationFindings:
        """对 Session 的当前 Proposal 做确定性校验，返回机器问题码。"""
        ...


# ---------------------------------------------------------------------------
# IntakeValidationService
# ---------------------------------------------------------------------------


class IntakeValidationService:
    """Intake 确定性校验 + 单次 CAS 组合服务。

    依赖：``sessions``（``IntakeSessionRepository``，唯一持久化 Port）与
    ``validator``（``IntakeProposalValidationPort``，Product Type 感知校验器）。

    流程（顺序固定，见模块 docstring）：

    1. 上下文 / ``session_id`` / ``expected_version`` 形状校验（纯参数校验）；
    2. capability ``PRODUCT_WRITE`` 在任何 Session IO 前判定（Viewer 拒绝）；
    3. 读取 Session；不存在 → ``NotFoundError``；
    4. 核对 ``expected_version``（漂移 → ``ConflictError``）；
    5. Proposal / 状态门禁：无 Proposal → ``InvalidStateError``（``no_proposal``）；
       状态非可编辑（REVIEW / NEEDS_REGENERATION）→ ``InvalidStateError``；
    6. 调用 ``validator.validate(session)`` **恰好一次**（未知异常 → 稳定
       ``ConfigurationError``；``CommerceOpsError`` 原样透传）；
    7. 把 ``review.diagnose_structure`` 的问题码按确定性顺序并入 errors 并去重；
    8. 调用 ``review.refresh_validation`` **恰好一次**得到 version+1 的新 Session；
    9. **单次** ``IntakeSessionRepository.save``（线性化 CAS）。

    返回 CAS 持久化后的新 ``IntakeSession``（``version == expected_version+1``），
    供调用方编码 / 渲染刷新后的审核稿。
    """

    __slots__ = ("_sessions", "_validator")

    def __init__(
        self,
        *,
        sessions: IntakeSessionRepository,
        validator: IntakeProposalValidationPort,
    ) -> None:
        _require_dependency(sessions, IntakeSessionRepository, "sessions")
        _require_dependency(validator, IntakeProposalValidationPort, "validator")
        self._sessions = sessions
        self._validator = validator

    def diagnose(
        self, session: object,
    ) -> tuple[SkuPreflightDiagnostic, ...]:
        """Return optional read-only SKU diagnostics for a session Proposal.

        The legacy validation Port contract remains unchanged.  Production
        adapters may expose ``preflight_proposal_sku`` as an additive pure
        helper; test and older fakes without that method simply yield no extra
        diagnostics.  This method performs no repository access, persistence,
        model call, or status transition.
        """
        if not isinstance(session, IntakeSession) or session.proposal is None:
            return ()
        preflight = getattr(self._validator, "preflight_proposal_sku", None)
        if not callable(preflight):
            return ()
        try:
            result = preflight(session.proposal)
            code = getattr(result, "code", None)
            collisions = getattr(result, "collisions", ())
            if not isinstance(code, str) or not isinstance(collisions, Iterable):
                return ()
            diagnostics: list[SkuPreflightDiagnostic] = []
            for collision in collisions:
                variant_ids = getattr(collision, "variant_ids", None)
                try:
                    diagnostics.append(SkuPreflightDiagnostic(
                        code=code, variant_ids=variant_ids))
                except (InvalidArgumentError, TypeError):
                    continue
            return tuple(diagnostics)
        except Exception:  # noqa: BLE001 - optional read-only bridge is fail-closed
            return ()

    def execute(
        self,
        session_id: object,
        expected_version: object,
        context: object,
    ) -> IntakeSession:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, "context must be an ExecutionContext")
        cleaned_id = _clean_opaque(session_id, field="session_id")
        cleaned_version = _clean_non_negative_int(expected_version, field="expected_version")

        # capability PRODUCT_WRITE 在任何 Session IO 前判定（Viewer 不得触发校验写入）。
        self._require_product_write(context)

        session = self._sessions.get(cleaned_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": _REASON_SESSION_NOT_FOUND},
            )
        self._require_version(session, cleaned_version)
        self._require_validation_eligible(session)

        # 验证器 Port 恰好一次（任何失败 / 未知异常在此抛 → 零保存）。
        findings = self._validate_once(session)

        # 结构问题码按确定性顺序并入 errors 并去重；低置信度不自动成为 error。
        proposal = session.proposal
        assert proposal is not None  # _require_validation_eligible 已保证
        structure_codes = tuple(issue.code for issue in review.diagnose_structure(proposal))
        errors = _ordered_dedup((*structure_codes, *findings.errors))
        warnings = _ordered_dedup(findings.warnings)

        # 恰好一次 refresh_validation（version+1；任何状态/结构非法在此抛 → 零保存）。
        updated = review.refresh_validation(session, errors=errors, warnings=warnings)

        # 恰好一次线性化 CAS；冲突（并发版本漂移）原样抛回，不覆盖并发状态。
        self._sessions.save(updated, expected_version=session.version)
        return updated

    @staticmethod
    def _require_product_write(context: ExecutionContext) -> None:
        """capability PRODUCT_WRITE 在任何 Session IO 前判定（Viewer 不得校验写入）。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    @staticmethod
    def _require_version(session: IntakeSession, expected_version: int) -> None:
        """读取即核对 expected_version（漂移即冲突，零保存）。"""
        if session.version != expected_version:
            raise ConflictError(
                "the intake session version drifted from the expected version",
                details={"reason": _REASON_VERSION_MISMATCH},
            )

    @staticmethod
    def _require_validation_eligible(session: IntakeSession) -> None:
        """Proposal / 状态门禁：无 Proposal 或状态非可编辑即拒绝（零保存）。"""
        if session.proposal is None:
            raise InvalidStateError(
                "session has no proposal to validate",
                details={"reason": _REASON_NO_PROPOSAL},
            )
        if session.status not in _VALIDATABLE_STATUSES:
            raise InvalidStateError(
                "validation requires a reviewable proposal (REVIEW or NEEDS_REGENERATION)",
                details={"reason": _REASON_INVALID_STATUS},
            )

    def _validate_once(self, session: IntakeSession) -> ValidationFindings:
        """调用 ``IntakeProposalValidationPort.validate`` **一次**并校验返回值。

        返回非 ``ValidationFindings`` / Port 抛未知异常 → 在任何持久化前以稳定
        ``ConfigurationError`` 失败（不透传未知 repr / 异常内容）；已冻结的稳定
        ``CommerceOpsError`` 原样透传。
        """
        try:
            findings = self._validator.validate(session)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise _config(
                "validator",
                _REASON_VALIDATION_PORT_FAILED,
                "the intake proposal validation port failed",
            ) from exc
        if not isinstance(findings, ValidationFindings):
            raise _config(
                "validator",
                _REASON_VALIDATION_RESULT_INVALID,
                "the intake proposal validation port must return ValidationFindings",
            )
        return findings
