"""``commerce_ops.application.channel`` 渠道 Application **纯合同**子包（S6-01）。

本子包是**私有窄公共面**：只提供纯合同（固定 token / 不可变 DTO / 状态机迁移 /
纯校验函数 / 窄 Port Protocol），**无任何存储/IO 实现**；只用 Python 标准库与既有
``commerce_ops.application.contracts``（错误模型、ExecutionContext/Capability、
时间约定），不导入 SQLite / Files / Web / CLI / Worker / AI / 渠道 SDK，不从
``commerce_ops.application`` 或包根扩大导出。实现位于后续 Infrastructure 阶段
（S6-04 Repository/Worker），Web/CLI/Worker 只经 Application 批量服务使用，从不
直接操作 Repository（V2 2.2）。

覆盖（V2 设计 §12/§13，S6-01 冻结边界）：

- ``accounts.py``：多 Channel Account（同一内部经营主体、无 tenant_id；首版只支持
  ``mercado_libre``/``paris``；``credential_ref`` 为不透明引用，合同/repr/public
  输出不承载 secret）。
- ``prices.py``：渠道售价（``internal_sku + channel_account_key + CLP`` 正整数；
  ``PriceHistory`` 追加式、无 update/delete；AI 不得生成/修改价格）。
- ``plans.py``：Listing Plan（单 Product、单一账号、两种组合方式、member SKU、
  类目/内容/属性/描述、hero 版本顺序、账号配置快照、版本与验证结果；确认即冻结
  canonical payload + SHA-256）。
- ``media_preparation.py``（S7-01g2）：渠道图片准备纯合同 —— Plan 媒体选择
  （``PlanMediaAssetRef``/``PlanMediaSelection``）、账号级内容哈希上传记录
  （``ChannelMediaUploadRecord``，PENDING/READY/FAILED/UNKNOWN，READY 缓存键 =
  channel_account_key + sha256）、claim/settle CAS 与上传 Port、以及把 selection +
  READY 记录编译为按 SKU（hero-first + detail ordinal）外部 picture id 映射的
  纯函数（缺失/未 READY/账号·哈希·媒体漂移一律稳定阻断，绝不返回部分映射）。
- ``listings.py``：Channel Listing / Member（稳定内部身份；外部删除后重新发布必须
  新 ``listing_key`` + ``supersedes_listing_key``，不覆盖历史身份）。
- ``submissions.py``/``attempts.py``/``jobs.py``：Submission/Attempt/Job 状态机
  （非法迁移 fail-closed；超时/断线/解析失败 → UNKNOWN 禁止自动重发；Attempt 追加式）。
- ``errors.py``/``exchange.py``：错误分类（SKU/Listing 局部 vs 账号/鉴权/限流/渠道
  不可用全局；无法分类按全局风险）与请求/响应脱敏快照（白名单 header）。
- ``snapshots.py``：Observed Snapshot（可丢弃查询缓存）+ ``ChannelQueryResult``
  （``query_status`` 与 snapshot 独立返回；失败只允许明确 stale 历史/None，不写回
  Product/价格/库存）。
- ``adapter.py``/``inventory_port.py``：窄 ``ChannelAdapter`` 与最小
  ``InventoryAvailabilityPort``（纯 DTO 输入输出；不决定组合/售价/库存/发布；
  不读取 Repository；不导入 S5 具体模块）。
- ``permissions.py``/``operations.py``：动作级能力门禁（显式以 ExecutionContext
  capability 校验，不能只靠 UI）。

导出清单即本包公共面；新增导出须 Codex 审核。内部 ``_common`` 模块不属于公共面。
"""

from __future__ import annotations

