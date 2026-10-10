"""Description 独立写步骤的纯合同（2026-09-14 紧急修复）。

背景（根因）：Mercado create item 文档**不含 description**；描述必须经独立资源
``/items/{id}/description`` 维护（body 恒为 ``{"plain_text": ...}``：POST 创建、
PUT 更新）。V2 首版把描述编译进 create-item payload 的预期从未生效，且把第二次
写与创建写在同一次 ``adapter.publish`` 调用里会让「item 已创建但描述失败」丢失
外部 ID。本模块冻结**最小完整闭环**的纯合同：

1. **冻结**：用户确认的 ``ListingContent.description`` 在生成描述步骤时转换并
   冻结为**独立** ``FrozenPayload``（schema ``mercado.item-description.v1``，
   文档 ``{"plain_text": <纯文本>}``）。Worker 只发送该冻结字节，绝不重新读取
   草稿或已变更内容。计划只在 ``draft`` 可编辑，``confirmed`` 计划的内容本身即
   已冻结，因此生成时刻读到的就是用户确认文案。
2. **独立步骤**：描述步骤 = 一条**独立** ``Submission``（``operation=update`` +
   描述 schema）与一条独立 ``Job``（``job_type=channel.description``），复用既有
   Submission/Job 状态机与原子领取/终态落库语义，无需新表、无需新 schema 迁移。
   它在 item 创建成功、外部 ID 与占用**落库的同一事务**内生成（见
   ``ChannelStore.finalize_execution`` 的 ``description_submission``/
   ``description_job``），创建成功后绝不因描述失败而重新创建 item 或释放库存。
3. **描述步骤不应用价格/库存**：它不是 publish，不产生任何占用效果、不修改
   Listing、不改变 Item。
4. **幂等与冲突**：GET 读回相同文本 = 核验完成（零写）；不同文本**绝不静默覆盖**
   （明确失败/人工复核）；GET 404 才是「无描述」，其它错误不得当作不存在。

本模块只用 Python 标准库与既有 ``application.contracts``；无存储/IO/渠道 SDK。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
from typing import Any, Final

from commerce_ops.application.contracts.dto import (
    ensure_aware_datetime,
    to_iso8601,
    utc_now,
)

from ._common import _invalid, clean_identity_token
from .jobs import Job, JobStatus
from .listings import ChannelListing
from .payload import FrozenPayload, freeze_payload
from .plans import ListingPlan, ListingPlanStatus
from .packaging_text import packaging_description
from .submissions import Submission, SubmissionOperation, SubmissionStatus

#: 描述写步骤的 payload schema 版本（稳定机器 token；识别描述步骤的唯一依据）。
DESCRIPTION_PAYLOAD_SCHEMA_VERSION: Final[str] = "mercado.item-description.v1"

#: 描述资源的 body 键（官方：``{"plain_text": ...}``）。
DESCRIPTION_PLAIN_TEXT_KEY: Final[str] = "plain_text"

#: 描述步骤的 Job type（稳定机器 token；Worker 据此分派描述执行器）。
JOB_TYPE_DESCRIPTION: Final[str] = "channel.description"

#: 描述纯文本长度上限（沿用本地长文本护栏，不代表所有类目的官方上限）。
MAX_DESCRIPTION_LENGTH: Final[int] = 20000

_DESCRIPTION_SUFFIX: Final[str] = ".description"
_DESCRIPTION_SEQUENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<source>[A-Za-z0-9][A-Za-z0-9._-]*)\.description(?:\.(?P<seq>[1-9][0-9]{0,5}))?$"
)

# Markdown → 纯文本的**受控子集**（确定性子集，不是完整 Markdown 解析）：
# 标题 / 列表 / 引用 / 分隔线 / 围栏代码 / 行内代码 / 强调 / 链接 / 图片 / 转义。
_MD_FENCE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:```|~~~)")
_MD_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^\s{0,3}#{1,6}\s+")
_MD_QUOTE_RE: Final[re.Pattern[str]] = re.compile(r"^\s{0,3}>\s?")
_MD_BULLET_RE: Final[re.Pattern[str]] = re.compile(r"^(\s*)[-*+]\s+")
_MD_ORDERED_RE: Final[re.Pattern[str]] = re.compile(r"^(\s*)\d{1,9}[.)]\s+")
_MD_RULE_RE: Final[re.Pattern[str]] = re.compile(r"^\s{0,3}(?:[-*_]\s*){3,}$")
_MD_IMAGE_RE: Final[re.Pattern[str]] = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK_RE: Final[re.Pattern[str]] = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_MARK_RE: Final[re.Pattern[str]] = re.compile(r"\*\*|__|~~|\*|_|`")
_MD_ESCAPE_RE: Final[re.Pattern[str]] = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>~|])")


def _markdown_to_plain_lines(lines: list[str]) -> list[str]:
    """把受控 Markdown 子集逐行转为纯文本（保留段落边界，确定性）。

    规则（顺序固定；围栏代码块内容原样保留，仅去掉围栏行）：

    - 标题行：去掉 ``#``~``######`` 前缀，标题文字独立成段；
    - 列表：去掉 ``-``/``*``/``+`` 与 ``1.``/``1)`` 标记，条目文字独立成行；
    - 引用 ``> ``、行内代码反引号、强调 ``**``/``__``/``*``/``_``/``~~`` 去掉标记；
    - 链接 ``[text](url)`` → ``text``（丢弃 URL；渠道描述不接受任意外链），
      图片 ``![alt](url)`` → ``alt``；
    - 水平线行（``---``/``***``/``___``）整行丢弃；
    - 反斜杠转义在最后还原为字面字符。
    """
    result: list[str] = []
    in_fence = False
    for line in lines:
        if _MD_FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            result.append(line.rstrip(" \t"))
            continue
        if _MD_RULE_RE.fullmatch(line):
            continue
        text = _MD_HEADING_RE.sub("", line)
        text = _MD_QUOTE_RE.sub("", text)
        text = _MD_BULLET_RE.sub(r"\1", text)
        text = _MD_ORDERED_RE.sub(r"\1", text)
        text = _MD_IMAGE_RE.sub(r"\1", text)
        text = _MD_LINK_RE.sub(r"\1", text)
        text = _MD_MARK_RE.sub("", text)
        text = _MD_ESCAPE_RE.sub(r"\1", text)
        result.append(text.rstrip(" \t"))
    return result


# ---------------------------------------------------------------------------
# 纯文本归一（保留段落）
# ---------------------------------------------------------------------------


def normalize_description_plain_text(value: object) -> str:
    """把用户确认的描述归一为**渠道纯文本**（保留段落，确定性）。

    规则（失败抛 ``InvalidArgumentError``，不回显输入值）：

    - ``None`` → 空串；
    - 只接受 ``str``（不 ``str()`` 强制转换）；
    - Markdown 子集 → 纯文本：标题 ``##`` 前缀、``*``/``-``/``+`` 与有序列表标记、
      引用 ``>``、强调/行内代码标记、链接/图片语法、水平线、围栏代码标记全部
      去掉并保留文字（``_markdown_to_plain_lines``；受控子集，非完整 Markdown
      解析）；
    - 统一换行：``\\r\\n``/``\\r`` → ``\\n``；逐行去除行尾空白；
    - 连续 3 行以上空行折叠为 1 个空行（保留段落分隔）；去除首尾空白行；
    - 超过 :data:`MAX_DESCRIPTION_LENGTH`（**本地**护栏，非渠道官方上限）→ 拒绝
      （不静默截断用户文案）。
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _invalid("description", "not_a_string", "description must be a string")
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    lines = _markdown_to_plain_lines(
        [line.rstrip(" \t") for line in text.split("\n")]
    )
    collapsed: list[str] = []
    blank_run = 0
    for line in lines:
        if line == "":
            blank_run += 1
            if blank_run > 1:
                continue
        else:
            blank_run = 0
        collapsed.append(line)
    while collapsed and collapsed[0] == "":
        collapsed.pop(0)
    while collapsed and collapsed[-1] == "":
        collapsed.pop()
    result = "\n".join(collapsed)
    if len(result) > MAX_DESCRIPTION_LENGTH:
        raise _invalid(
            "description", "too_long", "description exceeds the local plain-text limit"
        )
    return result


