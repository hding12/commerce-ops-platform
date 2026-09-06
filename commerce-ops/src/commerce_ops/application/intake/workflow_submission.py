"""``commerce_ops.application.intake.workflow_submission``：Intake 网页提交门面（S3-04B5）。

本模块实现 S3-04 网页入库「检查并入库」的**纯 Application 提交门面**
（plans/2026-09-06-v2-s3-04-web-intake.md §2 步骤 6 与 §6 Web 边界补充合同；
本模块不实现任何 Web 层）。浏览器**不提供内部正式身份**：正式
``mutation_id``、``IntakeIdentityPlan``（product/revision/hero/Style/Variant/
SKU 特征代码映射）与脱敏 ``MediaFact``（媒体内容哈希等）全部由受控
``IntakeSubmissionPreparationPort`` 按 Session 与幂等键给出；本门面把它们装配成
既有 ``IntakeApplyCommand`` 并**恰调用一次**既有 ``IntakeApplyService.execute``
（S3-03D）。本门面是纯编排，**不复制**编译器的正式身份/代码/媒体装配，也不复制
Apply 的媒体预检 / APPLYING 检查点 / executor / recovery / 清理状态机。

公开面（冻结）：

- ``IntakeSubmissionCommand``：不可变严格校验命令。只含 ``session_id`` /
  ``expected_version`` / ``warnings_confirmed`` / ``ExecutionContext`` 与可选
  ``change_reason``；**不接收** mutation/product/revision/hero ID、SKU 特征代码、
  媒体哈希或模型/Profile/Prompt 等模型参数。
- ``PreparedSubmission``：不可变准备结果（``mutation_id`` /
  ``IntakeIdentityPlan`` / 唯一 ``MediaFact`` 列表）；构造即校验类型、唯一性与
  脱敏。
- ``IntakeSubmissionPreparationPort``：受控准备 Port —— ``prepare`` 按
  Session 与幂等键返回 ``PreparedSubmission``。正式身份/媒体事实**只来自本
  Port**，不由 Web 或模型生成；本模块**不实现也不发明**任何准备策略（确定性
  身份、SKU 特征映射、暂存媒体事实的实现与完整 Product Type 装配属后续组合
  任务 S3-04C / 端到端；本模块只冻结消费面）。
- ``IntakeSubmissionService``：``execute(command)`` 提交门面（固定顺序见下）。

固定执行顺序（§6；顺序不可调换，任何前置失败都在 Session IO / Port 调用之前
发生）：

1. 命令形状校验（``command`` 必须为 ``IntakeSubmissionCommand``）。
2. capability ``PRODUCT_WRITE`` 在**任何 IO 前**判定（Viewer 拒绝）。
3. 幂等键存在性在**任何 IO 前**判定（幂等键只取自 ``context.idempotency_key``）。
4. 读取 Session（不存在 → ``NotFoundError``）并核对 ``expected_version``
   （漂移 → ``ConflictError``）——先于准备 Port 失败，零 Port / 零 Apply 调用。
5. ``IntakeSubmissionPreparationPort.prepare`` **恰调用一次**，返回必须为
   ``PreparedSubmission``：返回其它类型 → 稳定 ``ConfigurationError``
   （``preparation_result_invalid``）；Port 抛未知异常 → 稳定脱敏
   ``ConfigurationError``（``preparation_port_failed``，不透传异常正文/repr）；
   已冻结的 ``CommerceOpsError`` 原样透传。
6. 用准备结果构造 ``IntakeApplyCommand``（``session_id`` /
   ``expected_version`` / ``context`` / ``warnings_confirmed`` /
   ``change_reason`` 原样透传；``mutation_id`` / ``identity_plan`` /
   ``media_facts`` 只来自 ``PreparedSubmission``）。
7. ``IntakeApplyService.execute`` **恰调用一次**并把结果**原样返回**；Apply 抛
   出的错误（状态分派 / compile / 媒体 / 维护门禁 / CAS 等全部 S3-03D 语义）
   原样透传，本门面不包装、不复制、不吞并。Apply 服务入口自身会再次执行
   capability / 幂等键 / 维护只读门禁与状态分派，与第 2–3 步叠加不引入任何
   第二套写入语义。

依赖纪律（与同包 apply/compile/review/workflow_* 一致）：

- 只依赖 ``IntakeSessionRepository``（**只读** ``get`` + 版本核对）、受控准备
  Port 与 ``IntakeApplyService`` 最小消费面（结构等价；测试注入同构 fake）；
  **不导入** infrastructure / adapters / product-ingest / web / worker /
  SQLite / 渠道实现，不读取环境变量或数据根，不解析文件 / manifest / 媒体。
- 本门面**不自行生成任何随机 ID**，不分配 product key / revision / hero /
  mutation 身份，不读取媒体内容，不接触 SKU 特征代码、模型参数或 Profile。
- 依赖注入构造即校验（稳定 ``InvalidArgumentError``）；``repr`` 一律
  ``<redacted>``；错误 details 只含稳定 ``field`` / ``reason``，不回显 session
  值、正式身份、媒体哈希或异常正文。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.contracts._tokens import clean_free_text
from commerce_ops.application.contracts.errors import CommerceOpsError

from .apply import IntakeApplyCommand, IntakeApplyResult
from .compile import IntakeIdentityPlan, MediaFact
from .contracts import (
    IntakeSession,
    IntakeSessionRepository,
    _clean_non_negative_int,
    _clean_opaque,
)

__all__ = [
    "IntakeSubmissionCommand",
    "PreparedSubmission",
    "IntakeSubmissionPreparationPort",
    "IntakeSubmissionService",
]

# ---------------------------------------------------------------------------
# 稳定 reason（追加须 Codex 审核；错误不回显业务值）
# ---------------------------------------------------------------------------

#: 命令类型 / 字段形状非法
_REASON_REQUEST_INVALID = "request_invalid"
#: 缺少 product.write 能力（与 apply/executor 门禁同一语义）
_REASON_PRODUCT_WRITE_REQUIRED = "product_write_required"
#: 幂等键缺失（任何 IO 前拒绝）
_REASON_IDEMPOTENCY_KEY_MISSING = "idempotency_key_missing"
#: 依赖注入不满足契约
_REASON_DEPENDENCY_INVALID = "dependency_invalid"
#: Session 不存在
_REASON_SESSION_NOT_FOUND = "session_not_found"
#: 乐观版本漂移（expected_version 与当前存储版本不一致）
_REASON_VERSION_MISMATCH = "version_mismatch"
#: 准备 Port 抛未知异常（不透传异常正文/repr）
_REASON_PREPARATION_PORT_FAILED = "preparation_port_failed"
#: 准备 Port 返回非 PreparedSubmission（Port 违约）
_REASON_PREPARATION_RESULT_INVALID = "preparation_result_invalid"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _config(field: str, reason: str, message: str) -> ConfigurationError:
    """稳定 ConfigurationError（details 只含 field+reason）。"""
    return ConfigurationError(message, details={"field": field, "reason": reason})


def _require_dependency(value: object, protocol: type, field: str) -> None:
    """构造期依赖契约检查（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       f"the service requires a {field} dependency")


