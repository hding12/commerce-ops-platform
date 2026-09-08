"""``commerce_ops.application.media.detail_precondition``：Detail Media Mutation
业务前置检查的**生产实现**（补齐 ``MutationExecutor`` precondition_checker
注入面）。

背景：``DetailMediaService`` 的 ``DetailMutationSubmitter`` 真实对象为通用
``MutationExecutor``，而 ``MutationExecutor`` 构造要求注入业务前置检查
``MutationPreconditionChecker``——该 Port 在 src 长期只有 Protocol、无生产实现
（一直由测试替身注入）。本模块提供该 Port 的 Use Case 专属生产实现：

- ``DetailMediaPreconditionChecker``：无状态、runtime conform
  ``application.mutation.MutationPreconditionChecker``，可直接注入
  ``MutationExecutor(precondition_checker=...)``。

冻结判定（``check(request, latest)``，全部 fail-closed、零副作用、不执行 IO）：

1. **类型面**（防御）：``request`` 必须是 ``MutationRequest``，``latest`` 必须为
   ``RevisionMetadata`` 或 None；任一违约抛稳定错误——检查器绝不因缺属性等裸
   异常泄漏（AttributeError 不是 CommerceOpsError）。
2. **operation 门禁**：只接受冻结 detail media operation
   （``DETAIL_MEDIA_OPERATION == "media.detail.update"``，常量直接复用
   ``detail_service`` 的权威导出，杜绝词表漂移）；其它 operation 一律稳定错误
   （``unsupported_operation``）。本检查器**不以无条件 allow checker 冒充生产
   实现**：非 detail media 请求即使 Revision 链全对也 fail-closed。
3. **持锁重查一致性**：detail media 更新永远扩展既有 Revision
   （``DetailMediaService`` 只构造 ``revision_number = source_revision_number + 1
   >= 2``、``parent_revision_id = source_revision_id`` 的请求），因此持锁重查到的
   latest 必须存在且与请求的 product/父修订链一致：

   - ``latest is None``（商品尚无任何 Revision，或请求试图成为首版）→
     ``ConflictError``（reason ``parent_revision_missing``）；
   - ``latest.product_key != request.snapshot.product_key``（product 漂移）、
     ``latest.revision_id != request.parent_revision_id``（父修订漂移）或
     ``latest.revision_number != request.revision_number - 1``（序号漂移）→
     ``ConflictError``（reason ``revision_chain_mismatch``）。

   reason 词表与 ``executor._require_revision_chain`` 同义复用（消费方错误映射
   一致）：executor 的锁内线性重查是通用防线，本检查器在业务层对同一事实再作
   一次 Use Case 专属判定，两者构成乐观并发防线；本检查器另承担上述 operation
   门禁。

依赖纪律：本模块只用 Python 标准库 + ``application.contracts`` +
``application.mutation.contracts`` + 同子包 ``detail_service`` 的冻结常量；
**不导入** adapters / infrastructure / web / cli / worker / SQLite / 路径 /
环境变量 / ``application.system``，不执行任何 IO、不读取时钟。

错误纪律与 ``detail_service`` 一致：message 为静态文本，details 只含固定
``field``/``reason``，**不回显** mutation_id / product_key / revision id /
revision_number / operation 正文等任何动态值。
"""

from __future__ import annotations

from typing import Final

from commerce_ops.application.contracts import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    RevisionMetadata,
)
from commerce_ops.application.media.detail_service import DETAIL_MEDIA_OPERATION
from commerce_ops.application.mutation.contracts import MutationRequest

__all__ = [
    "DetailMediaPreconditionChecker",
]


# ---------------------------------------------------------------------------
# 冻结常量 / 稳定 reason（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: request 不是 MutationRequest（防御：类型违约）。
_REASON_REQUEST_TYPE: Final[str] = "invalid_type"
#: latest 既非 None 也非 RevisionMetadata（防御：依赖返回违约）。
_REASON_LATEST_TYPE: Final[str] = "latest_invalid"
#: operation 不在冻结集合内（只接受 detail media operation）。
_REASON_UNSUPPORTED_OPERATION: Final[str] = "unsupported_operation"
#: 商品尚无 latest Revision（detail media 更新必须扩展既有修订）。
_REASON_PARENT_REVISION_MISSING: Final[str] = "parent_revision_missing"
#: latest 与请求 product/父修订链不一致（并发/漂移 fail-closed）。
_REASON_REVISION_CHAIN_MISMATCH: Final[str] = "revision_chain_mismatch"

#: 固定公开 message（不含任何用户输入/内容；保持稳定便于消费方匹配）。
_MSG_REQUEST_TYPE: Final[str] = "request must be a validated MutationRequest"
_MSG_LATEST_TYPE: Final[str] = "latest must be a RevisionMetadata or None"
_MSG_UNSUPPORTED_OPERATION: Final[str] = \
    "unsupported detail media precondition operation"
_MSG_PARENT_REVISION_MISSING: Final[str] = \
    "the product has no latest revision; a detail media update requires an " \
    "existing parent revision"
_MSG_REVISION_CHAIN_MISMATCH: Final[str] = \
    "the latest revision does not match the declared parent of this detail " \
    "media update"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# DetailMediaPreconditionChecker
# ---------------------------------------------------------------------------


class DetailMediaPreconditionChecker:
    """``MutationPreconditionChecker`` 的 Detail Media Use Case 生产实现。

    无状态（``__slots__`` 为空、无构造参数）；判定规则见模块 docstring。
    合法请求**零副作用**通过（不调用任何注入对象、不执行 IO、不读时钟）；任一
    不满足抛稳定 ``CommerceOpsError`` 即中止本次提交（零写入）。
    """

    __slots__ = ()

    def check(
        self,
        request: MutationRequest,
        latest: RevisionMetadata | None,
    ) -> None:
        """业务前置检查（锁内、线性 Revision 重查之后、任何持久化之前调用）。

        只接受冻结 detail media operation；并要求持锁重查到的 latest 存在且与
        请求 product/父修订链一致，否则抛稳定 ``CommerceOpsError``。
        """
        if not isinstance(request, MutationRequest):
            raise _invalid("request", _REASON_REQUEST_TYPE, _MSG_REQUEST_TYPE)
        if latest is not None and not isinstance(latest, RevisionMetadata):
            raise InvalidStateError(
                _MSG_LATEST_TYPE,
                details={"field": "latest", "reason": _REASON_LATEST_TYPE},
            )
        if request.operation != DETAIL_MEDIA_OPERATION:
            raise _invalid("operation", _REASON_UNSUPPORTED_OPERATION,
                           _MSG_UNSUPPORTED_OPERATION)
        if latest is None:
            raise ConflictError(
                _MSG_PARENT_REVISION_MISSING,
                details={"reason": _REASON_PARENT_REVISION_MISSING},
            )
        if (
            latest.product_key != request.snapshot.product_key
            or latest.revision_id != request.parent_revision_id
            or latest.revision_number != request.revision_number - 1
        ):
            raise ConflictError(
                _MSG_REVISION_CHAIN_MISMATCH,
                details={"reason": _REASON_REVISION_CHAIN_MISMATCH},
            )
