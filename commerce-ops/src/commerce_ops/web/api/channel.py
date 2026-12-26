"""``commerce_ops.web.api.channel``：S6 渠道运营 JSON API 薄 FastAPI Router（S6-05A）。

本模块把 S6-04B 冻结的渠道 Application 批量服务（``application.channel.services``
的 ``ChannelQueryService``/``ChannelCommandService``）与 S6-01 纯合同 DTO 映射为
渠道运营页面（S6-05B ``static/js/channel.js`` 头部「冻结 API 面」）所需的 JSON API。
**不复制**领域校验、状态迁移、能力/维护门禁、幂等、事务、时间或渠道 IO 逻辑；
只做薄映射 + 严格请求形状 + 安全公开投影 + 确定性错误。

冻结端点（全部位于 ``/api/v1/channel`` 资源根下；成功统一 ``{data:…}``；错误由全局
异常处理器输出稳定 ``{error:{code,message,details}}``）：

- ``GET  /overview`` → ``{data:{fetched_at, accounts:[…]}}``：全部账号 + **每启用账号
  恰一次轻量检查**（``ChannelAccountCheckService``；属于 channel.sync 渠道只读
  访问，本地停用账号跳过渠道调用并返回 ``check: null``）+ 本地统计（草稿/已确认/
  价格阻断计划、活动 Listing、待处理、运行中 Job、提交总数；待处理语义与
  ``channel.js`` 一致：计划价格阻断、Listing 下架中、开放 Submission）。
- ``GET  /accounts/{channel_account_key}`` → 账号**本地运营数据**（V2 §15.5：不做
  任何实时检查/同步；plans/listings/submissions/jobs/prices 全按存储升序透传 + 按
  product 聚合 products 摘要 + 本地 account 静态字段）；``account.check`` 恒为
  ``null``（页面按「无检查记录」空态渲染）。
- ``GET  /listings/{channel_account_key}/{listing_key}`` → Listing 本地身份 + 来源
  计划 + **本次请求至多一次实时 read/sync**（``ChannelListingLiveQueryService``；
  属于 channel.sync 只读同步；失败返回 ``query_status=failed`` 与旧 snapshot 时间、
  绝不伪装实时）+ 逐 Submission 的 Job 分组历史。尚未发布成功（本地无
  ``external_listing_id``）的 Listing 保留完整本地详情、实时服务零调用并返回
  failed/unavailable 语义（snapshot 恒 None）。
- ``POST /prices`` → 设置渠道售价（``pricing.write``；CLP 正整数，追加式）。
- ``GET  /categories/search`` / ``GET /categories/{category_id}/attributes`` →
  官方类目候选/属性 Schema 的**实时**只读查询（channel.sync 渠道读取；正式
  category ID 只来自官方候选）。
- ``POST /ai/suggestions`` → AI 类目搜索词建议（仅 ``kind=category_search_term``；
  需要 ``ai.invoke``；**只产生建议文本**，绝不产生正式 category_id/标题/描述/价格/
  数量，也不参与任何发布决定）。
- ``POST /ai/optional-attributes`` → 官方**可选**属性 VLM 补全建议（需要 ``read`` +
  ``ai.invoke``）：后端按权威商品 Revision + 主图版本 + 官方类目 Schema 投影输入，
  经统一 ``AiService`` 恰一次远端 VLM 调用返回严格校验后的属性值；只填官方
  ``required=False`` 且 ``allow_variations=False`` 的属性，绝不产生价格/库存/成本/
  类目或发布决定，也不写任何商品/草稿/渠道状态（建议只经既有草稿保存路径进入）。
  组合未注入该服务时，仅本端点以稳定 ``configuration_error`` 安全拒绝。
- ``GET /plans/{plan_id}`` / ``POST /plans`` / ``PATCH /plans/{plan_id}`` /
  ``POST /plans/{plan_id}/actions``：草稿读/建/改与动作（confirm/cancel）。
  ``GET`` 在计划公开投影外附带 ``media_preparation`` 安全状态（S7-01o；草稿非
  stale / 已确认计划在本次请求内调用 ``inspect`` 恰一次；其余状态与 stale 草稿
  返回 ``null``——媒体准备只适用于可确认窗口内的计划）。
- ``POST /plans/{plan_id}/media/actions``（S7-01o）：显式渠道图片准备动作——
  只接受精确 ``{action: "prepare"}``；要求 read + ``channel.publish`` +
  Idempotency-Key，且计划必须为**非 stale 草稿**。**prepare 是 Web 层唯一触发
  上传的动作**：调用注入 ``prepare`` 恰一次后再 ``inspect`` 恰一次并返回安全
  状态；confirm 确认路径**绝不**调用 ``prepare``、绝不隐式上传。
- ``POST /submissions/{submission_id}/actions``：cancel/requeue/resubmit/reconcile。
- ``GET  /jobs/{job_id}``：Job 状态只读轮询。

**S7-01o 确认硬门禁**：confirm 在任何 payload compose / Submission / Job 创建
**之前**先对计划 ``inspect`` 恰一次（仅草稿非 stale 与已确认计划；stale 草稿由
下游 ``stale_draft`` 阻断、非 DRAFT/CONFIRMED 状态由下游 ``plan_not_confirmed``
等阻断，语义保持不变）；非 ``overall_ready`` 以稳定 ``media_not_ready`` 阻断且
不上传、不 compose、不创建 Submission/Job。错误按确定性优先级（UNKNOWN →
FAILED → PENDING → MISSING）区分状态并输出固定中文安全说明；UNKNOWN 明确要求
人工与渠道核对、禁止自动重试。

**角色与能力（后端权威；UI 隐藏不代替授权）**：售价/草稿 = Editor+；confirm/cancel/
requeue/resubmit = Publisher+；reconcile 与只读查询/实时观测 = Viewer+；AI 建议 =
Editor+（``ai.invoke``）。本模块在所有入口显式校验 READ；**任何外部渠道只读访问
（总览每账号轻量检查 / Listing 实时 read/sync / 官方类目与属性查询）在调用外部
服务前都显式要求 channel.sync（先 READ 再 sync，缺一即稳定 403 且外部服务零调
用）**——注入的检查/实时/类目服务不携带 ExecutionContext，无法自行判权，故由本
层统一执行；账号详情（V2 §15.5）只读本地运营数据，不要求 sync、不调用外部服务。
写能力与维护只读门禁由注入的 ``ChannelCommandService`` 权威判定（本 Router 不
复制、不绕过）。

**错误与脱敏**：错误消息为静态语言中性文案；结构化状态差异经稳定
``details.reason`` token 与数据字段透传区分（如 ``submission_not_cancellable`` /
``plan_not_draft`` / ``unknown_status`` / Submission 状态 FAILED/UNKNOWN/
NEEDS_REVIEW 与 ``blocked_reason``「库存不足」文本均原样来自本地记录）。任何错误
响应与成功正文都**不**回显：Idempotency-Key、actor、原始请求正文、payload 内容
（FrozenPayload 只投影 schema 版本/长度/哈希）、渠道响应原文或 secret。

**组合与注入（对 Codex 组合验收透明）**：本模块不注册到 ``web.app``/``web.api`` 根
（与既有 ``web.api.inventory`` 同一纪律：组合装配阶段由调用方显式
``app.include_router(create_channel_router(...))``）。``create_channel_router``
显式注入下列 runtime Protocol（构造期 fail-closed 校验；真实对象类型见各 Protocol
docstring）：

- ``query``（``ChannelQueryProtocol``）：本地只读查询。真实对象
  ``ChannelQueryService``；其中账号级只读窄面（``list_listings_for_account`` /
  ``list_submissions_for_account`` / ``list_jobs_for_account`` /
  ``list_prices_for_account``）为 **S6-05A1 待接线窄面**（真实服务随后续窄面任务
  补齐，与 S5-03A/03A1 ``get_sku_movements`` 同一协作模式），组合须在其合并后接线。
- ``commands``（``ChannelCommandProtocol``）：全部写命令。真实对象
  ``ChannelCommandService``（能力 + 维护只读门禁 + 幂等权威判定）。
- ``plan_checks``（``ChannelPlanChecksService``）：确认时对计划执行一次**只读**
  校验（实时官方类目/属性 + 本地售价/主图 + 库存可用量；查询失败阻止确认、不自动
  重试）并把校验行持久化到草稿（校验未通过计划保持草稿并返回 ``checks_failed``，
  供第 4 步复查展示「库存不足」等原因）。
- ``account_checks``（``ChannelAccountCheckService``）：账号轻量检查。真实对象为
  组合提供的账号检查服务（经 S6-03D Bridge/渠道 Adapter 的 ``check_account``；
  任何失败都必须归一为失败的 ``AccountCheckResult``，绝不抛渠道异常）。**只在
  总览使用**——账号详情（§15.5）不调用本服务。
- ``live_queries``（``ChannelListingLiveQueryService``）：单 Listing 实时
  read/sync + ObservedSnapshot 最近成功缓存读/写（S6-01 ``ChannelQueryResult``
  语义；失败携带旧 snapshot 时 ``snapshot_is_stale``，从不伪装实时）。
- ``catalog``（``ChannelCatalogService``）：官方类目候选/属性 Schema 实时查询。
- ``ai``（``ChannelAiSuggestionService``）：类目搜索词 AI 建议（文本 only）。
- ``payload_composer``（``PlanPayloadComposer``）：确认时由计划确定性派生**整组
  ``ComposedPlanPayloads``**（逐 Listing payload；schema 版本 = 计划 schema
  版本；失败 → 稳定错误，不回显内容）。Web 只传整组、不做单文档隐式兼容：多成员
  ``one_listing_per_sku`` 的计划能确认并完整返回各自 Submission/Job。
- ``media_preparation``（``ChannelMediaPreparationService``，S7-01o）：渠道图片
  准备编排服务最小消费面（``inspect(plan)`` / ``prepare(plan)``）。GET 计划 / 确认
  硬门禁只调用只读 ``inspect``；``POST .../media/actions`` 才是显式上传入口
  （``prepare``）。本层绝不隐式上传、绝不在确认路径调用 ``prepare``。
- ``clock``：可选 tz-aware 时钟（``fetched_at`` 与草稿显式时间；测试注入固定时钟）。

工厂不读取环境变量 / 数据根 / 文件；本模块不导入 Infrastructure / Repository /
SQLite / Files / Worker / pages / ``web.app``，不访问 adapter client、credential
或任何本地文件。身份 / Host / Origin / CSRF / Idempotency-Key / 维护只读门禁由既有
全局安全链与注入服务执行。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Annotated, Any, Final, Literal, Protocol, runtime_checkable

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError, model_validator

from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.channel import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategorySearchResult,
    MercadoCategoryTreeResult,
    Channel,
    ChannelAccount,
    ChannelError,
    ChannelFailureKind,
    ChannelListing,
    ChannelPriceRecord,
    ComposedPlanPayloads,
    Job,
    ListingContent,
    ListingPlan,
    ListingPlanStatus,
    PlanMember,
    PlanValidation,
    Submission,
    SubmissionOperation,
    SubmissionStatus,
    SizeGridResult,
)
from commerce_ops.application.channel.plans import ParisClassification, ParisPricing
from commerce_ops.application.channel.paris_publish_policy import (
    paris_publish_schedule_reasons,
)
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaPreparationStatus,
    ExternalPictureMapping,
)
from commerce_ops.application.channel.fixed_bundle import BundleComponent
from commerce_ops.application.channel.optional_attributes import (
    OptionalAttributeSuggestion,
)
from commerce_ops.application.channel.optional_attribute_tasks import (
    OptionalAttributeTask,
    OptionalAttributeTaskStart,
    task_to_public,
)
from commerce_ops.application.channel.listing_copy import ListingCopySuggestion
from commerce_ops.application.channel.snapshots import (
    ChannelQueryResult,
    ObservedSnapshot,
    QueryStatus,
)

from ..deps import web_execution_context

# ---------------------------------------------------------------------------
# 路由常量（S6-05B channel.js「冻结 API 面」；改动须 Codex 审核）
# ---------------------------------------------------------------------------

#: API 资源根（与 channel.js CHANNEL_API 精确一致）。
API_PREFIX: Final[str] = "/api/v1/channel"
#: 总览端点相对路径。
OVERVIEW_PATH: Final[str] = "/overview"
ACCOUNTS_PATH: Final[str] = "/accounts"
ACCOUNT_CHECK_PATH: Final[str] = "/accounts/{channel_account_key}/check"
#: 账号详情端点相对路径（channel_account_key 来自 URL 路径）。
ACCOUNT_PATH: Final[str] = "/accounts/{channel_account_key}"
#: 单 Listing 详情 + 实时查询端点相对路径。
LISTING_PATH: Final[str] = "/listings/{channel_account_key}/{listing_key}"
# 商品工作台渠道关联（仅本地聚合，不触发任何渠道 API）。
PRODUCT_LISTINGS_PATH: Final[str] = "/products/{product_key}/listings"
PUBLISH_CONTEXT_PATH: Final[str] = "/products/{product_key}/publish-context/{channel_account_key}"
# 商品卡片发布摘要（一次只读本地聚合；不触发任何渠道 API）。
CATALOG_PUBLICATIONS_PATH: Final[str] = "/catalog-publications"
#: 设置渠道售价端点相对路径。
PRICES_PATH: Final[str] = "/prices"
#: 官方类目候选实时查询端点相对路径。
CATEGORY_SEARCH_PATH: Final[str] = "/categories/search"
MERCADO_CATEGORY_TREE_PATH: Final[str] = "/mercado/categories/tree"
#: 目标类目属性 Schema 实时查询端点相对路径。
CATEGORY_ATTRIBUTES_PATH: Final[str] = "/categories/{category_id}/attributes"
PARIS_CATEGORIES_PATH: Final[str] = "/paris/families/{family_id}/categories"
PARIS_VARIANT_ATTRIBUTES_PATH: Final[str] = "/paris/families/{family_id}/variant-attributes"
PARIS_PRICING_OPTIONS_PATH: Final[str] = "/paris/pricing-options"
#: 类目尺码表与真实行实时查询端点相对路径。
SIZE_GRIDS_PATH: Final[str] = "/categories/{category_id}/size-grids"
#: AI 类目搜索词建议端点相对路径。
AI_SUGGESTIONS_PATH: Final[str] = "/ai/suggestions"
AI_CATEGORY_RECOMMENDATION_PATH: Final[str] = "/ai/category-recommendation"
#: AI 官方可选属性建议端点相对路径（S7-01af；只读建议，不写任何状态）。
AI_OPTIONAL_ATTRIBUTES_PATH: Final[str] = "/ai/optional-attributes"
AI_OPTIONAL_ATTRIBUTE_TASKS_PATH: Final[str] = "/ai/optional-attributes/tasks"
AI_OPTIONAL_ATTRIBUTE_TASK_PATH: Final[str] = "/ai/optional-attributes/tasks/{task_id}"
AI_LISTING_COPY_PATH: Final[str] = "/ai/listing-copy"
AI_ATTRIBUTE_EVIDENCE_PATH: Final[str] = "/ai/attribute-evidence-preview"
#: 计划详情（GET/PATCH）端点相对路径。
PLAN_PATH: Final[str] = "/plans/{plan_id}"
#: 计划创建端点相对路径。
PLANS_PATH: Final[str] = "/plans"
#: 计划动作端点相对路径。
PLAN_ACTIONS_PATH: Final[str] = "/plans/{plan_id}/actions"
#: 计划媒体准备动作端点相对路径（S7-01o；唯一显式上传入口）。
MEDIA_ACTIONS_PATH: Final[str] = "/plans/{plan_id}/media/actions"
#: Submission 动作端点相对路径。
SUBMISSION_ACTIONS_PATH: Final[str] = "/submissions/{submission_id}/actions"
DESCRIPTION_PREVIEW_PATH: Final[str] = "/submissions/{submission_id}/description-preview"
DESCRIPTION_BACKFILL_PATH: Final[str] = "/submissions/{submission_id}/description-backfill"
#: Job 状态轮询端点相对路径。
JOB_PATH: Final[str] = "/jobs/{job_id}"

#: token 形状（与 Application 身份清洗兼容的不透明 token 超集：
#: 字母数字开头、仅 ``[A-Za-z0-9._-]``、最长 256）。
_OPAQUE_PATTERN: Final[str] = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$"
#: 路径段 token 长度上限（URL 路径段内不可能合法的超长 → fail-closed）。
_TOKEN_MAX: Final[int] = 200
#: 派生 token 截断位长（48 hex = 192 bit，与既有确定性派生一致）。
_DERIVE_DIGEST_BITS: Final[int] = 48
#: 计划草稿/克隆一次性请求上限（与成员/SKU 上限对齐，防超长正文）。
_MAX_MEMBERS: Final[int] = 200
#: 单条属性值长度上限（与前端输入一致；正文上限，防超长正文）。
_MAX_ATTRIBUTES: Final[int] = 200
_MAX_ATTRIBUTE_VALUE: Final[int] = 2000
_MAX_DESCRIPTION: Final[int] = 20000
_MAX_TITLE: Final[int] = 500
_MAX_NOTE: Final[int] = 500
_MAX_REASON: Final[int] = 500
_MAX_SEARCH_TERM: Final[int] = 200
_MAX_AI_CURRENT: Final[int] = 200
#: 可选属性建议的用户补充描述上限（与 Application 合同一致）。
_MAX_OPTIONAL_DESCRIPTION: Final[int] = 12000
_MAX_HERO_REFS: Final[int] = 200

#: 计划 schema/adapter/rules 版本 token（按渠道；S6-01 冻结 token 形状）。
#: 注意：Paris 值在组合时须与 Paris v2 Adapter 冻结的发布/规则版本一致（Codex
#: 审核点）；Mercado 值沿用渠道层既有测试/仓库 token（``mercado.adapter.v1`` /
#: ``rules.v3`` / ``mercado.publish.v1``）。
_PLAN_SCHEMA_VERSIONS: Final[dict[str, tuple[str, str, str]]] = {
    Channel.MERCADO_LIBRE.value: (
        "mercado.adapter.v1",
        "rules.v3",
        "mercado.publish.v1",
    ),
    Channel.PARIS.value: (
        "paris.adapter.v1",
        "rules.v3",
        "paris.publish.v2",
    ),
}

# ---------------------------------------------------------------------------
# 稳定 reason / message（改动须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
_REASON_UNKNOWN_ACTION: Final[str] = "unknown_action"
_REASON_MISSING_FIELD: Final[str] = "missing_field"
_REASON_EXTRA_FIELD: Final[str] = "extra_field"
_REASON_INVALID_TYPE: Final[str] = "invalid_type"
_REASON_INVALID_TOKEN: Final[str] = "invalid_token"
_REASON_OUT_OF_RANGE: Final[str] = "out_of_range"
_REASON_NOT_FOUND: Final[str] = "not_found"
_REASON_READ_REQUIRED: Final[str] = "read_required"
_REASON_AI_REQUIRED: Final[str] = "ai_invoke_required"
_REASON_SYNC_REQUIRED: Final[str] = "channel_sync_required"
_REASON_PUBLISH_REQUIRED: Final[str] = "channel_publish_required"
_REASON_IDEMPOTENCY_KEY_MISSING: Final[str] = "idempotency_key_missing"
_REASON_EMPTY: Final[str] = "empty"
_REASON_PLAN_MODE_MISMATCH: Final[str] = "plan_mode_mismatch"
_REASON_PLAN_ACCOUNT_MISMATCH: Final[str] = "plan_account_mismatch"
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_SERVICE_RESULT_INVALID: Final[str] = "service_result_invalid"
_REASON_UNKNOWN_CHANNEL: Final[str] = "unsupported_channel"
_REASON_UNSUPPORTED_KIND: Final[str] = "unsupported_kind"
_REASON_ACCOUNT_DISABLED: Final[str] = "account_disabled"
#: Listing 尚未发布成功、本地尚无外部渠道 ID（实时查询不可执行）。
_REASON_LISTING_NOT_PUBLISHED: Final[str] = "listing_not_published"

#: S7-01o：确认前媒体未全部就绪（只读 inspect 门禁阻断）。
_REASON_MEDIA_NOT_READY: Final[str] = "media_not_ready"
#: S7-01o：媒体动作拒绝 stale 草稿（与媒体准备服务 ``plan_stale`` 同 token）。
_REASON_PLAN_STALE: Final[str] = "plan_stale"

_MSG_DEPENDENCY_INVALID: Final[str] = "a channel api requires conforming service dependencies"
_MSG_RESULT_INVALID: Final[str] = (
    "a channel service returned a result that does not match this request"
)
_MSG_KEY_REQUIRED: Final[str] = (
    "an idempotency-key header is required for deterministic channel tokens"
)
_MSG_ACCOUNT_NOT_FOUND: Final[str] = "the channel account does not exist"
_MSG_PLAN_NOT_FOUND: Final[str] = "the listing plan does not exist"
_MSG_LISTING_NOT_FOUND: Final[str] = "the channel listing does not exist"
_MSG_SUBMISSION_NOT_FOUND: Final[str] = "the submission does not exist"
_MSG_JOB_NOT_FOUND: Final[str] = "the worker job does not exist"
_MSG_PAYLOAD_INVALID: Final[str] = "the channel request payload is invalid"
_MSG_READ_CAPABILITY: Final[str] = "actor lacks the read capability"
_MSG_AI_CAPABILITY: Final[str] = "actor lacks the ai.invoke capability"
_MSG_SYNC_CAPABILITY: Final[str] = "actor lacks the channel.sync capability"
_MSG_PUBLISH_CAPABILITY: Final[str] = "actor lacks the channel.publish capability"
_MSG_PLAN_MODE_MISMATCH: Final[str] = (
    "a draft cannot change its listing mode; create a new plan to change the mode"
)
_MSG_PLAN_ACCOUNT_MISMATCH: Final[str] = (
    "the draft payload does not belong to the plan being edited"
)
_MSG_EMPTY_REASON: Final[str] = "a cancel action requires a non-empty reason"
_MSG_UNKNOWN_ACTION: Final[str] = "unknown channel action"
_MSG_ACTION_MISSING: Final[str] = "the action request is missing a required field"
_MSG_ACTION_EXTRA: Final[str] = "the action request carries a field that is not allowed"
_MSG_SEARCH_TERM: Final[str] = "category search requires a non-empty search term"
_MSG_ACCOUNT_DISABLED: Final[str] = "the channel account is disabled"
#: 尚无外部 ID 的 Listing 无法实时查询渠道；安全中文说明（用户可见，非回显）。
_MSG_LISTING_NOT_PUBLISHED: Final[str] = (
    "该 Listing 本地尚无外部渠道 ID（渠道发布尚未成功），暂无法实时查询渠道状态"
)

#: S7-01o：媒体动作拒绝非草稿计划（与既有草稿编辑 plan_not_draft 语义一致）。
_MSG_MEDIA_PREPARE_NOT_DRAFT: Final[str] = (
    "只有草稿计划可以显式准备渠道图片；已确认/已取消计划请先克隆为新草稿"
)
#: S7-01o：媒体动作拒绝 stale 草稿（源数据变化后必须先重建计划）。
_MSG_MEDIA_PREPARE_STALE: Final[str] = (
    "该草稿的源数据已发生变化（stale），不能准备图片：请基于最新源数据重新创建计划"
)

#: S7-01o：确认前媒体门禁按状态输出的固定中文安全说明（状态 token → 文案；
#: 阻断优先级见 ``_media_block_state``）。UNKNOWN 文案明确要求人工与渠道核对并
#: 禁止自动重试；MISSING 引导执行显式「准备图片」动作；PENDING 提示等待刷新。
_MEDIA_STATE_MESSAGES: Final[dict[str, str]] = {
    "unknown": (
        "该计划的渠道图片存在结果未知项：渠道可能已收到图片，请人工与渠道核对后"
        "再确认；系统不会自动重试"
    ),
    "failed": (
        "该计划的渠道图片存在明确失败项，请修正素材后重新执行「准备图片」再确认"
    ),
    "pending": (
        "该计划的渠道图片准备正在进行中，请稍后刷新查看结果后再确认"
    ),
    "missing": (
        "该计划的渠道图片尚未准备完成，请先执行「准备图片」上传后再确认"
    ),
}

#: S7-01o：媒体状态 inspect 可计算/确认门禁适用的计划窗口（草稿/已确认）。
#: stale 草稿与其它状态（canceled/blocked 等）不适用：GET 返回 null、确认由下游
#: 既有稳定阻断（``stale_draft`` / ``plan_not_confirmed``）负责，不改变其语义。
_MEDIA_READY_WINDOW: Final[frozenset[ListingPlanStatus]] = frozenset(
    {ListingPlanStatus.DRAFT, ListingPlanStatus.CONFIRMED}
)

#: 越界错误类型词表（Field ge/gt/le/lt 违约）。
_RANGE_ERROR_TYPES: Final[frozenset[str]] = frozenset(
    {"greater_than_equal", "greater_than", "less_than_equal", "less_than"}
)
_TYPE_ERROR_SUFFIX: Final[str] = "_type"
_TYPE_ERROR_EXTRA: Final[frozenset[str]] = frozenset(
    {"int_parsing", "int_from_float", "int_from_str", "bool_parsing", "str_parsing"}
)


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _invalid_state() -> InvalidStateError:
    """稳定 InvalidStateError（服务返回类型/身份漂移；值不回显）。"""
    return InvalidStateError(
        _MSG_RESULT_INVALID, details={"reason": _REASON_SERVICE_RESULT_INVALID}
    )


def _not_found(field: str, message: str) -> NotFoundError:
    """稳定 404（未知/非法资源统一语义；不回显原值）。"""
    return NotFoundError(message, details={"field": field, "reason": _REASON_NOT_FOUND})


def _permission(reason: str, message: str, capability: str) -> PermissionDeniedError:
    return PermissionDeniedError(
        message, details={"reason": reason, "capability": capability}
    )


# ---------------------------------------------------------------------------
# 路径 token 安全形状（非法一律稳定 404；与未知资源同语义）
# ---------------------------------------------------------------------------


def _require_token(value: object, *, field: str, message: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _TOKEN_MAX:
        raise _not_found(field, message)
    if re.fullmatch(_OPAQUE_PATTERN, value) is None:
        raise _not_found(field, message)
    return value


def _require_account_key(value: object) -> str:
    return _require_token(value, field="channel_account_key", message=_MSG_ACCOUNT_NOT_FOUND)


def _require_listing_key(value: object) -> str:
    if isinstance(value, str) and value.startswith("external:"):
        association_id = value.removeprefix("external:")
        if re.fullmatch(_OPAQUE_PATTERN, association_id):
            return value
        raise _not_found("listing_key", _MSG_LISTING_NOT_FOUND)
    return _require_token(value, field="listing_key", message=_MSG_LISTING_NOT_FOUND)


def _require_product_key(value: object) -> str:
    return _require_token(value, field="product_key", message="the product does not exist")


def _require_plan_id(value: object) -> str:
    return _require_token(value, field="plan_id", message=_MSG_PLAN_NOT_FOUND)


def _require_submission_id(value: object) -> str:
    return _require_token(value, field="submission_id", message=_MSG_SUBMISSION_NOT_FOUND)


def _require_job_id(value: object) -> str:
    return _require_token(value, field="job_id", message=_MSG_JOB_NOT_FOUND)


def _require_attribute_task_id(value: object) -> str:
    return _require_token(value, field="task_id", message="the attribute task was not found")


def _require_category_id(value: object) -> str:
    return _require_token(value, field="category_id", message=_MSG_PAYLOAD_INVALID)


# ---------------------------------------------------------------------------
# 确定性身份派生（plan_id / clone 新 plan_id；域隔离 kind）
# ---------------------------------------------------------------------------


def derive_channel_token(
    kind: str, *, actor: str, idempotency_key: str | None,
) -> str:
    """从 (kind, actor, Idempotency-Key) **单向确定性**派生计划草稿身份。

    - 相同输入 → 相同输出（同请求重试映射到同一 plan_id）；
    - 不可逆（SHA-256），原始 Idempotency-Key / actor 不回显；
    - ``kind`` 域隔离（新建草稿与克隆草稿互不碰撞）；
    - 输出为 ``<kind>-<48 hex>``，满足不透明 token 形状。

    输入形状非法时抛稳定 ``InvalidArgumentError``（不回显 key / actor 内容）。
    """
    if not isinstance(kind, str) or not kind.strip():
        raise _invalid("kind", _REASON_INVALID_TOKEN, _MSG_PAYLOAD_INVALID)
    cleaned_kind = kind.strip()
    if len(cleaned_kind) > 48 or re.fullmatch(_OPAQUE_PATTERN, cleaned_kind) is None:
        raise _invalid("kind", _REASON_INVALID_TOKEN, _MSG_PAYLOAD_INVALID)
    if not isinstance(actor, str) or not actor.strip():
        raise _invalid("actor", _REASON_INVALID_TOKEN, _MSG_PAYLOAD_INVALID)
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING, _MSG_KEY_REQUIRED)
    raw_key = idempotency_key.strip()
    if re.fullmatch(_OPAQUE_PATTERN, raw_key) is None:
        raise _invalid("idempotency_key", _REASON_INVALID_TOKEN, _MSG_KEY_REQUIRED)
    digest = hashlib.sha256(
        f"{cleaned_kind}\x00{actor.strip()}\x00{raw_key}".encode("utf-8")
    ).hexdigest()
    return f"{cleaned_kind}-{digest[:_DERIVE_DIGEST_BITS]}"


def _utc_now() -> datetime:
    """系统 UTC 时钟（仅作未注入时钟时的回退；测试一律注入固定时钟）。"""
    return datetime.now(timezone.utc)


def _plan_version_tokens(channel: Channel) -> tuple[str, str, str]:
    """按渠道返回 ``(adapter_version, rules_version, schema_version)``。

    渠道 token 已由 S6-01 ``parse_channel`` 限定；未知渠道 fail-closed（正常不可达）。
    """
    tokens = _PLAN_SCHEMA_VERSIONS.get(channel.value)
    if tokens is None:
        raise _invalid("channel", _REASON_UNKNOWN_CHANNEL, _MSG_PAYLOAD_INVALID)
    return tokens


# ---------------------------------------------------------------------------
# 严格 Pydantic 请求（extra forbid + strict；数值只接收严格用户值）
# ---------------------------------------------------------------------------

_Opaque = Annotated[str, StringConstraints(pattern=_OPAQUE_PATTERN)]


class _StrictBody(BaseModel):
    """公共配置：严格类型 + 拒绝额外字段（所有请求模型继承）。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class _BundleComponentRow(_StrictBody):
    """固定组合中的真实库存 SKU 与每套数量（Application 会对照可信配置复验）。"""

    internal_sku: _Opaque
    quantity: int = Field(ge=1, le=2147483647)


