"""渠道 Application **批量服务**（S6-04B，V2 13.x/12.x；Web/CLI/Worker 唯一消费面）。

在已冻结 S6-01 纯合同（``channel.accounts/plans/listings/submissions/attempts/jobs/
prices/payload/operations``）之上，为 Browser/CLI 冻结**创建持久化 Plan/Submission/
Job** 的命令服务与只读查询服务，并为单 Worker（``commerce_ops.worker``）冻结其唯一
消费的 **Repository Port（``ChannelStore``）** 与维护只读门禁窄 Port
（``ChannelWriteGate``）。边界（本模块 docstring 即契约）：

- **无平台 IO**：Browser/CLI 经本服务只持久化状态与 Job；任何渠道写请求都在
  ``confirm_plan``/``requeue_submission``/``resubmit_submission``/
  ``reconcile_submission`` 时以 **PENDING Job** 表达，**不直接等待**渠道（V2 13.5）。
  Adapter 调用只发生在 Worker（``worker.channel``）执行循环内。
- **Web/CLI/Worker 只经本层**：三个入口从不直接操作 Repository（V2 2.2）。本模块
  **不复制/不重写**任何冻结合同校验；状态迁移全部调用 S6-01 纯方法/``operations``
  动作 helper。
- **依赖只包括**：S6-01 纯合同、既有 ``application.contracts``，以及本模块声明的
  ``ChannelStore``/``ChannelWriteGate``。**不导入** SQLite / Files / FastAPI / Web /
  CLI / Worker / AI / 渠道 Adapter / 锁 / 时钟 / 路径 / 环境变量。
- **能力门禁**（V2 5.2）：查询只读要求 ``read``；草稿/售价要求 Editor
  （``product.write``/``pricing.write``）；确认/取消/重新执行/重提要求 Publisher/
  Admin（``channel.publish``）；UNKNOWN 的**只读对账**要求 Viewer（``channel.sync``）。
- **写纪律**：每个写命令先校验 context 类型 → Capability → 注入维护只读门禁
  （operation token ``channel.write``，维护期由门禁一律拒绝）→ 领域状态/幂等校验
  → **恰一次** store 原子提交。重复点击/重放由**业务身份幂等**保证：同一
  plan_id/submission_id + 同内容 → 返回既有状态（不产生第二个 Job/Submission）；
  内容漂移/身份冲突 → ``ConflictError``。系统**不自动重试**。
- **错误纪律**：公开错误与 repr 永不回显输入值（message 静态、details 只含固定
  field+稳定 reason）；store/依赖返回类型或归属漂移 fail-closed
  （``InvalidStateError``）。

本模块导出：operation token ``CHANNEL_WRITE_OPERATION``；Job type 固定 token
（``channel.publish``/``channel.update``/``channel.reconcile``）；存储与门禁 Port
（``ChannelStore``/``ChannelWriteGate``）；结果 DTO（``PlanConfirmResult`` /
``SubmissionActionResult``）；``ChannelQueryService`` / ``ChannelCommandService``。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from contextlib import contextmanager
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    utc_now,
)
from commerce_ops.application.channel._common import (
    _invalid,
    clean_identity_token,
    clean_required_free_text,
)
from commerce_ops.application.channel.accounts import ChannelAccount
from commerce_ops.application.channel.attempts import AttemptKind, AttemptOutcome
from commerce_ops.application.channel.adapter import AccountCheckResult
from commerce_ops.application.channel.descriptions import (
    JOB_TYPE_DESCRIPTION,
    DescriptionBackfillResult,
    DescriptionPreview,
    build_description_step,
    description_plain_text,
    description_sha256,
    description_source_submission_id,
    description_submission_id,
    is_description_submission,
    is_open_description_step,
    normalize_description_plain_text,
    plan_description_plain_text,
)
from commerce_ops.application.channel.fixed_bundle import BundleComponent, normalize_bundle_components
from commerce_ops.application.channel.jobs import Job, JobStatus
from commerce_ops.application.channel.listings import (
    ChannelListing,
    ListingLifecycleStatus,
    ListingMember,
)
from commerce_ops.application.channel.operations import (
    cancel_listing_plan,
    cancel_submission,
    confirm_listing_plan,
    create_plan_draft,
    create_submission,
    queue_submission,
    resubmit_submission,
    set_channel_price,
    update_plan_draft,
)
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.channel.payload import (
    ComposedPlanPayloads,
    FrozenPayload,
    ListingPayload,
    compose_plan_freeze_document,
    freeze_payload,
)
from commerce_ops.application.channel.plans import (
    ListingContent,
    ListingMode,
    ListingPlan,
    ListingPlanStatus,
    PlanMember,
    parse_listing_mode,
)
from commerce_ops.application.channel.packaging_text import (
    has_packaging_label,
    packaging_description,
    packaging_title,
)
from commerce_ops.application.channel.prices import ChannelPriceRecord
from commerce_ops.application.channel.submissions import (
    Submission,
    SubmissionOperation,
    SubmissionStatus,
    has_ambiguous_latest_send_failure,
)


def _content_for_packaging(content: object, units_per_sale: int) -> ListingContent:
    """Freeze the buyer-facing package facts into the persisted plan projection."""
    if not isinstance(content, ListingContent):
        raise InvalidArgumentError(
            "packaged plans require valid listing content",
            details={"field": "content", "reason": "invalid_content"},
        )
    return dataclasses.replace(
        content,
        title=packaging_title(content.title, units_per_sale),
        description=packaging_description(
            content.description, units_per_sale, max_length=20000
        ),
    )

if TYPE_CHECKING:  # pragma: no cover - 仅供类型标注（future annotations 下不求值）
    from commerce_ops.application.channel.account_management import (
        ChannelAccountUpsertResult,
    )

__all__ = [
    "CHANNEL_WRITE_OPERATION",
    "JOB_TYPE_PUBLISH",
    "JOB_TYPE_UPDATE",
    "JOB_TYPE_RECONCILE",
    "JOB_TYPE_DESCRIPTION",
    "job_type_for_operation",
    "ChannelWriteGate",
    "ChannelStore",
    "ChannelCommandReceiptStore",
    "PlanConfirmResult",
    "SubmissionActionResult",
    "OccupancyEffectKind",
    "SkuOccupancyEffect",
    "ChannelQueryService",
    "ChannelCommandService",
]


class AccountCheckPort(Protocol):
    """可选的账号能力探测窄依赖；旧调用方不注入时保持兼容。"""

    def check(self, account: ChannelAccount) -> AccountCheckResult: ...


class PayloadValidatorPort(Protocol):
    def validate(self, account: ChannelAccount, document: Mapping[str, Any]) -> Mapping[str, Any]: ...


class PackagingSelectionPort(Protocol):
    """Trusted read contract for the current sales-packaging configuration."""

    def list(self, product_key: str, context: object) -> object: ...


class FixedBundleLabelReaderPort(Protocol):
    """Resolve fixed-bundle SKU labels from the exact source Product Revision."""

    def labels(
        self, product_key: str, revision_id: str, internal_skus: Sequence[str],
    ) -> Mapping[str, str]: ...


_FIXED_BUNDLE_COPY_MARKER = "Composición fija seleccionada:"
_FIXED_BUNDLE_COMPONENT_LINE = re.compile(r"- ([1-9][0-9]*) (unidad|unidades): (.+)\.")
_FIXED_BUNDLE_TOTAL_LINE = re.compile(r"Total por venta: Pack de ([1-9][0-9]*) unidades\.")


def _is_fixed_bundle_copy_block(value: str) -> bool:
    lines = value.splitlines()
    if len(lines) < 3 or lines[0] != _FIXED_BUNDLE_COPY_MARKER:
        return False
    total_match = _FIXED_BUNDLE_TOTAL_LINE.fullmatch(lines[-1])
    if total_match is None or int(total_match.group(1)) < 2:
        return False
    total = 0
    for line in lines[1:-1]:
        match = _FIXED_BUNDLE_COMPONENT_LINE.fullmatch(line)
        if match is None:
            return False
        quantity = int(match.group(1))
        expected_unit = "unidad" if quantity == 1 else "unidades"
        if match.group(2) != expected_unit:
            return False
        total += quantity
    return total == int(total_match.group(1))


def _fixed_bundle_copy_block(
    member: PlanMember, labels: Mapping[str, str],
) -> str:
    expected_skus = {component.internal_sku for component in member.components}
    if set(labels) != expected_skus:
        raise InvalidStateError(
            "fixed bundle component labels could not be verified",
            details={"field": "members", "reason": "fixed_bundle_labels_invalid"},
        )
    lines = [_FIXED_BUNDLE_COPY_MARKER]
    for component in member.components:
        label = labels.get(component.internal_sku)
        if (
            not isinstance(label, str) or not label.strip()
            or any(ord(char) < 0x20 and char != "\n" for char in label)
        ):
            raise InvalidStateError(
                "fixed bundle component labels could not be verified",
                details={"field": "members", "reason": "fixed_bundle_labels_invalid"},
            )
        amount = "unidad" if component.quantity == 1 else "unidades"
        lines.append(f"- {component.quantity} {amount}: {label.strip()}.")
    lines.append(f"Total por venta: Pack de {member.units_per_sale} unidades.")
    return "\n".join(lines)


def _strip_fixed_bundle_copy(description: str) -> str:
    marker = f"\n\n{_FIXED_BUNDLE_COPY_MARKER}\n"
    leading_marker = f"{_FIXED_BUNDLE_COPY_MARKER}\n"
    if marker not in description:
        if description.startswith(leading_marker):
            if _is_fixed_bundle_copy_block(description):
                return ""
            raise InvalidArgumentError(
                "fixed bundle composition text must remain a complete final section",
                details={"field": "content", "reason": "fixed_bundle_copy_incomplete"},
            )
        if _FIXED_BUNDLE_COPY_MARKER in description:
            raise InvalidArgumentError(
                "fixed bundle composition text must remain a complete final section",
                details={"field": "content", "reason": "fixed_bundle_copy_incomplete"},
            )
        return description
    base, separator, _generated = description.rpartition(marker)
    generated = f"{_FIXED_BUNDLE_COPY_MARKER}\n{_generated}"
    if (
        not separator or _FIXED_BUNDLE_COPY_MARKER in base
        or not _is_fixed_bundle_copy_block(generated)
    ):
        raise InvalidArgumentError(
            "fixed bundle composition text must remain a complete final section",
            details={"field": "content", "reason": "fixed_bundle_copy_incomplete"},
        )
    return base


def _with_fixed_bundle_copy(
    content: ListingContent, member: PlanMember, labels: Mapping[str, str],
) -> ListingContent:
    # Composition is authoritative in the package snapshot; buyer copy remains
    # explicitly editable and optional, rather than being silently regenerated.
    return _content_for_packaging(content, member.units_per_sale)


def _unit_basis_proven(package: Mapping[str, object], current_revision: object) -> bool:
    evidence = package.get("basis_evidence")
    if (
        not isinstance(current_revision, str)
        or package.get("unit_basis_revision_id") != current_revision
        or not isinstance(evidence, Mapping)
        or evidence.get("product_revision_id") != current_revision
    ):
        return False
    source, basis = evidence.get("source"), evidence.get("basis")
    if source == "product_revision":
        return basis == "units_per_pack=1"
    if source == "user_confirmation":
        return (
            basis == "one inventory unit represents one item"
            and isinstance(evidence.get("actor"), str)
            and bool(evidence.get("actor"))
            and isinstance(evidence.get("confirmed_at"), str)
            and bool(evidence.get("confirmed_at"))
        )
    return False


# ---------------------------------------------------------------------------
# 固定 token（维护只读门禁 / Job type；都不在 MAINTENANCE_READ_ONLY_ALLOWLIST 内）
# ---------------------------------------------------------------------------

#: 渠道全部写命令（草稿/价格/确认/取消/入队/重提/对账）共用的维护门禁 operation token。
CHANNEL_WRITE_OPERATION: Final[str] = "channel.write"
#: 发布 Job type（Submission operation publish → Worker 执行渠道发布）。
JOB_TYPE_PUBLISH: Final[str] = "channel.publish"
#: 更新 Job type（Submission operation update → Worker 执行渠道更新）。
JOB_TYPE_UPDATE: Final[str] = "channel.update"
#: 只读对账 Job type（UNKNOWN → Worker 执行只读渠道查询确认）。
JOB_TYPE_RECONCILE: Final[str] = "channel.reconcile"
JOB_TYPE_FORBIDDEN_DELETE: Final[str] = JOB_TYPE_UPDATE
FORBIDDEN_DELETE_PAYLOAD_SCHEMA: Final[str] = "mercado.forbidden-delete.v1"
PARIS_REVIEW_REPAIR_SCHEMA: Final[str] = "paris.review_resubmit.v1"


def job_type_for_operation(operation: object) -> str:
    """Submission operation → Worker Job type（publish/update；stop 不在本版执行面）。"""
    if isinstance(operation, SubmissionOperation) or (
        isinstance(operation, str) and operation in (
            SubmissionOperation.PUBLISH.value, SubmissionOperation.UPDATE.value
        )
    ):
        resolved = SubmissionOperation(operation) if isinstance(operation, str) else operation
        if resolved is SubmissionOperation.PUBLISH:
            return JOB_TYPE_PUBLISH
        return JOB_TYPE_UPDATE
    raise InvalidArgumentError(
        "no worker job type is defined for this operation yet",
        details={"field": "operation", "reason": "unsupported_operation"},
    )


# ---------------------------------------------------------------------------
# 稳定 reason / 静态 message（追加须 Codex 审核；错误不回显输入值）
# ---------------------------------------------------------------------------

_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
_REASON_READ_REQUIRED: Final[str] = "read_required"
_REASON_PUBLISH_REQUIRED: Final[str] = "channel_publish_required"
_REASON_SYNC_REQUIRED: Final[str] = "channel_sync_required"
_REASON_EDITOR_REQUIRED: Final[str] = "product_write_required"
_REASON_PRICE_EDITOR_REQUIRED: Final[str] = "pricing_write_required"
_REASON_STORE_INVALID: Final[str] = "store_invalid"
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_VIEW_INVALID: Final[str] = "view_invalid"
_REASON_NOT_FOUND: Final[str] = "not_found"
_REASON_PLAN_NOT_DRAFT: Final[str] = "plan_not_draft"
_REASON_PLAN_NOT_CONFIRMED: Final[str] = "plan_not_confirmed"
_REASON_SUBMISSION_NOT_CANCELLABLE: Final[str] = "submission_not_cancellable"
_REASON_SUBMISSION_NOT_REQUEUEABLE: Final[str] = "submission_not_requeueable"
_REASON_SUBMISSION_NOT_RESUBMITTABLE: Final[str] = "submission_not_resubmittable"
_REASON_SUBMISSION_NOT_RECONCILABLE: Final[str] = "submission_not_reconcilable"
_REASON_CONTENT_DRIFT: Final[str] = "content_drift"
_REASON_ACCOUNT_NOT_FOUND: Final[str] = "account_not_found"
_REASON_ACCOUNT_DISABLED: Final[str] = "account_disabled"
_REASON_LISTING_DERIVATION: Final[str] = "listing_key_derivation"
_REASON_PLAN_CANCEL_STATE: Final[str] = "plan_cancel_state"
_REASON_PAYLOAD_INPUT_INVALID: Final[str] = "one_payload_input_expected"
_REASON_PAYLOAD_SET_REQUIRED: Final[str] = "payload_set_required"
_REASON_PAYLOAD_COUNT_MISMATCH: Final[str] = "payload_count_mismatch"
_REASON_PAYLOAD_SKU_MISMATCH: Final[str] = "payload_sku_mismatch"
_REASON_SUBMISSION_PAYLOAD_DRIFT: Final[str] = "submission_payload_drift"
_REASON_SUBMISSION_NOT_DERIVED: Final[str] = "submission_not_derived"
_REASON_LISTING_NOT_DERIVED: Final[str] = "listing_not_derived"
_REASON_DESCRIPTION_STEP_OPEN: Final[str] = "description_step_open"
_REASON_DESCRIPTION_PREVIEW_STALE: Final[str] = "description_preview_stale"
_REASON_DESCRIPTION_ALREADY_APPLIED: Final[str] = "description_already_applied"


_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_READ_CAPABILITY: Final[str] = "actor lacks the read capability"
_MSG_DEPENDENCY_INVALID: Final[str] = (
    "a channel service requires a conforming dependency"
)


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖返回类型/归属/状态违约；只含固定 field+reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _require_dependency(value: object, protocol: type[Protocol], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)


def _derive_listing_keys(plan: ListingPlan) -> tuple[tuple[str, PlanMember | None], ...]:
    """为已确认计划确定性派生 ``(listing_key, 该 Listing 的唯一 member)`` 清单。

    - ``one_listing_with_variations``：单 Listing 承载计划全部 member，派生
      ``(key, None)``（None = 整计划 member 集）。
    - ``one_listing_per_sku``：每 SKU 独立 Listing（键由 (plan_id, internal_sku)
      确定性派生），派生 ``(key, member)``。

    Listing key 只由计划身份派生，保证重放/崩溃收敛产生**同一批** Listing 身份
    （listing_key 一经创建不可复用，见 ``channel.listings``）。派生失败（身份过长
    等）→ 稳定错误，不回显计划内容。
    """
    if not isinstance(plan, ListingPlan):
        raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
    plan_token = clean_identity_token(plan.plan_id, field="plan_id")
    if plan.members[0].packaging_kind == "fixed_bundle":
        member = plan.members[0]
        return ((_derive_listing_token(f"lst-{plan_token}-{member.sale_key}"), member),)
    mode = parse_listing_mode(plan.listing_mode)
    if mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
        return ((_derive_listing_token(f"lst-{plan_token}"), None),)
    derived: list[tuple[str, PlanMember | None]] = []
    for member in plan.members:
        key = _derive_listing_token(f"lst-{plan_token}-{member.internal_sku}")
        derived.append((key, member))
    return tuple(derived)


def _members_for_submission_listing(
    plan: ListingPlan,
    submission: Submission,
    listing: ChannelListing,
) -> tuple[PlanMember, ...] | None:
    """返回一个 Submission 对应 Listing 的计划成员，绑定失败返回 ``None``。

    Listing 是持久化的权威归属。逐 SKU 计划通过 Listing 的唯一成员映射到
    唯一 ``PlanMember``；变体 Listing 则必须包含计划的全部成员。只比较不透明
    身份及成员字段，不从 listing/submission 字符串中解析 SKU。该函数同时复核
    跨层绑定，供 Worker 与 SQLite finalize 共用。
    """
    if not isinstance(plan, ListingPlan):
        return None
    if not isinstance(submission, Submission) or not isinstance(
        listing, ChannelListing
    ):
        return None
    if submission.plan_id != plan.plan_id:
        return None
    if (
        submission.channel is not listing.channel
        or submission.channel_account_key != listing.channel_account_key
        or submission.listing_key != listing.listing_key
        or plan.channel is not listing.channel
        or plan.channel_account_key != listing.channel_account_key
        or plan.product_key != listing.product_key
        or plan.source_revision_id != listing.source_revision_id
        or plan.listing_mode.value != listing.listing_mode
        or listing.created_from_plan_id != plan.plan_id
    ):
        return None
    if plan.members[0].packaging_kind == "fixed_bundle":
        if len(listing.members) != 1:
            return None
        selected = plan.members[0]
        persisted = listing.members[0]
        if (
            persisted.sale_key != selected.sale_key
            or persisted.components != selected.components
            or persisted.packaging_name != selected.packaging_name
            or persisted.packaging_kind != selected.packaging_kind
            or persisted.effective_seller_sku != selected.effective_seller_sku
        ):
            return None
        return (selected,)
    if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
        expected = plan.members
    else:
        # The persisted Listing member is the authority for the per-SKU
        # submission.  Its identity is checked against the plan member below;
        # no SKU is inferred from listing_key or submission_id text.
        if len(listing.members) != 1:
            return None
        selected = next(
            (
                member
                for member in plan.members
                if member.internal_sku == listing.members[0].internal_sku
            ),
            None,
        )
        if selected is None:
            return None
        expected = (selected,)
    expected_by_sku = {member.internal_sku: member for member in expected}
    if len(listing.members) != len(expected) or len(expected_by_sku) != len(expected):
        return None
    for listing_member in listing.members:
        member = expected_by_sku.get(listing_member.internal_sku)
        if member is None:
            return None
        if (
            member.variant_key != listing_member.variant_key
            or member.effective_seller_sku != listing_member.effective_seller_sku
        ):
            return None
    if set(expected_by_sku) != {member.internal_sku for member in listing.members}:
        return None
    return tuple(expected)


def _resolve_at(value: object | None) -> datetime:
    """调用方显式时间；缺省时取当前 UTC（与冻结合同 ``at=None`` 语义一致）。

    服务本身不持有时钟/随机源：调用方（Web/CLI 组合）应显式传时间保证确定性；
    缺省回退只用于便捷调用，时间来源仍是单一时钟读取。
    """
    if value is None:
        from commerce_ops.application.contracts.dto import utc_now

        return utc_now()
    if not isinstance(value, datetime):
        raise _invalid("at", "invalid_type", "at must be an aware datetime")
    return value


def _command_fingerprint(value: object, *, omit: frozenset[str] = frozenset()) -> str:
    """Hash canonical business input; omit caller-selected service clock fields."""
    def normalize(item: object) -> object:
        if item is ...:
            return {"$omitted": True}
        if dataclasses.is_dataclass(item) and not isinstance(item, type):
            return {
                field.name: normalize(getattr(item, field.name))
                for field in dataclasses.fields(item)
                if field.name not in omit
            }
        if isinstance(item, Mapping):
            return {
                str(key): normalize(val)
                for key, val in sorted(item.items(), key=lambda pair: str(pair[0]))
            }
        if isinstance(item, (tuple, list)):
            return [normalize(val) for val in item]
        if isinstance(item, datetime):
            return item.isoformat()
        enum_value = getattr(item, "value", None)
        if isinstance(enum_value, (str, int)):
            return enum_value
        return item

    encoded = json.dumps(
        normalize(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _packaging_selection(
    source: object | None, *, product_key: str, source_revision_id: str,
    context: object, packaging_id: str, packaging_version: int,
    members: Sequence[PlanMember], hero_version_refs: Sequence[str],
) -> Mapping[str, object]:
    """Resolve the current, revision-bound package for a channel plan."""
    if source is None or not callable(getattr(source, "list", None)):
        raise InvalidStateError(
            "sales packaging is unavailable for channel plans",
            details={"field": "packaging_id", "reason": "packaging_source_unavailable"},
        )
    result = source.list(product_key, context)
    if not isinstance(result, Mapping):
        raise InvalidStateError(
            "sales packaging could not be verified",
            details={"field": "packaging_id", "reason": "packaging_source_invalid"},
        )
    items = result.get("items")
    current_revision = result.get("current_product_revision_id")
    blocked_reason = result.get("unit_basis_blocked_reason")
    confirmation_required = result.get(
        "unit_basis_confirmation_required", result.get("base_unit_confirmation_required")
    )
    if (
        not isinstance(items, Sequence) or isinstance(items, (str, bytes))
        or not isinstance(current_revision, str) or current_revision != source_revision_id
        or blocked_reason in {"existing_multi_unit_product", "conflicting_unit_basis"}
        or blocked_reason not in (None, "unit_basis_unknown", "unit_basis_confirmation_required")
        or type(confirmation_required) is not bool
    ):
        raise InvalidStateError(
            "sales packaging must be revalidated against the current product revision",
            details={"field": "packaging_id", "reason": "packaging_revision_stale"},
        )
    matches = [item for item in items if isinstance(item, Mapping) and item.get("packaging_id") == packaging_id]
    if len(matches) != 1:
        raise InvalidStateError(
            "the selected sales packaging does not exist",
            details={"field": "packaging_id", "reason": "packaging_not_found"},
        )
    package = matches[0]
    if members and all(member.packaging_kind == "fixed_bundle" for member in members):
        component_rows = package.get("components")
        hero_sha = package.get("hero_sha256")
        raw_details = package.get("detail_sha256s", ())
        readiness = package.get("publish_readiness")
        if (
            package.get("kind") != "fixed_bundle"
            or package.get("product_key") != product_key
            or package.get("active") is not True
            or type(package.get("version")) is not int or package.get("version") != packaging_version
            or package.get("unit_basis_revision_id") != source_revision_id
            or type(package.get("units_per_sale")) is not int
            or package.get("units_per_sale") != members[0].units_per_sale
            or not isinstance(component_rows, Sequence)
            or isinstance(component_rows, (str, bytes))
            or not isinstance(raw_details, Sequence)
            or isinstance(raw_details, (str, bytes))
            or (hero_sha is not None and (not isinstance(hero_sha, str) or re.fullmatch(r"[0-9a-f]{64}", hero_sha) is None))
            or any(not isinstance(item, str) or re.fullmatch(r"[0-9a-f]{64}", item) is None for item in raw_details)
            or not isinstance(readiness, Mapping)
            or type(readiness.get("ready")) is not bool
            or not isinstance(readiness.get("issues"), Sequence)
            or isinstance(readiness.get("issues"), (str, bytes))
            or bool(hero_version_refs)
        ):
            raise InvalidStateError(
                "the selected fixed bundle does not match this plan",
                details={"field": "packaging_id", "reason": "fixed_bundle_configuration_stale"},
            )
        expected_components = tuple(
            {"internal_sku": item.internal_sku, "quantity": item.quantity}
            for item in members[0].components
        )
        raw_configured_components = tuple(
            dict(item) for item in component_rows if isinstance(item, Mapping)
        )
        try:
            normalized_configured_components = normalize_bundle_components(raw_configured_components)
            configured_components = tuple(
                {"internal_sku": item.internal_sku, "quantity": item.quantity}
                for item in normalized_configured_components
            )
        except InvalidArgumentError:
            configured_components = ()
        if len(raw_configured_components) != len(component_rows):
            configured_components = ()
        issues = readiness.get("issues", ())
        blocking_issues = [
            item for item in issues
            if not isinstance(item, Mapping)
            or item.get("reason") not in {"missing_hero", "missing_detail"}
        ] if isinstance(issues, Sequence) and not isinstance(issues, (str, bytes)) else [None]
        if (
            configured_components != expected_components
            or members[0].packaging_name != package.get("name")
            or (members[0].hero_sha256 is not None and members[0].hero_sha256 != hero_sha)
            or (members[0].detail_sha256s and members[0].detail_sha256s != tuple(raw_details))
            or readiness.get("ready") != (not issues)
            or blocking_issues
        ):
            raise InvalidArgumentError(
                "the fixed bundle selection does not match its saved configuration",
                details={"field": "members", "reason": "fixed_bundle_selection_mismatch"},
            )
        return package
    version, units = package.get("version"), package.get("units_per_sale")
    sku_values = package.get("internal_skus")
    hero_version_id = package.get("hero_version_id")
    valid = (
        package.get("product_key") == product_key
        and package.get("active") is True
        and type(version) is int and version == packaging_version
        and type(units) is int and units >= 2
        and isinstance(sku_values, Sequence) and not isinstance(sku_values, (str, bytes))
        and _unit_basis_proven(package, current_revision)
        and (hero_version_id is None or isinstance(hero_version_id, str))
        and all(type(member.units_per_sale) is int and member.units_per_sale == units for member in members)
        and {member.internal_sku for member in members}.issubset(set(sku_values))
        and tuple(hero_version_refs) == ((hero_version_id,) if hero_version_id else ())
    )
    if not valid:
        raise InvalidStateError(
            "the selected sales packaging no longer matches this plan",
            details={"field": "packaging_id", "reason": "packaging_configuration_stale"},
        )
    all_skus = {
        sku for item in items if isinstance(item, Mapping)
        for sku in item.get("internal_skus", ())
        if isinstance(sku, str)
    }
    package_ids = {
        item.get("packaging_id") for item in items
        if isinstance(item, Mapping) and isinstance(item.get("packaging_id"), str)
    }
    if any(
        _packaging_seller_sku(member.internal_sku, packaging_id) in all_skus
        or sum(
            1 for other_id in package_ids
            if _packaging_seller_sku(member.internal_sku, other_id)
            == _packaging_seller_sku(member.internal_sku, packaging_id)
        ) != 1
        for member in members
    ):
        raise InvalidStateError(
            "the selected sales packaging seller SKU conflicts with another product identity",
            details={"field": "seller_sku", "reason": "packaging_seller_sku_conflict"},
        )
    return package


def _members_for_fixed_bundle(
    members: Sequence[PlanMember], packaging_id: str, packaging_version: int,
    package: Mapping[str, object],
) -> tuple[PlanMember, ...]:
    """Bind user-entered price/quantity to trusted fixed-bundle identity and media."""
    if len(members) != 1 or members[0].packaging_kind != "fixed_bundle":
        raise InvalidArgumentError(
            "a fixed bundle plan must contain exactly one fixed bundle member",
            details={"field": "members", "reason": "fixed_bundle_member_count"},
        )
    member = members[0]
    identity = f"{packaging_id}-v{packaging_version}"
    if member.sale_identity not in (None, identity):
        raise InvalidArgumentError(
            "the fixed bundle sale identity is assigned by its configuration",
            details={"field": "sale_identity", "reason": "fixed_bundle_identity_mismatch"},
        )
    return (replace(
        member,
        sale_identity=identity,
        components=tuple(BundleComponent(row["internal_sku"], row["quantity"])
                         for row in package["components"]),
        packaging_name=package["name"],
        hero_sha256=package.get("hero_sha256"),
        detail_sha256s=tuple(package.get("detail_sha256s", ())),
    ),)


def _packaging_seller_sku(internal_sku: str, packaging_id: str) -> str:
    digest = hashlib.sha256(f"{internal_sku}\0{packaging_id}".encode("utf-8")).hexdigest()[:12].upper()
    return f"{internal_sku[:40]}-PKG{digest}"


def _members_for_packaging(
    members: Sequence[PlanMember], packaging_id: str | None,
) -> tuple[PlanMember, ...]:
    if packaging_id is None:
        return tuple(members)
    result: list[PlanMember] = []
    seller_skus: set[str] = set()
    for member in members:
        seller_sku = _packaging_seller_sku(member.internal_sku, packaging_id)
        if (
            member.seller_sku not in (None, seller_sku)
            or seller_sku in seller_skus
            or seller_sku == member.internal_sku
        ):
            raise InvalidArgumentError(
                "packaging seller SKU conflicts with the selected package",
                details={"field": "seller_sku", "reason": "packaging_seller_sku_conflict"},
            )
        seller_skus.add(seller_sku)
        result.append(replace(member, seller_sku=seller_sku))
    return tuple(result)


def _validate_packaging_payloads(plan: ListingPlan, entries: Sequence[ListingPayload]) -> None:
    if plan.packaging_id is None:
        return
    if plan.channel.value == "paris":
        from .paris_packaging import validate_paris_packaging_payloads
        validate_paris_packaging_payloads(plan, entries)
        return
    if plan.channel.value != "mercado_libre":
        raise InvalidArgumentError(
            "sales packaging is not supported for this channel",
            details={"field": "packaging_id", "reason": "packaging_channel_unsupported"},
        )
    units = plan.members[0].units_per_sale
    expected = {"SALE_FORMAT": "Pack", "UNITS_PER_PACK": str(units)}
    fixed_bundle = plan.members[0].packaging_kind == "fixed_bundle"
    if fixed_bundle and (
        plan.members[0].hero_sha256 is None or not plan.members[0].detail_sha256s
    ):
        raise InvalidArgumentError(
            "fixed bundle publishing requires one hero and at least one detail image",
            details={"field": "media", "reason": "fixed_bundle_media_incomplete"},
        )
    category_check = next(
        (check for check in reversed(plan.validation.checks)
         if check.check == "category_schema"), None,
    )
    if category_check is None or not category_check.ok:
        raise InvalidArgumentError(
            "packaging confirmation requires a successful category check",
            details={"field": "validation", "reason": "checks_failed"},
        )
    supported = set(category_check.supported_packaging_attributes)
    supported_packaging = supported.intersection(expected) if fixed_bundle else supported
    # Description is sent through its separate resource; its immutable plan copy
    # must carry the same presentation as the actual create-item title/family.
    expected_title = packaging_title(plan.content.title, units)
    expected_description = plan.content.description if fixed_bundle else packaging_description(plan.content.description, units, max_length=20000)
    if expected_title != plan.content.title or expected_description != plan.content.description:
        raise InvalidArgumentError(
            "packaging text must match the selected package",
            details={"field": "payloads", "reason": "packaging_text_conflict"},
        )
    for entry in entries:
        document = entry.document
        title = document.get("family_name", document.get("title"))
        if title != expected_title:
            raise InvalidArgumentError(
                "packaging payload title must match the reviewed package text",
                details={"field": "payloads", "reason": "packaging_text_conflict"},
            )
        attributes = document.get("attributes", ())
        if not isinstance(attributes, Sequence) or isinstance(attributes, (str, bytes)):
            raise InvalidArgumentError(
                "packaging payload attributes are invalid",
                details={"field": "payloads", "reason": "packaging_attributes_missing"},
            )
        rows = [row for row in attributes if isinstance(row, Mapping) and row.get("id") in expected]
        values = {row["id"]: row.get("value_name") for row in rows}
        if (len(rows) != len(values) or set(values) != supported_packaging
                or any(values[key] != expected[key] for key in supported_packaging)):
            raise InvalidArgumentError(
                "packaging payload attributes do not match the selected package and category",
                details={"field": "payloads", "reason": "packaging_attributes_mismatch"},
            )


def _derive_listing_token(value: str) -> str:
    try:
        return clean_identity_token(value, field="listing_key")
    except InvalidArgumentError:
        raise _invalid(
            "listing_key",
            _REASON_LISTING_DERIVATION,
            "cannot derive a listing identity from this plan",
        ) from None


def _resolve_confirm_entries(
    plan: ListingPlan,
    *,
    payload_document: object | None,
    payloads: object | None,
) -> tuple[ListingPayload, ...]:
    """把确认请求归一为与派生 Listing 对齐的逐 Listing payload 条目（严格校验）。

    - ``payload_document``（单文档旧调用）只在**单 Listing 语义**下向后兼容：
      派生 Listing 恰好一个时接受为整组（其冻结清单即该文档本身）；多 Listing
      派生（多成员 ``one_listing_per_sku``）传单文档一律 fail-closed —— 绝不把
      单文档复制到多个 Submission。
    - ``payloads``（``ComposedPlanPayloads``）与计划组合严格对应：
      ``one_listing_with_variations`` 必须恰好一项且 ``internal_sku=None``；
      ``one_listing_per_sku`` 必须每个 plan member 恰好一项、``internal_sku``
      精确覆盖成员、顺序按 ``plan.members`` 确定（索引即归属，杜绝跨 SKU 串线）。

    校验失败在**任何 store IO 之前**抛稳定 ``InvalidArgumentError``（不回显内容）。
    """
    if not isinstance(plan, ListingPlan):
        raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
    if (payload_document is None) == (payloads is None):
        raise _invalid(
            "payloads",
            _REASON_PAYLOAD_INPUT_INVALID,
            "confirm requires exactly one of payload_document or payloads",
        )
    derived = _derive_listing_keys(plan)
    if payload_document is not None:
        if len(derived) != 1:
            raise _invalid(
                "payload_document",
                _REASON_PAYLOAD_SET_REQUIRED,
                "a single payload document requires a single-listing plan",
            )
        return (ListingPayload(internal_sku=None, document=payload_document),)
    if not isinstance(payloads, ComposedPlanPayloads):
        raise _invalid(
            "payloads", "invalid_type", "payloads must be a ComposedPlanPayloads"
        )
    items = payloads.items
    if plan.members[0].packaging_kind == "fixed_bundle":
        if len(items) != 1 or items[0].internal_sku is not None:
            raise _invalid(
                "payloads",
                _REASON_PAYLOAD_SKU_MISMATCH,
                "a fixed bundle requires one un-attributed listing payload",
            )
        return items
    mode = parse_listing_mode(plan.listing_mode)
    if mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
        if len(items) != 1:
            raise _invalid(
                "payloads",
                _REASON_PAYLOAD_COUNT_MISMATCH,
                "one_listing_with_variations requires exactly one listing payload",
            )
        if items[0].internal_sku is not None:
            raise _invalid(
                "payloads",
                _REASON_PAYLOAD_SKU_MISMATCH,
                "one_listing_with_variations payload must not carry an internal_sku",
            )
        return items
    # one_listing_per_sku：每 member 恰一项；顺序/归属按 plan.members 精确对齐。
    if len(items) != len(plan.members):
        raise _invalid(
            "payloads",
            _REASON_PAYLOAD_COUNT_MISMATCH,
            "one_listing_per_sku requires exactly one payload per plan member",
        )
    for item, member in zip(items, plan.members):
        if item.internal_sku != member.internal_sku:
            raise _invalid(
                "payloads",
                _REASON_PAYLOAD_SKU_MISMATCH,
                "each payload must be attributed to its member in plan.members order",
            )
    return items


# ---------------------------------------------------------------------------
# 查询/结果 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class PlanConfirmResult:
    """``confirm_plan`` 的结果（不可变）：确认后的计划 + 已持久化 Submission/Job。

    ``submissions``/``jobs`` 为本次确认创建并持久化的行（顺序确定：Listing 派生
    顺序，逐 Listing 一条 QUEUED Submission + 一个 PENDING Job）。重复确认
    （同内容）返回**同一批**身份（幂等，不产生第二个 Job）。
    """

    plan: ListingPlan
    submissions: tuple[Submission, ...]
    jobs: tuple[Job, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.plan, ListingPlan):
            raise _invalid("plan", _REASON_VIEW_INVALID, "result requires a ListingPlan")
        submissions = tuple(self.submissions)
        jobs = tuple(self.jobs)
        if len(submissions) != len(jobs):
            raise _invalid(
                "jobs", _REASON_VIEW_INVALID, "each created submission must carry one job"
            )
        for submission, job in zip(submissions, jobs):
            if not isinstance(submission, Submission) or not isinstance(job, Job):
                raise _invalid("submissions", _REASON_VIEW_INVALID,
                               "result must contain Submission and Job rows")
            if submission.plan_id != self.plan.plan_id:
                raise _invalid("submissions", _REASON_VIEW_INVALID,
                               "every submission must belong to the confirmed plan")
            if job.submission_id != submission.submission_id:
                raise _invalid("jobs", _REASON_VIEW_INVALID,
                               "every job must reference its submission")
        object.__setattr__(self, "submissions", submissions)
        object.__setattr__(self, "jobs", jobs)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, repr=False)
class SubmissionActionResult:
    """Submission 动作（取消/重新检查/重提/对账）的结果（不可变）。

    ``submission`` 为动作后的新 Submission；``jobs`` 为该 Submission 的全部相关
    Job（升序；取消后含被取消的 PENDING Job）。
    """

    submission: Submission
    jobs: tuple[Job, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.submission, Submission):
            raise _invalid("submission", _REASON_VIEW_INVALID,
                           "result requires a Submission")
        jobs = tuple(self.jobs)
        for job in jobs:
            if not isinstance(job, Job):
                raise _invalid("jobs", _REASON_VIEW_INVALID,
                               "jobs must only contain Job rows")
            if job.submission_id != self.submission.submission_id:
                raise _invalid("jobs", _REASON_VIEW_INVALID,
                               "every job must reference the submission")
        object.__setattr__(self, "jobs", jobs)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 维护只读门禁窄 Port
# ---------------------------------------------------------------------------


@runtime_checkable
class ChannelWriteGate(Protocol):
    """维护只读门禁的等价 Port（真实实现 ``application.system.MaintenanceWriteGate``）。

    所有命令服务在**任何 Repository IO 之前**实时调用
    ``require_write_allowed(context, operation)``；``maintenance_read_only`` 模式下
    非 allowlist 操作抛稳定 ``PermissionDeniedError``（本服务 operation token
    ``channel.write`` 不在维护只读 allowlist 内，维护期间一律被门禁拒绝）。门禁只
    解除维护状态，Capability 授权由本服务负责。
    """

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        """判定当前持久运行模式是否允许该写操作；不允许抛稳定错误。"""


# ---------------------------------------------------------------------------
# 占用写回批次 DTO（finalize 的原子参数；S6-04A SQLite 实现据此单事务落库）
# ---------------------------------------------------------------------------


class OccupancyEffectKind(StrEnum):
    """一次 SKU 占用效果的**稳定语义 token**（只增不改，新增须 Codex 审核）。

    - ``confirm``：渠道明确成功 → 为该 (SKU, 账号) **增加**确认占用
      （``base_units`` 基础件；实现以乐观 CAS 复核 confirmed+unknown ≤ 总库存）。
    - ``mark_unknown``：结果不确定 → 为该 (SKU, 账号) 增加**安全未知占用**
      （不可自动释放，只能经显式 reconcile 转移；同样过容量 CAS）。
    - ``confirm_unknown``：对账确认渠道目标存在 → 把既有**未知占用转移到确认
      占用**（要求既有 unknown ≥ ``base_units``，否则 ``InvalidStateError``，
      reason ``exposure_mismatch``）。
    """

    CONFIRM = "confirm"
    MARK_UNKNOWN = "mark_unknown"
    CONFIRM_UNKNOWN = "confirm_unknown"
    RESERVE = "reserve"
    RELEASE_NO_SIDE_EFFECT = "release_no_side_effect"
    RELEASE_CONFIRMED_DELETE = "release_confirmed_delete"


@dataclass(frozen=True, slots=True, repr=False)
class SkuOccupancyEffect:
    """一条 SKU 占用效果（不可变；构造即校验；``base_units`` 为**基础件数**）。

    ``internal_sku``/``channel_account_key`` 为不透明身份 token；``base_units``
    必须为正整数（计划内用户确认件数，见 ``PlanMember.required_base_units``）；
    ``kind`` 为冻结 ``OccupancyEffectKind`` token。整批效果随
    ``ChannelStore.finalize_execution`` 与 Submission/Job/Listing/Attempt **同一
    原子事务**提交，禁止在 finalize 之外产生任何占用写副作用。
    """

    internal_sku: str
    channel_account_key: str
    base_units: int
    kind: OccupancyEffectKind

    def __post_init__(self) -> None:
        sku = clean_identity_token(self.internal_sku, field="internal_sku")
        account = clean_identity_token(self.channel_account_key, field="channel_account_key")
        from commerce_ops.application.channel._common import validate_positive_int

        units = validate_positive_int(self.base_units, field="base_units")
        if not isinstance(self.kind, OccupancyEffectKind):
            if isinstance(self.kind, str):
                try:
                    kind = OccupancyEffectKind(self.kind)
                except ValueError:
                    raise _invalid("kind", "unknown_kind", "unknown occupancy effect kind") from None
            else:
                raise _invalid("kind", "invalid_type", "kind must be an OccupancyEffectKind")
        else:
            kind = self.kind
        object.__setattr__(self, "internal_sku", sku)
        object.__setattr__(self, "channel_account_key", account)
        object.__setattr__(self, "base_units", units)
        object.__setattr__(self, "kind", kind)

    def __repr__(self) -> str:
        return (
            f"SkuOccupancyEffect(sku=<redacted>, account=<redacted>, "
            f"base_units={self.base_units}, kind={self.kind.value})"
        )


def _checked_occupancy_effects(value: object) -> tuple[SkuOccupancyEffect, ...]:
    """防御归一占用效果批次：拒绝文本/重复身份/坏类型（fail-closed，值不回显）。"""
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise _invalid("occupancy_effects", "invalid_type",
                       "occupancy_effects must be a sequence of SkuOccupancyEffect")
    items = tuple(value)
    seen: set[tuple[str, str, OccupancyEffectKind]] = set()
    for item in items:
        if not isinstance(item, SkuOccupancyEffect):
            raise _invalid("occupancy_effects", "invalid_effect",
                           "occupancy_effects must only contain SkuOccupancyEffect")
        key = (item.internal_sku, item.channel_account_key, item.kind)
        if key in seen:
            raise _invalid("occupancy_effects", "duplicate_effect",
                           "an effect must be unique per (sku, account, kind)")
        seen.add(key)
    return items


# ---------------------------------------------------------------------------
# 存储 Port（S6-04 Repository/Infrastructure 阶段实现；本模块只依赖 Protocol）
# ---------------------------------------------------------------------------


@runtime_checkable
class ChannelStore(Protocol):
    """渠道 Plan/Listing/Submission/Job/售价/账号的**窄 Repository Port**。

    实现层（后续 Infrastructure 统一 SQLite Repository）必须满足：

    - **读取顺序确定性**：所有 ``list_*`` 按 ``created_at`` 升序、同刻按身份升序。
    - **身份唯一、不可覆盖**：plan_id / (channel_account_key, listing_key) /
      submission_id / job_id 唯一；售价历史**追加式**（无 update/delete）。
    - **单方法原子 + 幂等重放**：相同身份 + 相同内容重放返回成功不重复写；同身份
      内容漂移 → ``ConflictError``。带 ``expected_*`` 参数的方法以持久行状态做
      乐观 CAS：当前行与期望不一致 → ``ConflictError``（reason ``stale_write``），
      防跨进程覆盖（如 Worker 领取后 Web 取消 → CAS 拒绝）。
    - ``claim_job``/``claim_send``/``block_before_send``/``finalize_execution`` 把
      相关行在**同一原子事务**内落库，并以行状态做并发锚点（领取后 Job 必须已
      RUNNING、Submission 必须已 SENDING；终态落库时当前 Job 必须仍 RUNNING），
      保证 Worker 崩溃后由恢复路径唯一判定、不把不确定写重放。
    - **占用写唯一入口 = ``finalize_execution`` 的 ``occupancy_effects`` 批次**：
      该批次（见 ``SkuOccupancyEffect``/``OccupancyEffectKind``）与
      Submission/Job/Listing/Attempt 终态在**同一事务内全有或全无**提交，任何
      SKU 的容量/暴露量校验失败（乐观 CAS 复核 confirmed+unknown ≤ 总库存、
      ``confirm_unknown`` 要求既有 unknown ≥ base_units）→ 整个 finalize 回滚、
      零部分占用；实现禁止在 finalize 之外接收/应用占用写，也不得用补偿写或
      吞异常伪装原子性。实现侧占用行与 ``InventoryAvailabilityPort`` 绑定为同一
      SKU 台账（只读查询见 channel.inventory_port）。
    - Port 不暴露 SQL/行锁细节（V2 2.2）；任何键一律当不透明 token，不当路径解析。
    """

    # -- 账号/只读查询 ------------------------------------------------
    def list_accounts(self) -> Sequence[ChannelAccount]:
        """全部渠道账号（channel 升序、同渠道 account_key 升序，确定性）。"""

    def get_account(self, channel_account_key: str) -> ChannelAccount | None:
        """按 channel_account_key 精确返回账号；不存在返回 None。"""

    def get_plan(self, plan_id: str) -> ListingPlan | None:
        """按 plan_id 精确返回 Listing Plan；不存在返回 None。"""

    def list_plans_for_account(self, channel_account_key: str) -> Sequence[ListingPlan]:
        """该账号全部 Plan（created_at 升序、同刻 plan_id 升序）。"""

    def get_listing(self, channel_account_key: str, listing_key: str) -> ChannelListing | None:
        """按 (channel_account_key, listing_key) 精确返回 Listing；不存在返回 None。"""

    def list_listings_for_account(self, channel_account_key: str) -> Sequence[ChannelListing]:
        """该账号全部 Listing（created_at 升序、同刻 listing_key 升序）。"""

    def list_listings_for_plan(self, plan_id: str) -> Sequence[ChannelListing]:
        """来源计划为该 plan_id 的全部 Listing（created_at 升序）。"""

    def get_submission(self, submission_id: str) -> Submission | None:
        """按 submission_id 精确返回 Submission；不存在返回 None。"""

    def list_submissions_for_account(self, channel_account_key: str) -> Sequence[Submission]:
        """该账号全部 Submission（created_at 升序、同刻 submission_id 升序）。"""

    def list_submissions_for_plan(self, plan_id: str) -> Sequence[Submission]:
        """来源计划为该 plan_id 的全部 Submission（created_at 升序）。"""

    def list_submissions_for_listing(
        self, channel_account_key: str, listing_key: str
    ) -> Sequence[Submission]:
        """指向该 Listing 的全部 Submission（created_at 升序）。"""

    def list_jobs_for_submission(self, submission_id: str) -> Sequence[Job]:
        """该 Submission 的全部 Job（created_at 升序、同刻 job_id 升序）。"""

    def list_jobs_for_account(self, channel_account_key: str) -> Sequence[Job]:
        """该账号全部 Job（created_at 升序；用于账号页 Job 聚合）。"""

    def get_job(self, job_id: str) -> Job | None:
        """按 job_id 精确返回 Job；不存在返回 None。"""

    def list_price_records(
        self, channel_account_key: str, internal_sku: str, packaging_id: str | None = None
    ) -> Sequence[ChannelPriceRecord]:
        """该 (账号, SKU) 的全部售价记录（occurred_at 升序；追加式历史）。"""

    def list_prices_for_account(
        self, channel_account_key: str
    ) -> Sequence[ChannelPriceRecord]:
        """该账号的**全部**售价记录（追加式；occurred_at 升序、同刻 internal_sku
        升序、同 (账号, SKU) 按 price_record_seq 升序，稳定排序；供账号页售价历史
        聚合，不做跨 SKU 去重、不修改单 SKU 历史语义）。"""

    def next_pending_job(self) -> Job | None:
        """返回最早的 PENDING Job（created_at 升序、同刻 job_id 升序；只读扫描）。

        领取采用 claim CAS（见 ``claim_job``/``claim_send``）；本方法不改变状态。
        """

    def list_running_jobs(self) -> Sequence[Job]:
        """全部 RUNNING Job（created_at 升序、同刻 job_id 升序；启动恢复扫描用）。

        单 Worker 正常情况下至多一条 RUNNING；进程中断遗留的运行中 Job 由
        ``worker.channel.ChannelWorker.recover`` 消费。
        """

    # -- 实体写（幂等/CAS 语义见类 docstring） ------------------------
    def save_account(self, account: ChannelAccount) -> None:
        """创建/更新渠道账号（同 channel_account_key + 同内容幂等；漂移冲突）。"""

    def save_plan(
        self, plan: ListingPlan, *, expected_status: ListingPlanStatus | None = None,
        size_grid_guard: object | None = None,
    ) -> None:
        """创建/更新 Plan；expected_status 非 None 时对当前行状态做乐观 CAS。"""

    def delete_draft_plan(self, plan_id: str) -> None:
        """删除 DRAFT 计划记录（幂等：不存在视为已删除）。"""

    def save_listing(self, listing: ChannelListing) -> None:
        """创建/更新 Listing（external id 回填覆盖由领域层先校验不可覆盖）。"""

    def save_submission(
        self, submission: Submission, *, expected_status: SubmissionStatus | None = None
    ) -> None:
        """创建/更新 Submission（attempts 追加式；expected_status 为乐观 CAS）。"""

    def append_price_record(self, record: ChannelPriceRecord) -> None:
        """追加一条售价历史（逐字节相同记录重放幂等；其余一律追加）。"""

    def create_job(self, job: Job) -> None:
        """创建 Job（job_id 幂等）；同一 Submission 已存在 PENDING/RUNNING Job 时
        拒绝新 Job（``ConflictError``，防重复发送）。"""

    def save_job(self, job: Job, *, expected_status: JobStatus | None = None) -> None:
        """更新 Job（expected_status 为乐观 CAS）。"""

    # -- Worker 原子领取 / 执行落库 ------------------------------------
    def claim_job(self, job: Job) -> None:
        """原子领取：当前 Job 必须 PENDING → 持久化为 RUNNING（CAS；冲突拒绝）。"""

    def claim_send(self, job: Job, submission: Submission) -> None:
        """原子领取并标记发送：Job PENDING→RUNNING 且 Submission QUEUED→SENDING
        在同一事务持久化（任一当前状态不匹配 → ConflictError）。"""

    def block_before_send(
        self,
        job: Job,
        submission: Submission,
        plan: ListingPlan | None = None,
    ) -> None:
        """发送前门禁失败落库：Submission → BLOCKED、其 PENDING Job → CANCELED
        （可选 plan 变化同事务）。CAS：当前 Job 必须 PENDING、当前 Submission 必须
        QUEUED/CONFIRMED。"""

    def finalize_execution(
        self,
        submission: Submission,
        job: Job,
        *,
        plan: ListingPlan | None = None,
        listing: ChannelListing | None = None,
        occupancy_effects: Sequence[SkuOccupancyEffect] = (),
        description_submission: Submission | None = None,
        description_job: Job | None = None,
    ) -> None:
        """执行终态**原子落库**（finalize 唯一入口；占用写唯一入口）。

        Submission/Job 终态（含追加 Attempt）与可选的 plan/listing 变化以及
        ``occupancy_effects`` 占用批次在**同一事务内全有或全无**提交；CAS：
        当前 Job 必须 RUNNING（终态/恢复唯一判定）、当前 Submission 必须处于
        执行中状态（SENDING / RECONCILING）。任一 SKU 占用校验失败 → 整体回滚、
        零部分占用（不允许在调用前产生任何占用写副作用）。

        ``description_submission``/``description_job``（可选，成对出现）：publish
        成功时在**同一事务**内额外植入的独立描述写步骤。描述步骤插入失败
        **不得**回滚 item 创建/外部 ID/占用——实现必须用保存点隔离该插入，
        失败时仅跳过描述步骤（由显式补齐入口恢复）。
        """

    def create_description_step(self, submission: Submission, job: Job) -> None:
        """原子创建**显式补齐**的独立描述步骤（Submission + Job 同事务）。

        身份：``submission.submission_id`` 不得已存在；``job`` 必须引用该
        submission 且 pending。同身份幂等重放返回成功；内容漂移 →
        ``ConflictError``。本方法只写描述步骤记录，**不**产生占用、不修改
        Listing/价格/图片。"""


@runtime_checkable
class ChannelCommandReceiptStore(Protocol):
    """请求 receipt 扩展 Port；业务行与 receipt 必须由实现一次原子提交。"""

    def get_plan_command_replay(self, actor: str, operation: str, key: str,
                                fingerprint: str) -> ListingPlan | None: ...
    def get_price_command_replay(self, actor: str, operation: str, key: str,
                                 fingerprint: str) -> ChannelPriceRecord | None: ...
    def create_plan_command(self, plan: ListingPlan, actor: str, operation: str,
                            key: str, fingerprint: str, *,
                            size_grid_guard: object | None = None) -> ListingPlan: ...
    def update_plan_command(self, previous: ListingPlan, current: ListingPlan,
                            actor: str, operation: str, key: str,
                            fingerprint: str, *,
                            size_grid_guard: object | None = None) -> ListingPlan: ...
    def append_price_command(self, record: ChannelPriceRecord, actor: str,
                             operation: str, key: str,
                             fingerprint: str) -> ChannelPriceRecord: ...


def _require_command_receipt_store(store: object) -> ChannelCommandReceiptStore:
    methods = (
        "get_plan_command_replay", "get_price_command_replay", "create_plan_command",
        "update_plan_command", "append_price_command",
    )
    if not isinstance(store, ChannelCommandReceiptStore) or any(
        not callable(getattr(store, method, None)) for method in methods
    ):
        raise InvalidStateError(
            "channel command idempotency is unavailable",
            details={"reason": "idempotency_unavailable"},
        )
    return store


# ---------------------------------------------------------------------------
# 只读查询服务
# ---------------------------------------------------------------------------


class ChannelQueryService:
    """渠道只读查询服务（``Capability.READ``，Viewer 可调用；无写方法）。

    依赖注入最小 Port：``store``（ChannelStore）。所有读取都在调用时刻重新读取；
    存储返回逐项核验（坏类型/身份漂移 → 固定 ``InvalidStateError``，fail-closed）。
    本服务**不调用 Adapter、不做任何平台 IO**——实时渠道查询由 Worker（对账 Job）
    与后续 Web 组合在各自边界内执行，本服务只提供本地持久状态的确定性读面。
    """

    __slots__ = ("_store", "_binding_resolver", "_snapshots")

    def listing_observations(self, ctx, account, rows):
        from .listing_monitor import observations
        if self._snapshots is None or not ctx.has_capability(Capability.CHANNEL_SYNC):
            return {}
        return observations(ctx, account, rows, self._snapshots, _resolve_at(None))

    def __init__(self, *, store: ChannelStore, binding_resolver: object | None = None, snapshots=None) -> None:
        self._snapshots = snapshots
        _require_dependency(store, ChannelStore, "store")
        self._store = store
        if binding_resolver is None:
            binding_resolver = getattr(store, "listing_binding_resolver", None)
        if binding_resolver is not None and (
            not callable(getattr(binding_resolver, "list_for_product", None))
            or not callable(getattr(binding_resolver, "canonical_product_key", None))
        ):
            raise _invalid("binding_resolver", "dependency_invalid", "listing binding resolver is invalid")
        self._binding_resolver = binding_resolver

    @staticmethod
    def _require_read(context: object) -> ExecutionContext:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                _MSG_READ_CAPABILITY, details={"reason": _REASON_READ_REQUIRED}
            )
        return context

    def list_accounts(self, context: object) -> tuple[ChannelAccount, ...]:
        """全部渠道账号（存储顺序；Viewer 只读可调用）。"""
        self._require_read(context)
        return _checked_tuple(self._store.list_accounts(), ChannelAccount, "account")

    def catalog_publication_summary(self, context: object) -> dict[str, object]:
        self._require_read(context)
        reader=getattr(self._store,"catalog_publication_summary_rows",None)
        if not callable(reader):
            raise InvalidStateError("catalog publication summary is unavailable", details={"reason":"store_invalid"})
        from .catalog_publications import summarize_publications
        return summarize_publications(reader())

    def list_listings_for_product(
        self, context: object, product_key: object
    ) -> tuple[ChannelListing, ...]:
        """按商品聚合全部本地 Listing（只读，不触发渠道查询）。

        按当前商品与绑定来源筛选，仍校验原始刊登和成员身份。
        """
        self._require_read(context)
        product = clean_identity_token(product_key, field="product_key")
        canonical = product
        binding_rows: tuple[dict[str, object], ...] = ()
        if self._binding_resolver is not None:
            try:
                canonical_value = self._binding_resolver.canonical_product_key(product)
            except Exception:
                raise _state("binding_resolver", "binding_unavailable",
                             "the effective product identity is unavailable") from None
            canonical = clean_identity_token(canonical_value, field="canonical_product_key")
            binding_rows = self.effective_listing_bindings(context, canonical)
        by_listing: dict[tuple[str, str], list[dict[str, object]]] = {}
        for binding in binding_rows:
            by_listing.setdefault((str(binding["channel_account_key"]),
                                   str(binding["listing_key"])), []).append(binding)
        accounts = _checked_tuple(self._store.list_accounts(), ChannelAccount, "account")
        rows: list[ChannelListing] = []
        for account in accounts:
            key = account.channel_account_key
            if callable(getattr(self._store, "list_listings_for_account_product", None)):
                sources = {canonical}
                sources.update(b["origin_product_key"] for b in binding_rows if b["channel_account_key"] == key)
                account_rows = tuple(row for source in sorted(sources)
                                     for row in self.list_listings_for_account_product(context, key, source))
            else:
                account_rows = _checked_tuple(self._store.list_listings_for_account(key), ChannelListing, "listing")
            for row in account_rows:
                if row.channel_account_key != account.channel_account_key:
                    raise _state("store", _REASON_STORE_INVALID,
                                 "the store returned a listing for another account")
                listing_bindings = by_listing.get((account.channel_account_key, row.listing_key), ())
                if listing_bindings and any(binding["origin_product_key"] != row.product_key
                                            or binding["target_product_key"] != canonical
                                            or not any(member.member_key == binding["member_key"]
                                                       and member.product_key == row.product_key
                                                       for member in row.members)
                                            for binding in listing_bindings):
                    raise _state("binding_resolver", "binding_identity_mismatch",
                                 "an effective listing binding does not match its source listing")
                if row.product_key == canonical or listing_bindings:
                    rows.append(row)
        rows.sort(key=lambda row: (row.created_at, row.listing_key))
        return tuple(rows)

    def effective_listing_bindings(
        self, context: object, product_key: object,
    ) -> tuple[dict[str, object], ...]:
        """Return current member bindings with both source and effective identities.

        Listing and Plan domain objects remain unchanged; callers can attach these
        projections to a product card without rewriting historical identities.
        """
        self._require_read(context)
        product = clean_identity_token(product_key, field="product_key")
        resolver = self._binding_resolver
        if resolver is None:
            return ()
        try:
            canonical = clean_identity_token(
                resolver.canonical_product_key(product), field="canonical_product_key"
            )
            values = resolver.list_for_product(canonical, as_of=utc_now())
        except Exception:
            raise _state("binding_resolver", "binding_unavailable",
                         "effective listing bindings are unavailable") from None
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
            raise _state("binding_resolver", "binding_store_invalid",
                         "the binding resolver returned invalid rows")
        result: list[dict[str, object]] = []
        seen: set[tuple[str, str, str]] = set()
        for value in values:
            account = getattr(value, "channel_account_key", None)
            listing = getattr(value, "listing_key", None)
            member = getattr(value, "member_key", None)
            origin = getattr(value, "source_product_key", None)
            target = getattr(value, "target_product_key", None)
            version_id = getattr(value, "binding_version_id", None)
            effective_at = getattr(value, "effective_at", None)
            source_units = getattr(value, "source_units_per_sale", None)
            target_units = getattr(value, "target_units_per_sale", None)
            package_version = getattr(value, "target_packaging_version", None)
            source_variant = getattr(value, "source_variant_key", None)
            source_sku = getattr(value, "source_internal_sku", None)
            source_plan = getattr(value, "source_plan_id", None)
            source_snapshot = getattr(value, "source_snapshot_seq", None)
            target_variant = getattr(value, "target_variant_key", None)
            target_sku = getattr(value, "target_internal_sku", None)
            target_package = getattr(value, "target_packaging_id", None)
            remote_units = getattr(value, "remote_units_per_sale", None)
            target_kind = getattr(value, "target_kind", "uniform")
            components = getattr(value, "components", ())
            identity = (account, listing, member)
            target_identity_valid = (
                target_kind == "fixed_bundle"
                and target_sku is None and target_variant is None
                and isinstance(components, tuple) and bool(components)
                and all(isinstance(pair, tuple) and len(pair) == 2
                        and isinstance(pair[0], str) and pair[0]
                        and isinstance(pair[1], int) and not isinstance(pair[1], bool) and pair[1] > 0
                        for pair in components)
            ) or (
                target_kind in {"single", "uniform"}
                and isinstance(target_sku, str) and bool(target_sku.strip())
                and isinstance(target_variant, str) and bool(target_variant.strip())
                and (target_package is None or isinstance(target_package, str))
            )
            if (any(not isinstance(item, str) or not item.strip() for item in identity)
                    or not isinstance(origin, str) or not origin.strip()
                    or target != canonical or not isinstance(version_id, str) or not version_id.strip()
                    or not isinstance(effective_at, datetime) or effective_at.tzinfo is None
                    or effective_at.utcoffset() is None or effective_at > utc_now()
                    or isinstance(source_units, bool) or not isinstance(source_units, int) or source_units < 1
                    or not isinstance(source_variant, str) or not source_variant.strip()
                    or not isinstance(source_sku, str) or not source_sku.strip()
                    or not isinstance(source_plan, str) or not source_plan.strip()
                    or isinstance(source_snapshot, bool) or not isinstance(source_snapshot, int) or source_snapshot < 1
                    or isinstance(target_units, bool) or not isinstance(target_units, int) or target_units < 1
                    or (target_kind != "single" and
                        (isinstance(package_version, bool) or not isinstance(package_version, int) or package_version < 1))
                    or not target_identity_valid
                    or (target_kind == "fixed_bundle" and
                        (not isinstance(target_package, str) or not target_package.strip()))
                    or (remote_units is not None and
                        (isinstance(remote_units, bool) or not isinstance(remote_units, int) or remote_units < 1))):
                raise _state("binding_resolver", "binding_store_invalid",
                             "the binding resolver returned an invalid binding")
            if identity in seen:
                raise _state("binding_resolver", "binding_ambiguous",
                             "multiple effective bindings exist for one listing member")
            seen.add(identity)
            result.append({
                "binding_version_id": version_id,
                "effective_at": effective_at.isoformat(),
                "channel_account_key": account,
                "listing_key": listing,
                "member_key": member,
                "origin_product_key": origin,
                "origin_variant_key": source_variant,
                "source_internal_sku": source_sku,
                "source_variant_key": source_variant,
                "source_plan_id": source_plan,
                "source_snapshot_seq": source_snapshot,
                "source_units_per_sale": source_units,
                "target_product_key": target,
                "product_key": target,
                "target_internal_sku": target_sku,
                "target_variant_key": target_variant,
                "variant_key": target_variant,
                "target_kind": target_kind,
                "target_packaging_id": target_package,
                "target_packaging_version": package_version,
                "target_units_per_sale": target_units,
                "remote_units_per_sale": remote_units,
                "components": ([{"internal_sku": sku, "quantity": quantity} for sku, quantity in components]
                               if target_kind == "fixed_bundle" else []),
            })
        return tuple(result)

    def get_account(self, context: object, channel_account_key: object) -> ChannelAccount:
        """按账号键精确返回账号；不存在 → ``NotFoundError``（不回显键值）。"""
        self._require_read(context)
        account = self._store.get_account(
            clean_identity_token(channel_account_key, field="channel_account_key")
        )
        if account is None:
            raise NotFoundError(
                "the channel account does not exist",
                details={"field": "channel_account_key", "reason": _REASON_NOT_FOUND},
            )
        if not isinstance(account, ChannelAccount):
            raise _state("store", _REASON_STORE_INVALID,
                         "the store returned an invalid account row")
        return account

    def get_plan(self, context: object, plan_id: object) -> ListingPlan:
        """按 plan_id 精确返回 Plan；不存在 → ``NotFoundError``。"""
        self._require_read(context)
        plan = self._store.get_plan(clean_identity_token(plan_id, field="plan_id"))
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": _REASON_NOT_FOUND},
            )
        if not isinstance(plan, ListingPlan):
            raise _state("store", _REASON_STORE_INVALID,
                         "the store returned an invalid plan row")
        return plan

    def list_plans_for_account(
        self, context: object, channel_account_key: object
    ) -> tuple[ListingPlan, ...]:
        """某账号的全部 Plan（存储顺序）。"""
        self._require_read(context)
        return _checked_tuple(
            self._store.list_plans_for_account(
                clean_identity_token(channel_account_key, field="channel_account_key")
            ),
            ListingPlan,
            "plan",
        )

    def get_listing(
        self, context: object, channel_account_key: object, listing_key: object
    ) -> ChannelListing:
        """按 (账号, Listing) 精确返回；不存在 → ``NotFoundError``。"""
        self._require_read(context)
        listing = self._store.get_listing(
            clean_identity_token(channel_account_key, field="channel_account_key"),
            clean_identity_token(listing_key, field="listing_key"),
        )
        if listing is None:
            raise NotFoundError(
                "the channel listing does not exist",
                details={"field": "listing_key", "reason": _REASON_NOT_FOUND},
            )
        if not isinstance(listing, ChannelListing):
            raise _state("store", _REASON_STORE_INVALID,
                         "the store returned an invalid listing row")
        return listing

    def list_submissions_for_listing(
        self, context: object, channel_account_key: object, listing_key: object
    ) -> tuple[Submission, ...]:
        """指向某 Listing 的全部 Submission（存储顺序）。"""
        self._require_read(context)
        return _checked_tuple(
            self._store.list_submissions_for_listing(
                clean_identity_token(channel_account_key, field="channel_account_key"),
                clean_identity_token(listing_key, field="listing_key"),
            ),
            Submission,
            "submission",
        )

    def listing_media_replacements(self, context, channel_account_key, listing_key):
        """Local replacement history; success means API acceptance, not verified pictures."""
        listing = self.get_listing(context, channel_account_key, listing_key)
        records = []
        for sub in self.list_submissions_for_listing(context, channel_account_key, listing_key):
            if sub.payload.payload_schema_version != "paris.derived_media_replace.v1":
                continue
            env = json.loads(sub.payload.payload_bytes)
            if (sub.plan_id != listing.created_from_plan_id or sub.source_revision_id != listing.source_revision_id
                    or env.get("product_key") != listing.product_key
                    or env.get("external_listing_id") != listing.external_listing_id
                    or not isinstance(env.get("hero_version_id"), str)):
                raise _state("submission", _REASON_STORE_INVALID, "invalid stored media replacement")
            records.append({"hero_version_id": env["hero_version_id"], "submission_id": sub.submission_id,
                            "status": sub.status.value})
        return tuple(records)

    def list_submissions_for_plan(
        self, context: object, plan_id: object
    ) -> tuple[Submission, ...]:
        """某发布计划的全部 Submission（存储顺序；仅按计划键读取）。"""
        self._require_read(context)
        plan_key = clean_identity_token(plan_id, field="plan_id")
        # A well-formed token alone is not a valid plan identity. Validate it
        # through the same READ-gated query before touching the scoped collection.
        self.get_plan(context, plan_key)
        rows = _checked_tuple(
            self._store.list_submissions_for_plan(plan_key), Submission, "submission"
        )
        if any(row.plan_id != plan_key for row in rows):
            raise _state("store", _REASON_STORE_INVALID,
                         "the store returned a submission for another plan")
        return rows

    def expected_listing_members_for_plan(
        self, context: object, plan_id: object
    ) -> tuple[tuple[str, PlanMember | None], ...]:
        """精确返回计划派生的 Listing 身份及对应成员；None 表示整组成员。

        用于把尚未持久化 Listing 的待执行 Submission 绑定回计划成员；不从
        Submission 顺序或 opaque listing_key 文本猜测 SKU。
        """
        plan = self.get_plan(context, plan_id)
        return _derive_listing_keys(plan)

    def get_submission(self, context: object, submission_id: object) -> Submission:
        """按 submission_id 精确返回；不存在 → ``NotFoundError``。"""
        self._require_read(context)
        submission = self._store.get_submission(
            clean_identity_token(submission_id, field="submission_id")
        )
        if submission is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": _REASON_NOT_FOUND},
            )
        if not isinstance(submission, Submission):
            raise _state("store", _REASON_STORE_INVALID,
                         "the store returned an invalid submission row")
        return submission

    def list_jobs_for_submission(
        self, context: object, submission_id: object
    ) -> tuple[Job, ...]:
        """某 Submission 的全部 Job（存储顺序）。"""
        self._require_read(context)
        return _checked_tuple(
            self._store.list_jobs_for_submission(
                clean_identity_token(submission_id, field="submission_id")
            ),
            Job,
            "job",
        )

    def get_job(self, context: object, job_id: object) -> Job:
        """按 job_id 精确返回 Job；不存在 → ``NotFoundError``。"""
        self._require_read(context)
        job = self._store.get_job(clean_identity_token(job_id, field="job_id"))
        if job is None:
            raise NotFoundError(
                "the worker job does not exist",
                details={"field": "job_id", "reason": _REASON_NOT_FOUND},
            )
        if not isinstance(job, Job):
            raise _state("store", _REASON_STORE_INVALID,
                         "the store returned an invalid job row")
        return job

    # ---------------------------------------------- 账号级只读窄面（S6-05A1）
    # 渠道账号详情只读聚合：Listings / Submissions / Jobs / 全部售价历史。每个方法
    # 与其它只读方法一致 —— 先要求 ``Capability.READ``、严格清洗 account key、逐项
    # 类型核验并**保持存储顺序**；不调用 Adapter、不做平台 IO、不写数据。

    def list_listings_for_account(
        self, context: object, channel_account_key: object
    ) -> tuple[ChannelListing, ...]:
        """某账号的全部 Listing（存储顺序；账号页只读聚合）。"""
        self._require_read(context)
        return _checked_tuple(
            self._store.list_listings_for_account(
                clean_identity_token(channel_account_key, field="channel_account_key")
            ),
            ChannelListing,
            "listing",
        )

    def list_listings_for_account_product(self, context: object, channel_account_key: object,
                                          product_key: object) -> tuple[ChannelListing, ...]:
        self._require_read(context)
        account = clean_identity_token(channel_account_key, field="channel_account_key")
        product = clean_identity_token(product_key, field="product_key")
        reader = getattr(self._store, "list_listings_for_account_product", None)
        rows = (_checked_tuple(reader(account, product), ChannelListing, "listing") if callable(reader)
                else tuple(r for r in self.list_listings_for_account(context, account) if r.product_key == product))
        if any(r.channel_account_key != account or r.product_key != product for r in rows):
            raise _state("store", _REASON_STORE_INVALID, "the store returned an out-of-scope listing")
        return rows

    def list_submissions_for_account(
        self, context: object, channel_account_key: object
    ) -> tuple[Submission, ...]:
        """某账号的全部 Submission（存储顺序；账号页只读聚合）。"""
        self._require_read(context)
        return _checked_tuple(
            self._store.list_submissions_for_account(
                clean_identity_token(channel_account_key, field="channel_account_key")
            ),
            Submission,
            "submission",
        )

    def list_jobs_for_account(
        self, context: object, channel_account_key: object
    ) -> tuple[Job, ...]:
        """某账号的全部 Job（存储顺序；账号页 Job 聚合）。"""
        self._require_read(context)
        return _checked_tuple(
            self._store.list_jobs_for_account(
                clean_identity_token(channel_account_key, field="channel_account_key")
            ),
            Job,
            "job",
        )

    def list_prices_for_account(
        self, context: object, channel_account_key: object
    ) -> tuple[ChannelPriceRecord, ...]:
        """某账号的**全部**售价历史（存储顺序；账号页售价聚合，追加式只读）。"""
        self._require_read(context)
        return _checked_tuple(
            self._store.list_prices_for_account(
                clean_identity_token(channel_account_key, field="channel_account_key")
            ),
            ChannelPriceRecord,
            "price",
        )


def _checked_tuple(rows: object, row_type: type, kind: str) -> tuple[Any, ...]:
    """防御核验存储返回序列（坏类型 fail-closed；值不回显）。"""
    if isinstance(rows, (str, bytes, bytearray)) or not isinstance(rows, Sequence):
        raise _state("store", _REASON_STORE_INVALID,
                     "the store returned an invalid result")
    frozen = tuple(rows)
    for row in frozen:
        if not isinstance(row, row_type):
            raise _state("store", _REASON_STORE_INVALID,
                         f"the store returned an invalid {kind} row")
    return frozen


def _description_text_of(submission: Submission) -> str:
    """从描述步骤 Submission 读回冻结纯文本（形状违约 → 空串，不抛）。"""
    try:
        return description_plain_text(submission.payload)
    except Exception:  # noqa: BLE001 —— 防御：坏 payload 不参与幂等比较
        return ""


# ---------------------------------------------------------------------------
# 写命令服务
# ---------------------------------------------------------------------------


class ChannelCommandService:
    """渠道**写**命令服务：Plan/Listing/Submission/Job/售价 的持久化入口。

    依赖全部为最小注入 Port（构造期 runtime_checkable 校验）：``store``
    （ChannelStore：全部实体唯一写面）、``write_gate``（ChannelWriteGate：全部写
    命令在**任何 store IO 前**实时过维护只读门禁）。

    方法固定执行顺序（不可调换；任一校验失败在任何 store IO 前抛出）：

    1. 请求/上下文类型（fail-closed）；2. Capability（发布动作 =
       ``channel.publish``，草稿 = ``product.write``，售价 = ``pricing.write``，
       只读对账 = ``channel.sync``）；3. 注入维护只读门禁（operation token
       ``channel.write``）；4. 领域状态/幂等校验；5. **恰一次** store 原子提交并
       返回确定性结果。

    幂等约定：同一业务身份（plan_id / submission_id）+ 同内容的重放返回既有状态
    （不产生第二个 Submission/Job）；内容漂移/身份冲突 → ``ConflictError``；状态
    不允许（如 SENDING/UNKNOWN/SUCCEEDED 不可取消）→ ``InvalidStateError``
    （fail-closed）。系统**不自动重试**：FAILED 只能用户显式重提生成新 Submission；
    UNKNOWN 只能显式只读对账。
    """

    __slots__ = ("_store", "_write_gate", "_account_check", "_payload_validator", "_size_grid_guard", "_write_lock", "_product_status_guard", "_sales_packaging", "_fixed_bundle_labels", "_binding_resolver")

    def __init__(
        self, *, store: ChannelStore, write_gate: ChannelWriteGate,
        account_check: "AccountCheckPort | None" = None,
        payload_validator: "PayloadValidatorPort | None" = None,
        size_grid_guard: object | None = None,
        write_lock: object | None = None,
        product_status_guard: object | None = None,
        sales_packaging: "PackagingSelectionPort | None" = None,
        fixed_bundle_labels: "FixedBundleLabelReaderPort | None" = None,
        binding_resolver: object | None = None,
    ) -> None:
        _require_dependency(store, ChannelStore, "store")
        _require_dependency(write_gate, ChannelWriteGate, "write_gate")
        self._store = store
        self._write_gate = write_gate
        if account_check is not None and not callable(getattr(account_check, "check", None)):
            raise _invalid("account_check", "dependency_invalid", "account check is invalid")
        self._account_check = account_check
        if payload_validator is not None and not callable(getattr(payload_validator, "validate", None)):
            raise _invalid("payload_validator", "dependency_invalid", "payload validator is invalid")
        self._payload_validator = payload_validator
        if size_grid_guard is not None and not callable(
            getattr(size_grid_guard, "assert_selection_enabled_in_transaction", None)
        ):
            raise _invalid("size_grid_guard", "dependency_invalid", "size-grid guard is invalid")
        self._size_grid_guard = size_grid_guard
        if (write_lock is None) != (product_status_guard is None):
            raise _invalid("product_status_guard", "dependency_invalid", "product status guard and global write lock must be configured together")
        if write_lock is not None and not callable(product_status_guard):
            raise _invalid("product_status_guard", "dependency_invalid", "product status guard is invalid")
        self._write_lock = write_lock
        self._product_status_guard = product_status_guard
        if sales_packaging is not None and not callable(getattr(sales_packaging, "list", None)):
            raise _invalid("sales_packaging", "dependency_invalid", "sales packaging source is invalid")
        self._sales_packaging = sales_packaging
        if fixed_bundle_labels is not None and not callable(
            getattr(fixed_bundle_labels, "labels", None)
        ):
            raise _invalid("fixed_bundle_labels", "dependency_invalid", "fixed bundle label reader is invalid")
        self._fixed_bundle_labels = fixed_bundle_labels
        if binding_resolver is None:
            binding_resolver = getattr(store, "listing_binding_resolver", None)
        if binding_resolver is not None and not callable(
            getattr(binding_resolver, "canonical_product_key", None)
        ):
            raise _invalid("binding_resolver", "dependency_invalid", "listing binding resolver is invalid")
        self._binding_resolver = binding_resolver

    def _fixed_bundle_labels_for(
        self, product_key: str, revision_id: str, member: PlanMember,
    ) -> Mapping[str, str]:
        reader = self._fixed_bundle_labels
        if reader is None:
            raise InvalidStateError(
                "fixed bundle composition labels are unavailable",
                details={"field": "members", "reason": "fixed_bundle_labels_unavailable"},
            )
        try:
            labels = reader.labels(
                product_key,
                revision_id,
                tuple(component.internal_sku for component in member.components),
            )
        except InvalidStateError:
            raise
        except Exception:
            raise InvalidStateError(
                "fixed bundle composition labels are unavailable",
                details={"field": "members", "reason": "fixed_bundle_labels_unavailable"},
            ) from None
        if not isinstance(labels, Mapping):
            raise InvalidStateError(
                "fixed bundle composition labels are unavailable",
                details={"field": "members", "reason": "fixed_bundle_labels_invalid"},
            )
        return labels

    def _assert_product_not_merged(self, product_key: object) -> str:
        """Reject new/edited drafts for a source product after an effective merge."""
        product = clean_identity_token(product_key, field="product_key")
        resolver = self._binding_resolver
        if resolver is None:
            return product
        try:
            canonical = clean_identity_token(
                resolver.canonical_product_key(product), field="canonical_product_key"
            )
        except Exception:
            raise _state("binding_resolver", "binding_unavailable",
                         "the effective product identity is unavailable") from None
        if canonical != product:
            raise InvalidArgumentError(
                "a merged source product cannot be used for a new listing plan",
                details={"field": "product_key", "reason": "merged_product",
                         "target_product_key": canonical},
            )
        return product

    @contextmanager
    def _product_write_scope(self, product_key: str):
        """Serialize plan writes with Product lifecycle mutations and recheck status."""
        if self._write_lock is None:
            yield
            return
        with self._write_lock:
            self._product_status_guard(product_key)
            yield

    def _size_grid_transaction_guard(
        self, plan: ListingPlan, previous: ListingPlan | None = None,
    ) -> object | None:
        if plan.channel.value != "mercado_libre" or self._size_grid_guard is None:
            return None
        target = (plan.content.attributes or {}).get("SIZE_GRID_ID")
        previous_target = (
            (previous.content.attributes or {}).get("SIZE_GRID_ID")
            if previous is not None and previous.channel_account_key == plan.channel_account_key
            else None
        )
        if not isinstance(target, str) or not target or target == previous_target:
            return None
        guard = getattr(self._size_grid_guard, "assert_selection_enabled_in_transaction")
        return lambda connection: guard(connection, plan.channel_account_key, target)

    def _verify_plan_packaging(self, plan: ListingPlan, context: object) -> None:
        if plan.packaging_id is None:
            return
        package = _packaging_selection(
            self._sales_packaging,
            product_key=plan.product_key,
            source_revision_id=plan.source_revision_id,
            context=context,
            packaging_id=plan.packaging_id,
            packaging_version=plan.packaging_version,
            members=plan.members,
            hero_version_refs=plan.hero_version_refs,
        )
        if plan.members[0].packaging_kind == "fixed_bundle":
            expected_member = _members_for_fixed_bundle(
                plan.members, plan.packaging_id, plan.packaging_version, package
            )[0]
            if expected_member != plan.members[0]:
                raise InvalidStateError(
                    "the fixed bundle snapshot does not match its selected configuration",
                    details={"field": "members", "reason": "fixed_bundle_snapshot_stale"},
                )
            labels = self._fixed_bundle_labels_for(
                plan.product_key, plan.source_revision_id, plan.members[0],
            )
            return
        expected = {
            member.internal_sku: _packaging_seller_sku(member.internal_sku, plan.packaging_id)
            for member in plan.members
        }
        if any(member.seller_sku != expected[member.internal_sku] for member in plan.members):
            raise InvalidStateError(
                "the plan seller SKU does not match its selected sales packaging",
                details={"field": "seller_sku", "reason": "packaging_seller_sku_mismatch"},
            )

    # ------------------------------------------------------------ 公共前置

    def _require_write(
        self,
        context: object,
        capability: Capability,
    ) -> ExecutionContext:
        """固定前置：类型 → Capability → 维护只读门禁（任何 IO 前）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(capability):
            reason = {
                Capability.CHANNEL_PUBLISH: _REASON_PUBLISH_REQUIRED,
                Capability.PRICING_WRITE: _REASON_PRICE_EDITOR_REQUIRED,
                Capability.PRODUCT_WRITE: _REASON_EDITOR_REQUIRED,
                Capability.CHANNEL_SYNC: _REASON_SYNC_REQUIRED,
            }.get(capability, "missing_capability")
            raise PermissionDeniedError(
                "actor lacks the required channel capability",
                details={"reason": reason, "capability": capability.value},
            )
        self._write_gate.require_write_allowed(context, CHANNEL_WRITE_OPERATION)
        return context

    # ------------------------------------------------------------ 售价

    def set_channel_price(
        self,
        context: object,
        *,
        channel_account_key: object,
        internal_sku: object,
        amount: object,
        note: object | None = None,
        occurred_at: object | None = None,
        product_key: object | None = None,
        packaging_id: object | None = None,
    ) -> ChannelPriceRecord:
        """录入一条渠道售价（追加式；需要 ``pricing.write``，Editor+）。

        请求为**显式用户输入**（CLP 正整数）；服务不推导数值；时间缺省时由合同
        默认。重复提交逐字节相同记录（同账号/SKU/金额/时间/录入者）由 store 幂等
        去重，不产生重复历史。
        """
        context = self._require_write(context, Capability.PRICING_WRITE)
        idem_key = context.idempotency_key
        price_fingerprint: dict[str, object] = {
            "channel_account_key": channel_account_key,
            "internal_sku": internal_sku,
            "amount": amount,
            "note": note,
            "occurred_at": occurred_at,
        }
        if product_key is not None or packaging_id is not None:
            price_fingerprint.update({"product_key": product_key, "packaging_id": packaging_id})
        fingerprint = _command_fingerprint(price_fingerprint) if idem_key is not None else ""
        receipt_store = _require_command_receipt_store(self._store) if idem_key is not None else None
        if receipt_store is not None:
            prior = receipt_store.get_price_command_replay(
                context.actor, "price.set", idem_key, fingerprint
            )
            if prior is not None:
                return prior
        account = self._require_account(channel_account_key)
        if not account.enabled:
            raise InvalidArgumentError(
                "the channel account is disabled",
                details={"field": "status", "reason": _REASON_ACCOUNT_DISABLED},
            )
        package_key = clean_identity_token(packaging_id, field="packaging_id") if packaging_id is not None else None
        if package_key is not None:
            if account.channel.value not in ("mercado_libre", "paris"):
                raise InvalidArgumentError(
                    "sales packaging is not supported for this channel",
                    details={"field": "packaging_id", "reason": "packaging_channel_unsupported"},
                )
            product = clean_identity_token(product_key, field="product_key")
            if self._sales_packaging is None:
                raise InvalidStateError(
                    "sales packaging is unavailable for channel prices",
                    details={"field": "packaging_id", "reason": "packaging_source_unavailable"},
                )
            package_list = self._sales_packaging.list(product, context)
            if not isinstance(package_list, Mapping):
                raise InvalidStateError("sales packaging could not be verified", details={"field": "packaging_id", "reason": "packaging_source_invalid"})
            rows = package_list.get("items")
            matches = [row for row in rows if isinstance(row, Mapping) and row.get("packaging_id") == package_key] if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)) else []
            if (len(matches) != 1 or matches[0].get("product_key") != product
                    or matches[0].get("active") is not True
                    or not isinstance(package_list.get("current_product_revision_id"), str)
                    or not _unit_basis_proven(matches[0], package_list.get("current_product_revision_id"))
                    or package_list.get("unit_basis_blocked_reason") in {"existing_multi_unit_product", "conflicting_unit_basis"}
                    or package_list.get("unit_basis_blocked_reason") not in (None, "unit_basis_unknown", "unit_basis_confirmation_required")
                    or type(package_list.get("unit_basis_confirmation_required", package_list.get("base_unit_confirmation_required"))) is not bool
                    or clean_identity_token(internal_sku, field="internal_sku") not in matches[0].get("internal_skus", ())):
                raise InvalidArgumentError(
                    "the selected sales packaging is not valid for this SKU",
                    details={"field": "packaging_id", "reason": "packaging_sku_mismatch"},
                )
            if account.channel.value == "paris" and matches[0].get("kind") == "fixed_bundle":
                raise InvalidArgumentError("Paris fixed bundles are not supported", details={"field": "packaging_id", "reason": "packaging_channel_unsupported"})
        elif product_key is not None:
            raise InvalidArgumentError(
                "product_key requires a packaging_id",
                details={"field": "product_key", "reason": "packaging_required"},
            )
        record = set_channel_price(
            context,
            account=account,
            internal_sku=clean_identity_token(internal_sku, field="internal_sku"),
            amount=amount,
            occurred_at=occurred_at,
            note=note,
            packaging_id=package_key,
        )
        if receipt_store is not None:
            return receipt_store.append_price_command(
                record, context.actor, "price.set", idem_key, fingerprint
            )
        self._store.append_price_record(record)
        return record

    # ------------------------------------------------------------ 草稿

    def create_plan_draft(
        self,
        context: object,
        *,
        plan_id: object,
        channel_account_key: object,
        product_key: object,
        source_revision_id: object,
        listing_mode: object,
        members: object,
        content: object,
        account_config_snapshot: Mapping[str, object] | None = None,
        adapter_version: object,
        rules_version: object,
        schema_version: object,
        hero_version_refs: object = (),
        packaging_id: object | None = None,
        packaging_version: object | None = None,
        created_at: object | None = None,
    ) -> ListingPlan:
        """创建 Listing Plan 草稿（需要 ``product.write``，Editor+）并持久化。

        单一 Product + 单一账号；``account_config_snapshot`` 缺省时**确定性复制**
        账号默认发布配置快照（无隐式继承，V2 12.1）。同 ``plan_id`` 同内容重放
        返回既有草稿；内容漂移 → ``ConflictError``。
        """
        context = self._require_write(context, Capability.PRODUCT_WRITE)
        self._assert_product_not_merged(product_key)
        idem_key = context.idempotency_key
        create_fingerprint: dict[str, object] = {
            "plan_id": plan_id, "channel_account_key": channel_account_key,
            "product_key": product_key, "source_revision_id": source_revision_id,
            "listing_mode": listing_mode, "members": members, "content": content,
            "account_config_snapshot": account_config_snapshot,
            "adapter_version": adapter_version, "rules_version": rules_version,
            "schema_version": schema_version, "hero_version_refs": hero_version_refs,
        }
        if packaging_id is not None or packaging_version is not None:
            create_fingerprint.update({"packaging_id": packaging_id, "packaging_version": packaging_version})
        fingerprint = _command_fingerprint(create_fingerprint) if idem_key is not None else ""
        receipt_store = _require_command_receipt_store(self._store) if idem_key is not None else None
        if receipt_store is not None:
            prior = receipt_store.get_plan_command_replay(
                context.actor, "plan.create", idem_key, fingerprint
            )
            if prior is not None:
                return prior
        account = self._require_account(channel_account_key)
        if not account.enabled:
            raise InvalidArgumentError(
                "the channel account is disabled",
                details={"field": "status", "reason": _REASON_ACCOUNT_DISABLED},
            )
        snapshot = (
            dict(account.config_profile or {})
            if account_config_snapshot is None
            else dict(account_config_snapshot)
        )
        if self._account_check is not None and account.channel.value == "mercado_libre":
            try:
                check = self._account_check.check(account)
            except Exception as exc:  # noqa: BLE001 - capability probe is fail-closed
                raise InvalidArgumentError(
                    "the channel account capability could not be checked",
                    details={"field": "account", "reason": "account_check_failed"},
                ) from exc
            if not isinstance(check, AccountCheckResult) or not check.ok or not check.authorized:
                raise InvalidArgumentError(
                    "the channel account is not ready for a new plan",
                    details={"field": "account", "reason": "account_check_failed"},
                )
            model = check.publishing_model
            if model not in ("legacy", "user_product"):
                raise InvalidArgumentError(
                    "the channel publishing model could not be determined",
                    details={"field": "publishing_model", "reason": "account_check_failed"},
                )
            snapshot["publishing_model"] = model
            if model == "user_product":
                listing_mode = ListingMode.ONE_LISTING_PER_SKU.value
        normalized_members = tuple(members) if isinstance(members, Sequence) else members
        normalized_hero_refs = tuple(hero_version_refs) if isinstance(hero_version_refs, Sequence) and not isinstance(hero_version_refs, (str, bytes)) else hero_version_refs
        package_key = clean_identity_token(packaging_id, field="packaging_id") if packaging_id is not None else None
        package_version = packaging_version
        if package_key is None and package_version is not None:
            raise InvalidArgumentError("packaging_version requires packaging_id", details={"field": "packaging_version", "reason": "missing_packaging"})
        fixed_members = [member for member in normalized_members if member.packaging_kind == "fixed_bundle"]
        if fixed_members and (
            len(fixed_members) != 1 or len(normalized_members) != 1
            or package_key is None or package_version is None
        ):
            raise InvalidArgumentError(
                "a fixed bundle requires exactly one configured package selection",
                details={"field": "packaging_id", "reason": "fixed_bundle_configuration_required"},
            )
        if package_key is not None:
            if account.channel.value not in ("mercado_libre", "paris") or (account.channel.value == "paris" and fixed_members):
                raise InvalidArgumentError(
                    "sales packaging is not supported for this channel",
                    details={"field": "packaging_id", "reason": "packaging_channel_unsupported"},
                )
            # Validate package selection before assigning its deterministic seller identity.
            selected_package = _packaging_selection(
                self._sales_packaging, product_key=clean_identity_token(product_key, field="product_key"),
                source_revision_id=clean_identity_token(source_revision_id, field="source_revision_id"),
                context=context, packaging_id=package_key, packaging_version=package_version,
                members=normalized_members, hero_version_refs=normalized_hero_refs,
            )
            if normalized_members[0].packaging_kind == "fixed_bundle":
                normalized_members = _members_for_fixed_bundle(
                    normalized_members, package_key, package_version, selected_package
                )
                content = _with_fixed_bundle_copy(
                    content,
                    normalized_members[0],
                    self._fixed_bundle_labels_for(
                        clean_identity_token(product_key, field="product_key"),
                        clean_identity_token(source_revision_id, field="source_revision_id"),
                        normalized_members[0],
                    ),
                )
            else:
                normalized_members = _members_for_packaging(normalized_members, package_key)
                content = _content_for_packaging(content, normalized_members[0].units_per_sale)
        draft = create_plan_draft(
            context,
            plan_id=plan_id,
            account=account,
            product_key=product_key,
            source_revision_id=source_revision_id,
            listing_mode=listing_mode,
            members=normalized_members,
            content=content,
            account_config_snapshot=snapshot,
            adapter_version=adapter_version,
            rules_version=rules_version,
            schema_version=schema_version,
            hero_version_refs=normalized_hero_refs,
            created_at=_resolve_at(created_at),
            packaging_id=package_key,
            packaging_version=package_version,
        )
        size_grid_guard = self._size_grid_transaction_guard(draft)
        with self._product_write_scope(draft.product_key):
            self._assert_product_not_merged(draft.product_key)
            if receipt_store is not None:
                if size_grid_guard is None:
                    return receipt_store.create_plan_command(
                        draft, context.actor, "plan.create", idem_key, fingerprint
                    )
                return receipt_store.create_plan_command(
                    draft, context.actor, "plan.create", idem_key, fingerprint,
                    size_grid_guard=size_grid_guard,
                )
            existing = self._store.get_plan(draft.plan_id)
            if existing is not None:
                if existing == draft:
                    return existing  # 幂等重放
                raise ConflictError(
                    "a listing plan with this identity already exists",
                    details={"field": "plan_id", "reason": _REASON_CONTENT_DRIFT},
                )
            if size_grid_guard is None:
                self._store.save_plan(draft)
            else:
                self._store.save_plan(draft, size_grid_guard=size_grid_guard)
            return draft

    def update_plan_draft(
        self,
        context: object,
        *,
        plan_id: object,
        expected_plan: ListingPlan | None = None,
        content: object | None = None,
        members: object | None = None,
        hero_version_refs: object | None = None,
        validation: object | None = None,
        packaging_id: object = ...,
        packaging_version: object = ...,
        at: object | None = None,
    ) -> ListingPlan:
        """编辑草稿内容（需要 ``product.write``；只允许 DRAFT；返回新 DTO 并持久化）。"""
        context = self._require_write(context, Capability.PRODUCT_WRITE)
        cleaned_plan_id = clean_identity_token(plan_id, field="plan_id")
        prechecked_plan = None
        if self._binding_resolver is not None:
            # Check before command-receipt replay too: a source draft must not be
            # editable after its product has acquired an effective target.
            prechecked_plan = self._store.get_plan(cleaned_plan_id)
            if prechecked_plan is not None:
                self._assert_product_not_merged(prechecked_plan.product_key)
        idem_key = context.idempotency_key
        update_fingerprint: dict[str, object] = {
            "plan_id": cleaned_plan_id, "content": content, "members": members,
            "hero_version_refs": hero_version_refs, "validation": validation,
        }
        if packaging_id is not ... or packaging_version is not ...:
            update_fingerprint.update({"packaging_id": packaging_id, "packaging_version": packaging_version})
        fingerprint = _command_fingerprint(update_fingerprint) if idem_key is not None else ""
        receipt_store = (
            _require_command_receipt_store(self._store)
            if idem_key is not None and validation is None else None
        )
        if receipt_store is not None:
            prior = receipt_store.get_plan_command_replay(
                context.actor, "plan.update", idem_key, fingerprint
            )
            if prior is not None:
                return prior
        plan = (prechecked_plan if self._binding_resolver is not None
                else self._store.get_plan(cleaned_plan_id))
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": _REASON_NOT_FOUND},
            )
        if expected_plan is not None and plan != expected_plan:
            raise InvalidStateError("listing preview changed")
        if plan.status is not ListingPlanStatus.DRAFT:
            raise _state("plan", _REASON_PLAN_NOT_DRAFT, "only drafts may be edited")
        target_packaging_id = plan.packaging_id if packaging_id is ... else (
            clean_identity_token(packaging_id, field="packaging_id") if packaging_id is not None else None
        )
        target_packaging_version = plan.packaging_version if packaging_version is ... else packaging_version
        effective_members = plan.members if members is None else tuple(members)
        effective_hero_refs = plan.hero_version_refs if hero_version_refs is None else tuple(hero_version_refs)
        fixed_members = [member for member in effective_members if member.packaging_kind == "fixed_bundle"]
        if fixed_members and (
            len(fixed_members) != 1 or len(effective_members) != 1
            or target_packaging_id is None or target_packaging_version is None
        ):
            raise InvalidArgumentError(
                "a fixed bundle requires exactly one configured package selection",
                details={"field": "packaging_id", "reason": "fixed_bundle_configuration_required"},
            )
        if target_packaging_id is not None:
            if plan.channel.value not in ("mercado_libre", "paris") or (plan.channel.value == "paris" and fixed_members):
                raise InvalidArgumentError("sales packaging is not supported for this channel", details={"field": "packaging_id", "reason": "packaging_channel_unsupported"})
            if not effective_members:
                raise InvalidArgumentError(
                    "a packaging plan requires at least one member",
                    details={"field": "members", "reason": "empty"},
                )
            selected_package = _packaging_selection(
                self._sales_packaging, product_key=plan.product_key,
                source_revision_id=plan.source_revision_id, context=context,
                packaging_id=target_packaging_id, packaging_version=target_packaging_version,
                members=effective_members, hero_version_refs=effective_hero_refs,
            )
            if effective_members[0].packaging_kind == "fixed_bundle":
                effective_members = _members_for_fixed_bundle(
                    effective_members, target_packaging_id, target_packaging_version,
                    selected_package,
                )
            else:
                effective_members = _members_for_packaging(effective_members, target_packaging_id)
        elif plan.packaging_id is not None and (
            members is None or hero_version_refs is None or content is None
        ):
            raise InvalidArgumentError(
                "clearing a sales packaging requires explicit member, hero and content confirmation",
                details={"field": "content", "reason": "single_unit_reconfirmation_required"},
            )
        if target_packaging_id is not None and effective_members[0].packaging_kind == "fixed_bundle":
            effective_content = plan.content if content is None else content
            if not isinstance(effective_content, ListingContent):
                raise InvalidArgumentError(
                    "fixed bundle plans require valid listing content",
                    details={"field": "content", "reason": "invalid_content"},
                )
            content = _with_fixed_bundle_copy(
                effective_content,
                effective_members[0],
                self._fixed_bundle_labels_for(
                    plan.product_key, plan.source_revision_id, effective_members[0],
                ),
            )
        elif target_packaging_id is not None:
            effective_content = plan.content if content is None else content
            if plan.members[0].packaging_kind == "fixed_bundle":
                if not isinstance(effective_content, ListingContent):
                    raise InvalidArgumentError(
                        "packaged plans require valid listing content",
                        details={"field": "content", "reason": "invalid_content"},
                    )
                effective_content = dataclasses.replace(
                    effective_content,
                    description=_strip_fixed_bundle_copy(effective_content.description),
                )
            content = _content_for_packaging(
                effective_content, effective_members[0].units_per_sale
            )
        elif plan.packaging_id is not None:
            if not isinstance(content, ListingContent):
                raise InvalidArgumentError(
                    "clearing a sales packaging requires valid listing content",
                    details={"field": "content", "reason": "invalid_content"},
                )
            if plan.members[0].packaging_kind == "fixed_bundle":
                content = dataclasses.replace(
                    content,
                    description=_strip_fixed_bundle_copy(content.description),
                )
            if has_packaging_label(content.title) or has_packaging_label(content.description):
                raise InvalidArgumentError(
                    "remove the multi-unit package label before clearing this packaging",
                    details={"field": "content", "reason": "packaging_label_not_cleared"},
                )
        at = _resolve_at(at)
        updated = update_plan_draft(
            context,
            plan,
            content=content,
            members=effective_members if members is not None or target_packaging_id != plan.packaging_id else None,
            hero_version_refs=effective_hero_refs if hero_version_refs is not None else None,
            validation=validation,
            packaging_id=packaging_id,
            packaging_version=packaging_version,
            at=at,
        )
        size_grid_guard = self._size_grid_transaction_guard(updated, previous=plan)
        self._assert_product_not_merged(updated.product_key)
        if receipt_store is not None:
            if size_grid_guard is None:
                return receipt_store.update_plan_command(
                    plan, updated, context.actor, "plan.update", idem_key, fingerprint
                )
            return receipt_store.update_plan_command(
                plan, updated, context.actor, "plan.update", idem_key, fingerprint,
                size_grid_guard=size_grid_guard,
            )
        if size_grid_guard is None:
            self._store.save_plan(updated, expected_status=ListingPlanStatus.DRAFT)
        else:
            self._store.save_plan(
                updated, expected_status=ListingPlanStatus.DRAFT,
                size_grid_guard=size_grid_guard,
            )
        return updated

    def clone_plan(
        self,
        context: object,
        *,
        plan_id: object,
        new_plan_id: object,
        at: object | None = None,
    ) -> ListingPlan:
        """把已确认/价格阻断计划克隆为新草稿（Publisher+；V2 13.1）。

        新草稿沿用账号/Product/组合/member/内容，**不携带**冻结 payload 与确认
        元数据；旧计划保留（不改写）。
        """
        context = self._require_write(context, Capability.CHANNEL_PUBLISH)
        cleaned_plan_id = clean_identity_token(plan_id, field="plan_id")
        new_id = clean_identity_token(new_plan_id, field="new_plan_id")
        idem_key = context.idempotency_key
        fingerprint = (
            _command_fingerprint({"plan_id": cleaned_plan_id, "new_plan_id": new_id})
            if idem_key is not None else ""
        )
        receipt_store = _require_command_receipt_store(self._store) if idem_key is not None else None
        if receipt_store is not None:
            prior = receipt_store.get_plan_command_replay(
                context.actor, "plan.clone", idem_key, fingerprint
            )
            if prior is not None:
                return prior
        plan = self._store.get_plan(cleaned_plan_id)
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": _REASON_NOT_FOUND},
            )
        if plan.status is ListingPlanStatus.DRAFT:
            raise _state("plan", _REASON_PLAN_NOT_DRAFT,
                         "only confirmed or blocked plans may be cloned")
        self._assert_product_not_merged(plan.product_key)
        at = _resolve_at(at)
        existing = self._store.get_plan(new_id)
        if existing is not None:
            if existing == plan:
                raise ConflictError(
                    "a listing plan with this identity already exists",
                    details={"field": "new_plan_id", "reason": _REASON_CONTENT_DRIFT},
                )
            raise ConflictError(
                "a listing plan with this identity already exists",
                details={"field": "new_plan_id", "reason": _REASON_CONTENT_DRIFT},
            )
        cloned = plan.clone_as_draft(new_plan_id=new_id, by=context.actor, at=at)
        if self._account_check is not None and cloned.channel.value == "mercado_libre":
            try:
                capability = self._account_check.check(self._require_account(cloned.channel_account_key))
            except Exception as exc:  # noqa: BLE001 - capability probe is fail-closed
                raise InvalidArgumentError(
                    "the channel account capability could not be checked",
                    details={"field": "publishing_model", "reason": "account_check_failed"},
                ) from exc
            if not isinstance(capability, AccountCheckResult) or not capability.ok or capability.publishing_model not in ("legacy", "user_product"):
                raise InvalidArgumentError(
                    "the channel publishing model could not be determined",
                    details={"field": "publishing_model", "reason": "account_check_failed"},
                )
            snapshot = dict(cloned.account_config_snapshot)
            snapshot["publishing_model"] = capability.publishing_model
            mode = ListingMode.ONE_LISTING_PER_SKU if capability.publishing_model == "user_product" else cloned.listing_mode
            cloned = replace(cloned, account_config_snapshot=snapshot, listing_mode=mode)
        self._verify_plan_packaging(cloned, context)
        size_grid_guard = self._size_grid_transaction_guard(cloned)
        if receipt_store is not None:
            if size_grid_guard is None:
                return receipt_store.create_plan_command(
                    cloned, context.actor, "plan.clone", idem_key, fingerprint
                )
            return receipt_store.create_plan_command(
                cloned, context.actor, "plan.clone", idem_key, fingerprint,
                size_grid_guard=size_grid_guard,
            )
        if size_grid_guard is None:
            self._store.save_plan(cloned)
        else:
            self._store.save_plan(cloned, size_grid_guard=size_grid_guard)
        return cloned

    # ------------------------------------------------------------ 确认并发布

    def validate_official_payloads(
        self,
        context: object,
        *,
        plan_id: object,
        payload_document: object | None = None,
        payloads: object | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        """Read-only official preflight for the exact payload set of a current draft.

        Requires READ + CHANNEL_SYNC. It loads and validates the stored plan and
        package snapshot, then runs the same official validator used by confirm;
        it never changes plan, submission, listing, job, or inventory state.
        """
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                "actor lacks the read capability", details={"reason": _REASON_READ_REQUIRED},
            )
        if not context.has_capability(Capability.CHANNEL_SYNC):
            raise PermissionDeniedError(
                "actor lacks the channel sync capability", details={"reason": _REASON_SYNC_REQUIRED},
            )
        key = clean_identity_token(plan_id, field="plan_id")
        plan = self._store.get_plan(key)
        if plan is None:
            raise NotFoundError("the listing plan does not exist", details={
                "field": "plan_id", "reason": _REASON_NOT_FOUND,
            })
        if not isinstance(plan, ListingPlan):
            raise _state("store", _REASON_STORE_INVALID, "the store returned an invalid plan row")
        if plan.channel.value != "mercado_libre" or plan.status is not ListingPlanStatus.DRAFT:
            raise InvalidStateError("official validation is only available for Mercado Libre draft plans", details={
                "field": "plan_id", "reason": "official_validation_not_applicable",
            })
        self._verify_plan_packaging(plan, context)
        entries = _resolve_confirm_entries(
            plan, payload_document=payload_document, payloads=payloads,
        )
        _validate_packaging_payloads(plan, entries)
        self._validate_user_product_payloads(plan, entries)
        account = self._require_account(plan.channel_account_key)
        return self._official_validation_results(plan, entries, account)

    @staticmethod
    def _validate_user_product_payloads(
        plan: ListingPlan, entries: Sequence[ListingPayload],
    ) -> None:
        if plan.account_config_snapshot.get("publishing_model") != "user_product":
            return
        for entry in entries:
            document = entry.document
            if (
                not isinstance(document, Mapping)
                or not isinstance(document.get("family_name"), str)
                or "title" in document
                or document.get("variations")
            ):
                raise InvalidArgumentError(
                    "user product plans require family_name single-item payloads",
                    details={"field": "payloads", "reason": "publishing_model_conflict"},
                )

    def _official_validation_results(
        self, plan: ListingPlan, entries: Sequence[ListingPayload], account: ChannelAccount,
        *, stop_on_failure: bool = False,
    ) -> tuple[Mapping[str, object], ...]:
        """Shared confirm/diagnostic validator adapter; only bounded identifiers escape."""
        validator = self._payload_validator
        if validator is None:
            return tuple(self._validation_row(plan, entry, ok=False, reason="official_validation_unavailable")
                         for entry in entries)
        family_validator = getattr(validator, "validate_family", None)
        if plan.account_config_snapshot.get("publishing_model") == "user_product":
            if not callable(family_validator):
                return tuple(self._validation_row(
                    plan, entry, ok=False, reason="family_validation_unavailable",
                    cause_codes=("family.validation_unavailable",),
                ) for entry in entries)
            try:
                family_validator(account, [entry.document for entry in entries])
            except Exception as exc:  # noqa: BLE001 - extract a bounded safe diagnostic
                safe = self._safe_validation_exception(exc)
                return tuple(self._validation_row(plan, entry, ok=False, **safe) for entry in entries)
        rows: list[Mapping[str, object]] = []
        for entry in entries:
            try:
                result = validator.validate(account, entry.document)
            except Exception as exc:  # noqa: BLE001 - no exception text/body leaves this boundary
                rows.append(self._validation_row(
                    plan, entry, ok=False, **self._safe_validation_exception(exc),
                ))
                if stop_on_failure:
                    break
                continue
            if not isinstance(result, Mapping):
                rows.append(self._validation_row(plan, entry, ok=False, reason="invalid_validation_result"))
                if stop_on_failure:
                    break
                continue
            fields = self._safe_validation_result(result)
            rows.append(self._validation_row(plan, entry, **fields))
            if stop_on_failure and fields.get("ok") is not True:
                break
        return tuple(rows)

    @staticmethod
    def _safe_validation_result(result: Mapping[str, object]) -> dict[str, object]:
        ok = result.get("ok") is True
        fields: dict[str, object] = {"ok": ok}
        for key in ("reason", "identifier", "exception_type"):
            value = result.get(key)
            if isinstance(value, str) and value.isascii() and 0 < len(value) <= 100 \
                    and all(ch.isalnum() or ch in "._-" for ch in value):
                fields[key] = value
        status = result.get("http_status")
        if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
            fields["http_status"] = status
        raw_codes = result.get("cause_codes")
        if isinstance(raw_codes, (list, tuple)):
            codes = [code for code in raw_codes if isinstance(code, str) and code.isascii()
                     and 0 < len(code) <= 160 and code[0].isalpha()
                     and all(ch.isalnum() or ch in "._-" for ch in code)][:8]
            fields["cause_codes"] = codes
        raw_warnings = result.get("warnings")
        if isinstance(raw_warnings, (list, tuple)):
            warnings = [code for code in raw_warnings if isinstance(code, str) and code.isascii()
                        and 0 < len(code) <= 160 and code[0].isalpha()
                        and all(ch.isalnum() or ch in "._-" for ch in code)][:8]
            fields["warnings"] = warnings
        if not ok and "reason" not in fields:
            fields["reason"] = "official_validation_failed"
        return fields

    @staticmethod
    def _safe_validation_exception(exc: Exception) -> dict[str, object]:
        details = getattr(exc, "details", None)
        safe: dict[str, object] = {"reason": "official_validation_exception"}
        if isinstance(details, Mapping):
            safe.update(ChannelCommandService._safe_validation_result({"ok": False, **details}))
        safe.pop("ok", None)
        name = type(exc).__name__
        if name.isascii() and name.isidentifier() and len(name) <= 80:
            safe["exception_type"] = name
        return safe

    @staticmethod
    def _validation_row(
        plan: ListingPlan, entry: ListingPayload, *, ok: bool,
        **diagnostics: object,
    ) -> Mapping[str, object]:
        row: dict[str, object] = {
            "internal_sku": entry.internal_sku,
            "internal_skus": ([entry.internal_sku] if entry.internal_sku is not None
                              else [member.internal_sku for member in plan.members]),
            "ok": ok,
        }
        row.update(diagnostics)
        return row

    def confirm_plan(
        self,
        context: object,
        *,
        plan_id: object,
        expected_plan: ListingPlan | None = None,
        payload_document: object | None = None,
        payloads: object | None = None,
        recovery_confirmation: object | None = None,
        at: object | None = None,
    ) -> PlanConfirmResult:
        """确认渠道计划前在共享全局写锁内复核 Product 生命周期。"""
        checked = self._require_write(context, Capability.CHANNEL_PUBLISH)
        key = clean_identity_token(plan_id, field="plan_id")
        plan = self._store.get_plan(key)
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": _REASON_NOT_FOUND},
            )
        if not isinstance(plan, ListingPlan):
            raise _state("store", _REASON_STORE_INVALID, "the store returned an invalid plan row")
        with self._product_write_scope(plan.product_key):
            self._assert_product_not_merged(plan.product_key)
            if expected_plan is not None and self._store.get_plan(key) != expected_plan:
                raise InvalidStateError("listing preview changed")
            return self._confirm_plan_locked(
                checked,
                plan_id=plan_id,
                payload_document=payload_document,
                payloads=payloads,
                recovery_confirmation=recovery_confirmation,
                at=at,
            )

    def _confirm_plan_locked(
        self,
        context: object,
        *,
        plan_id: object,
        payload_document: object | None = None,
        payloads: object | None = None,
        recovery_confirmation: object | None = None,
        at: object | None = None,
    ) -> PlanConfirmResult:
        """确认 Listing Plan 并**冻结整组逐 Listing payload**、创建 Submission + Job。

        需要 ``channel.publish``（Publisher/Admin）。两种输入（**二选一**）：

        - ``payloads``（``ComposedPlanPayloads``，推荐）：与计划组合严格对应
          （``one_listing_with_variations`` 恰好一项且 ``internal_sku=None``；
          ``one_listing_per_sku`` 每个 plan member 恰好一项、SKU 精确覆盖成员、
          顺序按 ``plan.members`` 确定）。确认时先编译整组为确定性 canonical
          **计划冻结清单**（单 Listing 时即文档本身，hash 与旧语义逐字节兼容；
          多 Listing 时为含 SKU 归属的 envelope），冻结于计划用于幂等/重放判等。
        - ``payload_document``（单文档旧调用）：**只在单 Listing 语义**下向后
          兼容；多成员 ``one_listing_per_sku`` 传单文档一律 fail-closed，绝不
          复制到多个 Submission。

        确认成功即创建：计划 CONFIRMED、按组合方式派生的 Listing（外部 ID 未回填）、
        QUEUED Submission（operation publish）、PENDING Job（job_type
        ``channel.publish``）——Browser/CLI **不等待平台 IO**，Job 由 Worker 领取；
        Worker 不解析计划清单，只发送每个 Submission 自己的原始渠道 payload。

        幂等：同计划 + 同整组 payload 重放返回既有 Submission/Job（不产生第二个
        Job）；任一子文档、顺序或 SKU 归属漂移 → ``ConflictError``（绝不半批）；
        任何既有 Listing/Submission 的归属或 payload 漂移在**状态迁移/写入之前**
        的只读预检中失败（失败调用连计划状态都不改变）；已取消/价格阻断计划 →
        稳定错误。
        """
        context = self._require_write(context, Capability.CHANNEL_PUBLISH)
        plan = self._store.get_plan(clean_identity_token(plan_id, field="plan_id"))
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": _REASON_NOT_FOUND},
            )
        if not isinstance(plan, ListingPlan):
            raise _state("store", _REASON_STORE_INVALID,
                         "the store returned an invalid plan row")
        self._verify_plan_packaging(plan, context)
        at = _resolve_at(at)
        entries = _resolve_confirm_entries(
            plan,
            payload_document=payload_document,
            payloads=payloads,
        )
        _validate_packaging_payloads(plan, entries)
        self._validate_user_product_payloads(plan, entries)
        recovery_source_ids = self._validate_recovery_confirmation(
            context, plan, recovery_confirmation,
        )
        recovery_previous_plan = plan if recovery_source_ids else None
        if self._payload_validator is not None and plan.status is ListingPlanStatus.DRAFT and plan.channel.value == "mercado_libre":
            account = self._require_account(plan.channel_account_key)
            results = self._official_validation_results(
                plan, entries, account, stop_on_failure=True,
            )
            if any(result.get("ok") is not True for result in results):
                cause_codes = list(dict.fromkeys(
                    code for result in results
                    for code in result.get("cause_codes", ())
                    if isinstance(code, str)
                ))[:8]
                raise InvalidArgumentError(
                    "the channel payload validation failed",
                    details={
                        "field": "payloads", "reason": "official_validation_failed",
                        "validation_failures": [dict(result) for result in results if result.get("ok") is not True][:8],
                        "cause_codes": cause_codes,
                    },
                )
        # 整组 → 确定性 canonical 计划冻结清单（幂等/hash 锚点；单 Listing 时即
        # 该 Listing 文档本身，保持既有冻结 hash 语义）。
        manifest_document = compose_plan_freeze_document(entries)
        frozen_manifest = freeze_payload(
            manifest_document,
            payload_schema_version=plan.schema_version,
            frozen_at=at,
        )
        # CONFIRMED：先做整组清单 hash 判等（输入级漂移 → ConflictError，保持既有
        # 语义；发生在任何行级预检/写入之前）。
        if plan.status is ListingPlanStatus.CONFIRMED:
            if (
                plan.frozen_payload is None
                or plan.frozen_payload.payload_sha256 != frozen_manifest.payload_sha256
            ):
                raise ConflictError(
                    "the plan payload set has already been frozen with different content",
                    details={"field": "payloads", "reason": _REASON_CONTENT_DRIFT},
                )
        elif plan.status is not ListingPlanStatus.DRAFT:
            raise _state("plan", _REASON_PLAN_NOT_CONFIRMED,
                         "only draft or confirmed plans may be confirmed")
        # 只读整组预检（**任何状态迁移/写入之前**；DRAFT 迁移前与 CONFIRMED 幂等
        # 重放都执行）：既有 Listing/Submission 归属与 payload 漂移在此失败，计划
        # 状态与全部行零变化（不把 DRAFT 改成 CONFIRMED、不补齐、不产生 Job）。
        derived, frozen_own = self._preflight_confirm_rows(
            plan, entries=entries, at=at
        )
        if plan.status is ListingPlanStatus.DRAFT:
            confirmed = confirm_listing_plan(
                context,
                plan,
                payload_document=manifest_document,
                at=at,
            )
            if not recovery_source_ids:
                self._store.save_plan(confirmed, expected_status=ListingPlanStatus.DRAFT)
            plan = confirmed
        submissions, jobs = self._persist_confirm_publish(
            context, plan, derived=derived, frozen_own=frozen_own, at=at,
            recovery_source_ids=recovery_source_ids,
            recovery_previous_plan=recovery_previous_plan,
            recovery_confirmation=recovery_confirmation,
        )
        return PlanConfirmResult(plan=plan, submissions=submissions, jobs=jobs)

    def _validate_recovery_confirmation(
        self, context: ExecutionContext, plan: ListingPlan, confirmation: object | None,
    ) -> Mapping[str, str]:
        """Recovery association is a command-layer hard gate, including non-Web callers."""
        getter = getattr(self._store, "get_publish_recovery", None)
        metadata = getter(plan.plan_id) if callable(getter) else None
        if metadata is None:
            if confirmation is not None:
                raise InvalidArgumentError("recovery confirmation does not match this plan",
                                           details={"field": "recovery_confirmation", "reason": "not_recovery_plan"})
            return {}
        if plan.channel.value != "paris" or not isinstance(confirmation, Mapping):
            raise InvalidArgumentError("recovery confirmation is required",
                                       details={"field": "recovery_confirmation", "reason": "required"})
        from .paris_publish_recovery import _fingerprint, _source_binding_matches
        source = self._store.get_plan(str(metadata.get("source_plan_id", "")))
        if not isinstance(source, ListingPlan):
            raise ConflictError("the source plan is no longer available",
                                details={"field": "source_plan_id", "reason": "source_changed_since_preview"})
        source_rows = tuple(self._store.list_submissions_for_plan(source.plan_id))
        source_listings = tuple(self._store.list_listings_for_plan(source.plan_id))
        source_ids = tuple(metadata.get("source_submission_ids", ()))
        actual = _fingerprint(source, source_rows, source_listings, source_ids)
        if (not _source_binding_matches(source, source_rows, source_listings, source_ids,
                                        str(metadata.get("source_fingerprint")), context=context)
                or confirmation.get("expected_source_fingerprint") != actual):
            raise ConflictError("the source publish changed after recovery preview",
                                details={"field": "source_fingerprint", "reason": "source_changed_since_preview"})
        latest: dict[str, Submission] = {}
        for row in source_rows:
            if row.payload.payload_schema_version != "paris.publish.v2":
                continue
            prior = latest.get(row.listing_key)
            if prior is None or (row.created_at, row.submission_id) > (prior.created_at, prior.submission_id):
                latest[row.listing_key] = row
        unknown_ids: list[str] = []
        selected_rows: dict[str, Submission] = {}
        for source_id in source_ids:
            row = self._store.get_submission(source_id)
            if row is None or row.plan_id != source.plan_id or latest.get(row.listing_key) != row:
                raise ConflictError("a selected source unit changed after recovery preview",
                                    details={"field": "source_submission_ids", "reason": "source_unit_changed"})
            listing = self._store.get_listing(row.channel_account_key, row.listing_key)
            if (listing is None or listing.external_listing_id is not None
                    or listing.created_from_plan_id != source.plan_id):
                raise ConflictError("a source listing became bound after recovery preview",
                                    details={"field": "listing", "reason": "source_listing_bound"})
            jobs = tuple(self._store.list_jobs_for_submission(source_id))
            if any(job.status.value in ("pending", "running") for job in jobs):
                raise ConflictError("a source job is still active",
                                    details={"field": "source_submission_id", "reason": "source_job_active"})
            from .paris_publish_recovery import _needs_attestation
            if _needs_attestation(row):
                unknown_ids.append(source_id)
            elif row.status not in (SubmissionStatus.FAILED, SubmissionStatus.CANCELED):
                # Queued work is canceled before a recovery draft is created.
                raise ConflictError("a source unit is not safely recoverable",
                                    details={"field": "source_submission_id", "reason": "source_unit_changed"})
            selected_rows[row.listing_key] = row
        if unknown_ids:
            if (not context.has_capability(Capability.ADMIN)
                    or confirmation.get("manual_not_found") is not True
                    or confirmation.get("duplicate_risk_acknowledged") is not True
                    or not isinstance(confirmation.get("reason"), str)
                    or not confirmation.get("reason", "").strip()):
                raise PermissionDeniedError("Admin absence and duplicate-risk attestations are required",
                                            details={"field": "recovery_confirmation", "reason": "unknown_attestation_required"})
        if not source_ids:
            raise InvalidStateError("the recovery plan has no source units",
                                    details={"field": "source_submission_ids", "reason": "empty"})
        source_by_listing = dict(_derive_listing_keys(source))
        expected_members: dict[str, PlanMember] = {}
        for listing_key, source_member in source_by_listing.items():
            if listing_key not in selected_rows:
                continue
            candidates = source.members if source_member is None else (source_member,)
            for original in candidates:
                expected_members[original.sale_key] = original
        if set(expected_members) != {member.sale_key for member in plan.members}:
            raise ConflictError("the recovery draft must preserve the complete selected listing units",
                                details={"field": "members", "reason": "recovery_member_set_drift"})
        if any(not self._recovery_member_preserved(
                expected_members[member.sale_key], member) for member in plan.members):
            raise ConflictError("a recovery member differs from its frozen source unit",
                                details={"field": "members", "reason": "recovery_member_drift"})
        mapping: dict[str, str] = {}
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS or plan.members[0].packaging_kind == "fixed_bundle":
            source_row = next(iter(selected_rows.values())) if len(selected_rows) == 1 else None
            if source_row is None:
                raise ConflictError("the recovery listing unit mapping changed",
                                    details={"reason": "source_unit_mapping_invalid"})
            mapping = {member.sale_key: source_row.submission_id for member in plan.members}
        else:
            for member in plan.members:
                source_listing_key = next((key for key, source_member in source_by_listing.items()
                                           if source_member is not None and source_member.sale_key == member.sale_key), None)
                source_row = selected_rows.get(source_listing_key or "")
                if source_row is None:
                    raise ConflictError("a recovery member differs from its frozen source unit",
                                        details={"field": "members", "reason": "recovery_member_drift"})
                mapping[member.sale_key] = source_row.submission_id
        if set(mapping) != {member.sale_key for member in plan.members}:
            raise ConflictError("the recovery plan contains an unmapped member",
                                details={"reason": "source_unit_mapping_invalid"})
        if tuple(plan.hero_version_refs) != tuple(source.hero_version_refs):
            raise ConflictError("recovery media references must match the source plan",
                                details={"field": "hero_version_refs", "reason": "recovery_media_drift"})
        return mapping

    @staticmethod
    def _recovery_member_preserved(source: PlanMember, current: PlanMember) -> bool:
        return source == current

    def _preflight_confirm_rows(
        self,
        plan: ListingPlan,
        *,
        entries: Sequence[ListingPayload],
        at: object | None,
    ) -> tuple[tuple[tuple[str, PlanMember | None], ...], tuple[FrozenPayload, ...]]:
        """只读整组预检（**任何写入/状态迁移之前**；失败抛稳定错误、零副作用）。

        核对（fail-closed）：计划既有 Submission/Listing 必须归属当前 derived
        Listing 集；derived-key 既有 Listing 必须归属本计划；每个既有 Submission
        的 payload 必须与其对应 ``entries`` 子文档冻结结果逐字节一致。任何漂移先
        抛稳定 ``InvalidStateError``，不新增/不修改任何 Listing/Submission/Job ——
        ``confirm_plan`` 在状态迁移前调用本方法，失败调用连计划状态都不改变。

        返回 ``(derived, frozen_own)``：确定性派生的 (listing_key, member) 与按
        ``plan.schema_version`` 冻结的逐 Listing own payload（此处已冻结并核对，
        补齐阶段直接复用，不二次冻结/校验）。
        """
        derived = _derive_listing_keys(plan)
        if len(entries) != len(derived):
            raise _state("payloads", "payload_listing_mismatch",
                         "per-listing payloads must align with the derived listings")
        derived_keys = frozenset(listing_key for listing_key, _member in derived)
        at_aware = _resolve_at(at)
        plan_submissions = tuple(self._store.list_submissions_for_plan(plan.plan_id))
        replacement_deletes = tuple(
            row for row in plan_submissions
            if row.payload.payload_schema_version == FORBIDDEN_DELETE_PAYLOAD_SCHEMA
        )
        if replacement_deletes:
            self._validate_replacement_deletes(plan, derived, replacement_deletes)
        for row in plan_submissions:
            if (row.payload.payload_schema_version != FORBIDDEN_DELETE_PAYLOAD_SCHEMA
                    and row.listing_key not in derived_keys):
                raise _state(
                    "submission",
                    _REASON_SUBMISSION_NOT_DERIVED,
                    "a plan submission does not belong to any derived listing",
                )
        plan_listings = tuple(self._store.list_listings_for_plan(plan.plan_id))
        for listing in plan_listings:
            if listing.listing_key not in derived_keys:
                raise _state(
                    "listing",
                    _REASON_LISTING_NOT_DERIVED,
                    "a plan listing does not match the derived listing set",
                )
        by_listing = {
            row.listing_key: row for row in plan_submissions
            if row.payload.payload_schema_version != FORBIDDEN_DELETE_PAYLOAD_SCHEMA
        }
        frozen_own: list[FrozenPayload] = []
        for (listing_key, _member), entry in zip(derived, entries):
            # 每个 Submission 独立冻结自己的子文档（同一 schema 版本；内容确定性）。
            own_payload = freeze_payload(
                entry.document,
                payload_schema_version=plan.schema_version,
                frozen_at=at_aware,
            )
            frozen_own.append(own_payload)
            existing_listing = self._store.get_listing(
                plan.channel_account_key, listing_key
            )
            if (
                existing_listing is not None
                and existing_listing.created_from_plan_id != plan.plan_id
            ):
                raise _state(
                    "listing",
                    _REASON_LISTING_NOT_DERIVED,
                    "an existing listing identity does not belong to this plan",
                )
            expected_old_key = self._replacement_old_listing_key(plan, _member)
            if (existing_listing is not None and expected_old_key is not None
                    and existing_listing.supersedes_listing_key != expected_old_key):
                raise _state("listing", "replacement_supersedes_drift",
                             "replacement listing does not preserve its source relationship")
            submission = by_listing.get(listing_key)
            if (
                submission is not None
                and submission.payload.payload_bytes != own_payload.payload_bytes
            ):
                raise _state(
                    "submission",
                    _REASON_SUBMISSION_PAYLOAD_DRIFT,
                    "an existing submission does not carry this listing's frozen payload",
                )
        return derived, tuple(frozen_own)

    def _validate_replacement_deletes(
        self, plan: ListingPlan,
        derived: Sequence[tuple[str, PlanMember | None]],
        delete_rows: Sequence[Submission],
    ) -> None:
        """Bind every replacement member to exactly one confirmed external deletion."""
        if len(delete_rows) != len(derived):
            raise _state("submission", "replacement_delete_set_mismatch",
                         "replacement plan must have one completed deletion per SKU")
        covered: set[str] = set()
        for row in delete_rows:
            if (row.operation is not SubmissionOperation.UPDATE
                    or row.plan_id != plan.plan_id
                    or row.payload.payload_bytes != b'{"deleted":"true"}'
                    or row.status is not SubmissionStatus.SUCCEEDED):
                raise _state("submission", "replacement_delete_not_complete",
                             "replacement listing deletion has not been confirmed")
            old = self._store.get_listing(row.channel_account_key, row.listing_key)
            if (old is None or old.lifecycle_status is not ListingLifecycleStatus.EXTERNAL_DELETED
                    or old.channel is not plan.channel
                    or old.channel_account_key != plan.channel_account_key
                    or old.product_key != plan.product_key or len(old.members) != 1):
                raise _state("listing", "replacement_delete_binding_invalid",
                             "replacement deletion does not match the new plan")
            if old.listing_key in {key for key, _member in derived}:
                raise _state("listing", "replacement_listing_identity_collision",
                             "replacement source and target listing identities must differ")
            sku = old.members[0].internal_sku
            if sku in covered or not any(
                member is not None and member.internal_sku == sku
                for _listing_key, member in derived
            ):
                raise _state("listing", "replacement_delete_binding_invalid",
                             "replacement deletion SKU does not match the new plan")
            covered.add(sku)
        expected = {member.internal_sku for _key, member in derived if member is not None}
        if covered != expected:
            raise _state("listing", "replacement_delete_set_mismatch",
                         "replacement plan must cover each deleted SKU exactly once")

    def _replacement_old_listing_key(self, plan: ListingPlan, member: PlanMember | None) -> str | None:
        if member is None:
            return None
        for row in self._store.list_submissions_for_plan(plan.plan_id):
            if row.payload.payload_schema_version != FORBIDDEN_DELETE_PAYLOAD_SCHEMA:
                continue
            old = self._store.get_listing(row.channel_account_key, row.listing_key)
            if old is not None and member.internal_sku in old.member_skus:
                return old.listing_key
        # A remotely closed, zero-sale listing has no delete submission. Preserve its
        # identity as supersedes only when the SQLite audit event proves that this
        # exact stopped listing was accepted through the closed-release workflow.
        if (plan.channel.value == "mercado_libre" and plan.listing_mode == "one_listing_per_sku"
                and member.packaging_kind == "uniform" and member.units_per_sale == 1):
            account_listings = tuple(self._store.list_listings_for_account(plan.channel_account_key))
            superseded = {old.supersedes_listing_key for old in account_listings
                          if old.created_from_plan_id != plan.plan_id and old.supersedes_listing_key is not None}
            candidates = [old for old in account_listings
                          if old.product_key == plan.product_key
                          and old.channel is plan.channel
                          and old.listing_mode == "one_listing_per_sku"
                          and old.lifecycle_status is ListingLifecycleStatus.STOPPED
                          and old.listing_key not in superseded
                          and member.internal_sku in old.member_skus
                          and callable(getattr(self._store, "is_closed_listing_release_proven", None))
                          and self._store.is_closed_listing_release_proven(plan.channel_account_key, old.listing_key)]
            if len(candidates) > 1:
                raise _state("listing", "closed_release_source_ambiguous",
                             "more than one verified closed listing matches this SKU")
            if candidates:
                return candidates[0].listing_key
        return None

    def _persist_confirm_publish(
        self,
        context: ExecutionContext,
        plan: ListingPlan,
        *,
        derived: Sequence[tuple[str, PlanMember | None]],
        frozen_own: Sequence[FrozenPayload],
        at: object | None,
        recovery_source_ids: Mapping[str, str] | None = None,
        recovery_previous_plan: ListingPlan | None = None,
        recovery_confirmation: object | None = None,
    ) -> tuple[tuple[Submission, ...], tuple[Job, ...]]:
        """补齐阶段：只读整组预检已在状态迁移前完成（``_preflight_confirm_rows``），
        本方法只做确定性收敛补齐，不含任何漂移校验失败路径。

        每个派生 Listing 选择预检阶段已冻结的 ``frozen_own`` 子文档写入自己的
        Submission（Worker 只发送该文档，不解析计划清单）；已存在的
        Listing/Submission/开放 Job 跳过、缺失的补齐（崩溃重放安全）——同计划同整组
        重放返回既有 Submission/Job，不产生第二个 Job。
        """
        derived_rows = tuple(derived)
        recovery_source_ids = recovery_source_ids or {}
        if len(derived_rows) != len(frozen_own):
            raise _state("payloads", "payload_listing_mismatch",
                         "per-listing payloads must align with the derived listings")
        if recovery_source_ids:
            if recovery_previous_plan is None:
                raise _state("plan", "recovery_previous_plan_missing",
                             "the recovery draft state is unavailable")
            return self._persist_confirm_publish_recovery(
                context, plan, recovery_previous_plan,
                derived=derived_rows, frozen_own=frozen_own, at=at,
                recovery_source_ids=recovery_source_ids,
                recovery_confirmation=recovery_confirmation,
            )
        existing = {
            row.listing_key: row
            for row in self._store.list_submissions_for_plan(plan.plan_id)
            if row.payload.payload_schema_version != FORBIDDEN_DELETE_PAYLOAD_SCHEMA
        }
        submissions: list[Submission] = []
        jobs: list[Job] = []
        for index, (listing_key, member) in enumerate(derived_rows):
            listing = self._store.get_listing(plan.channel_account_key, listing_key)
            if listing is None:
                listing = self._build_listing_for_confirm(
                    context,
                    plan,
                    listing_key=listing_key,
                    members=plan.members if member is None else (member,),
                    at=at,
                )
                self._store.save_listing(listing)
            own_payload = frozen_own[index]
            submission = existing.get(listing_key)
            expected_source_id = None
            if member is None:
                expected_source_id = next(iter(recovery_source_ids.values()), None) if recovery_source_ids else None
            elif member.sale_key in recovery_source_ids:
                expected_source_id = recovery_source_ids[member.sale_key]
            if submission is None:
                created = create_submission(
                    context,
                    submission_id=f"sub-{listing_key}",
                    operation=SubmissionOperation.PUBLISH,
                    listing=listing,
                    payload=own_payload,
                    plan=plan,
                    source_revision_id=plan.source_revision_id,
                    resubmits_submission_id=expected_source_id,
                    created_at=at,
                )
                submission = queue_submission(context, created, at=at)
                self._store.save_submission(submission, expected_status=SubmissionStatus.DRAFT)
            elif submission.resubmits_submission_id != expected_source_id:
                raise _state("submission", "recovery_source_link_drift",
                             "an existing recovery submission has a different source")
            submissions.append(submission)
            open_jobs = [
                row for row in self._store.list_jobs_for_submission(submission.submission_id)
                if row.status in (JobStatus.PENDING, JobStatus.RUNNING)
            ]
            prior_jobs = tuple(self._store.list_jobs_for_submission(submission.submission_id))
            if open_jobs:
                jobs.append(open_jobs[0])
            elif submission.status is SubmissionStatus.QUEUED or not prior_jobs:
                # 新确认或崩溃收敛：为 QUEUED Submission 创建 PENDING Job。
                job = self._build_job(context, submission, job_type=JOB_TYPE_PUBLISH, at=at)
                self._store.create_job(job)
                jobs.append(job)
            else:
                # 重放已执行/已阻断项：**不产生第二个 Job**（结果行数保持配对）。
                jobs.append(prior_jobs[-1])
        return tuple(submissions), tuple(jobs)

    def _persist_confirm_publish_recovery(
        self, context: ExecutionContext, plan: ListingPlan, previous: ListingPlan, *,
        derived: Sequence[tuple[str, PlanMember | None]],
        frozen_own: Sequence[FrozenPayload], at: object | None,
        recovery_source_ids: Mapping[str, str], recovery_confirmation: object | None,
    ) -> tuple[tuple[Submission, ...], tuple[Job, ...]]:
        """Recovery confirmation commits lineage and the full publish bundle atomically."""
        committer = getattr(self._store, "confirm_publish_recovery", None)
        if not callable(committer):
            raise InvalidStateError("atomic publish recovery confirmation is unavailable",
                                    details={"reason": "recovery_confirmation_unavailable"})
        at_value = _resolve_at(at)
        listings: list[ChannelListing] = []
        submissions: list[Submission] = []
        jobs: list[Job] = []
        for index, (listing_key, member) in enumerate(derived):
            existing_listing = self._store.get_listing(plan.channel_account_key, listing_key)
            if existing_listing is not None:
                if existing_listing.created_from_plan_id != plan.plan_id:
                    raise _state("listing", _REASON_LISTING_NOT_DERIVED,
                                 "an existing listing identity does not belong to this plan")
                listing = existing_listing
            else:
                listing = self._build_listing_for_confirm(
                    context, plan, listing_key=listing_key,
                    members=plan.members if member is None else (member,), at=at_value,
                )
            source_id = (next(iter(recovery_source_ids.values()), None) if member is None
                         else recovery_source_ids.get(member.sale_key))
            if source_id is None:
                raise ConflictError("a recovery listing has no source submission",
                                    details={"field": "members", "reason": "source_unit_mapping_invalid"})
            current = next((row for row in self._store.list_submissions_for_listing(
                plan.channel_account_key, listing_key
            ) if row.plan_id == plan.plan_id), None)
            if current is not None:
                if current.resubmits_submission_id != source_id or current.payload.payload_bytes != frozen_own[index].payload_bytes:
                    raise ConflictError("the recovery submission changed after confirmation",
                                        details={"field": "submission", "reason": "recovery_submission_drift"})
                prior_jobs = tuple(self._store.list_jobs_for_submission(current.submission_id))
                if not prior_jobs:
                    raise ConflictError("the recovery job is missing", details={"reason": "recovery_job_missing"})
                listings.append(listing)
                submissions.append(current)
                jobs.append(prior_jobs[-1])
                continue
            created = create_submission(
                context, submission_id=f"sub-{listing_key}",
                operation=SubmissionOperation.PUBLISH, listing=listing,
                payload=frozen_own[index], plan=plan,
                source_revision_id=plan.source_revision_id,
                resubmits_submission_id=source_id, created_at=at_value,
            )
            queued = queue_submission(context, created, at=at_value)
            job = self._build_job(context, queued, job_type=JOB_TYPE_PUBLISH, at=at_value)
            listings.append(listing)
            submissions.append(queued)
            jobs.append(job)
        now = plan.confirmed_at or at_value
        recovery_metadata = self._store.get_publish_recovery(plan.plan_id)
        if not isinstance(recovery_metadata, Mapping):
            raise InvalidStateError("the recovery association is missing",
                                    details={"reason": "recovery_association_missing"})
        attestation = recovery_confirmation if isinstance(recovery_confirmation, Mapping) else {}
        from .paris_publish_recovery import _needs_attestation
        source_rows = tuple(self._store.list_submissions_for_plan(str(recovery_metadata["source_plan_id"])))
        selected_ids = set(recovery_metadata["source_submission_ids"])
        unknown_ids = tuple(row.submission_id for row in source_rows
                            if row.submission_id in selected_ids and _needs_attestation(row))
        reason = attestation.get("reason") if isinstance(attestation.get("reason"), str) else None
        event = AuditEvent.from_context(
            context, event_id=f"audit-recovery-confirm-{plan.plan_id}",
            action="channel.paris_publish_recovery.confirm", object_type="channel.plan",
            object_id=plan.plan_id, result=AuditResult.SUCCESS,
            reason=reason or "确认 Paris 发布恢复计划", occurred_at=now,
            change_summary={
                "source_plan_id": recovery_metadata["source_plan_id"],
                "source_submission_ids": list(recovery_metadata["source_submission_ids"]),
                "source_fingerprint": recovery_metadata["source_fingerprint"],
                "confirmed_source_fingerprint": attestation.get("expected_source_fingerprint"),
                "unknown_submission_ids": list(unknown_ids),
                "manual_not_found_attested": bool(attestation.get("manual_not_found")),
                "duplicate_publish_risk_acknowledged": bool(attestation.get("duplicate_risk_acknowledged")),
                "new_reservation_created": True,
                "source_unknown_reservation_retained": True,
            },
        )
        committer(
            previous_plan=previous, confirmed_plan=plan,
            listings=tuple(listings), submissions=tuple(submissions), jobs=tuple(jobs),
            recovery_confirmation=attestation, audit_event=event,
            context=context, write_gate=self._write_gate,
        )
        return tuple(submissions), tuple(jobs)

    def _build_listing_for_confirm(
        self,
        context: ExecutionContext,
        plan: ListingPlan,
        *,
        listing_key: str,
        members: Sequence[Any],
        at: object | None,
    ) -> ChannelListing:
        """为确认路径构造本地 Listing（Publisher 已校验；member 已按模式裁剪）。"""
        listing_members: list[ListingMember] = []
        for member in members:
            if not isinstance(member, PlanMember):
                raise _invalid("members", "invalid_member", "members must be PlanMember")
            listing_members.append(
                ListingMember(
                    member_key=f"{listing_key}-{member.sale_key}",
                    product_key=plan.product_key,
                    variant_key=member.variant_key,
                    internal_sku=member.internal_sku,
                    seller_sku=member.seller_sku,
                    sale_identity=member.sale_identity,
                    components=member.components,
                    packaging_kind=member.packaging_kind,
                    packaging_name=member.packaging_name,
                )
            )
        return ChannelListing(
            listing_key=listing_key,
            channel=plan.channel,
            channel_account_key=plan.channel_account_key,
            listing_mode=plan.listing_mode,
            members=tuple(listing_members),
            product_key=plan.product_key,
            source_revision_id=plan.source_revision_id,
            created_from_plan_id=plan.plan_id,
            created_by=context.actor,
            created_at=_resolve_at(at),
            supersedes_listing_key=self._replacement_old_listing_key(plan, members[0] if len(members) == 1 else None),
        )

    def _build_job(
        self,
        context: ExecutionContext,
        submission: Submission,
        *,
        job_type: str,
        at: object | None,
    ) -> Job:
        """为该 Submission 派生下一个 Job 身份并构造 PENDING Job。"""
        sequence = len(tuple(self._store.list_jobs_for_submission(submission.submission_id))) + 1
        created_at = _resolve_at(at)
        return Job(
            job_id=f"{submission.submission_id}.job.{sequence}",
            job_type=job_type,
            submission_id=submission.submission_id,
            created_by=context.actor,
            created_at=created_at,
            status=JobStatus.PENDING,
        )

    # ------------------------------------------------------------ 计划/提交取消

    def cancel_plan(
        self,
        context: object,
        *,
        plan_id: object,
        reason: object,
        at: object | None = None,
    ) -> ListingPlan:
        """取消已确认计划（需要 ``channel.publish``；V2 13.4）。

        - 取消**只影响未发送**的 Submission（confirmed/queued/blocked），其 PENDING
          Job 一并取消（SENDING/UNKNOWN/SUCCEEDED 不可取消，fail-closed）。
        - 计划已有已发送/成功 Submission（多 Submission 计划）→ 计划进入
          ``partially_canceled``；全部可取消 → 计划 → ``canceled``。
        - ``blocked_price_changed``/``partially_canceled`` 计划可再次取消（→
          ``canceled``）；DRAFT 计划删除属 Repository 层，不在此取消。
        """
        context = self._require_write(context, Capability.CHANNEL_PUBLISH)
        reason_text = clean_required_free_text(reason, field="reason")
        plan = self._store.get_plan(clean_identity_token(plan_id, field="plan_id"))
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": _REASON_NOT_FOUND},
            )
        if plan.status not in (
            ListingPlanStatus.CONFIRMED,
            ListingPlanStatus.BLOCKED_PRICE_CHANGED,
            ListingPlanStatus.PARTIALLY_CANCELED,
        ):
            raise _state("plan", _REASON_PLAN_CANCEL_STATE,
                         "only confirmed or blocked plans may be cancelled")
        at = _resolve_at(at)
        submissions = tuple(self._store.list_submissions_for_plan(plan.plan_id))
        in_flight = [
            row for row in submissions
            if row.status
            in (SubmissionStatus.SENDING, SubmissionStatus.UNKNOWN,
                SubmissionStatus.RECONCILING, SubmissionStatus.SUCCEEDED)
        ]
        # 取消只影响未发送项（confirmed/queued/blocked）：
        for row in submissions:
            if row.status not in (
                SubmissionStatus.CONFIRMED, SubmissionStatus.QUEUED, SubmissionStatus.BLOCKED
            ):
                continue
            canceled = cancel_submission(context, row, reason=reason_text, at=at)
            self._store.save_submission(canceled, expected_status=row.status)
            self._cancel_pending_jobs(context, row.submission_id, at=at)
        # 计划有不可取消的已发送/成功项（多 Submission）→ PARTIALLY_CANCELED；
        # 否则 → CANCELED（partial=True 只允许从 CONFIRMED 进入）。
        partial = plan.status is ListingPlanStatus.CONFIRMED and bool(in_flight)
        if partial:
            canceled_plan = cancel_listing_plan(context, plan, reason=reason_text,
                                                at=at, partial=True)
        else:
            canceled_plan = cancel_listing_plan(context, plan, reason=reason_text, at=at)
        self._store.save_plan(canceled_plan, expected_status=plan.status)
        return canceled_plan

    def cancel_submission(
        self,
        context: object,
        *,
        submission_id: object,
        reason: object,
        at: object | None = None,
    ) -> SubmissionActionResult:
        """取消 Submission（需要 ``channel.publish``；V2 13.4）。

        只允许 ``confirmed``/``queued``/``blocked`` → ``canceled``（保留历史）；
        ``sending``/``unknown``/``succeeded`` 不可取消（fail-closed）。同时取消该
        Submission 的全部 PENDING Job。
        """
        context = self._require_write(context, Capability.CHANNEL_PUBLISH)
        reason_text = clean_required_free_text(reason, field="reason")
        submission = self._store.get_submission(
            clean_identity_token(submission_id, field="submission_id")
        )
        if submission is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": _REASON_NOT_FOUND},
            )
        if not submission.can_cancel:
            raise _state("submission", _REASON_SUBMISSION_NOT_CANCELLABLE,
                         "only confirmed, queued or blocked submissions may be cancelled")
        at = _resolve_at(at)
        canceled = cancel_submission(context, submission, reason=reason_text, at=at)
        self._store.save_submission(canceled, expected_status=submission.status)
        jobs = self._cancel_pending_jobs(context, submission.submission_id, at=at)
        return SubmissionActionResult(submission=canceled, jobs=jobs)

    def _cancel_pending_jobs(
        self, context: ExecutionContext, submission_id: str, *, at: object | None
    ) -> tuple[Job, ...]:
        """取消某 Submission 的全部 PENDING Job（RUNNING 的 Job 不可取消）。"""
        resulting: list[Job] = []
        for job in self._store.list_jobs_for_submission(submission_id):
            if job.status is JobStatus.PENDING:
                canceled = job.cancel(by=context.actor, at=at)
                self._store.save_job(canceled, expected_status=JobStatus.PENDING)
                resulting.append(canceled)
            else:
                resulting.append(job)
        return tuple(resulting)

    # ------------------------------------------------------------ blocked → requeue

    def requeue_submission(
        self,
        context: object,
        *,
        submission_id: object,
        at: object | None = None,
    ) -> SubmissionActionResult:
        """把 BLOCKED Submission 重新入队（需要 ``channel.publish``）。

        BLOCKED → QUEUED 并创建新 PENDING Job；发送前门禁在 Worker 领取时重新
        执行（用户修复后显式「重新检查并执行」，V2 13.3）。重复入队（已 QUEUED 且
        有开放 Job）幂等返回既有状态。
        """
        context = self._require_write(context, Capability.CHANNEL_PUBLISH)
        submission = self._store.get_submission(
            clean_identity_token(submission_id, field="submission_id")
        )
        if submission is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": _REASON_NOT_FOUND},
            )
        if submission.payload.payload_schema_version == FORBIDDEN_DELETE_PAYLOAD_SCHEMA:
            raise _state("submission", "forbidden_delete_requires_admin_workflow",
                         "forbidden deletion cannot use generic requeue")
        if submission.payload.payload_schema_version in ('paris.public_media_repair.v1', 'paris.public_media_recovery.v1', 'paris.public_media_validation_recovery.v1', 'paris.derived_media_replace.v1', 'paris.stock_repair.v1'):
            raise _state('submission', 'public_media_repair_already_claimed',
                         'public media repair cannot use generic requeue')
        if submission.status is SubmissionStatus.BLOCKED:
            requeued = submission.requeue(at=at)
            self._store.save_submission(requeued, expected_status=SubmissionStatus.BLOCKED)
            submission = requeued
        elif submission.status is SubmissionStatus.QUEUED:
            pass  # 幂等重放
        else:
            raise _state("submission", _REASON_SUBMISSION_NOT_REQUEUEABLE,
                         "only a blocked submission may be requeued")
        at = _resolve_at(at)
        jobs = self._ensure_open_job(context, submission, job_type=JOB_TYPE_PUBLISH, at=at)
        return SubmissionActionResult(submission=submission, jobs=jobs)

    def _ensure_open_job(
        self,
        context: ExecutionContext,
        submission: Submission,
        *,
        job_type: str,
        at: object | None,
    ) -> tuple[Job, ...]:
        """确保 Submission 恰有一个开放（PENDING/RUNNING）Job；幂等收敛。"""
        jobs = tuple(self._store.list_jobs_for_submission(submission.submission_id))
        if any(job.status in (JobStatus.PENDING, JobStatus.RUNNING) for job in jobs):
            return jobs
        job = self._build_job(context, submission, job_type=job_type, at=at)
        self._store.create_job(job)
        return jobs + (job,)

    # ------------------------------------------------------------ failed → resubmit

    def resubmit_submission(
        self,
        context: object,
        *,
        submission_id: object,
        at: object | None = None,
    ) -> SubmissionActionResult:
        """显式重新提交（需要 ``channel.publish``；仅 Publisher/Admin）。

        只允许从**终态** ``failed``/``needs_review`` 发起；生成**新** Submission
        （新 id、新幂等键），经 ``resubmits_submission_id`` 引用原记录；payload 复用
        原冻结 payload（用户修正数据时由调用方另行创建新计划/新 Submission，V2
        13.2 禁止自动重发、重提永远显式）。新 Submission 直接 QUEUED 并创建
        PENDING Job。
        """
        context = self._require_write(context, Capability.CHANNEL_PUBLISH)
        original = self._store.get_submission(
            clean_identity_token(submission_id, field="submission_id")
        )
        if original is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": _REASON_NOT_FOUND},
            )
        if original.payload.payload_schema_version == FORBIDDEN_DELETE_PAYLOAD_SCHEMA:
            raise _state("submission", "forbidden_delete_requires_admin_workflow",
                         "forbidden deletion cannot use generic resubmit")
        if original.payload.payload_schema_version == PARIS_REVIEW_REPAIR_SCHEMA:
            raise _state("submission", "paris_review_repair_requires_admin_workflow",
                         "Paris review repair cannot use generic resubmit")
        if original.payload.payload_schema_version in ('paris.public_media_repair.v1', 'paris.public_media_recovery.v1', 'paris.public_media_validation_recovery.v1', 'paris.derived_media_replace.v1', 'paris.stock_repair.v1'):
            raise _state('submission', 'public_media_repair_already_claimed',
                         'public media repair cannot use generic resubmit')
        if original.status not in (SubmissionStatus.FAILED, SubmissionStatus.NEEDS_REVIEW):
            raise _state("submission", _REASON_SUBMISSION_NOT_RESUBMITTABLE,
                         "resubmit requires a terminal failed or needs_review submission")
        unresolved_send = any(
            attempt.kind is AttemptKind.SEND
            and (
                attempt.outcome is AttemptOutcome.UNKNOWN
                or (
                    attempt.outcome is AttemptOutcome.FAILED
                    and (attempt.error is None or not attempt.error.no_remote_side_effect)
                )
            )
            for attempt in original.attempts
        )
        if unresolved_send:
            raise _state(
                "submission",
                "send_outcome_requires_reconciliation",
                "a send without proven absence cannot be resubmitted",
            )
        listing = self._store.get_listing(original.channel_account_key, original.listing_key)
        if listing is None:
            raise _state("store", _REASON_STORE_INVALID,
                         "the referenced listing is missing")
        at = _resolve_at(at)
        siblings = tuple(
            self._store.list_submissions_for_listing(
                original.channel_account_key, original.listing_key
            )
        )
        new_id = f"sub-{original.listing_key}-r{len(siblings) + 1}"
        renewed = resubmit_submission(
            context,
            original,
            new_submission_id=new_id,
            payload=original.payload,
            created_at=at,
        )
        queued = queue_submission(context, renewed, at=at)
        self._store.save_submission(queued, expected_status=SubmissionStatus.DRAFT)
        jobs = self._ensure_open_job(context, queued, job_type=JOB_TYPE_PUBLISH, at=at)
        return SubmissionActionResult(submission=queued, jobs=jobs)

    # ------------------------------------------------------------ unknown → reconcile

    def reconcile_submission(
        self,
        context: object,
        *,
        submission_id: object,
        at: object | None = None,
    ) -> SubmissionActionResult:
        """发起 UNKNOWN 或歧义 FAILED 的只读核对（需要 ``channel.sync``，Viewer 可调用）。

        用户批准的中断恢复例外：仅 Worker 恢复标记、原 SEND UNKNOWN 且持久中断
        RECONCILE Job 与当前版本匹配时，可从 NEEDS_REVIEW 显式重新只读对账。
        已完成但仍不确定的对账不在此范围，不提供重新发送权限。
        UNKNOWN，以及最新 SEND 为 FAILED 且缺少无副作用证明的 FAILED，均可进入
        RECONCILING 并创建 ``channel.reconcile`` PENDING Job。Worker 只尝试既有只读
        查询，**不重发 payload**。此入口只提供本地核对流程，不推断渠道端空搜索/404
        对再次发送的安全保证，也不改变历史 SEND 的重提拦截。
        """
        context = self._require_write(context, Capability.CHANNEL_SYNC)
        submission = self._store.get_submission(
            clean_identity_token(submission_id, field="submission_id")
        )
        if submission is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": _REASON_NOT_FOUND},
            )
        interrupted = submission.is_interrupted_reconcile()
        if interrupted:
            plan = self._store.get_plan(submission.plan_id) if submission.plan_id else None
            listing = self._store.get_listing(submission.channel_account_key, submission.listing_key)
            if (plan is None or listing is None
                    or plan.channel_account_key != submission.channel_account_key
                    or listing.created_from_plan_id != submission.plan_id
                    or plan.source_revision_id != submission.source_revision_id):
                raise _state("submission", _REASON_SUBMISSION_NOT_RECONCILABLE,
                             "interrupted reconcile plan binding does not match")
            prior_jobs = tuple(self._store.list_jobs_for_submission(submission.submission_id))
            latest = max(prior_jobs, key=lambda row: row.created_at, default=None)
            if (
                latest is None or latest.job_type != JOB_TYPE_RECONCILE
                or latest.status is not JobStatus.UNKNOWN
                or latest.started_at is None
                or latest.finished_at != submission.updated_at
                or any(row.status in (JobStatus.PENDING, JobStatus.RUNNING) for row in prior_jobs)
            ):
                raise _state("submission", _REASON_SUBMISSION_NOT_RECONCILABLE,
                             "interrupted reconcile evidence does not match")
        if interrupted or submission.status is SubmissionStatus.UNKNOWN or (
            submission.status is SubmissionStatus.FAILED
            and has_ambiguous_latest_send_failure(submission)
        ):
            reconciling = submission.reconcile_start(at=at)
            self._store.save_submission(
                reconciling, expected_status=submission.status
            )
            submission = reconciling
        elif submission.status is SubmissionStatus.RECONCILING:
            pass  # 幂等重放
        else:
            raise _state("submission", _REASON_SUBMISSION_NOT_RECONCILABLE,
                         "reconcile requires UNKNOWN or a FAILED submission with an unresolved send")
        at = _resolve_at(at)
        jobs = self._ensure_open_job(context, submission, job_type=JOB_TYPE_RECONCILE, at=at)
        return SubmissionActionResult(submission=submission, jobs=jobs)

    # ------------------------------------------------------------ 描述显式补齐

    def preview_description_backfill(
        self, context: object, *, publish_submission_id: object
    ) -> DescriptionPreview:
        """只读预览描述补齐：从历史**成功** publish Submission 关联已确认计划冻结文案。

        需要 ``read``（不写、不过写门禁、不调用渠道）。返回目标 listing/account/
        来源与将写入的纯文本 + 内容哈希；写入口要求回传该哈希重校验（防「预览 A、
        写入 B」）。校验（任一不满足 → 稳定错误）：

        - 来源 Submission 存在、``operation=publish`` 且 ``succeeded``、有 ``plan_id``；
        - 计划存在、``confirmed``，且账号/计划与来源一致；
        - 目标 Listing 存在且已回填外部 ID，与来源账号/listing_key 一致；
        - 已确认描述归一后非空（空 → 无描述可补）。
        """
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                _MSG_READ_CAPABILITY, details={"reason": _REASON_READ_REQUIRED}
            )
        source, plan, listing, sequence = self._description_backfill_target(
            publish_submission_id
        )
        text = plan_description_plain_text(plan)
        if not text:
            raise InvalidArgumentError(
                "the confirmed plan carries no description",
                details={"field": "description", "reason": "empty"},
            )
        return DescriptionPreview(
            publish_submission_id=source.submission_id,
            plan_id=plan.plan_id,
            channel_account_key=source.channel_account_key,
            listing_key=source.listing_key,
            external_listing_id=listing.external_listing_id or "",
            plain_text=text,
            description_sha256=description_sha256(text),
            sequence=sequence,
        )

    def backfill_description(
        self,
        context: object,
        *,
        publish_submission_id: object,
        expected_description_sha256: object,
        at: object | None = None,
    ) -> DescriptionBackfillResult:
        """显式补齐描述（需要 ``channel.publish``；维护只读期间拒绝）。

        只补描述：创建**新的独立**描述步骤 Submission + ``channel.description``
        PENDING Job；**不**修改 Item/价格/图片，**不**重提 publish，**不**产生
        占用。要求调用方回传预览得到的内容哈希（不一致 →
        ``description_preview_stale``）。已有开放描述步骤 → ``description_step_open``
        （先解决再补）；已有相同文本的成功描述步骤 → 幂等返回既有结果。
        """
        context = self._require_write(context, Capability.CHANNEL_PUBLISH)
        expected = expected_description_sha256
        if not isinstance(expected, str) or not expected.strip():
            raise InvalidArgumentError(
                "expected_description_sha256 is required",
                details={"field": "expected_description_sha256", "reason": "missing"},
            )
        source, plan, listing, sequence = self._description_backfill_target(
            publish_submission_id
        )
        text = plan_description_plain_text(plan)
        if not text:
            raise InvalidArgumentError(
                "the confirmed plan carries no description",
                details={"field": "description", "reason": "empty"},
            )
        digest = description_sha256(text)
        if digest != expected.strip().lower():
            raise InvalidArgumentError(
                "the description preview does not match the confirmed text",
                details={"field": "expected_description_sha256",
                         "reason": _REASON_DESCRIPTION_PREVIEW_STALE},
            )
        existing = tuple(
            self._store.list_submissions_for_listing(
                source.channel_account_key, source.listing_key
            )
        )
        for row in existing:
            if not is_description_submission(row):
                continue
            if not isinstance(row, Submission) or row.plan_id != plan.plan_id:
                continue
            if is_open_description_step(row):
                raise _state(
                    "description", _REASON_DESCRIPTION_STEP_OPEN,
                    "an open description step already exists for this listing",
                )
        for row in existing:
            if not is_description_submission(row) or not isinstance(row, Submission):
                continue
            if row.plan_id != plan.plan_id or row.status is not SubmissionStatus.SUCCEEDED:
                continue
            if description_sha256(_description_text_of(row)) != digest:
                continue
            jobs = tuple(self._store.list_jobs_for_submission(row.submission_id))
            if jobs:
                return DescriptionBackfillResult(
                    preview=self._preview_of(source, plan, listing, text, sequence),
                    submission=row,
                    job=jobs[-1],
                )
        built = build_description_step(
            publish_submission=source,
            plan=plan,
            listing=listing,
            created_by=context.actor,
            at=_resolve_at(at),
            sequence=sequence,
        )
        if built is None:  # 理论上前面已排除空描述；防御
            raise InvalidArgumentError(
                "the confirmed plan carries no description",
                details={"field": "description", "reason": "empty"},
            )
        submission, job = built
        try:
            self._store.create_description_step(submission, job)
        except ConflictError:
            raise _state(
                "description", _REASON_DESCRIPTION_ALREADY_APPLIED,
                "a description step with this identity already exists",
            ) from None
        return DescriptionBackfillResult(
            preview=self._preview_of(source, plan, listing, text, sequence),
            submission=submission,
            job=job,
        )

    def _preview_of(
        self,
        source: Submission,
        plan: ListingPlan,
        listing: ChannelListing,
        text: str,
        sequence: int,
    ) -> DescriptionPreview:
        return DescriptionPreview(
            publish_submission_id=source.submission_id,
            plan_id=plan.plan_id,
            channel_account_key=source.channel_account_key,
            listing_key=source.listing_key,
            external_listing_id=listing.external_listing_id or "",
            plain_text=text,
            description_sha256=description_sha256(text),
            sequence=sequence,
        )

    def _description_backfill_target(
        self, publish_submission_id: object
    ) -> tuple[Submission, ListingPlan, ChannelListing, int]:
        """校验并返回补齐目标（来源 Submission/确认计划/Listing/下一个序号）。"""
        source = self._store.get_submission(
            clean_identity_token(publish_submission_id, field="publish_submission_id")
        )
        if source is None or not isinstance(source, Submission):
            raise NotFoundError(
                "the publish submission does not exist",
                details={"field": "publish_submission_id", "reason": _REASON_NOT_FOUND},
            )
        if (
            source.operation is not SubmissionOperation.PUBLISH
            or source.status is not SubmissionStatus.SUCCEEDED
        ):
            raise _state(
                "submission", _REASON_SUBMISSION_NOT_DERIVED,
                "description backfill requires a succeeded publish submission",
            )
        if source.plan_id is None:
            raise _state(
                "submission", _REASON_SUBMISSION_NOT_DERIVED,
                "description backfill requires the source plan",
            )
        plan = self._store.get_plan(source.plan_id)
        if plan is None or not isinstance(plan, ListingPlan):
            raise NotFoundError(
                "the source plan does not exist",
                details={"field": "plan_id", "reason": _REASON_NOT_FOUND},
            )
        if plan.status is not ListingPlanStatus.CONFIRMED:
            raise _state(
                "plan", _REASON_PLAN_NOT_CONFIRMED,
                "description backfill requires a confirmed plan",
            )
        if plan.channel_account_key != source.channel_account_key:
            raise _state(
                "plan", _REASON_SUBMISSION_NOT_DERIVED,
                "the plan account does not match the publish submission",
            )
        listing = self._store.get_listing(source.channel_account_key, source.listing_key)
        if listing is None or not isinstance(listing, ChannelListing):
            raise NotFoundError(
                "the channel listing does not exist",
                details={"field": "listing_key", "reason": _REASON_NOT_FOUND},
            )
        if not listing.external_listing_id:
            raise _state(
                "listing", _REASON_LISTING_NOT_DERIVED,
                "the listing has no external id yet",
            )
        sequence = 0
        highest = 0
        for row in self._store.list_submissions_for_listing(
            source.channel_account_key, source.listing_key
        ):
            if not isinstance(row, Submission):
                continue
            related = description_source_submission_id(row.submission_id)
            if related != source.submission_id:
                continue
            sequence = 1
            suffix = row.submission_id[len(description_submission_id(source.submission_id)) :]
            if suffix.startswith("."):
                try:
                    highest = max(highest, int(suffix[1:]))
                except ValueError:
                    highest = max(highest, 0)
        return source, plan, listing, (highest + 1 if sequence else 0)

    # ------------------------------------------------------------ 内部读取

    def _require_account(self, channel_account_key: object) -> ChannelAccount:
        account = self._store.get_account(
            clean_identity_token(channel_account_key, field="channel_account_key")
        )
        if account is None:
            raise NotFoundError(
                "the channel account does not exist",
                details={"field": "channel_account_key", "reason": _REASON_ACCOUNT_NOT_FOUND},
            )
        if not isinstance(account, ChannelAccount):
            raise _state("store", _REASON_STORE_INVALID,
                         "the store returned an invalid account row")
        return account

    # ------------------------------------------------------------ 账号配置

    def upsert_account(
        self,
        context: object,
        *,
        channel: object,
        channel_account_key: object,
        display_name: object,
        credential_ref: object,
        status: object | None = None,
        config_profile: object | None = None,
    ) -> "ChannelAccountUpsertResult":
        """创建/更新渠道账号配置（需要 ``admin``；维护只读期间拒绝）。

        复用同一 ``store`` 与 ``write_gate``，把账号 upsert 的字段校验/幂等/可选
        审计全部委托 ``ChannelAccountManagementService``（单一实现，不复制规则）。
        ``credential_ref`` 只接受不透明引用（与 ``CredentialStore`` 同规则）；本
        方法不接受也不回显任何密码/token 值。
        """
        from commerce_ops.application.channel.account_management import (
            ChannelAccountManagementService,
        )

        service = ChannelAccountManagementService(
            store=self._store, write_gate=self._write_gate
        )
        return service.upsert_account(
            context,
            channel=channel,
            channel_account_key=channel_account_key,
            display_name=display_name,
            credential_ref=credential_ref,
            status=status,
            config_profile=config_profile,
        )