# ---------------------------------------------------------------------------
# IntakeSubmissionCommand（浏览器可见的最小提交命令）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class IntakeSubmissionCommand:
    """一次 Intake 提交命令（不可变；构造即校验，fail-closed）。

    只承载浏览器能理解并确认的调度输入：``session_id``（不透明 token）、
    ``expected_version``（调用方读取到的乐观版本，非负整数）、
    ``warnings_confirmed``（Proposal 存在 warnings 时须 True，语义由 Apply
    服务/编译器判定）、``context``（``ExecutionContext``，幂等键只取自
    ``context.idempotency_key``）与可选 ``change_reason``（进 Revision
    metadata）。

    **不接收**正式 mutation/product/revision/hero ID、Style/Variant 映射、
    SKU 特征代码、媒体哈希/内容/路径或任何模型/Profile/Prompt/Adapter 参数
    —— 内部正式身份与媒体事实只来自受控准备 Port。``repr`` 恒
    ``<redacted>``。
    """

    session_id: str
    expected_version: int
    warnings_confirmed: bool
    context: ExecutionContext
    change_reason: str | None = None

    def __init__(
        self,
        *,
        session_id: object,
        expected_version: object,
        warnings_confirmed: object,
        context: object,
        change_reason: object = None,
    ) -> None:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID,
                           "context must be an ExecutionContext")
        if type(warnings_confirmed) is not bool:
            raise _invalid("warnings_confirmed", _REASON_REQUEST_INVALID,
                           "warnings_confirmed must be a boolean")
        object.__setattr__(
            self, "session_id",
            _clean_opaque(session_id, field="session_id"))
        object.__setattr__(
            self, "expected_version",
            _clean_non_negative_int(expected_version, field="expected_version"))
        object.__setattr__(self, "warnings_confirmed", warnings_confirmed)
        object.__setattr__(self, "context", context)
        object.__setattr__(
            self, "change_reason",
            clean_free_text(change_reason, field="change_reason"))

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# PreparedSubmission / 受控准备 Port
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class PreparedSubmission:
    """受控准备的提交结果（不可变；构造即校验类型、唯一性与脱敏，fail-closed）。

    - ``mutation_id``：正式 mutation_id（Apply 编排身份；只来自准备 Port）。
    - ``identity_plan``：``IntakeIdentityPlan``（正式 product/revision/hero 身份
      与 Style/Variant → SKU 特征代码映射）。
    - ``media_facts``：脱敏 ``MediaFact`` 表；media_id **唯一**（重复一律拒绝）。

    构造只做形状/类型/唯一性校验，**不发明任何准备策略**：正式身份、SKU 特征
    映射与暂存媒体事实全部由准备 Port 决定，本对象只是受控结果的不可变载体。
    ``repr`` 恒 ``<redacted>``（不含 mutation_id / 正式身份 / 媒体哈希）。
    """

    mutation_id: str
    identity_plan: IntakeIdentityPlan
    media_facts: tuple[MediaFact, ...]

    def __init__(
        self,
        *,
        mutation_id: object,
        identity_plan: object,
        media_facts: object,
    ) -> None:
        if not isinstance(identity_plan, IntakeIdentityPlan):
            raise _invalid("identity_plan", _REASON_REQUEST_INVALID,
                           "identity_plan must be an IntakeIdentityPlan")
        if isinstance(media_facts, (str, bytes)) \
                or not isinstance(media_facts, (list, tuple)):
            raise _invalid("media_facts", _REASON_REQUEST_INVALID,
                           "media_facts must be an iterable of MediaFact")
        cleaned_facts = tuple(media_facts)
        seen_ids: set[str] = set()
        for index, item in enumerate(cleaned_facts):
            if not isinstance(item, MediaFact):
                raise _invalid(f"media_facts[{index}]", _REASON_REQUEST_INVALID,
                               "media_facts must contain only MediaFact values")
            if item.media_id in seen_ids:
                raise _invalid("media_facts", _REASON_REQUEST_INVALID,
                               "media_facts must not repeat a media id")
            seen_ids.add(item.media_id)
        object.__setattr__(
            self, "mutation_id", _clean_opaque(mutation_id, field="mutation_id"))
        object.__setattr__(self, "identity_plan", identity_plan)
        object.__setattr__(self, "media_facts", cleaned_facts)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@runtime_checkable