class _MemberRow(_StrictBody):
    """普通成员或固定组合的一条销售行；固定组合没有标量 physical SKU。"""

    internal_sku: _Opaque | None = None
    variant_key: _Opaque | None = None
    price_clp: int = Field(ge=1, le=2147483647)
    publish_quantity: int = Field(ge=1, le=2147483647)
    units_per_sale: int = Field(ge=1, le=2147483647)
    seller_sku: _Opaque | None = None
    packaging_kind: Literal["uniform", "fixed_bundle"] = "uniform"
    sale_identity: _Opaque | None = None
    components: list[_BundleComponentRow] = Field(default_factory=list, max_length=_MAX_MEMBERS)
    packaging_name: str | None = Field(default=None, min_length=1, max_length=500)


class _ParisClassificationBody(_StrictBody):
    """Paris 官方分类；``family_id`` 必须与旧字段 ``category_id`` 一致。"""

    family_id: _Opaque
    category_id: _Opaque


class _ParisPricingBody(_StrictBody):
    """Paris 官方查询得到的 store-price / price-type 身份。"""

    store_price_id: _Opaque
    price_type_id: _Opaque
    additional_store_price_ids: list[_Opaque] = Field(default_factory=list, max_length=32)
    price_overrides: dict[_Opaque, dict[_Opaque, int]] = Field(default_factory=dict, max_length=32)


class _ContentBody(_StrictBody):
    """草稿内容：类目 ID 为受限身份 token（正式来源由官方候选判定）；文本为用户值。

    ``variation_attributes``（S7-01x）为**每 SKU 变体属性组合**：
    ``internal_sku → attribute_id → 西语字符串值``（键均为受限身份 token；值为用户从
    官方 Schema 选择的西语值或自由西语文本）。缺省（旧五键草稿）视为空组合、向后兼容；
    ``None`` 与 ``{}`` 等价，由 ``ListingContent`` 归一为空映射。结构坏值（非
    dict / 非字符串值 / 空串 / 控制字符 / 坏 token）在此层或 ``_draft_dto`` 构造时
    稳定拒绝；未知 SKU（不在请求 members 内）由 ``_require_variation_member_refs`` 与
    ListingPlan 构造校验拒绝（``unknown_internal_sku``）。
    """

    category_id: _Opaque
    title: str = Field(min_length=1, max_length=_MAX_TITLE)
    description: str = Field(max_length=_MAX_DESCRIPTION)
    attributes: dict[str, str] = Field(default_factory=dict, max_length=_MAX_ATTRIBUTES)
    variation_attributes: dict[str, dict[str, str]] | None = Field(
        default=None, max_length=_MAX_MEMBERS,
    )
    catalog_snapshot_hash: str | None = Field(default=None, max_length=64)
    paris_classification: _ParisClassificationBody | None = None
    paris_pricing: _ParisPricingBody | None = None
    paris_description_attribute_id: _Opaque | None = None


class _PlanDraftBody(_StrictBody):
    """新建/编辑草稿请求（与 channel.js ``planDraftBody`` 一致；无任何内部/AI 字段）。

    ``hero_version_refs`` 可选；全部为受限身份 token。数值字段经严格整数解析
    （bool/float/字符串/0/负数按各自合同拒绝）。
    """

    channel_account_key: _Opaque
    product_key: _Opaque
    source_revision_id: _Opaque
    listing_mode: Literal["one_listing_with_variations", "one_listing_per_sku"]
    members: list[_MemberRow] = Field(min_length=1, max_length=_MAX_MEMBERS)
    content: _ContentBody
    hero_version_refs: list[_Opaque] = Field(default_factory=list, max_length=_MAX_HERO_REFS)
    packaging_id: _Opaque | None = None
    packaging_version: int | None = Field(default=None, ge=1, le=2147483647)


class _ClonePlanBody(_StrictBody):
    """克隆价格阻断/已确认计划为新草稿请求（Publisher+；携带唯一来源计划 id）。"""

    clone_of_plan_id: _Opaque


class _PriceSetBody(_StrictBody):
    """设置渠道售价：CLP 正整数 + 可选备注（只含用户显式输入）。"""

    channel_account_key: _Opaque
    internal_sku: _Opaque
    amount: int = Field(ge=1, le=2147483647)
    note: str | None = Field(default=None, max_length=_MAX_NOTE)
    product_key: _Opaque | None = None
    packaging_id: _Opaque | None = None


class _AiSuggestionBody(_StrictBody):
    """AI 类目搜索词建议（Codex 冻结：只允许 ``category_search_term``；只产生文本）。"""

    kind: Literal["category_search_term"]
    channel_account_key: _Opaque
    current: str | None = Field(default=None, max_length=_MAX_AI_CURRENT)


class _CategoryRecommendationBody(_StrictBody):
    channel_account_key: _Opaque
    product_key: _Opaque
    source_revision_id: _Opaque
    search_term: str | None = Field(default=None, min_length=1, max_length=200)
    search_terms: list[str] | None = Field(default=None, min_length=1, max_length=12)

    @model_validator(mode="after")
    def _validate_search_terms(self) -> "_CategoryRecommendationBody":
        if (self.search_term is None) == (self.search_terms is None):
            raise ValueError("provide exactly one of search_term or search_terms")
        if self.search_terms is not None and any(len(term) > 200 for term in self.search_terms):
            raise ValueError("each search term must be at most 200 characters")
        return self


class _OptionalAttributesBody(_StrictBody):
    """AI 官方可选属性建议请求（S7-01af；身份 token + 可选主图版本/补充描述）。

    ``hero_version_id`` 可空（空 = 后端确定性取最新 READY 主图版本）；
    ``description`` 可空且 ≤ 12000 字符。正文不接受任何价格/库存/发布字段
    （``extra="forbid"`` 一并拒绝）。
    """

    channel_account_key: _Opaque
    product_key: _Opaque
    source_revision_id: _Opaque
    category_id: _Opaque
    paris_category_id: _Opaque | None = None
    hero_version_id: _Opaque | None = None
    description: str | None = Field(default=None, max_length=_MAX_OPTIONAL_DESCRIPTION)
    evidence_preview_id: _Opaque | None = None
    approved_evidence_ids: list[_Opaque] = Field(default_factory=list, max_length=200)
    locked_attributes: list[_Opaque] = Field(default_factory=list, max_length=200)
    locked_variant_attributes: dict[_Opaque, Annotated[list[_Opaque], Field(max_length=200)]] = Field(default_factory=dict, max_length=200)


class _OptionalAttributeTaskBody(_OptionalAttributesBody):
    """异步任务请求；同一请求 key 只执行一次模型调用。"""

    request_key: _Opaque


class _ListingCopyBody(_StrictBody):
    channel_account_key: _Opaque
    product_key: _Opaque
    source_revision_id: _Opaque
    category_id: _Opaque
    packaging_id: _Opaque | None = None
    packaging_version: int | None = Field(default=None, ge=1, le=2147483647)
    variant_keys: list[_Opaque] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def _validate_packaging_pair(self) -> "_ListingCopyBody":
        if (self.packaging_id is None) != (self.packaging_version is None):
            raise ValueError("packaging ID and version must be supplied together")
        return self


class _AttributeEvidenceBody(_StrictBody):
    channel_account_key: _Opaque
    product_key: _Opaque
    source_revision_id: _Opaque
    category_id: _Opaque
    hero_version_id: _Opaque | None = None


class _PlanActionBody(_StrictBody):
    """计划动作（confirm 无正文；cancel 必须 reason；未知动作拒绝）。"""

    action: Literal["confirm", "cancel"]
    reason: str | None = Field(default=None, max_length=_MAX_REASON)
    recovery_confirmation: "_RecoveryConfirmationBody | None" = None


class _RecoveryConfirmationBody(_StrictBody):
    expected_source_fingerprint: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    manual_not_found: bool
    duplicate_risk_acknowledged: bool
    reason: str | None = Field(default=None, max_length=_MAX_REASON)


class _RecoveryDraftBody(_StrictBody):
    submission_ids: list[Annotated[str, StringConstraints(min_length=1, max_length=200)]] = Field(
        min_length=1, max_length=_MAX_MEMBERS,
    )


class _MediaActionBody(_StrictBody):
    """计划媒体准备动作（S7-01o）：只接受精确 ``action: prepare``。

    显式准备是 **Web 层唯一** 触发渠道图片上传的动作；本端点不接受其它 action，
    任何额外字段（如 reason）按 extra_forbid 拒绝（不回显输入正文）。
    """

    action: Literal["prepare"]


class _MediaRetryActionBody(_StrictBody):
    action: Literal["retry_failed"]
    expected_retry_token: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class _SubmissionActionBody(_StrictBody):
    """Submission 动作：cancel 必须 reason；requeue/resubmit/reconcile 无 reason。"""

    action: Literal["cancel", "requeue", "resubmit", "reconcile"]
    reason: str | None = Field(default=None, max_length=_MAX_REASON)