from .accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
    parse_channel,
    parse_channel_account_status,
)
from .adapter import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategoryAttribute,
    CategoryCandidate,
    CategorySearchResult,
    MercadoCategoryTreeQueries,
    MercadoCategoryTreeResult,
    ChannelAdapter,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    PreflightItemResult,
    PreflightResult,
    SizeGrid,
    SizeGridResult,
    SizeGridRow,
)
from .attempts import (
    AttemptKind,
    AttemptOutcome,
    SubmissionAttempt,
    UncertainReason,
    parse_uncertain_reason,
)
from .descriptions import (
    DESCRIPTION_PAYLOAD_SCHEMA_VERSION,
    DESCRIPTION_PLAIN_TEXT_KEY,
    JOB_TYPE_DESCRIPTION,
    MAX_DESCRIPTION_LENGTH,
    DescriptionBackfillResult,
    DescriptionPreview,
    DescriptionStatusResult,
    DescriptionWriteResult,
    build_description_payload,
    build_description_step,
    description_plain_text,
    description_sha256,
    description_source_submission_id,
    description_submission_id,
    is_description_payload,
    is_description_submission,
    is_open_description_step,
    normalize_description_plain_text,
)
from .errors import (
    ChannelError,
    ChannelFailureKind,
    ErrorScope,
    classify_failure_scope,
    parse_failure_kind,
)
from .exchange import (
    BODY_REDACTION_MARKER,
    BODY_SNAPSHOT_LIMIT,
    BodySnapshotKind,
    HTTP_HEADER_ALLOWLIST,
    SanitizedBody,
    SanitizedExchange,
    sanitize_body,
    sanitize_headers,
)
from .inventory_port import (
    InventoryAvailability,
    InventoryAvailabilityPort,
    availability_has_enough,
    base_units_required,
    check_plan_member_available,
)
from .jobs import Job, JobStatus, job_can_transition, parse_job_status
from .listings import (
    ChannelListing,
    ListingLifecycleStatus,
    ListingMember,
    parse_listing_lifecycle_status,
)
from .media_preparation import (
    ChannelMediaUploadRecord,
    ChannelMediaUploadRepository,
    ChannelMediaUploader,
    ExternalPictureMapping,
    MediaRole,
    MediaUploadOutcome,
    PlanMediaAssetRef,
    PlanMediaSelection,
    PlanMediaSelectionResolver,
    UploadFailureKind,
    UploadStatus,
    build_media_selection,
    compile_external_picture_mapping,
    parse_media_role,
    parse_upload_failure_kind,
    parse_upload_status,
    upload_can_transition,
)
from .operations import (
    append_price_history,
    cancel_listing_plan,
    cancel_submission,
    confirm_listing_plan,
    create_listing,
    create_plan_draft,
    create_submission,
    delete_draft_submission,
    queue_submission,
    resubmit_submission,
    set_channel_price,
    supersede_listing,
    update_plan_draft,
)
from .payload import (
    ComposedPlanPayloads,
    FrozenPayload,
    ListingPayload,
    canonical_json_bytes,
    compose_plan_freeze_document,
    freeze_payload,
)
from .permissions import (
    require_admin,
    require_channel_read,
    require_channel_sync,
    require_listing_editor,
    require_price_editor,
    require_publisher,
)
from .plans import (
    MODEL_ATTRIBUTE_ID,
    MODEL_MODE_ATTRIBUTE_ID,
    MODEL_MODE_AUTO,
    MODEL_MODE_MANUAL,
    MODEL_MODE_NONE,
    ListingContent,
    ListingMode,
    ListingPlan,
    ListingPlanStatus,
    PlanCheck,
    PlanMember,
    PlanValidation,
    model_mode_of,
    parse_listing_mode,
    parse_listing_plan_status,
    plan_can_transition,
)
from .prices import (
    ChannelPriceRecord,
    PriceCurrency,
    PriceHistory,
    parse_price_currency,
)
from .snapshots import (
    ChannelQueryResult,
    ObservedSnapshot,
    QueryStatus,
    parse_query_status,
)
from .submissions import (
    Submission,
    SubmissionOperation,
    SubmissionStatus,
    can_transition,
    parse_submission_operation,
    parse_submission_status,
)