class IntakeSubmissionPreparationPort(Protocol):
    """受控准备 Port（S3-04C / 后续组合任务实现；本层只冻结消费面，无实现）。

    ``prepare`` 按已核对版本的 ``IntakeSession`` 与幂等键给出本次提交需要的
    **完整正式身份与媒体事实**：``PreparedSubmission``（``mutation_id`` +
    ``IntakeIdentityPlan`` + 唯一 ``MediaFact`` 列表）。实现负责确定性正式身份、
    SKU 特征映射与暂存媒体事实；**不由 Web 或模型生成**。本服务保证对该 Port
    恰调用一次。
    """

    def prepare(
        self, *, session: IntakeSession, idempotency_key: str,
    ) -> PreparedSubmission:
        """按 Session 与幂等键准备完整提交身份/媒体事实。"""
        ...


@runtime_checkable
class _IntakeApplySurface(Protocol):
    """既有 ``apply.IntakeApplyService.execute`` 的最小消费面（结构等价）。

    真实依赖为 ``apply.IntakeApplyService``（具名导出，其 ``execute`` 天然满足
    本面）；本门面只按本面消费，不复制 Apply 语义。测试注入同构 fake。
    """

    def execute(self, command: IntakeApplyCommand) -> IntakeApplyResult:
        """执行一次已构造的 Intake Apply 命令。"""
        ...


# ---------------------------------------------------------------------------
# IntakeSubmissionService（提交门面）
# ---------------------------------------------------------------------------