def plan_description_source_text(plan: ListingPlan) -> str:
    """Return frozen source text with package facts before channel plain-text conversion."""
    text = plan.content.description
    if plan.packaging_id is None:
        return text
    return packaging_description(
        text, plan.members[0].units_per_sale, max_length=MAX_DESCRIPTION_LENGTH
    )


def plan_description_plain_text(plan: ListingPlan) -> str:
    """Return the buyer-facing plain description, including package facts."""
    return normalize_description_plain_text(plan_description_source_text(plan))


def description_sha256(plain_text: str) -> str:
    """描述纯文本的内容哈希（小写 64 位 hex；预览校验锚点）。"""
    if not isinstance(plain_text, str):
        raise _invalid("description", "not_a_string", "description must be a string")
    return hashlib.sha256(plain_text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 冻结 payload（独立 schema；旧 payload 兼容）
# ---------------------------------------------------------------------------


def is_description_payload(payload: object) -> bool:
    """是否为描述步骤的冻结 payload（按 schema 版本精确识别）。"""
    return (
        isinstance(payload, FrozenPayload)
        and payload.payload_schema_version == DESCRIPTION_PAYLOAD_SCHEMA_VERSION
    )


def build_description_payload(
    plain_text: object, *, frozen_at: datetime | None = None
) -> FrozenPayload:
    """把已确认的描述纯文本冻结为描述步骤 payload（规范化后为空则拒绝）。"""
    text = normalize_description_plain_text(plain_text)
    if not text:
        raise _invalid("description", "empty", "a description payload requires non-empty text")
    return freeze_payload(
        {DESCRIPTION_PLAIN_TEXT_KEY: text},
        payload_schema_version=DESCRIPTION_PAYLOAD_SCHEMA_VERSION,
        frozen_at=frozen_at,
    )


def description_plain_text(payload: object) -> str:
    """从冻结的描述 payload 读回纯文本（形状违约 fail-closed，不回显内容）。"""
    if not is_description_payload(payload):
        raise _invalid("payload", "not_a_description_payload", "payload is not a description payload")
    try:
        document = json.loads(payload.payload_bytes.decode("utf-8"))  # type: ignore[union-attr]
    except (UnicodeDecodeError, ValueError) as exc:
        raise _invalid("payload", "invalid_json", "description payload is not decodable") from exc
    if not isinstance(document, dict):
        raise _invalid("payload", "invalid_document", "description payload must be a JSON object")
    text = document.get(DESCRIPTION_PLAIN_TEXT_KEY)
    if not isinstance(text, str) or not text:
        raise _invalid("payload", "invalid_text", "description payload carries no text")
    return text


# ---------------------------------------------------------------------------
# 独立结果 DTO（Adapter 描述读/写；Bridge 逐字段重建）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DescriptionStatusResult:
    """渠道描述**只读**查询结果（对账/读回依据；不修改渠道与本地）。

    ``found=False`` 只允许由「渠道明确 404（无描述）」产生；其他错误必须由
    Adapter 归类为失败或不确定传输，**不得**用 ``found=False`` 伪装不存在。
    """

    found: bool
    external_listing_id: str
    plain_text: str | None = None
    observed_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.found, bool):
            raise _invalid("found", "not_a_bool", "found must be a bool")
        object.__setattr__(
            self,
            "external_listing_id",
            clean_identity_token(self.external_listing_id, field="external_listing_id"),
        )
        if self.plain_text is not None and not isinstance(self.plain_text, str):
            raise _invalid("plain_text", "not_a_string", "plain_text must be a string or None")
        observed_at = (
            ensure_aware_datetime(self.observed_at, field="observed_at")
            if self.observed_at is not None
            else utc_now()
        )
        object.__setattr__(self, "plain_text", self.plain_text)
        object.__setattr__(self, "observed_at", observed_at)

    def to_public(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "external_listing_id": self.external_listing_id,
            "plain_text": self.plain_text,
            "observed_at": to_iso8601(self.observed_at),
        }