__all__ = [
    # 渠道与账号
    "Channel",
    "ChannelAccount",
    "ChannelAccountStatus",
    "parse_channel",
    "parse_channel_account_status",
    # 渠道售价
    "PriceCurrency",
    "ChannelPriceRecord",
    "PriceHistory",
    "parse_price_currency",
    # payload 冻结
    "FrozenPayload",
    "canonical_json_bytes",
    "freeze_payload",
    # 逐 Listing payload 集（S7-01w）
    "ListingPayload",
    "ComposedPlanPayloads",
    "compose_plan_freeze_document",
    # Listing Plan
    "ListingMode",
    "ListingPlanStatus",
    "PlanMember",
    "ListingContent",
    "MODEL_ATTRIBUTE_ID",
    "MODEL_MODE_ATTRIBUTE_ID",
    "MODEL_MODE_AUTO",
    "MODEL_MODE_MANUAL",
    "MODEL_MODE_NONE",
    "model_mode_of",
    "PlanCheck",
    "PlanValidation",
    "ListingPlan",
    "parse_listing_mode",
    "parse_listing_plan_status",
    "plan_can_transition",
    # 渠道媒体准备（S7-01g2）
    "MediaRole",
    "parse_media_role",
    "PlanMediaAssetRef",
    "PlanMediaSelection",
    "build_media_selection",
    "UploadStatus",
    "UploadFailureKind",
    "parse_upload_status",
    "parse_upload_failure_kind",
    "upload_can_transition",
    "ChannelMediaUploadRecord",
    "MediaUploadOutcome",
    "PlanMediaSelectionResolver",
    "ChannelMediaUploadRepository",
    "ChannelMediaUploader",
    "ExternalPictureMapping",
    "compile_external_picture_mapping",
    # Channel Listing / Member
    "ListingLifecycleStatus",
    "ListingMember",
    "ChannelListing",
    "parse_listing_lifecycle_status",
    # Submission / Attempt / Job
    "SubmissionStatus",
    "SubmissionOperation",
    "Submission",
    # 描述独立写步骤（2026-09-14 紧急修复）
    "DESCRIPTION_PAYLOAD_SCHEMA_VERSION",
    "DESCRIPTION_PLAIN_TEXT_KEY",
    "JOB_TYPE_DESCRIPTION",
    "MAX_DESCRIPTION_LENGTH",
    "normalize_description_plain_text",
    "description_sha256",
    "is_description_payload",
    "build_description_payload",
    "description_plain_text",
    "description_submission_id",
    "description_source_submission_id",
    "is_description_submission",
    "is_open_description_step",
    "build_description_step",
    "DescriptionStatusResult",
    "DescriptionWriteResult",
    "DescriptionPreview",
    "DescriptionBackfillResult",
    "parse_submission_status",
    "parse_submission_operation",
    "can_transition",
    "AttemptKind",
    "AttemptOutcome",
    "UncertainReason",
    "SubmissionAttempt",
    "parse_uncertain_reason",
    "JobStatus",
    "Job",
    "parse_job_status",
    "job_can_transition",
    # 错误分类与脱敏
    "ErrorScope",
    "ChannelFailureKind",
    "ChannelError",
    "parse_failure_kind",
    "classify_failure_scope",
    "SanitizedExchange",
    "SanitizedBody",
    "BodySnapshotKind",
    "BODY_REDACTION_MARKER",
    "HTTP_HEADER_ALLOWLIST",
    "BODY_SNAPSHOT_LIMIT",
    "sanitize_headers",
    "sanitize_body",
    # Observed Snapshot
    "QueryStatus",
    "ObservedSnapshot",
    "ChannelQueryResult",
    "parse_query_status",
    # Ports
    "ChannelAdapter",
    "AccountCheckResult",
    "CategoryCandidate",
    "CategorySearchResult",
    "MercadoCategoryTreeQueries",
    "MercadoCategoryTreeResult",
    "CategoryAttribute",
    "AttributeSchemaResult",
    "PreflightItemResult",
    "PreflightResult",
    "SizeGrid",
    "SizeGridResult",
    "SizeGridRow",
    "ListingPublishResult",
    "ListingUpdateResult",
    "ListingStatusResult",
    "InventoryAvailability",
    "InventoryAvailabilityPort",
    "availability_has_enough",
    "base_units_required",
    "check_plan_member_available",
    # 能力门禁与动作 helper
    "require_channel_read",
    "require_channel_sync",
    "require_listing_editor",
    "require_price_editor",
    "require_publisher",
    "require_admin",
    "set_channel_price",
    "append_price_history",
    "create_plan_draft",
    "update_plan_draft",
    "confirm_listing_plan",
    "cancel_listing_plan",
    "create_listing",
    "supersede_listing",
    "create_submission",
    "queue_submission",
    "cancel_submission",
    "delete_draft_submission",
    "resubmit_submission",
]