class IntakeSubmissionService:
    """Intake 网页提交门面（固定流程见模块 docstring）。

    依赖（全部为 Application Port/服务实例）：

    - ``sessions``：``IntakeSessionRepository``（**只读** ``get`` + 版本核对）。
    - ``preparation``：``IntakeSubmissionPreparationPort``（受控准备；恰一次）。
    - ``apply``：既有 ``IntakeApplyService``（或同构 fake；恰一次，结果原样返回）。

    本服务**不导入**任何基础设施实现，不读取环境变量 / 路径，不解析 manifest /
    媒体，不生成随机 ID，不分配任何正式身份；正式身份/媒体事实只来自受控准备
    Port，模型不参与。
    """

    __slots__ = ("_sessions", "_preparation", "_apply")

    def __init__(
        self,
        *,
        sessions: IntakeSessionRepository,
        preparation: IntakeSubmissionPreparationPort,
        apply: _IntakeApplySurface,
    ) -> None:
        _require_dependency(sessions, IntakeSessionRepository, "sessions")
        _require_dependency(
            preparation, IntakeSubmissionPreparationPort, "preparation")
        _require_dependency(apply, _IntakeApplySurface, "apply")
        self._sessions = sessions
        self._preparation = preparation
        self._apply = apply

    # ------------------------------------------------------------- execute

    def execute(self, command: IntakeSubmissionCommand) -> IntakeApplyResult:
        """执行一次 Intake 提交（固定顺序，见模块 docstring）。

        1. 命令形状校验；
        2. capability ``PRODUCT_WRITE``（任何 IO 前；Viewer 拒绝）；
        3. 幂等键存在性（任何 IO 前）；
        4. 读取 Session 并核对 ``expected_version``（准备 Port 之前失败）；
        5. 受控准备 Port **恰一次**并校验结果为 ``PreparedSubmission``；
        6. 构造 ``IntakeApplyCommand``（正式身份只来自准备结果）；
        7. ``IntakeApplyService.execute`` **恰一次**，结果原样返回。

        Apply 抛出的错误（状态分派 / compile / 媒体 / 维护门禁 / CAS 等）原样
        透传；准备 Port 抛未知异常包装为稳定脱敏 ``ConfigurationError``，
        ``CommerceOpsError`` 原样透传。
        """
        if not isinstance(command, IntakeSubmissionCommand):
            raise _invalid("command", _REASON_REQUEST_INVALID,
                           "command must be an IntakeSubmissionCommand")
        # 2. capability（任何 IO / Port 调用之前）
        self._require_product_write(command.context)
        # 3. 幂等键（任何 IO / Port 调用之前；幂等键只取自 ExecutionContext）
        self._require_idempotency_key(command.context)
        # 4. 读取 Session + 版本核对（先于准备 Port 失败）
        session = self._require_session(command)
        # 5. 受控准备 Port 恰一次（未知异常稳定包装；稳定错误原样透传）
        prepared = self._prepare_once(
            session, command.context.idempotency_key)
        # 6. 构造 IntakeApplyCommand（正式身份/媒体事实只来自准备结果）
        apply_command = self._build_apply_command(command, prepared)
        # 7. Apply 恰一次，结果原样返回
        return self._apply.execute(apply_command)

    # ------------------------------------------------------------ 门禁

    @staticmethod
    def _require_product_write(context: ExecutionContext) -> None:
        """capability PRODUCT_WRITE 在任何 Session IO 前判定（Viewer 拒绝）。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "product.write is required to submit an intake apply",
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    @staticmethod
    def _require_idempotency_key(context: ExecutionContext) -> None:
        """幂等键缺失在任何 IO 前拒绝（幂等键只取自 ExecutionContext）。"""
        if context.idempotency_key is None:
            raise InvalidArgumentError(
                "an intake submission requires an explicit idempotency key",
                details={"field": "idempotency_key",
                         "reason": _REASON_IDEMPOTENCY_KEY_MISSING},
            )

    def _require_session(self, command: IntakeSubmissionCommand) -> IntakeSession:
        """读取 Session 并核对 expected_version（准备 Port 之前失败，零写入）。"""
        session = self._sessions.get(command.session_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id",
                         "reason": _REASON_SESSION_NOT_FOUND},
            )
        if session.version != command.expected_version:
            raise ConflictError(
                "the intake session version drifted from the expected version",
                details={"reason": _REASON_VERSION_MISMATCH},
            )
        return session

    # ------------------------------------------------------------ Ports

    def _prepare_once(
        self,
        session: IntakeSession,
        idempotency_key: str,
    ) -> PreparedSubmission:
        """把本次准备委托给 ``IntakeSubmissionPreparationPort`` **一次**并校验。

        返回非 ``PreparedSubmission`` / Port 抛未知异常 → 稳定脱敏
        ``ConfigurationError``（不透传未知 repr / 异常正文）；已冻结的稳定
        ``CommerceOpsError`` 原样透传。
        """
        try:
            prepared = self._preparation.prepare(
                session=session, idempotency_key=idempotency_key)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise _config("preparation", _REASON_PREPARATION_PORT_FAILED,
                          "the submission preparation port failed") from exc
        if not isinstance(prepared, PreparedSubmission):
            raise _config("preparation", _REASON_PREPARATION_RESULT_INVALID,
                          "the preparation port must return a PreparedSubmission")
        return prepared

    def _build_apply_command(
        self,
        command: IntakeSubmissionCommand,
        prepared: PreparedSubmission,
    ) -> IntakeApplyCommand:
        """构造 ``IntakeApplyCommand``：调度字段原样透传，正式身份/媒体事实只
        来自 ``PreparedSubmission``（构造即再次校验，任一非法稳定失败）。"""
        return IntakeApplyCommand(
            session_id=command.session_id,
            expected_version=command.expected_version,
            mutation_id=prepared.mutation_id,
            context=command.context,
            identity_plan=prepared.identity_plan,
            media_facts=prepared.media_facts,
            warnings_confirmed=command.warnings_confirmed,
            change_reason=command.change_reason,
        )