@dataclass(frozen=True, slots=True)
class DescriptionWriteResult:
    """渠道描述写步骤结果（不可变）。

    ``changed=False`` 表示渠道**已存在逐字符相同**的描述，本次未发生任何写请求
    （核验完成）；``changed=True`` 表示本次新建成功且已读回校验一致。Adapter
    **不**在既有文本不同时覆盖（那属明确失败 ``description_conflict``）。
    """

    external_listing_id: str
    plain_text: str
    changed: bool
    observed_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "external_listing_id",
            clean_identity_token(self.external_listing_id, field="external_listing_id"),
        )
        if not isinstance(self.plain_text, str) or not self.plain_text:
            raise _invalid("plain_text", "empty", "plain_text must be a non-empty string")
        if not isinstance(self.changed, bool):
            raise _invalid("changed", "not_a_bool", "changed must be a bool")
        observed_at = (
            ensure_aware_datetime(self.observed_at, field="observed_at")
            if self.observed_at is not None
            else utc_now()
        )
        object.__setattr__(self, "observed_at", observed_at)

    def to_public(self) -> dict[str, Any]:
        return {
            "external_listing_id": self.external_listing_id,
            "plain_text": self.plain_text,
            "changed": self.changed,
            "observed_at": to_iso8601(self.observed_at),
        }