class _DescriptionBackfillBody(_StrictBody):
    """描述补写仅接受预览返回的 SHA-256，不提供通用渠道字段透传。"""

    expected_description_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-fA-F]{64}$")]


_DRAFT_ADAPTER: TypeAdapter[Any] = TypeAdapter(_PlanDraftBody)
_CLONE_ADAPTER: TypeAdapter[Any] = TypeAdapter(_ClonePlanBody)
_PRICE_ADAPTER: TypeAdapter[Any] = TypeAdapter(_PriceSetBody)
_AI_ADAPTER: TypeAdapter[Any] = TypeAdapter(_AiSuggestionBody)
_CATEGORY_RECOMMENDATION_ADAPTER: TypeAdapter[Any] = TypeAdapter(_CategoryRecommendationBody)
_OPTIONAL_ATTRIBUTES_ADAPTER: TypeAdapter[Any] = TypeAdapter(_OptionalAttributesBody)
_OPTIONAL_ATTRIBUTE_TASK_ADAPTER: TypeAdapter[Any] = TypeAdapter(_OptionalAttributeTaskBody)
_LISTING_COPY_ADAPTER: TypeAdapter[Any] = TypeAdapter(_ListingCopyBody)
_ATTRIBUTE_EVIDENCE_ADAPTER: TypeAdapter[Any] = TypeAdapter(_AttributeEvidenceBody)
_PLAN_ACTION_ADAPTER: TypeAdapter[Any] = TypeAdapter(_PlanActionBody)
_RECOVERY_DRAFT_ADAPTER: TypeAdapter[Any] = TypeAdapter(_RecoveryDraftBody)
_MEDIA_ACTION_ADAPTER: TypeAdapter[Any] = TypeAdapter(_MediaActionBody)
_MEDIA_RETRY_ACTION_ADAPTER: TypeAdapter[Any] = TypeAdapter(_MediaRetryActionBody)
_SUBMISSION_ACTION_ADAPTER: TypeAdapter[Any] = TypeAdapter(_SubmissionActionBody)
_DESCRIPTION_BACKFILL_ADAPTER: TypeAdapter[Any] = TypeAdapter(_DescriptionBackfillBody)


def _parse_body(adapter: TypeAdapter[Any], raw: dict[str, Any]) -> BaseModel:
    """严格解析请求正文；失败映射稳定 InvalidArgumentError（不回显输入值）。"""
    try:
        parsed = adapter.validate_python(raw)
    except ValidationError as exc:
        raise _validation_error_to_invalid(exc) from None
    return parsed