# ---------------------------------------------------------------------------
# 描述步骤身份（无需新表：id 前缀承载来源 publish Submission）
# ---------------------------------------------------------------------------


def description_submission_id(publish_submission_id: object, *, sequence: int = 0) -> str:
    """由来源 publish Submission 派生描述步骤 id（确定性；``sequence`` 递增）。

    ``sequence=0`` → ``<publish>.description``（发布成功时自动生成）；显式补齐在
    既有步骤存在时使用 ``1``、``2``… 派生新记录（旧记录保持终态，绝不覆盖）。
    """
    source = clean_identity_token(publish_submission_id, field="publish_submission_id")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        raise _invalid("sequence", "invalid_sequence", "sequence must be a non-negative integer")
    if sequence == 0:
        return f"{source}{_DESCRIPTION_SUFFIX}"
    return f"{source}{_DESCRIPTION_SUFFIX}.{sequence}"


def description_source_submission_id(submission_id: object) -> str | None:
    """反解描述步骤 id 的来源 publish Submission id；非描述步骤返回 None。"""
    if not isinstance(submission_id, str):
        return None
    match = _DESCRIPTION_SEQUENCE_RE.fullmatch(submission_id.strip())
    return match.group("source") if match is not None else None


def is_description_submission(submission: object) -> bool:
    """是否为描述步骤 Submission（operation=update + 描述 schema）。"""
    return (
        isinstance(submission, Submission)
        and is_description_payload(submission.payload)
    )


def is_description_step_of(submission_id: object, publish_submission_id: object) -> bool:
    """该 Submission id 是否是由指定 publish Submission 派生的描述步骤 id。"""
    return description_source_submission_id(submission_id) == publish_submission_id


def is_open_description_step(submission: object) -> bool:
    """描述步骤是否仍**需要关注**（未成功/未明确失败/未取消，含 NEEDS_REVIEW）。

    显式补齐入口用它做互斥护栏：存在未成功且非明确失败的描述步骤时不得再叠加
    新步骤（先由人工解决 NEEDS_REVIEW，或由对账/重试收敛）。
    """
    if not is_description_submission(submission):
        return False
    return submission.status not in (  # type: ignore[union-attr]
        SubmissionStatus.SUCCEEDED,
        SubmissionStatus.FAILED,
        SubmissionStatus.CANCELED,
    )


# ---------------------------------------------------------------------------
# 描述步骤构建（Worker 自动生成 与 显式补齐 共用）
# ---------------------------------------------------------------------------


def build_description_step(
    *,
    publish_submission: object,
    plan: object,
    listing: object,
    created_by: object,
    at: datetime | None = None,
    sequence: int = 0,
) -> tuple[Submission, Job] | None:
    """构建一条**独立**描述步骤（Submission + Job）；无描述时返回 ``None``。

    严格前置（任一不满足 → ``InvalidArgumentError``/``InvalidStateError`` 由既有
    构造器抛出；本函数只做交叉一致性判定，fail-closed）：

    - ``publish_submission``：``operation=publish`` 且已成功、有 ``plan_id``；
    - ``plan``：``confirmed`` 且与 Submission 的计划/账号一致（确认计划内容即
      用户确认文案，不可再被编辑）；
    - ``listing``：与 Submission 的账号/listing_key 一致且已回填外部 ID；
    - 已确认描述归一后为空 → 返回 ``None``（**明确处理**：不创建写步骤，不产生
      空写请求；发布成功状态本身即为完成）。

    结果确定性：同输入多次调用产生逐字节相同的冻结 payload 与相同 id；生成的
    Submission 为 ``queued``（Worker 原子领取后单次执行），Job 为 ``pending``。
    """
    at_aware = ensure_aware_datetime(at, field="at") if at is not None else utc_now()
    if not isinstance(publish_submission, Submission):
        raise _invalid("publish_submission", "invalid_submission", "publish submission is required")
    if publish_submission.operation is not SubmissionOperation.PUBLISH:
        raise _invalid("publish_submission", "not_a_publish", "description steps require a publish submission")
    if not isinstance(plan, ListingPlan):
        raise _invalid("plan", "invalid_plan", "a confirmed listing plan is required")
    if not isinstance(listing, ChannelListing):
        raise _invalid("listing", "invalid_listing", "a channel listing is required")
    if plan.status is not ListingPlanStatus.CONFIRMED:
        raise _invalid("plan", "not_confirmed", "description steps require a confirmed plan")
    if publish_submission.plan_id != plan.plan_id:
        raise _invalid("plan", "plan_mismatch", "the plan does not belong to the publish submission")
    if publish_submission.channel_account_key != plan.channel_account_key:
        raise _invalid("plan", "account_mismatch", "the plan account does not match the submission")
    if (
        publish_submission.channel_account_key != listing.channel_account_key
        or publish_submission.listing_key != listing.listing_key
    ):
        raise _invalid("listing", "listing_mismatch", "the listing does not match the submission")
    if not listing.external_listing_id:
        raise _invalid("listing", "external_id_missing", "the listing has no external id yet")
    creator = clean_identity_token(created_by, field="created_by")
    text = plan_description_source_text(plan)
    if not text:
        return None
    payload = build_description_payload(text, frozen_at=at_aware)
    source = publish_submission.submission_id
    submission_id = description_submission_id(source, sequence=sequence)
    draft = Submission(
        submission_id=submission_id,
        channel=publish_submission.channel,
        channel_account_key=publish_submission.channel_account_key,
        operation=SubmissionOperation.UPDATE,
        listing_key=publish_submission.listing_key,
        payload=payload,
        created_by=creator,
        created_at=at_aware,
        plan_id=plan.plan_id,
        source_revision_id=publish_submission.source_revision_id,
        idempotency_key=submission_id,
    )
    job = Job(
        job_id=f"{submission_id}.job.1",
        job_type=JOB_TYPE_DESCRIPTION,
        submission_id=submission_id,
        created_by=creator,
        created_at=at_aware,
        status=JobStatus.PENDING,
    )
    return draft.queue(at=at_aware), job


# ---------------------------------------------------------------------------
# 显式补齐：预览与结果 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DescriptionPreview:
    """显式补齐前的**只读**预览（目标 listing/account/来源 + 将写入的文案与哈希）。

    写入口要求调用方回传 ``description_sha256``，服务重新校验一致后才落库，避免
    「预览的是 A、写入的是 B」。
    """

    publish_submission_id: str
    plan_id: str
    channel_account_key: str
    listing_key: str
    external_listing_id: str
    plain_text: str
    description_sha256: str
    sequence: int

    def to_public(self) -> dict[str, Any]:
        return {
            "publish_submission_id": self.publish_submission_id,
            "plan_id": self.plan_id,
            "channel_account_key": self.channel_account_key,
            "listing_key": self.listing_key,
            "external_listing_id": self.external_listing_id,
            "plain_text": self.plain_text,
            "description_sha256": self.description_sha256,
            "sequence": self.sequence,
        }


@dataclass(frozen=True, slots=True)
class DescriptionBackfillResult:
    """显式补齐落库结果（新描述步骤 Submission + Job；不改 Item/价格/图片）。"""

    preview: DescriptionPreview
    submission: Submission
    job: Job

    def to_public(self) -> dict[str, Any]:
        return {
            "preview": self.preview.to_public(),
            "submission": self.submission.to_public(),
            "job": self.job.to_public(),
        }