def _validation_error_to_invalid(exc: ValidationError) -> InvalidArgumentError:
    """把 pydantic ``ValidationError`` 映射为稳定错误（不回显任何输入值）。

    映射按稳定词表（见模块常量）；未知 pydantic 内部类型落到
    ``request_invalid``（防御分支）。只取首条错误（确定性输出）。
    """
    errors = exc.errors(include_url=False)
    if not errors:
        return _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    first = errors[0]
    etype = str(first.get("type") or "")
    loc = [part for part in (first.get("loc") or ()) if isinstance(part, str)]
    field = loc[-1] if loc else "payload"
    if etype == "literal_error":
        if field == "action":
            return _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_UNKNOWN_ACTION)
        if field == "kind":
            return _invalid("kind", _REASON_UNSUPPORTED_KIND, _MSG_PAYLOAD_INVALID)
        if field == "listing_mode":
            return _invalid("listing_mode", _REASON_INVALID_TOKEN, _MSG_PAYLOAD_INVALID)
        return _invalid(field, _REASON_INVALID_TYPE, _MSG_PAYLOAD_INVALID)
    if etype == "missing":
        return _invalid(field, _REASON_MISSING_FIELD, _MSG_PAYLOAD_INVALID)
    if etype == "extra_forbidden":
        return _invalid(field, _REASON_EXTRA_FIELD, _MSG_PAYLOAD_INVALID)
    if etype == "string_pattern_mismatch":
        return _invalid(field, _REASON_INVALID_TOKEN, _MSG_PAYLOAD_INVALID)
    if etype in _RANGE_ERROR_TYPES:
        return _invalid(field, _REASON_OUT_OF_RANGE, _MSG_PAYLOAD_INVALID)
    if etype == "string_too_short":
        return _invalid(field, _REASON_MISSING_FIELD, _MSG_PAYLOAD_INVALID)
    if etype.endswith(_TYPE_ERROR_SUFFIX) or etype in _TYPE_ERROR_EXTRA:
        return _invalid(field, _REASON_INVALID_TYPE, _MSG_PAYLOAD_INVALID)
    return _invalid(field or "payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)


# ---------------------------------------------------------------------------
# 服务消费面（最小 runtime Protocol；真实对象类型见模块 docstring）
# ---------------------------------------------------------------------------


@runtime_checkable
class ChannelQueryProtocol(Protocol):
    """渠道本地只读查询服务最小消费面。

    真实对象 ``application.channel.services.ChannelQueryService``（方法签名一一
    对应）；其中账号级窄面（``list_listings_for_account`` /
    ``list_submissions_for_account`` / ``list_jobs_for_account`` /
    ``list_prices_for_account``）为 **S6-05A1 待接线窄面**——由后续窄面任务在
    ``ChannelQueryService`` 上追加（与 S5-03A/03A1 ``get_sku_movements`` 同一协作
    模式），组合验收须在其合并后接线。每方法都要求 READ 能力并做本地存储读取
    （不含任何渠道实时 IO）。
    """

    def list_accounts(self, context: object) -> Sequence[ChannelAccount]:
        """全部渠道账号（存储顺序）。"""

    def get_account(self, context: object, channel_account_key: object) -> ChannelAccount:
        """按账号键精确返回；不存在/非法 → NotFoundError。"""

    def get_plan(self, context: object, plan_id: object) -> ListingPlan:
        """按 plan_id 精确返回；不存在 → NotFoundError。"""

    def list_plans_for_account(
        self, context: object, channel_account_key: object,
    ) -> Sequence[ListingPlan]:
        """该账号全部 Plan（created_at 升序）。"""

    def get_listing(
        self, context: object, channel_account_key: object, listing_key: object,
    ) -> ChannelListing:
        """按 (账号, Listing) 精确返回；不存在 → NotFoundError。"""

    def list_listings_for_account(
        self, context: object, channel_account_key: object,
    ) -> Sequence[ChannelListing]:
        """该账号全部 Listing（created_at 升序；S6-05A1 窄面）。"""

    def list_submissions_for_listing(
        self, context: object, channel_account_key: object, listing_key: object,
    ) -> Sequence[Submission]:
        """指向某 Listing 的全部 Submission（created_at 升序）。"""

    def list_submissions_for_plan(
        self, context: object, plan_id: object,
    ) -> Sequence[Submission]:
        """当前计划的全部 Submission（created_at 升序）。"""

    def expected_listing_members_for_plan(
        self, context: object, plan_id: object,
    ) -> Sequence[tuple[str, PlanMember | None]]:
        """计划派生 Listing 身份到成员的精确映射；None 表示整组。"""

    def list_submissions_for_account(
        self, context: object, channel_account_key: object,
    ) -> Sequence[Submission]:
        """该账号全部 Submission（created_at 升序；S6-05A1 窄面）。"""

    def get_submission(self, context: object, submission_id: object) -> Submission:
        """按 submission_id 精确返回；不存在 → NotFoundError。"""

    def list_jobs_for_submission(self, context: object, submission_id: object) -> Sequence[Job]:
        """该 Submission 的全部 Job（created_at 升序）。"""

    def list_jobs_for_account(
        self, context: object, channel_account_key: object,
    ) -> Sequence[Job]:
        """该账号全部 Job（created_at 升序；S6-05A1 窄面）。"""

    def get_job(self, context: object, job_id: object) -> Job:
        """按 job_id 精确返回；不存在 → NotFoundError。"""

    def list_prices_for_account(
        self, context: object, channel_account_key: object,
    ) -> Sequence[ChannelPriceRecord]:
        """该账号全部售价记录（occurred_at 升序；S6-05A1 窄面）。"""


@runtime_checkable
class ChannelCommandProtocol(Protocol):
    """渠道写命令服务最小消费面。

    真实对象 ``application.channel.services.ChannelCommandService``：每个方法在
    任何 Repository IO 前完成 ExecutionContext 类型 → Capability → 维护只读门禁
    校验；同业务身份 + 同内容重放幂等返回既有状态；内容漂移/状态违约抛稳定
    ``ConflictError``/``InvalidStateError``。
    """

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
        """录入一条渠道售价（``pricing.write``；CLP 正整数追加式）。"""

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
        """创建 Listing Plan 草稿（``product.write``；同 plan_id 同内容幂等）。"""

    def update_plan_draft(
        self,
        context: object,
        *,
        plan_id: object,
        content: object | None = None,
        members: object | None = None,
        hero_version_refs: object | None = None,
        validation: object | None = None,
        packaging_id: object = ...,
        packaging_version: object = ...,
        at: object | None = None,
    ) -> ListingPlan:
        """编辑草稿（``product.write``；只允许 DRAFT）。"""

    def clone_plan(
        self, context: object, *, plan_id: object, new_plan_id: object,
        at: object | None = None,
    ) -> ListingPlan:
        """克隆已确认/价格阻断计划为新草稿（``channel.publish``）。"""

    def confirm_plan(
        self, context: object, *, plan_id: object, payloads: object,
        at: object | None = None, recovery_confirmation: object | None = None,
    ) -> object:
        """确认并冻结**整组逐 Listing payload**（``ComposedPlanPayloads``）、创建
        持久化 Submission + Job（``channel.publish``；本 Web 面只传整组，绝不把
        单文档复制给多 Listing——模式/成员对齐由 Command 权威判定）。"""

    def cancel_plan(
        self, context: object, *, plan_id: object, reason: object,
        at: object | None = None,
    ) -> ListingPlan:
        """取消已确认计划（``channel.publish``）。"""

    def cancel_submission(
        self, context: object, *, submission_id: object, reason: object,
        at: object | None = None,
    ) -> object:
        """取消 Submission 并取消其 PENDING Job（``channel.publish``）。"""

    def requeue_submission(
        self, context: object, *, submission_id: object, at: object | None = None,
    ) -> object:
        """把 BLOCKED Submission 重新入队（``channel.publish``）。"""

    def resubmit_submission(
        self, context: object, *, submission_id: object, at: object | None = None,
    ) -> object:
        """显式重新提交（``channel.publish``；只从 failed/needs_review 终态发起）。"""

    def reconcile_submission(
        self, context: object, *, submission_id: object, at: object | None = None,
    ) -> object:
        """发起 UNKNOWN 的只读对账（``channel.sync``）。"""


@runtime_checkable
class ChannelAccountCheckService(Protocol):
    """账号轻量检查服务（真实对象：组合提供的账号检查服务）。

    ``check`` 在调用时刻访问一次渠道侧轻量检查（凭证有效/授权/到期；无写操作）。
    任何渠道失败（已分类 / 不确定传输 / 渠道不可用）都必须**归一为失败的
    ``AccountCheckResult``**（``ok=False``、安全静态 message）返回，绝不抛渠道
    异常、绝不泄漏凭证/响应正文；本服务不读取 Repository / 文件。
    """

    def check(self, account: ChannelAccount) -> AccountCheckResult:
        """返回该账号的一次渠道轻量检查结果（永不抛渠道失败异常）。"""


@runtime_checkable
class ChannelListingLiveQueryService(Protocol):
    """单 Listing 实时 read/sync 服务（真实对象：组合提供的实时观测服务）。

    ``query`` 每次调用**恰执行一次**实时渠道只读查询（S6-01 ``read_listing``
    语义）并返回 ``ChannelQueryResult``：

    - 成功：``query_status=succeeded`` + 本次实时 ObservedSnapshot；实现可把成功
      观测写入最近成功缓存（S6-04A ``channel_observed_snapshots``），供后续失败
      时作 stale 展示；
    - 失败：``query_status=failed`` + ``ChannelError``（安全）**至多**携带上次
      成功历史快照（``snapshot_is_stale`` 由 ``ChannelQueryResult`` 派生），从不
      把缓存伪装为实时；从未成功查询过 → ``snapshot=None``。
    - 网络超时/断线**不自动重试**（返回 FAILED，禁止把不确定写表达为成功）。

    本服务不读取 Repository / 文件；失败信息安全（不回显渠道响应正文/凭证）。
    """

    def query(
        self, account: ChannelAccount, listing: ChannelListing,
    ) -> ChannelQueryResult:
        """对该 Listing 执行一次实时渠道只读查询并返回独立结果。"""


@runtime_checkable
class ChannelCatalogService(Protocol):
    """官方类目/属性实时查询服务（真实对象：组合提供的渠道类目读取服务）。

    每次调用访问渠道官方 API；失败必须以稳定 ``CommerceOpsError`` 表达（不回显
    渠道响应正文）；正式 category ID / 必填属性 / 值域只来自官方结果。
    """

    def search_categories(
        self, account: ChannelAccount, search_term: str,
    ) -> CategorySearchResult:
        """官方类目候选实时查询（正式 ID 只来自官方 API）。"""

    def attribute_schema(
        self, account: ChannelAccount, category_id: str,
    ) -> AttributeSchemaResult:
        """目标类目的必填属性/值域实时查询。"""


@runtime_checkable
class ChannelPlanChecksService(Protocol):
    """计划校验执行服务（真实对象：组合提供的 S6 校验服务）。

    ``run`` 对计划执行一次**只读**校验并返回 ``PlanValidation``：

    - ``category_schema``：实时官方类目/必填属性查询结果（查询失败阻止确认、
      不自动重试）；
    - ``prices_set`` / ``hero_selected``：本地正式售价与主图版本记录检查；
    - ``final_preflight``：库存可用量等最终检查（消息可含「库存不足」安全文本）。

    每条 ``PlanCheck`` 带 ``checked_at`` 与安全 message；任何渠道失败都表现为
    failed 检查或稳定 ``CommerceOpsError``，绝不泄漏渠道响应正文/凭证；本服务不
    读取 Repository / 文件，不做任何渠道写。
    """

    def run(self, plan: ListingPlan) -> PlanValidation:
        """返回该计划的一次确定性校验结果（含检查时间与安全消息）。"""


@runtime_checkable
class ChannelAiSuggestionService(Protocol):
    """渠道 AI 建议服务（真实对象：组合提供的类目搜索词 AI 服务）。

    只用于**类目搜索词**建议；绝不产生正式 category_id、标题/描述等发布内容、
    价格、数量或发布决定。建议为短文本（1..200 字符）。失败以稳定
    ``CommerceOpsError`` 表达（不回显模型原文）。
    """

    def suggest_category_search_terms(
        self, account: ChannelAccount, current: str,
    ) -> tuple[str, ...]:
        """返回该账号上下文下的类目搜索词建议文本（每项非空、长度 ≤ 200）。"""


@runtime_checkable
class ChannelCategoryRecommendationService(Protocol):
    def recommend(self, account: ChannelAccount, context: ExecutionContext, *, product_key: str,
                  source_revision_id: str, search_term: str) -> dict[str, Any]: ...


@runtime_checkable
class ChannelOptionalAttributeService(Protocol):
    """渠道发布可选属性 VLM 建议服务（真实对象 = Application
    ``application.channel.optional_attributes.ChannelOptionalAttributeService``）。

    只用于官方**可选**属性建议：输入为权威商品/Revision/主图版本/官方类目 Schema，
    输出为严格校验后的官方属性 ID → 西语字符串值（空闲结果 = 无依据不填）。**绝不**
    产生价格、库存、成本、类目或发布决定，也不写任何商品/草稿/渠道状态。失败以
    稳定 ``CommerceOpsError`` 表达（不回显模型原文 / 商品内容 / 凭证）。
    """

    def suggest(
        self,
        account: ChannelAccount,
        context: ExecutionContext,
        *,
        product_key: str,
        source_revision_id: str,
        category_id: str,
        paris_category_id: str | None = None,
        hero_version_id: str | None = None,
        description: str | None = None,
        evidence_preview_id: str | None = None,
        approved_evidence_ids: Sequence[str] = (),
        locked_attributes: Sequence[str] = (),
        locked_variant_attributes: Mapping[str, Sequence[str]] | None = None,
    ) -> OptionalAttributeSuggestion:
        """返回该商品官方可选属性建议（只读；授权由 Application 自行复核）。"""


@runtime_checkable
class ChannelOptionalAttributeTaskService(Protocol):
    """持久可选属性异步任务 Application 服务。"""

    def start(self, account: ChannelAccount, context: ExecutionContext, **kwargs: object) -> object: ...

    def get(self, task_id: object, account: ChannelAccount, context: ExecutionContext) -> object: ...


@runtime_checkable
class PlanPayloadComposer(Protocol):
    """确认时的正式发布 payload 编译器（真实对象：组合提供的计划 → **整组逐
    Listing** 渠道 payload 映射，按 ``plan.schema_version`` / ``plan.listing_mode``
    输出严格 JSON 安全文档）。

    ``compose`` 输入已校验的计划（冻结字段）；**必须**返回 ``ComposedPlanPayloads``
    —— ``one_listing_with_variations`` 恰好一项且无 SKU 归属；``one_listing_per_sku``
    每个 ``plan.members`` 恰一项、SKU 精确覆盖且按 ``plan.members`` 顺序。任何
    无法编译的失败必须抛稳定 ``CommerceOpsError``（不回显计划内容）。
    """

    def compose(self, plan: ListingPlan) -> ComposedPlanPayloads:
        """从计划确定性派生整组逐 Listing 正式发布 payload。"""


@runtime_checkable
class ChannelMediaPreparationService(Protocol):
    """渠道图片准备编排服务最小消费面（S7-01o；真实对象 = 组合注入的
    ``application.channel.media_preparation_service.ChannelMediaPreparationService``）。

    - ``inspect(plan)``：**纯只读**状态查询（零 claim/settle/上传/写库），返回
      ``ChannelMediaPreparationStatus``（安全五类计数 + ``overall_ready``；全部
      READY 时内部携带编译完整映射，映射只供 Application composer 消费，**不经
      本 Web 层回显**）。GET 计划与 confirm 确认硬门禁只调用本方法（每次请求恰
      一次）。
    - ``prepare(plan)``：**显式上传**编排（Web 层唯一上传入口；幂等，READY 缓存
      下零 claim/上传）；成功返回编译完整 ``ExternalPictureMapping``（调用方不回
      显），任何素材非 READY / 既有 FAILED / UNKNOWN（禁止自动重试）以稳定
      ``CommerceOpsError`` 阻断。

    本服务不做 Web 层能力判定；read / channel.publish 由本 Router 显式执行。失败
    信息稳定（不回显媒体身份 / hash / URL / 路径 / 原始错误 / 凭证）。
    """

    def inspect(self, plan: ListingPlan) -> ChannelMediaPreparationStatus:
        """返回该计划的媒体准备只读状态（安全计数 + overall_ready）。"""

    def prepare(self, plan: ListingPlan) -> ExternalPictureMapping:
        """显式准备（上传）并返回编译完整外部图片映射；失败以稳定错误阻断。"""


@runtime_checkable
class ChannelClock(Protocol):
    """tz-aware 时钟提供者（返回 UTC；测试注入固定时钟）。"""

    def now(self) -> datetime:
        """返回当前 UTC 时间（tz-aware）。"""


class _SystemClock:
    """未显式注入时钟时的回退实现（只读系统 UTC 时钟；无其它副作用）。"""

    def now(self) -> datetime:
        return _utc_now()


# ---------------------------------------------------------------------------
# 能力门禁（AI / 实时读等注入服务不携带 context 的读面；写面由 Command 权威判定）
# ---------------------------------------------------------------------------


def _require_read(ctx: ExecutionContext) -> None:
    if not ctx.has_capability(Capability.READ):
        raise _permission(_REASON_READ_REQUIRED, _MSG_READ_CAPABILITY, Capability.READ.value)


def _require_ai_invoke(ctx: ExecutionContext) -> None:
    if not ctx.has_capability(Capability.AI_INVOKE):
        raise _permission(_REASON_AI_REQUIRED, _MSG_AI_CAPABILITY, Capability.AI_INVOKE.value)


def _require_sync(ctx: ExecutionContext) -> None:
    if not ctx.has_capability(Capability.CHANNEL_SYNC):
        raise _permission(_REASON_SYNC_REQUIRED, _MSG_SYNC_CAPABILITY,
                          Capability.CHANNEL_SYNC.value)


# ---------------------------------------------------------------------------
# 公开投影 / 派生（DTO 已有 to_public；此处只做类型核验与派生聚合）
# ---------------------------------------------------------------------------


def _project_account_row(account: Any, check: Any) -> dict[str, Any]:
    """总览行公开投影（本地静态字段 + 该账号轻量检查结果）。

    总览的检查属于 channel.sync 渠道只读访问；账号详情不调用本 helper（§15.5
    本地运营数据，check 恒 null）。
    """
    if not isinstance(account, ChannelAccount):
        raise _invalid_state()
    row = _account_public(account)
    row["check"] = _project_check(check)
    return row


def _account_public(account: ChannelAccount) -> dict[str, Any]:
    """账号公开投影（显式字段 allowlist）。

    只投影页面展示所需的非敏感静态字段；**不回显** ``credential_ref``（凭证引用）、
    ``config_profile`` 或创建时间——凭证引用不承载 secret 值，但浏览器与页面都不
    需要它，逐字段 allowlist 从结构上杜绝任何引用/配置内容进入响应。
    """
    return {
        "channel": account.channel.value,
        "channel_account_key": account.channel_account_key,
        "display_name": account.display_name,
        "status": account.status.value,
    }


def _project_check(check: Any) -> dict[str, Any] | None:
    if check is None:
        return None
    if not isinstance(check, AccountCheckResult):
        raise _invalid_state()
    return check.to_public()


def _project_plan(plan: Any) -> dict[str, Any]:
    if not isinstance(plan, ListingPlan):
        raise _invalid_state()
    public = plan.to_public()
    # S7-01x：Web 内容模型已接受第六键 ``variation_attributes``（见 ``_ContentBody``），
    # 恢复草稿 GET/PATCH 必须原样往返、不得丢每 SKU 变体组合。Application 侧
    # ``ListingPlan.to_public`` 暂把 content 内联为既有五键形状（S7-01t 冻结），故这里以
    # ``ListingContent`` 的完整公开投影覆盖 content：旧草稿（无该键）按空映射输出，
    # 计划创建/读取/克隆/确认/取消等全部 Web 投影统一带出第六键。
    public["content"] = plan.content.to_public()
    return public


def _project_publish_recovery(recovery: Mapping[str, Any]) -> dict[str, Any]:
    """Stable public recovery DTO; never serialize repository metadata wholesale."""
    created_at = recovery.get("created_at")
    confirmed_at = recovery.get("confirmed_at")
    return {
        "recovery_plan_id": recovery.get("recovery_plan_id"),
        "source_plan_id": recovery.get("source_plan_id"),
        "source_submission_ids": list(recovery.get("source_submission_ids", ())),
        "source_fingerprint": recovery.get("source_fingerprint"),
        "status": recovery.get("status"),
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        "confirmed_at": confirmed_at.isoformat() if hasattr(confirmed_at, "isoformat") else confirmed_at,
    }


def _project_listing(listing: Any) -> dict[str, Any]:
    if not isinstance(listing, ChannelListing):
        raise _invalid_state()
    return listing.to_public()


def _project_submission(submission: Any) -> dict[str, Any]:
    if not isinstance(submission, Submission):
        raise _invalid_state()
    return submission.to_public()


def _paris_schedule_reason_map(
    query_service: ChannelQueryProtocol,
    ctx: ExecutionContext,
    channel_account_key: str,
    *,
    channel: Channel,
    candidates: Sequence[Submission],
) -> dict[str, str]:
    """Read Paris history only when a Paris queued publish needs explanation."""
    if channel is not Channel.PARIS or not any(
        row.channel is Channel.PARIS
        and row.operation is SubmissionOperation.PUBLISH
        and row.status is SubmissionStatus.QUEUED
        for row in candidates
    ):
        return {}
    rows = _checked_rows(
        query_service.list_submissions_for_account(ctx, channel_account_key),
        Submission,
        "submission",
    )
    return paris_publish_schedule_reasons(rows)


def _project_submission_with_schedule_reason(
    submission: Submission,
    reason_by_submission: Mapping[str, str],
) -> dict[str, Any]:
    projected = _project_submission(submission)
    reason = reason_by_submission.get(submission.submission_id)
    if reason is not None:
        projected["scheduler_reason"] = reason
    return projected


def _project_job(job: Any) -> dict[str, Any]:
    if not isinstance(job, Job):
        raise _invalid_state()
    return job.to_public()


def _project_price(record: Any) -> dict[str, Any]:
    if not isinstance(record, ChannelPriceRecord):
        raise _invalid_state()
    return record.to_public()


def _project_query(query: Any) -> dict[str, Any]:
    if not isinstance(query, ChannelQueryResult):
        raise _invalid_state()
    return query.to_public()


def _checked_rows(rows: object, row_type: type, kind: str) -> list[Any]:
    """防御核验服务返回序列（坏类型 fail-closed；值不回显）。"""
    if isinstance(rows, (str, bytes, bytearray)) or not isinstance(rows, Sequence):
        raise _invalid_state()
    frozen = tuple(rows)
    for row in frozen:
        if not isinstance(row, row_type):
            raise _invalid_state()
    return list(frozen)


def _account_products(
    plans: Sequence[ListingPlan], listings: Sequence[ChannelListing],
) -> list[dict[str, Any]]:
    """账号下按 product 聚合的商品摘要（确定性：product_key 升序）。

    ``listing_count`` = 该商品本地 Listing 数；``draft_plan_count`` = 该商品
    DRAFT 计划数；``source_revision_id`` = 该商品**最新**计划（created_at 升序、
    同刻 plan_id 升序取末）的来源 Revision；该商品无任何计划时回退最新 Listing
    的来源 Revision（无记录则 None）。
    """
    per_listing: dict[str, int] = {}
    for listing in listings:
        if not isinstance(listing, ChannelListing):
            raise _invalid_state()
        per_listing[listing.product_key] = per_listing.get(listing.product_key, 0) + 1
    plans_by_product: dict[str, list[ListingPlan]] = {}
    for plan in plans:
        if not isinstance(plan, ListingPlan):
            raise _invalid_state()
        plans_by_product.setdefault(plan.product_key, []).append(plan)
    latest_listing_by_product: dict[str, ChannelListing] = {}
    for listing in listings:
        if not isinstance(listing, ChannelListing):
            raise _invalid_state()
        previous = latest_listing_by_product.get(listing.product_key)
        if previous is None or (listing.created_at, listing.listing_key) > (
            previous.created_at, previous.listing_key
        ):
            latest_listing_by_product[listing.product_key] = listing
    product_keys = sorted(set(per_listing) | set(plans_by_product))
    result: list[dict[str, Any]] = []
    for product_key in product_keys:
        rows = tuple(sorted(plans_by_product.get(product_key, ()),
                            key=lambda plan: (plan.created_at, plan.plan_id)))
        source = rows[-1].source_revision_id if rows else (
            latest_listing_by_product.get(product_key).source_revision_id
            if product_key in latest_listing_by_product else None
        )
        result.append(
            {
                "product_key": product_key,
                "listing_count": per_listing.get(product_key, 0),
                "draft_plan_count": sum(
                    1 for plan in rows if plan.status.value == "draft"
                ),
                "source_revision_id": source,
            }
        )
    return result


def _is_open_submission_status(status: object) -> bool:
    """待处理 Submission 判定（与 channel.js ``submissionIsOpen`` 一致）。

    开放 = queued/blocked/sending/unknown/reconciling/needs_review/failed；
    draft/succeeded/canceled 不计入待处理。
    """
    if not isinstance(status, str):
        return False
    return status in (
        "queued", "blocked", "sending", "unknown", "reconciling",
        "needs_review", "failed",
    )


def _account_local_stats(
    plans: Sequence[ListingPlan],
    listings: Sequence[ChannelListing],
    submissions: Sequence[Submission],
    jobs: Sequence[Job],
) -> dict[str, int]:
    """账号本地统计（与 channel.js ``deriveStats``/``pendingItemsOf`` 同一规则）。

    ``pending`` 统计需要人工关注的事项：计划价格阻断、Listing 下架中、开放
    Submission（queued/blocked/sending/unknown/reconciling/needs_review/failed）。
    """
    plan_drafts = plans_confirmed = plans_blocked = 0
    for plan in plans:
        if not isinstance(plan, ListingPlan):
            raise _invalid_state()
        if plan.status.value == "draft":
            plan_drafts += 1
        elif plan.status.value == "confirmed":
            plans_confirmed += 1
        elif plan.status.value == "blocked_price_changed":
            plans_blocked += 1
    listings_active = listings_total = 0
    for listing in listings:
        if not isinstance(listing, ChannelListing):
            raise _invalid_state()
        listings_total += 1
        if listing.lifecycle_status.value == "active":
            listings_active += 1
    pending = plans_blocked
    for listing in listings:
        if listing.lifecycle_status.value == "stopping":
            pending += 1
    for submission in submissions:
        if not isinstance(submission, Submission):
            raise _invalid_state()
        if _is_open_submission_status(submission.status.value):
            pending += 1
    jobs_running = submissions_total = 0
    for job in jobs:
        if not isinstance(job, Job):
            raise _invalid_state()
        if job.status.value in ("pending", "running"):
            jobs_running += 1
    for submission in submissions:
        submissions_total += 1
    return {
        "plan_drafts": plan_drafts,
        "plans_confirmed": plans_confirmed,
        "plans_blocked_price_changed": plans_blocked,
        "listings_active": listings_active,
        "listings_total": listings_total,
        "pending": pending,
        "jobs_running": jobs_running,
        "submissions_total": submissions_total,
    }


def _project_submission_groups(
    query_service: ChannelQueryProtocol,
    ctx: ExecutionContext,
    submissions: Sequence[Submission],
    *,
    schedule_reasons: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """把 Submission 序列投影为 ``[{submission, jobs}]`` 分组（逐条查询其 Job）。"""
    groups: list[dict[str, Any]] = []
    for submission in submissions:
        if not isinstance(submission, Submission):
            raise _invalid_state()
        jobs = _checked_rows(
            query_service.list_jobs_for_submission(ctx, submission.submission_id),
            Job,
            "job",
        )
        groups.append(
            {
                "submission": _project_submission_with_schedule_reason(
                    submission, schedule_reasons or {}
                ),
                "jobs": [_project_job(job) for job in jobs],
            }
        )
    return groups


def _json_data(data: Any) -> Response:
    """统一成功响应（恒 ``{data: ...}``；ensure_ascii=False 保留中文）。"""
    return Response(
        content=json.dumps({"data": data}, ensure_ascii=False),
        media_type="application/json",
    )


def _clean_reason(value: str | None, *, message: str) -> str:
    """cancel 类动作的必填 reason：空白/空串 → 稳定错误（不回显输入值）。"""
    if value is None or not value.strip():
        raise _invalid("reason", _REASON_EMPTY, message)
    return value.strip()


def _require_account_row(
    query_service: ChannelQueryProtocol, ctx: ExecutionContext, channel_account_key: str,
) -> ChannelAccount:
    return query_service.get_account(ctx, channel_account_key)


def _account_check(
    check_service: ChannelAccountCheckService,
    account: ChannelAccount,
) -> Any:
    """启用账号执行一次轻量检查；本地停用账号不调用渠道并返回 None（无检查记录）。

    只在**总览**（每启用账号恰一次）使用；账号详情（V2 §15.5）只投影本地运营
    数据，不执行任何实时检查。调用方必须先经 ``_require_sync``。
    """
    if not account.enabled:
        return None
    return check_service.check(account)


def _unpublished_query(now: datetime) -> ChannelQueryResult:
    """本地 Listing 尚无外部渠道 ID：返回 failed/unavailable（snapshot 恒 None）。

    不调用实时服务、不读取 SnapshotStore、不伪装实时或历史快照；failure 为安全
    中文说明（无外部 ID，发布尚未成功）。
    """
    return ChannelQueryResult(
        query_status=QueryStatus.FAILED,
        queried_at=now,
        snapshot=None,
        failure=ChannelError(
            kind=ChannelFailureKind.LISTING,
            message=_MSG_LISTING_NOT_PUBLISHED,
            code=None,
            details={
                "field": "external_listing_id",
                "reason": _REASON_LISTING_NOT_PUBLISHED,
            },
            occurred_at=now,
        ),
    )


def _listing_live_query(
    live_service: ChannelListingLiveQueryService,
    account: ChannelAccount,
    listing: ChannelListing,
    *,
    clock: ChannelClock,
) -> Any:
    """单 Listing 实时 read/sync 门禁（调用方须先经 ``_require_sync``）。

    - 停用账号不调用渠道（安全门禁）→ 返回 ``None``（无查询记录，页面空态）；
    - Listing 尚无 ``external_listing_id``（渠道发布尚未成功）→ 不调用实时服务、
      不读取 SnapshotStore，返回 failed/unavailable 结果（snapshot 恒 None，不
      伪装实时或历史快照）；
    - 否则调用实时服务**恰一次**。
    """
    if not account.enabled:
        return None
    if listing.external_listing_id is None:
        return _unpublished_query(clock.now())
    return live_service.query(account, listing)


# ---------------------------------------------------------------------------
# S7-01o 媒体状态辅助（安全投影 / 确认硬门禁；本层绝不调用 prepare/上传）
# ---------------------------------------------------------------------------


def _media_block_state(status: ChannelMediaPreparationStatus) -> str:
    """确认阻断分类（确定性优先级：UNKNOWN > FAILED > PENDING > MISSING）。

    任何非 READY 状态都阻断确认；多类并存时输出**最保守**类别（UNKNOWN 要求人工
    对账且禁止自动重试、FAILED 需修复、PENDING 等待、MISSING 引导准备），保证
    前端始终得到可执行的固定中文说明（不区分具体素材、不回显媒体身份）。
    """
    if status.unknown > 0:
        return "unknown"
    if status.failed > 0:
        return "failed"
    if status.pending > 0:
        return "pending"
    return "missing"


def _media_public(status: object, *, plan: ListingPlan) -> dict[str, Any]:
    """媒体准备**安全公开投影**（固定键 allowlist，见验收合同）。

    只输出身份（plan_id / source_revision_id / channel_account_key）、total、五类
    安全计数（missing/pending/ready/failed/unknown）与 ``overall_ready``；**绝不**
    透传 mapping、媒体身份、hash、URL、路径或任何依赖错误原文。状态与请求计划
    身份漂移 → fail-closed（稳定错误，不回显值）。
    """
    if not isinstance(status, ChannelMediaPreparationStatus):
        raise _invalid_state()
    if (
        status.plan_id != plan.plan_id
        or status.channel_account_key != plan.channel_account_key
        or status.source_revision_id != plan.source_revision_id
    ):
        raise _invalid_state()
    return {
        "plan_id": status.plan_id,
        "source_revision_id": status.source_revision_id,
        "channel_account_key": status.channel_account_key,
        "total": status.total,
        "missing": status.missing,
        "pending": status.pending,
        "ready": status.ready,
        "failed": status.failed,
        "unknown": status.unknown,
        "overall_ready": status.overall_ready,
        "retry_token": status.retry_token,
        "retryable_failed": status.retryable_failed,
    }


def _inspect_media(
    media_service: ChannelMediaPreparationService, plan: ListingPlan,
) -> ChannelMediaPreparationStatus:
    """调用注入服务 ``inspect`` 恰一次并核验返回类型（坏类型 fail-closed）。"""
    status = media_service.inspect(plan)
    if not isinstance(status, ChannelMediaPreparationStatus):
        raise _invalid_state()
    return status


def _media_status_or_none(
    media_service: ChannelMediaPreparationService, plan: ListingPlan,
) -> dict[str, Any] | None:
    """GET 计划：准备窗口内（非 stale 草稿 / 已确认）inspect 恰一次并安全投影。

    stale 草稿与窗口外状态（canceled / blocked_price_changed 等）→ ``None``
    （媒体状态不适用，既不调用 inspect 也不伪造计数）；窗口内依赖/归属异常按既有
    纪律 fail-closed（稳定错误），绝不静默伪装就绪。
    """
    if plan.stale or plan.status not in _MEDIA_READY_WINDOW:
        return None
    return _media_public(_inspect_media(media_service, plan), plan=plan)


def _require_media_ready(
    media_service: ChannelMediaPreparationService, plan: ListingPlan,
) -> None:
    """S7-01o **确认硬门禁**：任何 payload compose / Submission / Job 之前先对
    非 stale 的 DRAFT/CONFIRMED 计划 ``inspect`` 恰一次。

    - 非 ``overall_ready`` → 稳定 ``media_not_ready`` 阻断（按确定性优先级区分
      UNKNOWN/FAILED/PENDING/MISSING 并输出固定中文安全说明）；**不上传、不
      compose、不创建 Submission/Job**。
    - 确认路径**绝不**调用 ``prepare``（显式上传只发生在 ``.../media/actions``）。
    - stale 草稿（下游以 ``stale_draft`` 阻断）与窗口外状态（下游以
      ``plan_not_confirmed`` 等阻断）不调用 inspect，保持既有稳定语义。
    """
    if plan.stale or plan.status not in _MEDIA_READY_WINDOW:
        return
    status = _inspect_media(media_service, plan)
    if status.overall_ready:
        return
    state = _media_block_state(status)
    raise InvalidStateError(
        _MEDIA_STATE_MESSAGES[state],
        details={
            "field": "media",
            "reason": _REASON_MEDIA_NOT_READY,
            "state": state,
        },
    )


# ---------------------------------------------------------------------------
# 执行函数（薄映射；各端点独立）
# ---------------------------------------------------------------------------


def _execute_overview(
    query_service: ChannelQueryProtocol,
    check_service: ChannelAccountCheckService,
    clock: ChannelClock,
    *,
    ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    # 每账号轻量检查属于渠道**只读同步**（channel.sync）：任何外部检查前显式校验。
    _require_sync(ctx)
    accounts = _checked_rows(query_service.list_accounts(ctx), ChannelAccount, "account")
    rows: list[dict[str, Any]] = []
    for account in accounts:
        check = _account_check(check_service, account)
        plans = _checked_rows(
            query_service.list_plans_for_account(ctx, account.channel_account_key),
            ListingPlan, "plan",
        )
        listings = _checked_rows(
            query_service.list_listings_for_account(ctx, account.channel_account_key),
            ChannelListing, "listing",
        )
        submissions = _checked_rows(
            query_service.list_submissions_for_account(ctx, account.channel_account_key),
            Submission, "submission",
        )
        jobs = _checked_rows(
            query_service.list_jobs_for_account(ctx, account.channel_account_key),
            Job, "job",
        )
        row = _project_account_row(account, check)
        row["local"] = _account_local_stats(plans, listings, submissions, jobs)
        read_states = getattr(query_service, "listing_observations", None)
        states = read_states(ctx, account, listings) if callable(read_states) else {}
        if states:
            row["local"]["listing_alerts"] = sum(bool(x.get("alert")) for x in states.values())
            row["local"]["pending"] += row["local"]["listing_alerts"]
            row["local"]["listings_active"] = sum(
                x["status"] == "active" and not x["stale"] for x in states.values()
            )
        rows.append(row)
    return _json_data({"fetched_at": clock.now().isoformat(), "accounts": rows})


def _execute_accounts(query_service: ChannelQueryProtocol, *, ctx: ExecutionContext) -> Response:
    """发布入口的本地账号选择器数据；不触发渠道检查或读取账号历史。"""
    _require_read(ctx)
    accounts = _checked_rows(query_service.list_accounts(ctx), ChannelAccount, "account")
    return _json_data({"accounts": [_account_public(account) for account in accounts]})


def _execute_account_check(
    query_service: ChannelQueryProtocol,
    check_service: ChannelAccountCheckService,
    *, channel_account_key: str, ctx: ExecutionContext,
) -> Response:
    """仅在发布入口选择账号后执行单账号检查，保留原 channel.sync 门禁。"""
    _require_read(ctx)
    _require_sync(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    return _json_data({"account": _project_account_row(account, _account_check(check_service, account))})


def _execute_account_detail(
    query_service: ChannelQueryProtocol,
    *,
    channel_account_key: str,
    ctx: ExecutionContext,
) -> Response:
    """账号详情（V2 §15.5）：**只用本地运营数据**，不执行任何实时检查/同步。

    即使账号启用也不调用 ``account_checks``/渠道：``account.check`` 恒为 null
    （页面按「无检查记录」空态渲染）；只读门禁仍先校验 READ，但不要求
    channel.sync（本地读取不是渠道访问）。
    """
    _require_read(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    plans = _checked_rows(
        query_service.list_plans_for_account(ctx, channel_account_key),
        ListingPlan, "plan",
    )
    listings = _checked_rows(
        query_service.list_listings_for_account(ctx, channel_account_key),
        ChannelListing, "listing",
    )
    submissions = _checked_rows(
        query_service.list_submissions_for_account(ctx, channel_account_key),
        Submission, "submission",
    )
    jobs = _checked_rows(
        query_service.list_jobs_for_account(ctx, channel_account_key),
        Job, "job",
    )
    prices = _checked_rows(
        query_service.list_prices_for_account(ctx, channel_account_key),
        ChannelPriceRecord, "price",
    )
    read_states = getattr(query_service, "listing_observations", None)
    states = read_states(ctx, account, listings) if callable(read_states) else {}
    row = _account_public(account)
    row["check"] = None  # 账号详情不做实时检查（V2 §15.5 本地运营数据）
    return _json_data(
        {
            "account": row,
            "products": _account_products(plans, listings),
            "plans": [_project_plan(plan) for plan in plans],
            "listings": [dict(_project_listing(item), observation=states[item.listing_key])
                         if item.listing_key in states else _project_listing(item) for item in listings],
            "submissions": [_project_submission(submission) for submission in submissions],
            "jobs": [_project_job(job) for job in jobs],
            "prices": [_project_price(record) for record in prices],
        }
    )


def _execute_product_listings(
    query_service: ChannelQueryProtocol,
    *,
    product_key: str,
    ctx: ExecutionContext,
    association_service: object | None = None,
) -> Response:
    """商品级本地渠道聚合：返回关联 Listing、关联账号和当前可见账号目录。

    此端点只读取 Application Query Service，不要求 ``channel.sync``，也不调用
    ``overview`` 或实时 Listing 查询；``accounts`` 保持关联账号行为，
    ``visible_accounts`` 供用户界面按当前 READ 可见范围统计总账号数。用户选择
    具体渠道后由前端逐 Listing 复用既有实时端点。
    """
    _require_read(ctx)
    method = getattr(query_service, "list_listings_for_product", None)
    if not callable(method):
        raise _invalid_state()
    native_listings = _checked_rows(method(ctx, product_key), ChannelListing, "listing")
    binding_reader = getattr(query_service, "effective_listing_bindings", None)
    binding_rows = binding_reader(ctx, product_key) if callable(binding_reader) else ()
    if not isinstance(binding_rows, (tuple, list)) or any(not isinstance(row, dict) for row in binding_rows):
        raise _invalid_state()
    bindings_by_listing: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for binding in binding_rows:
        identity = (binding.get("channel_account_key"), binding.get("listing_key"))
        if not all(isinstance(value, str) and value for value in identity):
            raise _invalid_state()
        bindings_by_listing.setdefault(identity, []).append(binding)
    listings = []
    get_plan = getattr(query_service, "get_plan", None)
    plans_by_id: dict[str, ListingPlan | None] = {}
    for listing in native_listings:
        projected = _project_listing(listing) | {"origin": "native_publish", "inventory_management_status": "managed"}
        if callable(get_plan) and listing.created_from_plan_id:
            plan_id = listing.created_from_plan_id
            if plan_id not in plans_by_id:
                try:
                    plans_by_id[plan_id] = get_plan(ctx, plan_id)
                except NotFoundError:
                    plans_by_id[plan_id] = None
            plan = plans_by_id[plan_id]
            if plan is not None:
                if (not isinstance(plan, ListingPlan) or plan.plan_id != listing.created_from_plan_id
                        or plan.product_key != listing.product_key
                        or plan.channel_account_key != listing.channel_account_key
                        or plan.source_revision_id != listing.source_revision_id):
                    raise _invalid_state()
                # Confirmed snapshots retain their frozen evidence after later price or
                # cancellation state changes; keep historic published rows attributable.
                if plan.status is not ListingPlanStatus.DRAFT and plan.frozen_payload is not None:
                    frozen_packaging = None
                    if plan.packaging_id is not None and plan.packaging_version is not None:
                        kinds = {member.packaging_kind for member in plan.members}
                        if len(kinds) == 1:
                            frozen_packaging = {
                                "packaging_id": plan.packaging_id,
                                "packaging_version": plan.packaging_version,
                                "kind": next(iter(kinds)),
                            }
                    plan_by_sale_key = {member.sale_key: member for member in plan.members}
                    frozen_members = []
                    for listing_member in listing.members:
                        member = plan_by_sale_key.get(listing_member.sale_key)
                        if member is None:
                            frozen_members = []
                            break
                        same_identity = (
                            member.internal_sku == listing_member.internal_sku
                            and member.variant_key == listing_member.variant_key
                            and member.sale_identity == listing_member.sale_identity
                            and member.packaging_kind == listing_member.packaging_kind
                            and member.effective_seller_sku == listing_member.effective_seller_sku
                            and member.components == listing_member.components
                            and member.packaging_name == listing_member.packaging_name
                        )
                        if not same_identity:
                            frozen_members = []
                            break
                        frozen_members.append(member.to_public())
                    if len(frozen_members) == len(listing.members):
                        projected["frozen_plan_members"] = frozen_members
                        # Publish-time evidence, never a claim about live remote pictures.
                        # Rebound listings keep their original product's media provenance.
                        if listing.product_key == product_key:
                            projected["frozen_hero_version_refs"] = list(plan.hero_version_refs)
                        if frozen_packaging is not None:
                            projected["frozen_packaging"] = frozen_packaging
        replacement_reader = getattr(query_service, "listing_media_replacements", None)
        if callable(replacement_reader) and listing.product_key == product_key and listing.channel.value == "paris":
            projected["media_replacements"] = list(replacement_reader(ctx, listing.channel_account_key, listing.listing_key))
        bindings = bindings_by_listing.get((listing.channel_account_key, listing.listing_key), [])
        if bindings:
            members_by_key = {member.member_key: member for member in listing.members}
            if len(bindings) != len(members_by_key) or {row.get("member_key") for row in bindings} != set(members_by_key):
                raise _invalid_state()
            for binding in bindings:
                original = members_by_key[binding["member_key"]]
                if (binding.get("origin_product_key") != listing.product_key
                        or binding.get("source_internal_sku") != original.internal_sku
                        or binding.get("source_variant_key") != original.variant_key):
                    raise _invalid_state()
            projected["effective_members"] = [dict(binding, internal_sku=binding["target_internal_sku"],
                variant_key=binding["target_variant_key"], units_per_sale=binding["target_units_per_sale"],
                packaging_id=binding["target_packaging_id"], packaging_version=binding["target_packaging_version"])
                for binding in bindings]
        listings.append(projected)
    external_rows: tuple[dict[str, Any], ...] = ()
    if association_service is not None:
        read_associations = getattr(association_service, "list_for_product", None)
        if not callable(read_associations):
            raise _invalid_state()
        result = read_associations(ctx, product_key)
        if not isinstance(result, (tuple, list)) or any(not isinstance(row, dict) for row in result):
            raise _invalid_state()
        external_rows = tuple(result)
        listings.extend(external_rows)
    accounts = _checked_rows(query_service.list_accounts(ctx), ChannelAccount, "account")
    account_by_key = {account.channel_account_key: account for account in accounts}
    associated: dict[str, ChannelAccount] = {}
    for listing in native_listings:
        if listing.product_key != product_key:
            effective = bindings_by_listing.get((listing.channel_account_key, listing.listing_key), [])
            if not effective or any(row.get("target_product_key") != product_key for row in effective):
                raise _invalid_state()
        account = account_by_key.get(listing.channel_account_key)
        if account is None:
            raise _invalid_state()
        if listing.channel is not account.channel:
            raise _invalid_state()
        associated[account.channel_account_key] = account
    for listing in external_rows:
        account = account_by_key.get(listing.get("channel_account_key"))
        if (listing.get("product_key") != product_key or account is None
                or account.channel.value != "mercado_libre"
                or listing.get("channel") != "mercado_libre"
                or listing.get("origin") != "external_association"
                or listing.get("created_from_plan_id") is not None
                or listing.get("inventory_management_status") != "unreconciled"):
            raise _invalid_state()
        associated[account.channel_account_key] = account
    ordered_accounts = [
        account for account in accounts if account.channel_account_key in associated
    ]
    return _json_data(
        {
            "product_key": product_key,
            "listings": listings,
            "accounts": [_account_public(account) for account in ordered_accounts],
            "visible_accounts": [_account_public(account) for account in accounts],
        }
    )


def _execute_publish_context(
    query_service: ChannelQueryProtocol,
    *, product_key: str, channel_account_key: str, ctx: ExecutionContext,
    association_service: object | None = None,
) -> Response:
    """所选商品/店铺的已发布资料来源；仅返回存在成功 Listing 的非草稿计划。"""
    _require_read(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    method = getattr(query_service, "list_listings_for_product", None)
    get_plan = getattr(query_service, "get_plan", None)
    if not callable(method) or not callable(get_plan):
        raise _invalid_state()
    listings = _checked_rows(method(ctx, product_key), ChannelListing, "listing")
    sources: list[dict[str, Any]] = []
    published: list[dict[str, Any]] = []
    source_plan_cache: dict[str, ListingPlan | None] = {}
    for listing in listings:
        if listing.product_key != product_key:
            raise _invalid_state()
        if listing.channel_account_key != channel_account_key:
            continue
        if listing.channel is not account.channel:
            raise _invalid_state()
        if not listing.external_listing_id:
            continue
        published_listing = _project_listing(listing)
        published_listing["packaging_id"] = None
        published_listing["packaging_known"] = False
        published.append(published_listing)
        if not listing.created_from_plan_id:
            continue
        if listing.created_from_plan_id in source_plan_cache:
            plan = source_plan_cache[listing.created_from_plan_id]
        else:
            try:
                plan = get_plan(ctx, listing.created_from_plan_id)
            except NotFoundError:
                plan = None
            source_plan_cache[listing.created_from_plan_id] = plan
        if plan is None:
            continue
        if (not isinstance(plan, ListingPlan)
                or plan.plan_id != listing.created_from_plan_id
                or plan.product_key != product_key
                or plan.channel_account_key != channel_account_key
                or plan.source_revision_id != listing.source_revision_id
                or plan.status is ListingPlanStatus.DRAFT
                or plan.frozen_payload is None):
            continue
        sources.append({"listing": _project_listing(listing), "plan": _project_plan(plan)})
        published_listing["packaging_id"] = plan.packaging_id
        published_listing["packaging_known"] = True
    if association_service is not None:
        read_associations = getattr(association_service, "list_for_product", None)
        if not callable(read_associations):
            raise _invalid_state()
        external_rows = read_associations(ctx, product_key)
        if not isinstance(external_rows, (tuple, list)) or any(not isinstance(row, dict) for row in external_rows):
            raise _invalid_state()
        for row in external_rows:
            external_account = query_service.get_account(ctx, row.get("channel_account_key"))
            if (row.get("product_key") != product_key
                    or external_account.channel.value != "mercado_libre"
                    or row.get("channel") != "mercado_libre"
                    or row.get("origin") != "external_association"
                    or row.get("created_from_plan_id") is not None
                    or row.get("inventory_management_status") != "unreconciled"):
                raise _invalid_state()
            if row.get("channel_account_key") == channel_account_key and row.get("external_listing_id"):
                is_single = row.get("units_per_sale") == 1
                published.append(dict(row) | {"packaging_id": None, "packaging_known": is_single})
    return _json_data({"product_key": product_key, "channel_account_key": channel_account_key,
                       "listings": published, "sources": sources})


def _execute_catalog_publications(
    query_service: ChannelQueryProtocol,
    *,
    ctx: ExecutionContext,
) -> Response:
    """商品卡片发布摘要：一次读取所有账号的本地运营记录。

    只有本地 Listing 已关联 external_listing_id 才能确认已发布。计划和
    Submission 状态只用于区分待发布与结果待核实；这里绝不调用渠道实时查询。
    """
    _require_read(ctx)
    summary = getattr(query_service, "catalog_publication_summary", None)
    if callable(summary):
        return _json_data(summary(ctx))
    accounts = _checked_rows(query_service.list_accounts(ctx), ChannelAccount, "account")
    plans_by_product: dict[str, list[ListingPlan]] = {}
    listings_by_product: dict[str, list[ChannelListing]] = {}
    submissions_by_product: dict[str, list[Submission]] = {}
    account_by_key = {account.channel_account_key: account for account in accounts}
    plan_product: dict[tuple[str, str], str] = {}
    listing_product: dict[tuple[str, str], str] = {}
    submissions: list[Submission] = []

    for account in accounts:
        account_key = account.channel_account_key
        plans = _checked_rows(
            query_service.list_plans_for_account(ctx, account_key), ListingPlan, "plan",
        )
        listings = _checked_rows(
            query_service.list_listings_for_account(ctx, account_key), ChannelListing, "listing",
        )
        account_submissions = _checked_rows(
            query_service.list_submissions_for_account(ctx, account_key), Submission, "submission",
        )
        for plan in plans:
            if plan.channel_account_key != account_key or plan.channel is not account.channel:
                raise _invalid_state()
            plans_by_product.setdefault(plan.product_key, []).append(plan)
            plan_product[(account_key, plan.plan_id)] = plan.product_key
        for listing in listings:
            if listing.channel_account_key != account_key or listing.channel is not account.channel:
                raise _invalid_state()
            listings_by_product.setdefault(listing.product_key, []).append(listing)
            listing_product[(account_key, listing.listing_key)] = listing.product_key
        for submission in account_submissions:
            if submission.channel_account_key != account_key or submission.channel is not account.channel:
                raise _invalid_state()
            submissions.append(submission)

    for submission in submissions:
        product_key = listing_product.get((submission.channel_account_key, submission.listing_key))
        from_plan = plan_product.get((submission.channel_account_key, submission.plan_id or ""))
        if product_key is not None and from_plan is not None and product_key != from_plan:
            raise _invalid_state()
        product_key = product_key or from_plan
        if product_key is None:
            raise _invalid_state()
        submissions_by_product.setdefault(product_key, []).append(submission)

    products: dict[str, dict[str, Any]] = {}
    product_keys = set(plans_by_product) | set(listings_by_product) | set(submissions_by_product)
    uncertain_statuses = {
        SubmissionStatus.UNKNOWN,
        SubmissionStatus.RECONCILING,
        SubmissionStatus.NEEDS_REVIEW,
        SubmissionStatus.SENDING,
        # A success record without the corresponding external listing ID is an
        # inconsistent outcome that needs reconciliation, not an unpublished claim.
        SubmissionStatus.SUCCEEDED,
    }
    pending_submission_statuses = {
        SubmissionStatus.CONFIRMED,
        SubmissionStatus.QUEUED,
        SubmissionStatus.SENDING,
    }
    for product_key in sorted(product_keys):
        listings = listings_by_product.get(product_key, [])
        published = [listing for listing in listings if listing.external_listing_id]
        product_submissions = submissions_by_product.get(product_key, [])
        uncertain = any(submission.status in uncertain_statuses for submission in product_submissions)
        published_plan_ids = {
            (listing.channel_account_key, listing.created_from_plan_id) for listing in published
        }
        by_plan: dict[tuple[str, str], list[Submission]] = {}
        for submission in product_submissions:
            if submission.plan_id is not None:
                by_plan.setdefault(
                    (submission.channel_account_key, submission.plan_id), [],
                ).append(submission)
        pending_count = 0
        for plan in plans_by_product.get(product_key, []):
            if plan.status is ListingPlanStatus.DRAFT:
                pending_count += 1
                continue
            if plan.status is not ListingPlanStatus.CONFIRMED:
                continue
            if (plan.channel_account_key, plan.plan_id) in published_plan_ids:
                continue
            related = by_plan.get((plan.channel_account_key, plan.plan_id), [])
            states = {submission.status for submission in related}
            if not states or states & pending_submission_statuses:
                pending_count += 1

        channels_by_name: dict[str, dict[str, ChannelAccount]] = {}
        for listing in published:
            account = account_by_key.get(listing.channel_account_key)
            if account is None or listing.channel is not account.channel:
                raise _invalid_state()
            channels_by_name.setdefault(listing.channel.value, {})[
                account.channel_account_key
            ] = account
        channels = [
            {
                "channel": channel,
                "accounts": [
                    {
                        "channel_account_key": account.channel_account_key,
                        "display_name": account.display_name,
                    }
                    for account in sorted(
                        channel_accounts.values(), key=lambda row: row.channel_account_key,
                    )
                ],
            }
            for channel, channel_accounts in sorted(channels_by_name.items())
        ]
        products[product_key] = {
            "state": "published" if published else "uncertain" if uncertain else "unpublished",
            "pending_count": pending_count,
            "channels": channels,
        }
    return _json_data({"products": products})


def _execute_listing_detail(
    query_service: ChannelQueryProtocol,
    live_service: ChannelListingLiveQueryService,
    *,
    channel_account_key: str,
    listing_key: str,
    ctx: ExecutionContext,
    clock: ChannelClock,
    association_service: object | None = None,
) -> Response:
    """Listing 详情：本地身份/来源计划/提交历史 + 本次请求**至多一次**实时 read/sync。

    实时 read/sync 属于渠道**只读同步**（channel.sync）：任何外部查询前先 READ
    再显式 ``_require_sync``；缺少 channel.sync 时稳定 403 且 live_queries 零调用。
    Listing 尚未发布成功（本地无 ``external_listing_id``）时保留完整本地详情，
    实时服务零调用并返回 failed/unavailable 语义（snapshot 恒 None）。
    """
    _require_read(ctx)
    if listing_key.startswith("external:") and association_service is not None:
        _require_sync(ctx)
        method = getattr(association_service, "read_association", None)
        if not callable(method):
            raise _invalid_state()
        association = method(ctx, channel_account_key=channel_account_key,
                             association_id=listing_key.removeprefix("external:"))
        if not isinstance(association, dict) or association.get("listing_key") != listing_key:
            raise _not_found("listing_key", _MSG_LISTING_NOT_FOUND)
        succeeded = association.get("live_status") in {"current", "changed"}
        values = association.get("observed_values") if succeeded else association.get("historical_observed_values")
        snapshot = ({"listing_key": listing_key, "channel": "mercado_libre",
                     "channel_account_key": channel_account_key,
                     "external_listing_id": association.get("external_listing_id"),
                     "observed_at": association.get("queried_at") if succeeded else association.get("created_at"),
                     "values": values or {}}
                    if succeeded or values is not None else None)
        return _json_data({"listing": association, "plan": None,
                           "query": {"query_status": "succeeded" if succeeded else "failed",
                                     "queried_at": association.get("queried_at"),
                                     "is_current": succeeded, "snapshot_is_stale": not succeeded and snapshot is not None,
                                     "snapshot": snapshot,
                                     "mapping_needs_review": association.get("mapping_needs_review", False),
                                     "inventory_management_status": "unreconciled"},
                           "submissions": []})
    _require_sync(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    listing = query_service.get_listing(ctx, channel_account_key, listing_key)
    if not isinstance(listing, ChannelListing):
        raise _not_found("listing_key", _MSG_LISTING_NOT_FOUND)
    plan = None
    if listing.created_from_plan_id:
        try:
            plan = query_service.get_plan(ctx, listing.created_from_plan_id)
        except NotFoundError:
            plan = None  # 来源计划缺失（历史迁移）：本地无记录 → null，不伪造
    query = _listing_live_query(live_service, account, listing, clock=clock)
    submissions = _checked_rows(
        query_service.list_submissions_for_listing(ctx, channel_account_key, listing_key),
        Submission, "submission",
    )
    schedule_reasons = _paris_schedule_reason_map(
        query_service, ctx, channel_account_key,
        channel=account.channel, candidates=submissions,
    )
    return _json_data(
        {
            "listing": _project_listing(listing),
            "plan": _project_plan(plan) if plan is not None else None,
            "query": _project_query(query) if query is not None else None,
            "submissions": _project_submission_groups(
                query_service, ctx, submissions, schedule_reasons=schedule_reasons
            ),
        }
    )


def _execute_set_price(
    query_service: ChannelQueryProtocol,
    command_service: ChannelCommandProtocol,
    *,
    payload: dict[str, Any],
    ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    body = _parse_body(_PRICE_ADAPTER, payload)
    if not isinstance(body, _PriceSetBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    # 账号归属/启用与能力（pricing.write）由 Command 服务权威判定；此处先做本地
    # 读面一致性核验（未知账号 404 与写前检查同一语义）。
    _require_account_row(query_service, ctx, body.channel_account_key)
    price_kwargs: dict[str, Any] = dict(
        channel_account_key=body.channel_account_key,
        internal_sku=body.internal_sku,
        amount=body.amount,
        note=body.note,
    )
    if body.product_key is not None or body.packaging_id is not None:
        price_kwargs.update(product_key=body.product_key, packaging_id=body.packaging_id)
    record = command_service.set_channel_price(ctx, **price_kwargs)
    return _json_data({"record": _project_price(record)})


def _execute_category_search(
    query_service: ChannelQueryProtocol,
    catalog_service: ChannelCatalogService,
    *,
    channel_account_key: str,
    search_term: str,
    ctx: ExecutionContext,
) -> Response:
    """官方类目候选实时查询（渠道读取；READ 后显式要求 channel.sync）。"""
    _require_read(ctx)
    _require_sync(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    cleaned = (search_term or "").strip()
    if not cleaned or len(cleaned) > _MAX_SEARCH_TERM:
        raise _invalid("q", _REASON_EMPTY, _MSG_SEARCH_TERM)
    result = catalog_service.search_categories(account, cleaned)
    if not isinstance(result, CategorySearchResult):
        raise _invalid_state()
    return _json_data(result.to_public())


def _execute_mercado_category_tree(query_service: ChannelQueryProtocol, catalog_service: ChannelCatalogService, *, channel_account_key: str, category_id: str | None, ctx: ExecutionContext) -> Response:
    _require_read(ctx)
    _require_sync(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    if account.channel is not Channel.MERCADO_LIBRE:
        raise InvalidArgumentError("Mercado category tree is unsupported for this channel", details={"field": "channel", "reason": "unsupported"})
    cleaned = None if category_id is None else _require_category_id(category_id)
    query_tree = getattr(catalog_service, "mercado_category_tree", None)
    if not callable(query_tree):
        raise ConfigurationError("Mercado category tree is unavailable", details={"field": "category", "reason": "unsupported"})
    result = query_tree(account, cleaned)
    if not isinstance(result, MercadoCategoryTreeResult):
        raise _invalid_state()
    return _json_data(result.to_public())


def _execute_category_attributes(
    query_service: ChannelQueryProtocol,
    catalog_service: ChannelCatalogService,
    *,
    channel_account_key: str,
    category_id: str,
    ctx: ExecutionContext,
) -> Response:
    """目标类目属性 Schema 实时查询（渠道读取；READ 后显式要求 channel.sync）。"""
    _require_read(ctx)
    _require_sync(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    cleaned = _require_category_id(category_id)
    result = catalog_service.attribute_schema(account, cleaned)
    if not isinstance(result, AttributeSchemaResult):
        raise _invalid_state()
    return _json_data(result.to_public())


def _execute_paris_catalog_read(
    query_service: ChannelQueryProtocol,
    catalog_service: ChannelCatalogService,
    *,
    channel_account_key: str,
    family_id: str,
    operation: str,
    ctx: ExecutionContext,
) -> Response:
    """Paris family taxonomy/variant schema lookup through the shared READ+sync gate."""
    _require_read(ctx)
    _require_sync(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    if account.channel is not Channel.PARIS:
        raise _invalid("channel_account_key", _REASON_REQUEST_INVALID, _MSG_ACCOUNT_NOT_FOUND)
    cleaned_family = _require_category_id(family_id)
    method_name = {
        "categories": "category_tree",
        "variant_attributes": "variant_attribute_schema",
    }[operation]
    method = getattr(catalog_service, method_name, None)
    if not callable(method):
        raise ConfigurationError(
            "the Paris catalog service does not expose this query",
            details={"field": operation, "reason": "unsupported"},
        )
    result = method(account, cleaned_family)
    to_public = getattr(result, "to_public", None)
    if not callable(to_public):
        raise _invalid_state()
    return _json_data(to_public())


def _execute_paris_pricing_options(
    query_service: ChannelQueryProtocol,
    catalog_service: ChannelCatalogService,
    *,
    channel_account_key: str,
    category_id: str | None = None,
    ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    _require_sync(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    if account.channel is not Channel.PARIS:
        raise _invalid("channel_account_key", _REASON_REQUEST_INVALID, _MSG_ACCOUNT_NOT_FOUND)
    method = getattr(catalog_service, "pricing_options", None)
    if not callable(method):
        raise ConfigurationError(
            "the Paris catalog service does not expose pricing options",
            details={"field": "pricing_options", "reason": "unsupported"},
        )
    cleaned_category = _require_category_id(category_id) if category_id is not None else None
    result = method(account) if cleaned_category is None else method(account, cleaned_category)
    if cleaned_category is not None and (
        getattr(result, "category_id", None) != cleaned_category
        or getattr(result, "eligible_channel_ids", None) is None
    ):
        raise _invalid_state()
    to_public = getattr(result, "to_public", None)
    if not callable(to_public):
        raise _invalid_state()
    return _json_data(to_public())


def _execute_size_grids(
    query_service: ChannelQueryProtocol,
    catalog_service: ChannelCatalogService,
    size_grid_management: object | None = None,
    *,
    channel_account_key: str,
    category_id: str,
    gender: str | None,
    grid_id: str | None,
    ctx: ExecutionContext,
) -> Response:
    """读取官方启用状态、图表及真实 row_id（全链路只读）。"""
    _require_read(ctx)
    _require_sync(ctx)
    account = _require_account_row(query_service, ctx, channel_account_key)
    cleaned = _require_category_id(category_id)
    method = getattr(catalog_service, "get_size_grid", None) or getattr(catalog_service, "size_grid_schema", None)
    if not callable(method):
        raise ConfigurationError(
            "the selected channel does not expose size grid queries",
            details={"field": "size_grid", "reason": "unsupported"},
        )
    cleaned_gender = gender.strip() if isinstance(gender, str) and gender.strip() else None
    result = method(account, cleaned, cleaned_gender, grid_id)
    if not isinstance(result, SizeGridResult):
        raise _invalid_state()
    public = result.to_public()
    managed_method = getattr(size_grid_management, "managed", None)
    if callable(managed_method):
        managed = managed_method(ctx, channel_account_key, cleaned)
        by_id = {row["grid_id"]: row for row in managed if isinstance(row, dict) and isinstance(row.get("grid_id"), str)}
        public["grids"] = [
            {**grid,
             "managed": grid.get("grid_id") in by_id,
             "management_enabled": by_id[grid["grid_id"]]["enabled"] if grid.get("grid_id") in by_id else None,
             "management_version": by_id[grid["grid_id"]]["version"] if grid.get("grid_id") in by_id else None}
            for grid in public["grids"]
        ]
    return _json_data(public)


def _execute_ai_suggestions(
    query_service: ChannelQueryProtocol,
    ai_service: ChannelAiSuggestionService,
    *,
    payload: dict[str, Any],
    ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    _require_ai_invoke(ctx)
    body = _parse_body(_AI_ADAPTER, payload)
    if not isinstance(body, _AiSuggestionBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    account = _require_account_row(query_service, ctx, body.channel_account_key)
    current = (body.current or "").strip()
    if len(current) > _MAX_AI_CURRENT:
        raise _invalid("current", _REASON_OUT_OF_RANGE, _MSG_PAYLOAD_INVALID)
    suggestions = tuple(ai_service.suggest_category_search_terms(account, current))
    cleaned: list[str] = []
    for text in suggestions:
        if not isinstance(text, str) or not text or len(text) > _MAX_SEARCH_TERM:
            raise _invalid_state()
        cleaned.append(text)
    return _json_data({"suggestions": cleaned})


def _execute_category_recommendation(
    query_service: ChannelQueryProtocol,
    service: ChannelCategoryRecommendationService | None,
    *, payload: dict[str, Any], ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    _require_ai_invoke(ctx)
    body = _parse_body(_CATEGORY_RECOMMENDATION_ADAPTER, payload)
    if not isinstance(body, _CategoryRecommendationBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    if service is None:
        raise ConfigurationError(
            "the channel category recommendation service is not configured",
            details={"field": "category_recommendation", "reason": _REASON_DEPENDENCY_INVALID},
        )
    account = _require_account_row(query_service, ctx, body.channel_account_key)
    result = service.recommend(
        account, ctx, product_key=body.product_key,
        source_revision_id=body.source_revision_id, search_term=body.search_term,
        search_terms=body.search_terms,
    )
    if not isinstance(result, dict):
        raise _invalid_state()
    return _json_data(result)


def _execute_optional_attributes(
    query_service: ChannelQueryProtocol,
    optional_service: ChannelOptionalAttributeService | None,
    *,
    payload: dict[str, Any],
    ctx: ExecutionContext,
) -> Response:
    """AI 官方可选属性建议（S7-01af；READ + AI_INVOKE 先于任何读取/出站）。

    顺序：READ → AI_INVOKE → 严格正文 → （组合未注入服务时在**任何本地读取前**稳定
    ``configuration_error`` 安全拒绝）→ 账号行只读解析 → Application 建议服务恰一次
    → 结果类型复核 → ``{data: {attributes, hero_version_id, source_revision_id}}``。
    本层不做业务校验、不写任何状态、不触发渠道写。
    """
    _require_read(ctx)
    _require_ai_invoke(ctx)
    body = _parse_body(_OPTIONAL_ATTRIBUTES_ADAPTER, payload)
    if not isinstance(body, _OptionalAttributesBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    if optional_service is None:
        # 组合未配置：仅本端点安全拒绝（既有渠道端点行为不变），不读取任何存储。
        raise ConfigurationError(
            "the channel optional attribute assistance service is not configured",
            details={"field": "optional_attributes", "reason": _REASON_DEPENDENCY_INVALID},
        )
    account = _require_account_row(query_service, ctx, body.channel_account_key)
    if body.paris_category_id is not None and account.channel is not Channel.PARIS:
        raise _invalid(
            "paris_category_id", "unsupported_channel",
            "a Paris leaf category can only be used with a Paris account",
        )
    # Preserve older injected services for requests without the new protocol.
    evidence_options: dict[str, Any] = {}
    for field in ("evidence_preview_id", "approved_evidence_ids", "locked_attributes", "locked_variant_attributes"):
        if field in body.model_fields_set:
            evidence_options[field] = getattr(body, field)
    result = optional_service.suggest(
        account,
        ctx,
        product_key=body.product_key,
        source_revision_id=body.source_revision_id,
        category_id=body.category_id,
        hero_version_id=body.hero_version_id,
        description=body.description,
        **evidence_options,
        **({"paris_category_id": body.paris_category_id}
           if "paris_category_id" in body.model_fields_set else {}),
    )
    if not isinstance(result, OptionalAttributeSuggestion):
        raise _invalid_state()
    return _json_data(result.to_public())


def _execute_optional_attribute_task_start(
    query_service: ChannelQueryProtocol,
    task_service: ChannelOptionalAttributeTaskService | None,
    *, payload: dict[str, Any], ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    _require_ai_invoke(ctx)
    body = _parse_body(_OPTIONAL_ATTRIBUTE_TASK_ADAPTER, payload)
    if not isinstance(body, _OptionalAttributeTaskBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    if task_service is None:
        raise ConfigurationError(
            "the channel optional attribute task service is not configured",
            details={"field": "optional_attribute_tasks", "reason": _REASON_DEPENDENCY_INVALID},
        )
    account = _require_account_row(query_service, ctx, body.channel_account_key)
    if body.paris_category_id is not None and account.channel is not Channel.PARIS:
        raise _invalid("paris_category_id", "unsupported_channel",
                       "a Paris leaf category can only be used with a Paris account")
    kwargs = body.model_dump(exclude={"request_key", "channel_account_key"})
    started = task_service.start(account, ctx, request_key=body.request_key, **kwargs)
    if not isinstance(started, OptionalAttributeTaskStart):
        raise _invalid_state()
    task = started.task
    if not isinstance(task, OptionalAttributeTask):
        raise _invalid_state()
    response = _json_data(task_to_public(task))
    response.status_code = 202
    response.headers["Cache-Control"] = "no-store"
    return response


def _execute_optional_attribute_task_get(
    query_service: ChannelQueryProtocol,
    task_service: ChannelOptionalAttributeTaskService | None,
    *, task_id: str, channel_account_key: str, ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    _require_ai_invoke(ctx)
    if task_service is None:
        raise ConfigurationError(
            "the channel optional attribute task service is not configured",
            details={"field": "optional_attribute_tasks", "reason": _REASON_DEPENDENCY_INVALID},
        )
    account = _require_account_row(query_service, ctx, channel_account_key)
    task = task_service.get(task_id, account, ctx)
    if not isinstance(task, OptionalAttributeTask):
        raise _invalid_state()
    response = _json_data(task_to_public(task))
    response.headers["Cache-Control"] = "no-store"
    return response


def _execute_listing_copy(
    query_service: ChannelQueryProtocol,
    optional_service: object | None,
    *, payload: dict[str, Any], ctx: ExecutionContext,
) -> Response:
    """Revision-bound listing copy assistance; capability checks precede all reads."""
    _require_read(ctx)
    _require_ai_invoke(ctx)
    body = _parse_body(_LISTING_COPY_ADAPTER, payload)
    if not isinstance(body, _ListingCopyBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    method = getattr(optional_service, "suggest_copy", None)
    if not callable(method):
        raise ConfigurationError(
            "the channel listing copy assistance service is not configured",
            details={"field": "listing_copy", "reason": _REASON_DEPENDENCY_INVALID},
        )
    account = _require_account_row(query_service, ctx, body.channel_account_key)
    result = method(
        account, ctx, product_key=body.product_key,
        source_revision_id=body.source_revision_id, category_id=body.category_id,
        packaging_id=body.packaging_id, packaging_version=body.packaging_version,
        variant_keys=body.variant_keys,
    )
    if not isinstance(result, ListingCopySuggestion):
        raise _invalid_state()
    response = _json_data(result.to_public())
    response.headers["Cache-Control"] = "no-store"
    return response


def _execute_attribute_evidence(query_service, optional_service, *, payload, ctx) -> Response:
    """Authorized local preview; delegates evidence selection without invoking AI."""
    _require_read(ctx)
    _require_ai_invoke(ctx)
    body = _parse_body(_ATTRIBUTE_EVIDENCE_ADAPTER, payload)
    preview = getattr(optional_service, "preview_evidence", None)
    if not callable(preview):
        raise ConfigurationError("attribute evidence preview is not configured",
            details={"field": "optional_attributes", "reason": _REASON_DEPENDENCY_INVALID})
    account = _require_account_row(query_service, ctx, body.channel_account_key)
    result = preview(account, ctx, product_key=body.product_key,
                     source_revision_id=body.source_revision_id, category_id=body.category_id,
                     hero_version_id=body.hero_version_id)
    if not isinstance(result, dict):
        raise _invalid_state()
    response = _json_data(result)
    response.headers["Cache-Control"] = "no-store"
    return response


def _draft_dto(content: _ContentBody) -> ListingContent:
    """把严格内容模型构造为 ``ListingContent``（DTO 构造即清洗/校验；值不回显）。

    ``variation_attributes`` **原样**传入（不做本层加工/猜测）：清洗、去重、token 校验、
    空值/控制字符拒绝与不可变归一全部由 ``ListingContent`` 构造完成。
    """
    return ListingContent(
        category_id=content.category_id,
        title=content.title,
        description=content.description,
        attributes=dict(content.attributes),
        catalog_snapshot_hash=content.catalog_snapshot_hash,
        variation_attributes=content.variation_attributes,
        paris_classification=(
            ParisClassification(
                family_id=content.paris_classification.family_id,
                category_id=content.paris_classification.category_id,
            )
            if content.paris_classification is not None
            else None
        ),
        paris_pricing=(
            ParisPricing(
                store_price_id=content.paris_pricing.store_price_id,
                price_type_id=content.paris_pricing.price_type_id,
                additional_store_price_ids=tuple(content.paris_pricing.additional_store_price_ids),
                price_overrides=content.paris_pricing.price_overrides,
            )
            if content.paris_pricing is not None
            else None
        ),
        paris_description_attribute_id=content.paris_description_attribute_id,
    )


def _require_variation_member_refs(content: _ContentBody, members: Sequence[_MemberRow]) -> None:
    """草稿请求一致性：变体属性只能引用本请求的 sale_key。

    ListingPlan 构造只在**创建**时校验成员引用；草稿 PATCH 经 ``dataclasses.replace`` 不
    触发该校验，故本层在服务调用前统一校验（创建与编辑同一稳定 reason
    ``unknown_internal_sku``），避免草稿保存后留下引用非成员 SKU 的脏变体值。
    """
    if not content.variation_attributes:
        return
    sale_keys = {
        row.sale_identity if row.packaging_kind == "fixed_bundle" else row.internal_sku
        for row in members
    }
    reason = "unknown_sale_identity" if any(row.packaging_kind == "fixed_bundle" for row in members) else "unknown_internal_sku"
    for sale_key in content.variation_attributes:
        if sale_key not in sale_keys:
            raise InvalidArgumentError(
                "variation_attributes may only reference plan member sale identities",
                details={"field": "variation_attributes", "reason": reason},
            )


def _members_dto(rows: Sequence[_MemberRow]) -> tuple[PlanMember, ...]:
    """把严格成员模型序列构造为 ``PlanMember`` tuple（DTO 构造即清洗/校验）。"""
    members: list[PlanMember] = []
    for row in rows:
        members.append(
            PlanMember(
                internal_sku=row.internal_sku,
                variant_key=row.variant_key,
                price_clp=row.price_clp,
                publish_quantity=row.publish_quantity,
                units_per_sale=row.units_per_sale,
                seller_sku=row.seller_sku,
                packaging_kind=row.packaging_kind,
                sale_identity=row.sale_identity,
                components=tuple(
                    BundleComponent(component.internal_sku, component.quantity)
                    for component in row.components
                ),
                packaging_name=row.packaging_name,
            )
        )
    return tuple(members)


def _execute_get_plan(
    query_service: ChannelQueryProtocol,
    media_service: ChannelMediaPreparationService,
    *,
    plan_id: str,
    ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    plan = query_service.get_plan(ctx, plan_id)
    if not isinstance(plan, ListingPlan):
        raise _invalid_state()
    progress = None
    if plan.status is not ListingPlanStatus.DRAFT:
        submissions = _checked_rows(
            query_service.list_submissions_for_plan(ctx, plan.plan_id),
            Submission,
            "submission",
        )
        schedule_reasons = _paris_schedule_reason_map(
            query_service, ctx, plan.channel_account_key,
            channel=plan.channel, candidates=submissions,
        )
        expected_members = dict(
            query_service.expected_listing_members_for_plan(ctx, plan.plan_id)
        )
        groups: list[dict[str, Any]] = []
        for submission in submissions:
            if submission.plan_id != plan.plan_id:
                raise _invalid_state()
            jobs = _checked_rows(
                query_service.list_jobs_for_submission(ctx, submission.submission_id),
                Job,
                "job",
            )
            if any(job.submission_id != submission.submission_id for job in jobs):
                raise _invalid_state()
            projected_submission = _project_submission_with_schedule_reason(
                submission, schedule_reasons
            )
            if submission.payload.payload_schema_version != "mercado.item-description.v1":
                if submission.listing_key not in expected_members:
                    projected_submission["sale_item"] = "销售项"
                else:
                    member = expected_members[submission.listing_key]
                    projected_submission["sale_item"] = (
                        "整组商品" if member is None
                        else member.sale_identity or member.internal_sku or "销售项"
                    )
            groups.append({
                "submission": projected_submission,
                "jobs": [_project_job(job) for job in jobs],
            })
        progress = {"submissions": groups}
    # S7-01o：计划公开投影外附带媒体准备安全状态（准备窗口内 inspect 恰一次；
    # 窗口外 null）。状态只含身份/计数/overall_ready，不含 mapping 或媒体身份。
    result = {
        "plan": _project_plan(plan),
        "media_preparation": _media_status_or_none(media_service, plan),
    }
    if progress is not None:
        result["progress"] = progress
    return _json_data(result)


def _execute_create_plan(
    query_service: ChannelQueryProtocol,
    command_service: ChannelCommandProtocol,
    clock: ChannelClock,
    *,
    payload: dict[str, Any],
    ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    if isinstance(payload, Mapping) and "clone_of_plan_id" in payload:
        return _execute_clone_plan(
            query_service, command_service, payload=dict(payload), ctx=ctx,
        )
    body = _parse_body(_DRAFT_ADAPTER, payload)
    if not isinstance(body, _PlanDraftBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    account = _require_account_row(query_service, ctx, body.channel_account_key)
    if not account.enabled:
        raise _invalid("status", _REASON_ACCOUNT_DISABLED, _MSG_ACCOUNT_DISABLED)
    adapter_version, rules_version, schema_version = _plan_version_tokens(account.channel)
    _require_variation_member_refs(body.content, body.members)
    plan_id = derive_channel_token(
        "channel.plan", actor=ctx.actor, idempotency_key=ctx.idempotency_key,
    )
    create_kwargs: dict[str, Any] = dict(
        plan_id=plan_id,
        channel_account_key=body.channel_account_key,
        product_key=body.product_key,
        source_revision_id=body.source_revision_id,
        listing_mode=body.listing_mode,
        members=_members_dto(body.members),
        content=_draft_dto(body.content),
        hero_version_refs=tuple(body.hero_version_refs),
        adapter_version=adapter_version,
        rules_version=rules_version,
        schema_version=schema_version,
        created_at=clock.now(),
    )
    if body.packaging_id is not None or body.packaging_version is not None:
        create_kwargs.update(
            packaging_id=body.packaging_id, packaging_version=body.packaging_version
        )
    plan = command_service.create_plan_draft(ctx, **create_kwargs)
    return _json_data({"plan": _project_plan(plan)})


def _execute_clone_plan(
    query_service: ChannelQueryProtocol,
    command_service: ChannelCommandProtocol,
    *,
    payload: dict[str, Any],
    ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    body = _parse_body(_CLONE_ADAPTER, payload)
    if not isinstance(body, _ClonePlanBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    source = query_service.get_plan(ctx, body.clone_of_plan_id)
    account = query_service.get_account(ctx, source.channel_account_key)
    if not account.enabled:
        raise _invalid("status", _REASON_ACCOUNT_DISABLED, _MSG_ACCOUNT_DISABLED)
    new_plan_id = derive_channel_token(
        "channel.plan-clone", actor=ctx.actor, idempotency_key=ctx.idempotency_key,
    )
    plan = command_service.clone_plan(
        ctx, plan_id=body.clone_of_plan_id, new_plan_id=new_plan_id,
    )
    return _json_data({"plan": _project_plan(plan)})


def _execute_update_plan(
    query_service: ChannelQueryProtocol,
    command_service: ChannelCommandProtocol,
    *,
    plan_id: str,
    payload: dict[str, Any],
    ctx: ExecutionContext,
    expected_plan: ListingPlan | None = None,
) -> Response:
    _require_read(ctx)
    body = _parse_body(_DRAFT_ADAPTER, payload)
    if not isinstance(body, _PlanDraftBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    existing = query_service.get_plan(ctx, plan_id)
    if expected_plan is not None and existing != expected_plan:
        raise InvalidStateError("listing preview changed")

    if existing.channel_account_key != body.channel_account_key:
        raise InvalidArgumentError(
            _MSG_PLAN_ACCOUNT_MISMATCH,
            details={"field": "channel_account_key", "reason": _REASON_PLAN_ACCOUNT_MISMATCH},
        )
    if existing.product_key != body.product_key \
            or existing.source_revision_id != body.source_revision_id:
        raise InvalidArgumentError(
            _MSG_PLAN_ACCOUNT_MISMATCH,
            details={"field": "product_key", "reason": _REASON_PLAN_ACCOUNT_MISMATCH},
        )
    if existing.listing_mode.value != body.listing_mode:
        raise InvalidArgumentError(
            _MSG_PLAN_MODE_MISMATCH,
            details={"field": "listing_mode", "reason": _REASON_PLAN_MODE_MISMATCH},
        )
    # S7-01x：编辑请求一致性（创建后 dataclasses.replace 不再校验成员引用，故本层统一拒绝
    # 引用非成员 SKU 的变体值，避免草稿保存后留下脏值）。
    _require_variation_member_refs(body.content, body.members)
    update_kwargs: dict[str, Any] = dict(
        plan_id=plan_id,
        content=_draft_dto(body.content),
        members=_members_dto(body.members),
        hero_version_refs=tuple(body.hero_version_refs),
    )
    if {"packaging_id", "packaging_version"} & body.model_fields_set:
        update_kwargs.update(
            packaging_id=body.packaging_id, packaging_version=body.packaging_version
        )
    if expected_plan is not None:
        update_kwargs["expected_plan"] = expected_plan
    plan = command_service.update_plan_draft(ctx, **update_kwargs)
    return _json_data({"plan": _project_plan(plan)})


def _execute_plan_action(
    query_service: ChannelQueryProtocol,
    command_service: ChannelCommandProtocol,
    checks_service: ChannelPlanChecksService,
    payload_composer: PlanPayloadComposer,
    media_service: ChannelMediaPreparationService,
    publish_recovery: object | None = None,
    *,
    plan_id: str,
    payload: dict[str, Any],
    ctx: ExecutionContext,
    expected_plan: ListingPlan | None = None,
) -> Response:
    _require_read(ctx)
    body = _parse_body(_PLAN_ACTION_ADAPTER, payload)
    if not isinstance(body, _PlanActionBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    if body.action == "cancel":
        if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
            raise _permission(_REASON_PUBLISH_REQUIRED, _MSG_PUBLISH_CAPABILITY,
                              Capability.CHANNEL_PUBLISH.value)
        if not isinstance(ctx.idempotency_key, str) or not ctx.idempotency_key:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING, _MSG_KEY_REQUIRED)
        reason = _clean_reason(body.reason, message=_MSG_EMPTY_REASON)
        plan = command_service.cancel_plan(ctx, plan_id=plan_id, reason=reason)
        return _json_data({"plan": _project_plan(plan)})
    if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
        raise _permission(_REASON_PUBLISH_REQUIRED, _MSG_PUBLISH_CAPABILITY,
                          Capability.CHANNEL_PUBLISH.value)
    if body.reason is not None:
        raise _invalid("reason", _REASON_EXTRA_FIELD, _MSG_ACTION_EXTRA)
    # action == confirm：**S7-01o 媒体硬门禁**（任何 compose/Submission/Job 之前
    # inspect 恰一次；非 READY → ``media_not_ready`` 阻断、绝不隐式上传）→ 只读
    # 校验（把最新校验行持久化到草稿）→ composer ``compose(plan)`` 恰一次派生
    # **整组** ``ComposedPlanPayloads``（composer 输出类型 fail-closed）→ 把整组
    # 交给 Command 冻结并创建持久化 Submission + Job。**不做任何渠道写、不同步
    # 等待渠道**（Worker 异步领取执行；重复确认幂等由 Command 保证）。校验未通过
    # 时计划保持草稿，错误 ``checks_failed`` 与草稿上的校验行（含「库存不足」等
    # 安全消息）供页面复查展示。
    plan = query_service.get_plan(ctx, plan_id)
    if expected_plan is not None and plan != expected_plan:
        raise InvalidStateError("listing preview changed")

    recovery_confirmation = (
        body.recovery_confirmation.model_dump(exclude_none=True)
        if body.recovery_confirmation is not None else None
    )
    if publish_recovery is not None:
        publish_recovery.validate_confirmation(ctx, plan_id, recovery_confirmation)
    _require_media_ready(media_service, plan)
    if plan.status is ListingPlanStatus.DRAFT:
        validation = checks_service.run(plan)
        if not isinstance(validation, PlanValidation):
            raise _invalid_state()
        validated = command_service.update_plan_draft(
            ctx, plan_id=plan_id, validation=validation,
            **({"expected_plan": expected_plan} if expected_plan is not None else {}),
        )
        plan = query_service.get_plan(ctx, plan_id)
        if expected_plan is not None and plan != validated:
            raise InvalidStateError("listing preview changed")  # 以持久化后的计划继续
        if not plan.validation.all_ok:
            # 校验结果已经持久化；必须在生产 composer 前按 Web 合同阻断。
            raise InvalidStateError(
                "confirm requires all plan checks to pass",
                details={"field": "validation", "reason": "checks_failed"},
            )
    payloads = payload_composer.compose(plan)
    # 整组 fail-closed：composer 若返回 dict/错误类型（旧单文档 / 自定义坏类型），
    # **不提供隐式兼容转换**——直接稳定拒绝，计划不确认、不创建任何 Submission/Job。
    if not isinstance(payloads, ComposedPlanPayloads):
        raise _invalid_state()
    confirm_kwargs: dict[str, Any] = {"plan_id": plan_id, "payloads": payloads}
    if recovery_confirmation is not None:
        confirm_kwargs["recovery_confirmation"] = recovery_confirmation
    if expected_plan is not None:
        confirm_kwargs["expected_plan"] = plan
    result = command_service.confirm_plan(ctx, **confirm_kwargs)
    plan_result = getattr(result, "plan", None)
    submissions = getattr(result, "submissions", None)
    jobs = getattr(result, "jobs", None)
    if not isinstance(plan_result, ListingPlan):
        raise _invalid_state()
    rows = _checked_rows(submissions, Submission, "submission")
    job_rows = _checked_rows(jobs, Job, "job")
    if len(rows) != len(job_rows):
        raise _invalid_state()
    first_submission = rows[0] if rows else None
    first_job = job_rows[0] if job_rows else None
    return _json_data(
        {
            "plan": _project_plan(plan_result),
            "submission": _project_submission(first_submission) if first_submission else None,
            "job": _project_job(first_job) if first_job else None,
            "submissions": [_project_submission(submission) for submission in rows],
            "jobs": [_project_job(job) for job in job_rows],
        }
    )


def _execute_media_action(
    query_service: ChannelQueryProtocol,
    media_service: ChannelMediaPreparationService,
    *,
    plan_id: str,
    payload: dict[str, Any],
    ctx: ExecutionContext,
    machine_request: bool = False,
    expected_plan: ListingPlan | None = None,
) -> Response:
    """计划媒体动作（S7-01o）：**唯一显式上传入口**（``action: prepare``）。

    顺序（任何服务调用前 fail-fast）：READ → channel.publish → Idempotency-Key
    → 计划存在 → 非 stale 草稿门禁 → ``prepare`` 恰一次（成功即全部 READY）→
    ``inspect`` 恰一次 → 返回安全公开状态。Viewer/Editor（无 channel.publish）
    与缺 Idempotency-Key 的请求在媒体服务零调用下稳定拒绝。prepare 把素材推进
    到 READY（READY 缓存幂等）；既有 FAILED/UNKNOWN 由注入服务稳定阻断（禁止
    自动重试，需人工对账）。
    """
    _require_read(ctx)
    if isinstance(payload, Mapping) and payload.get("action") == "retry_failed":
        if machine_request:
            raise _permission("machine_retry_forbidden", "machine retry is not available",
                              Capability.CHANNEL_PUBLISH.value)
        body = _parse_body(_MEDIA_RETRY_ACTION_ADAPTER, payload)
        if not isinstance(body, _MediaRetryActionBody):
            raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
        if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
            raise _permission(_REASON_PUBLISH_REQUIRED, _MSG_PUBLISH_CAPABILITY,
                              Capability.CHANNEL_PUBLISH.value)
        if not isinstance(ctx.idempotency_key, str) or not ctx.idempotency_key:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING, _MSG_KEY_REQUIRED)
        plan = query_service.get_plan(ctx, plan_id)
        if not isinstance(plan, ListingPlan):
            raise _invalid_state()
        status = media_service.retry_failed(
            ctx, plan, expected_retry_token=body.expected_retry_token
        )
        return _json_data({"media_preparation": _media_public(status, plan=plan)})
    body = _parse_body(_MEDIA_ACTION_ADAPTER, payload)
    if not isinstance(body, _MediaActionBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
        raise _permission(_REASON_PUBLISH_REQUIRED, _MSG_PUBLISH_CAPABILITY,
                          Capability.CHANNEL_PUBLISH.value)
    if not isinstance(ctx.idempotency_key, str) or not ctx.idempotency_key:
        raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING, _MSG_KEY_REQUIRED)
    plan = query_service.get_plan(ctx, plan_id)
    if not isinstance(plan, ListingPlan):
        raise _invalid_state()
    if expected_plan is not None and plan != expected_plan:
        raise InvalidStateError("listing preview changed")

    if plan.stale:
        raise InvalidStateError(
            _MSG_MEDIA_PREPARE_STALE,
            details={"field": "stale", "reason": _REASON_PLAN_STALE},
        )
    if plan.status is not ListingPlanStatus.DRAFT:
        raise InvalidStateError(
            _MSG_MEDIA_PREPARE_NOT_DRAFT,
            details={"field": "status", "reason": "plan_not_draft"},
        )
    # 显式 prepare（恰一次；任何非 READY / 既有 FAILED/UNKNOWN 由服务稳定阻断）。
    media_service.prepare(plan)
    # 准备后 inspect 恰一次并返回安全公开状态（只含身份/计数/overall_ready）。
    status = _inspect_media(media_service, plan)
    return _json_data({"media_preparation": _media_public(status, plan=plan)})


def _execute_submission_action(
    query_service: ChannelQueryProtocol,
    command_service: ChannelCommandProtocol,
    *,
    submission_id: str,
    payload: dict[str, Any],
    ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    body = _parse_body(_SUBMISSION_ACTION_ADAPTER, payload)
    if not isinstance(body, _SubmissionActionBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    if body.action == "cancel":
        if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
            raise _permission(_REASON_PUBLISH_REQUIRED, _MSG_PUBLISH_CAPABILITY,
                              Capability.CHANNEL_PUBLISH.value)
        reason = _clean_reason(body.reason, message=_MSG_EMPTY_REASON)
        result = command_service.cancel_submission(
            ctx, submission_id=submission_id, reason=reason,
        )
    elif body.action in ("requeue", "resubmit"):
        if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
            raise _permission(_REASON_PUBLISH_REQUIRED, _MSG_PUBLISH_CAPABILITY,
                              Capability.CHANNEL_PUBLISH.value)
        if body.reason is not None:
            raise _invalid("reason", _REASON_EXTRA_FIELD, _MSG_ACTION_EXTRA)
        if body.action == "requeue":
            result = command_service.requeue_submission(ctx, submission_id=submission_id)
        else:
            result = command_service.resubmit_submission(ctx, submission_id=submission_id)
    else:  # reconcile（只读对账：channel.sync，Viewer+ 可发起）
        if not ctx.has_capability(Capability.CHANNEL_SYNC):
            raise _permission(_REASON_SYNC_REQUIRED, _MSG_SYNC_CAPABILITY,
                              Capability.CHANNEL_SYNC.value)
        if body.reason is not None:
            raise _invalid("reason", _REASON_EXTRA_FIELD, _MSG_ACTION_EXTRA)
        result = command_service.reconcile_submission(ctx, submission_id=submission_id)
    submission = getattr(result, "submission", None)
    jobs = getattr(result, "jobs", None)
    if not isinstance(submission, Submission):
        raise _invalid_state()
    job_rows = _checked_rows(jobs, Job, "job")
    return _json_data(
        {
            "submission": _project_submission(submission),
            "jobs": [_project_job(job) for job in job_rows],
        }
    )


def _execute_description_preview(
    command_service: ChannelCommandProtocol,
    *,
    submission_id: str,
    ctx: ExecutionContext,
) -> Response:
    """只通过 Application 描述补齐预览校验成功发布来源及账号归属。"""
    _require_read(ctx)
    preview = command_service.preview_description_backfill(
        ctx, publish_submission_id=submission_id,
    )
    to_public = getattr(preview, "to_public", None)
    if not callable(to_public):
        raise _invalid_state()
    public = to_public()
    if not isinstance(public, Mapping):
        raise _invalid_state()
    return _json_data(dict(public))


def _execute_description_backfill(
    command_service: ChannelCommandProtocol,
    *,
    submission_id: str,
    payload: dict[str, Any],
    ctx: ExecutionContext,
) -> Response:
    """窄确认入口：仅接受当前预览哈希，由 Application 执行校验与幂等写入。"""
    _require_read(ctx)
    body = _parse_body(_DESCRIPTION_BACKFILL_ADAPTER, payload)
    if not isinstance(body, _DescriptionBackfillBody):
        raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
    if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
        raise _permission(_REASON_PUBLISH_REQUIRED, _MSG_PUBLISH_CAPABILITY,
                          Capability.CHANNEL_PUBLISH.value)
    if not isinstance(ctx.idempotency_key, str) or not ctx.idempotency_key:
        raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING, _MSG_KEY_REQUIRED)
    result = command_service.backfill_description(
        ctx,
        publish_submission_id=submission_id,
        expected_description_sha256=body.expected_description_sha256,
    )
    submission = getattr(result, "submission", None)
    job = getattr(result, "job", None)
    if not isinstance(submission, Submission) or not isinstance(job, Job):
        raise _invalid_state()
    return _json_data({
        "submission": _project_submission(submission),
        "job": _project_job(job),
    })


def _execute_get_job(
    query_service: ChannelQueryProtocol, *, job_id: str, ctx: ExecutionContext,
) -> Response:
    _require_read(ctx)
    job = query_service.get_job(ctx, job_id)
    submission = query_service.get_submission(ctx, job.submission_id)
    return _json_data({"job": _project_job(job), "submission": _project_submission(submission)})


# ---------------------------------------------------------------------------
# Router 工厂
# ---------------------------------------------------------------------------


def create_channel_router(
    *,
    query: object,
    commands: object,
    account_checks: object,
    live_queries: object,
    catalog: object,
    plan_checks: object,
    payload_composer: object,
    ai: object,
    media_preparation: object,
    optional_attributes: object | None = None,
    optional_attribute_tasks: object | None = None,
    category_recommendation: object | None = None,
    size_grid_management: object | None = None,
    external_listing_associations: object | None = None,
    publish_recovery: object | None = None,
    clock: object | None = None,
) -> APIRouter:
    """构造 S6 渠道运营 JSON API router（显式注入；构造期 fail-closed 校验）。

    参数（全部 runtime_checkable fail-closed，类型不合抛稳定
    ``InvalidArgumentError``）：

    - ``query``：渠道本地只读查询（真实 ``ChannelQueryService``；账号级窄面为
      S6-05A1 待接线窄面，组合须在其合并后接线）。
    - ``commands``：渠道写命令（真实 ``ChannelCommandService``）。
    - ``account_checks``：账号轻量检查服务（失败归一为失败 ``AccountCheckResult``）；
      只用于总览（每启用账号恰一次）；账号详情不调用。
    - ``live_queries``：单 Listing 实时 read/sync 服务（``ChannelQueryResult``）。
    - ``catalog``：官方类目/属性实时查询服务。
    - ``plan_checks``：确认时计划只读校验服务（``ChannelPlanChecksService``）。
    - ``payload_composer``：确认时计划 → 正式发布 payload 编译器。
    - ``ai``：AI 类目搜索词建议服务（文本 only）。
    - ``media_preparation``（S7-01o）：渠道图片准备编排服务（``inspect`` /
      ``prepare``）。GET 计划与确认硬门禁只调用只读 ``inspect``；显式上传只经
      ``POST .../media/actions`` 的 ``prepare``。
    - ``optional_attributes``（S7-01af，可空）：渠道官方可选属性 VLM 建议服务
      （``suggest``）。缺省 None = 组合未配置：仅 ``POST /ai/optional-attributes``
      以稳定 ``configuration_error`` 安全拒绝，既有端点行为不变。
    - ``clock``：可选 tz-aware 时钟提供者（缺省回退系统 UTC 时钟；测试注入固定
      时钟保证确定性）。

    工厂不读取环境变量 / 数据根 / 文件；不注册到 ``create_app``（组合装配由
    调用方显式 ``include_router``）；身份 / CSRF / Host / Idempotency-Key / 只读
    维护门禁由既有全局安全链与服务权威执行。注册端点见模块 docstring。
    """
    if not isinstance(query, ChannelQueryProtocol):
        raise _invalid("query", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(commands, ChannelCommandProtocol):
        raise _invalid("commands", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(account_checks, ChannelAccountCheckService):
        raise _invalid("account_checks", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(live_queries, ChannelListingLiveQueryService):
        raise _invalid("live_queries", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(catalog, ChannelCatalogService):
        raise _invalid("catalog", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(plan_checks, ChannelPlanChecksService):
        raise _invalid("plan_checks", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(payload_composer, PlanPayloadComposer):
        raise _invalid("payload_composer", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(ai, ChannelAiSuggestionService):
        raise _invalid("ai", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    if not isinstance(media_preparation, ChannelMediaPreparationService):
        raise _invalid(
            "media_preparation", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID
        )
    if clock is None:
        clock_provider: ChannelClock = _SystemClock()
    else:
        if not isinstance(clock, ChannelClock):
            raise _invalid("clock", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
        clock_provider = clock

    query_service: ChannelQueryProtocol = query
    command_service: ChannelCommandProtocol = commands
    check_service: ChannelAccountCheckService = account_checks
    live_service: ChannelListingLiveQueryService = live_queries
    catalog_service: ChannelCatalogService = catalog
    checks_service: ChannelPlanChecksService = plan_checks
    composer: PlanPayloadComposer = payload_composer
    ai_service: ChannelAiSuggestionService = ai
    media_service: ChannelMediaPreparationService = media_preparation
    if optional_attributes is not None and not isinstance(
        optional_attributes, ChannelOptionalAttributeService
    ):
        raise _invalid(
            "optional_attributes", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID
        )
    if category_recommendation is not None and not isinstance(category_recommendation, ChannelCategoryRecommendationService):
        raise _invalid("category_recommendation", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    optional_service: ChannelOptionalAttributeService | None = optional_attributes
    if optional_attribute_tasks is not None and not isinstance(
        optional_attribute_tasks, ChannelOptionalAttributeTaskService
    ):
        raise _invalid("optional_attribute_tasks", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
    optional_task_service: ChannelOptionalAttributeTaskService | None = optional_attribute_tasks
    category_recommendation_service: ChannelCategoryRecommendationService | None = category_recommendation

    router = APIRouter(prefix=API_PREFIX)

    if publish_recovery is not None and any(
        not callable(getattr(publish_recovery, name, None))
        for name in ("list_units", "create_draft", "preview", "validate_confirmation")
    ):
        raise _invalid("publish_recovery", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)

    # ------------------------------------------------------- 总览（每账号一次轻量检查）

    @router.get(OVERVIEW_PATH, name="channel:overview")
    def channel_overview(
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_overview(
            query_service, check_service, clock_provider, ctx=ctx,
        )

    # ------------------------------------------------------- 发布入口：本地轻量账号列表

    @router.get(ACCOUNTS_PATH, name="channel:accounts")
    def channel_accounts(
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_accounts(query_service, ctx=ctx)

    @router.get(ACCOUNT_CHECK_PATH, name="channel:account_check")
    def channel_account_check(
        channel_account_key: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_account_check(
            query_service, check_service,
            channel_account_key=_require_account_key(channel_account_key), ctx=ctx,
        )

    # ------------------------------------------------------- 账号详情（只读本地运营数据；§15.5）

    @router.get(ACCOUNT_PATH, name="channel:account")
    def channel_account(
        channel_account_key: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_account_detail(
            query_service,
            channel_account_key=_require_account_key(channel_account_key), ctx=ctx,
        )

    # ------------------------------------------------------- Listing 详情（每次请求恰一次实时 read/sync）

    @router.get(LISTING_PATH, name="channel:listing")
    def channel_listing(
        channel_account_key: str,
        listing_key: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_listing_detail(
            query_service, live_service,
            channel_account_key=_require_account_key(channel_account_key),
            listing_key=_require_listing_key(listing_key),
            ctx=ctx,
            clock=clock_provider,
            association_service=external_listing_associations,
        )

    # ------------------------------------------------------- 商品级本地渠道关联

    @router.get(PRODUCT_LISTINGS_PATH, name="channel:product_listings")
    def channel_product_listings(
        product_key: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_product_listings(
            query_service,
            product_key=_require_product_key(product_key),
            ctx=ctx,
            association_service=external_listing_associations,
        )

    @router.get(PUBLISH_CONTEXT_PATH, name="channel:publish_context")
    def channel_publish_context(
        product_key: str, channel_account_key: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_publish_context(
            query_service,
            product_key=_require_product_key(product_key),
            channel_account_key=_require_account_key(channel_account_key), ctx=ctx,
            association_service=external_listing_associations,
        )

    @router.get("/plans/{source_plan_id}/recovery", name="channel:publish_recovery_units")
    def channel_publish_recovery_units(
        source_plan_id: str, ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        if publish_recovery is None:
            raise ConfigurationError("publish recovery is unavailable", details={"reason": "configuration_error"})
        source_plan = query_service.get_plan(ctx, source_plan_id)
        _require_account_row(query_service, ctx, source_plan.channel_account_key)
        result = publish_recovery.list_units(ctx, source_plan_id)
        return _json_data(result)

    @router.post("/plans/{source_plan_id}/recovery", name="channel:publish_recovery_create")
    def channel_publish_recovery_create(
        source_plan_id: str, payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        if publish_recovery is None:
            raise ConfigurationError("publish recovery is unavailable", details={"reason": "configuration_error"})
        if not isinstance(ctx.idempotency_key, str) or not ctx.idempotency_key:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING, _MSG_KEY_REQUIRED)
        source_plan = query_service.get_plan(ctx, source_plan_id)
        _require_account_row(query_service, ctx, source_plan.channel_account_key)
        body = _parse_body(_RECOVERY_DRAFT_ADAPTER, payload)
        if not isinstance(body, _RecoveryDraftBody):
            raise _invalid("payload", _REASON_REQUEST_INVALID, _MSG_PAYLOAD_INVALID)
        new_plan_id = derive_channel_token(
            "channel.publish-recovery", actor=ctx.actor, idempotency_key=ctx.idempotency_key,
        )
        result = publish_recovery.create_draft(
            ctx, source_plan_id, body.submission_ids, plan_id=new_plan_id,
            idempotency_key=ctx.idempotency_key,
        )
        return _json_data({"plan": _project_plan(result["plan"]),
                           "recovery": _project_publish_recovery(result["recovery"]),
                           "replayed": bool(result.get("replayed"))})

    @router.get("/plans/{plan_id}/recovery-preview", name="channel:publish_recovery_preview")
    def channel_publish_recovery_preview(
        plan_id: str, ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        if publish_recovery is None:
            raise ConfigurationError("publish recovery is unavailable", details={"reason": "configuration_error"})
        recovery_plan = query_service.get_plan(ctx, plan_id)
        _require_account_row(query_service, ctx, recovery_plan.channel_account_key)
        return _json_data(publish_recovery.preview(ctx, plan_id))

    @router.get(CATALOG_PUBLICATIONS_PATH, name="channel:catalog_publications")
    def channel_catalog_publications(
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_catalog_publications(query_service, ctx=ctx)

    # ------------------------------------------------------- 设置渠道售价

    @router.post(PRICES_PATH, name="channel:prices")
    def channel_prices(
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_set_price(
            query_service, command_service, payload=payload, ctx=ctx,
        )

    # ------------------------------------------------------- 官方类目/属性实时查询

    @router.get(CATEGORY_SEARCH_PATH, name="channel:category_search")
    def channel_category_search(
        channel_account_key: str = Query(default=""),
        q: str = Query(default=""),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_category_search(
            query_service, catalog_service,
            channel_account_key=_require_account_key(channel_account_key),
            search_term=q,
            ctx=ctx,
        )

    @router.get(MERCADO_CATEGORY_TREE_PATH, name="channel:mercado_category_tree")
    def channel_mercado_category_tree(
        channel_account_key: str = Query(default=""),
        category_id: str | None = Query(default=None),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_mercado_category_tree(query_service, catalog_service,
            channel_account_key=_require_account_key(channel_account_key), category_id=category_id, ctx=ctx)

    @router.get(CATEGORY_ATTRIBUTES_PATH, name="channel:category_attributes")
    def channel_category_attributes(
        category_id: str,
        channel_account_key: str = Query(default=""),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_category_attributes(
            query_service, catalog_service,
            channel_account_key=_require_account_key(channel_account_key),
            category_id=category_id,
            ctx=ctx,
        )

    @router.get(PARIS_CATEGORIES_PATH, name="channel:paris_family_categories")
    def channel_paris_family_categories(
        family_id: str,
        channel_account_key: str = Query(default=""),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_paris_catalog_read(
            query_service, catalog_service,
            channel_account_key=_require_account_key(channel_account_key),
            family_id=family_id, operation="categories", ctx=ctx,
        )

    @router.get(PARIS_VARIANT_ATTRIBUTES_PATH, name="channel:paris_variant_attributes")
    def channel_paris_variant_attributes(
        family_id: str,
        channel_account_key: str = Query(default=""),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_paris_catalog_read(
            query_service, catalog_service,
            channel_account_key=_require_account_key(channel_account_key),
            family_id=family_id, operation="variant_attributes", ctx=ctx,
        )

    @router.get(PARIS_PRICING_OPTIONS_PATH, name="channel:paris_pricing_options")
    def channel_paris_pricing_options(
        channel_account_key: str = Query(default=""),
        category_id: str | None = Query(default=None, max_length=1000),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_paris_pricing_options(
            query_service, catalog_service,
            channel_account_key=_require_account_key(channel_account_key),
            category_id=category_id, ctx=ctx,
        )

    @router.get(SIZE_GRIDS_PATH, name="channel:size_grids")
    def channel_size_grids(
        category_id: str,
        channel_account_key: str = Query(default=""),
        gender: str | None = Query(default=None, max_length=80),
        grid_id: str | None = Query(default=None, max_length=32),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_size_grids(
            query_service, catalog_service, size_grid_management,
            channel_account_key=_require_account_key(channel_account_key),
            category_id=category_id,
            gender=gender,
            grid_id=grid_id.strip() if isinstance(grid_id, str) and grid_id.strip() else None,
            ctx=ctx,
        )

    # ------------------------------------------------------- AI 类目搜索词建议

    @router.post(AI_SUGGESTIONS_PATH, name="channel:ai_suggestions")
    def channel_ai_suggestions(
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_ai_suggestions(
            query_service, ai_service, payload=payload, ctx=ctx,
        )

    @router.post(AI_CATEGORY_RECOMMENDATION_PATH, name="channel:ai_category_recommendation")
    def channel_ai_category_recommendation(
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_category_recommendation(
            query_service, category_recommendation_service, payload=payload, ctx=ctx,
        )

    @router.post(AI_ATTRIBUTE_EVIDENCE_PATH, name="channel:ai_attribute_evidence")
    def channel_ai_attribute_evidence(
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_attribute_evidence(query_service, optional_service, payload=payload, ctx=ctx)

    @router.post(AI_OPTIONAL_ATTRIBUTES_PATH, name="channel:ai_optional_attributes")
    def channel_ai_optional_attributes(
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_optional_attributes(
            query_service, optional_service, payload=payload, ctx=ctx,
        )

    @router.post(AI_OPTIONAL_ATTRIBUTE_TASKS_PATH, name="channel:ai_optional_attribute_task_start")
    def channel_ai_optional_attribute_task_start(
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_optional_attribute_task_start(
            query_service, optional_task_service, payload=payload, ctx=ctx,
        )

    @router.get(AI_OPTIONAL_ATTRIBUTE_TASK_PATH, name="channel:ai_optional_attribute_task_get")
    def channel_ai_optional_attribute_task_get(
        task_id: str,
        channel_account_key: _Opaque = Query(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_optional_attribute_task_get(
            query_service, optional_task_service, task_id=_require_attribute_task_id(task_id),
            channel_account_key=channel_account_key, ctx=ctx,
        )

    @router.post(AI_LISTING_COPY_PATH, name="channel:ai_listing_copy")
    def channel_ai_listing_copy(
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_listing_copy(
            query_service, optional_service, payload=payload, ctx=ctx,
        )

    # ------------------------------------------------------- 计划读/建/改/动作

    @router.get(PLAN_PATH, name="channel:plan")
    def channel_plan(
        plan_id: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_get_plan(
            query_service, media_service,
            plan_id=_require_plan_id(plan_id), ctx=ctx,
        )

    @router.post(PLANS_PATH, name="channel:plans")
    def channel_plans(
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_create_plan(
            query_service, command_service, clock_provider,
            payload=payload, ctx=ctx,
        )

    @router.patch(PLAN_PATH, name="channel:plan_patch")
    def channel_plan_patch(
        plan_id: str,
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_update_plan(
            query_service, command_service,
            plan_id=_require_plan_id(plan_id), payload=payload, ctx=ctx,
        )

    @router.post(PLAN_ACTIONS_PATH, name="channel:plan_actions")
    def channel_plan_actions(
        plan_id: str,
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_plan_action(
            query_service, command_service, checks_service, composer,
            media_service,
            publish_recovery=publish_recovery,
            plan_id=_require_plan_id(plan_id), payload=payload, ctx=ctx,
        )

    # ----------------------------------------- 计划媒体动作（唯一显式上传入口）

    @router.post(MEDIA_ACTIONS_PATH, name="channel:media_actions")
    def channel_media_actions(
        plan_id: str,
        request: Request,
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_media_action(
            query_service, media_service,
            plan_id=_require_plan_id(plan_id), payload=payload, ctx=ctx,
            machine_request=getattr(getattr(request, "state", None), "machine_scopes", None) is not None,
        )

    # ------------------------------------------------------- Submission 动作

    @router.post(SUBMISSION_ACTIONS_PATH, name="channel:submission_actions")
    def channel_submission_actions(
        submission_id: str,
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_submission_action(
            query_service, command_service,
            submission_id=_require_submission_id(submission_id), payload=payload, ctx=ctx,
        )

    @router.get(DESCRIPTION_PREVIEW_PATH, name="channel:description_preview")
    def channel_description_preview(
        submission_id: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_description_preview(
            command_service,
            submission_id=_require_submission_id(submission_id),
            ctx=ctx,
        )

    @router.post(DESCRIPTION_BACKFILL_PATH, name="channel:description_backfill")
    def channel_description_backfill(
        submission_id: str,
        payload: dict[str, Any] = Body(...),
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_description_backfill(
            command_service,
            submission_id=_require_submission_id(submission_id),
            payload=payload,
            ctx=ctx,
        )

    # ------------------------------------------------------- Job 状态轮询

    @router.get(JOB_PATH, name="channel:job")
    def channel_job(
        job_id: str,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        return _execute_get_job(
            query_service, job_id=_require_job_id(job_id), ctx=ctx,
        )

    return router


__all__ = [
    "API_PREFIX",
    "OVERVIEW_PATH",
    "ACCOUNTS_PATH",
    "ACCOUNT_CHECK_PATH",
    "ACCOUNT_PATH",
    "LISTING_PATH",
    "PRODUCT_LISTINGS_PATH",
    "PUBLISH_CONTEXT_PATH",
    "CATALOG_PUBLICATIONS_PATH",
    "PRICES_PATH",
    "CATEGORY_SEARCH_PATH",
    "MERCADO_CATEGORY_TREE_PATH",
    "CATEGORY_ATTRIBUTES_PATH",
    "SIZE_GRIDS_PATH",
    "AI_SUGGESTIONS_PATH",
    "AI_CATEGORY_RECOMMENDATION_PATH",
    "AI_OPTIONAL_ATTRIBUTES_PATH",
    "AI_OPTIONAL_ATTRIBUTE_TASKS_PATH",
    "AI_OPTIONAL_ATTRIBUTE_TASK_PATH",
    "AI_LISTING_COPY_PATH",
    "PLAN_PATH",
    "PLANS_PATH",
    "PLAN_ACTIONS_PATH",
    "MEDIA_ACTIONS_PATH",
    "SUBMISSION_ACTIONS_PATH",
    "DESCRIPTION_PREVIEW_PATH",
    "DESCRIPTION_BACKFILL_PATH",
    "JOB_PATH",
    "ChannelQueryProtocol",
    "ChannelCommandProtocol",
    "ChannelAccountCheckService",
    "ChannelListingLiveQueryService",
    "ChannelCatalogService",
    "ChannelPlanChecksService",
    "ChannelAiSuggestionService",
    "ChannelOptionalAttributeService",
    "ChannelOptionalAttributeTaskService",
    "OptionalAttributeSuggestion",
    "PlanPayloadComposer",
    "ChannelMediaPreparationService",
    "ChannelClock",
    "derive_channel_token",
    "create_channel_router",
]
