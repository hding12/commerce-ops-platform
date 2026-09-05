"""``commerce_ops.application.intake.compile``：Intake REVIEW → 首次 Apply 纯确定性编译器（S3-03C）。

本模块把已冻结的 REVIEW ``IntakeSession``（S3-03A）、**显式正式身份/代码**
（临时 Style/Variant → 正式 ID/key/SKU 特征代码的已确认映射）与**脱敏媒体证据**
（媒体 ID → sha256/filename/format/width/height 事实表）编译为不可变
``PreparedIntakeApply``：既有 ``ProductApplyRequest``（core.v2 Product +
首个 RevisionSnapshot + 全量活动 Variant ``SkuAllocationRequest``）、独立
``InitialHeroVersionIntent``（**自包含正式 ``hero_version_id`` /
``product_key``** + 审核稿版本名 + 每活动 Variant 恰一条内容寻址主图绑定）与
成功后清理引用（``cleanup_refs``）。``PreparedIntakeApply`` 构造时对 intent 的
hero/product 身份与 ``ProductApplyRequest`` 做全交叉校验。

边界与纪律（plans/2026-09-05-v2-s3-03-proposal-review-apply-contract.md §6/§7）：

- **纯只读与确定性**：本模块不写 Repository、不做任何文件/SQLite/网络/环境/
  时钟/随机访问；相同输入恒得相等结果；失败抛稳定错误，不产生任何持久化或
  半状态。本模块不实现 ``begin_apply``/版本切换/编辑/归档/渠道发送（S3-03D +
  Stage 4 职责）。
- **只接受 REVIEW**：``NEEDS_REGENERATION``、AI 运行中或任何终态一律拒绝；
  首次新商品 ``session.source_revision_id`` 必须为 ``None``；Proposal errors
  必须为空；存在 warnings 时调用方必须显式 ``warnings_confirmed=true``。
- **正式身份纪律**：正式 product_key 由注入的确定性 key allocator 根据
  ``product_key_candidate`` 解析（重复由 allocator 确定性追加序号，不由 AI /
  时钟决定）；product/style/variant/revision/mutation/hero_version 正式 ID、
  正式 style/variant key 与 SKU feature code（style_code/color_code/size_code）
  只来自 ``IntakeIdentityPlan`` 显式已确认映射；AI 临时 ID（draft style/variant
  id、媒体 id）**只作为映射键**，从不进入正式 Product/Revision/SKU/证据。
  初始主图 intent 自包含 ``hero_version_id``，不能在提交阶段临时发明正式身份。
- **初始主图版本名规则（V2 10.3，编译期执行）**：``version_name`` 严格 1–60
  字符；只允许 Unicode 字母/数字/``-``/``_``；拒绝一切 Unicode 空白（半/全角
  空格、Tab/换行/CR、NBSP、行/段分隔符等）与标点/符号/组合变音符；**不 strip、
  不 normalize**；错误详情不回显名称值。
- **Product Type 精确命中**：经注入的 ``ProductTypeResolver`` 按
  ``(product_type_key, adapter_version)`` 精确解析；``sku_category_code`` 只来自
  Definition（Registry 权威值）。
- **字段值严格解释**：每个 ``ProposalField.value_json`` 被原样解释为
  product-core **canonical FieldValue 文档**（``{"state": ..., "value": ...}``），
  不复制 product-core 私有 parser：编译器构造**完整 canonical core.v2 product
  dict** 后经公开 ``core.v2 product_from_dict`` 严格解析（未知键/重复键/坏枚举/
  类型漂移/内容非法 fail-closed），再以解析得到的 **Product** 与精确 Definition
  经 ``ProductValidator.validate(product, definition, media_evidence)`` 全量校验。
  解析与校验错误只含稳定 code/结构位置，不回显业务正文、字段值或文件名。
- **媒体**：每个活动 Variant 恰好 1 张 hero 且至少 1 张 detail；hero 不进
  product.json / media manifest（初始主图版本以独立 intent 表达）；detail 以
  ``detail_media_refs`` 严格进入 product dict。媒体 ID 必须在显式脱敏媒体表
  （``MediaFact``）中唯一解析为 sha256/filename/format/width/height，据此生成
  ``ProductMediaEvidence`` 并由 ProductValidator 执行最小边/方向/格式及
  Definition 媒体门槛校验。``MediaRef.filename`` 只使用脱敏 basename。
- **Revision codec 不复制**：首个 RevisionSnapshot 由注入的
  ``SnapshotFactory``（与 ``ProductCoreRevisionAdapter.make_snapshot(product,
  revision_id)`` 同签名）生成；本模块不重复实现 product.json / media-manifest
  codec。
- **SKU 只分配身份**：``SkuAllocationRequest`` 覆盖 Product 全量活动 Variant；
  basis 事实来自解析后 Product 的 canonical 身份维度，特征代码来自显式映射
  （与事实成对）；category_code 来自 Definition；不含库存；本模块不读取价格、
  成本或发布决定，不生成 ``internal_sku``。
- **依赖纪律**：本模块只用 Python 标准库 + 已冻结 ``core.v2`` /
  ``core.product_types`` public API + 既有 ``application.contracts`` /
  ``application.product`` 纯合同；不导入 infrastructure / adapters /
  product-ingest / web / worker / SQLite / 渠道实现，不读环境变量与路径。

错误：状态类拒绝（非 REVIEW / source_revision_id / errors / warnings 确认）抛
``InvalidStateError``；其余编译阻断（类型/映射/媒体/解析/校验/快照）抛
``InvalidArgumentError``（ProductValidator 全量 issue 以
``ValidationFailedError`` 携带稳定 ``fields`` 结构）。全部 details 只含固定
``field`` / ``reason`` / 稳定 issue 码与结构位置，**不回显**任何输入值、业务
正文、AI 原始文本、repr、路径或 secret；``repr`` 一律 ``<redacted>``。
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Protocol, runtime_checkable

from core.product_types import ProductTypeDefinition
from core.product_types.validator import (
    HeroImageEvidence,
    ImageEvidence,
    ProductMediaEvidence,
    ProductValidator,
)
from core.v2 import DEFAULT_KEY, Product, product_from_dict
from core.v2.errors import (
    InvalidArgumentError as CoreInvalidArgumentError,
    ValidationFailedError as CoreValidationFailedError,
)

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    RevisionSnapshot,
    ValidationFailedError,
)
from commerce_ops.application.contracts.errors import FieldIssue
from commerce_ops.application.product.apply import ProductApplyRequest
from commerce_ops.application.product.sku import (
    DEFAULT_STYLE_KEY,
    SkuAllocationRequest,
    SkuGenerationBasis,
    SkuVariantRequest,
)

from .contracts import (
    IntakeSession,
    IntakeSessionStatus,
    ProposalDraft,
    ProposalField,
)

# ---------------------------------------------------------------------------
# 稳定 details.reason（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 编译请求类型/形状非法
_REASON_REQUEST_INVALID = "compile_request_invalid"
#: 注入依赖不满足契约
_REASON_DEPENDENCY_INVALID = "dependency_invalid"
#: 只接受 REVIEW Session
_REASON_REQUIRES_REVIEW = "requires_review"
#: REVIEW Session 丢失 Proposal（结构不变量破坏）
_REASON_MISSING_PROPOSAL = "missing_proposal"
#: 首次新商品不允许 source_revision_id
_REASON_SOURCE_REVISION_NOT_ALLOWED = "source_revision_not_allowed"
#: Proposal 级 errors 未清零
_REASON_PROPOSAL_HAS_ERRORS = "proposal_has_errors"
#: 存在 warnings 但未显式确认
_REASON_WARNINGS_NOT_CONFIRMED = "warnings_not_confirmed"
#: Product Type 未注册 / 版本不匹配
_REASON_PRODUCT_TYPE_NOT_REGISTERED = "product_type_not_registered"
#: Product Type resolver 返回了非 exact ProductTypeDefinition
_REASON_PRODUCT_TYPE_INVALID_RESULT = "product_type_invalid_result"
#: key allocator 未返回合法小写 kebab-case product_key
_REASON_PRODUCT_KEY_INVALID = "product_key_invalid"
#: 媒体事实表重复 / 非法 / 无法解析绑定
_REASON_MEDIA_DUPLICATE_ID = "media_duplicate_id"
_REASON_MEDIA_FACT_INVALID = "media_fact_invalid"
_REASON_MEDIA_UNRESOLVED_ID = "media_unresolved_id"
#: 身份映射缺失 / 重复 / 冲突
_REASON_IDENTITY_MISSING = "identity_missing"
_REASON_IDENTITY_DUPLICATE = "identity_duplicate"
_REASON_IDENTITY_CONFLICT = "identity_conflict"
#: canonical product dict 解析失败（issue 结构见 details.issues）
_REASON_PRODUCT_DOCUMENT_INVALID = "product_document_invalid"
#: 媒体证据装配非法
_REASON_MEDIA_EVIDENCE_INVALID = "media_evidence_invalid"
#: SKU 请求构建失败（既有 Sku* 稳定错误直接透传；此处只防御性兜底）
_REASON_SKU_REQUEST_INVALID = "sku_request_invalid"
#: snapshot factory 违约
_REASON_SNAPSHOT_FACTORY_INVALID = "snapshot_factory_invalid"
#: hero intent 装配违约（不应发生；防御）
_REASON_HERO_INTENT_INVALID = "hero_intent_invalid"
#: hero 版本名违反 V2 10.3 规则（1–60 字符；仅 Unicode 字母/数字/'-'/'_'；无空白）
_REASON_HERO_VERSION_NAME_INVALID = "hero_version_name_invalid"

#: media id / draft id：稳定不透明 token（同 S3-03A ``_OPAQUE_TOKEN_RE``）。
_OPAQUE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$"
)
#: 小写 ASCII kebab-case（product_key 权威形态）。
_KEBAB_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
)
#: sha256：64 位小写十六进制。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
#: 脱敏 basename：无路径分隔符/控制字符、首尾无空白。
_FILENAME_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
#: image_format：稳定小写代码（与原样合同一致）。
_FORMAT_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: V2 10.3 初始主图版本名最大长度（严格 1–60，编译期执行）。
_MAX_HERO_VERSION_NAME_LENGTH: Final[int] = 60


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _invalid_state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（details 只含 field+reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _require_instance(value: object, cls: type, *, field: str) -> None:
    if not isinstance(value, cls):
        raise _invalid(field, _REASON_REQUEST_INVALID,
                       f"{field} must be a validated instance")


# ---------------------------------------------------------------------------
# 脱敏媒体事实（编译输入）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class MediaFact:
    """一条脱敏媒体事实（编译输入；媒体 ID → 脱敏元数据）。

    ``media_id`` 为 Intake 临时媒体 ID（映射键；AI 临时 ID 只作映射键，不进
    正式 Revision/SKU/证据）；``sha256`` 为内容寻址稳定引用；``filename`` 为
    可选**脱敏 basename**（不含路径/分隔符/控制字符，进入 ``MediaRef.filename``）；
    ``image_format`` / ``width`` / ``height`` 为**声明元数据**（可为 None =
    元数据缺失，由 ProductValidator 输出稳定 issue）；``decode_failed`` 标记
    解码失败（此时 format/width/height 必须为 None）。

    只承载脱敏声明事实；不含文件名路径、媒体二进制或任何媒体正文。
    构造即校验；失败抛 ``InvalidArgumentError``（不回显输入值）。
    """

    media_id: str
    sha256: str
    filename: str | None = None
    image_format: str | None = None
    width: int | None = None
    height: int | None = None
    decode_failed: bool = False

    def __init__(
        self,
        media_id: object,
        sha256: object,
        filename: object = None,
        image_format: object = None,
        width: object = None,
        height: object = None,
        decode_failed: object = False,
    ) -> None:
        if not isinstance(media_id, str) or _OPAQUE_TOKEN_RE.fullmatch(media_id) is None:
            raise _invalid("media_id", _REASON_MEDIA_FACT_INVALID,
                           "media_id must be an opaque token")
        if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
            raise _invalid("sha256", _REASON_MEDIA_FACT_INVALID,
                           "media sha256 must be 64 lowercase hex characters")
        cleaned_filename: str | None = None
        if filename is not None:
            if not isinstance(filename, str):
                raise _invalid("filename", _REASON_MEDIA_FACT_INVALID,
                               "media filename must be a string or None")
            stripped = filename.strip()
            if not stripped:
                raise _invalid("filename", _REASON_MEDIA_FACT_INVALID,
                               "media filename must not be empty")
            if "/" in stripped or "\\" in stripped \
                    or _FILENAME_CONTROL_RE.search(stripped) is not None:
                raise _invalid("filename", _REASON_MEDIA_FACT_INVALID,
                               "media filename must be a plain basename "
                               "without path separators or control characters")
            cleaned_filename = stripped
        cleaned_format: str | None = None
        if image_format is not None:
            if not isinstance(image_format, str) \
                    or _FORMAT_CODE_RE.fullmatch(image_format) is None:
                raise _invalid("image_format", _REASON_MEDIA_FACT_INVALID,
                               "image_format must be a stable lowercase code "
                               "or None")
            cleaned_format = image_format
        cleaned_width = _clean_positive_int(width, field="width")
        cleaned_height = _clean_positive_int(height, field="height")
        if type(decode_failed) is not bool:
            raise _invalid("decode_failed", _REASON_MEDIA_FACT_INVALID,
                           "decode_failed must be a boolean")
        present = (cleaned_format is not None, cleaned_width is not None,
                   cleaned_height is not None)
        # 元数据矩阵（严格，不猜测）：
        # - decode_failed=true  → format/width/height 必须**全部为 None**
        #   （解码失败态不携带任何声明元数据：拒绝部分或完整元数据）。
        # - decode_failed=false → 元数据要么**全部缺席**（无元数据，由
        #   ProductValidator 输出 media_missing_metadata），要么**全部完整**；
        #   任何半套（部分有、部分无）一律拒绝。
        if decode_failed:
            if any(present):
                raise _invalid("image_format", _REASON_MEDIA_FACT_INVALID,
                               "decode_failed media must not carry image "
                               "format/width/height metadata")
        elif 0 < sum(present) < 3:
            raise _invalid("image_format", _REASON_MEDIA_FACT_INVALID,
                           "image metadata must be complete or absent "
                           "together when not decode_failed")
        object.__setattr__(self, "media_id", media_id)
        object.__setattr__(self, "sha256", sha256)
        object.__setattr__(self, "filename", cleaned_filename)
        object.__setattr__(self, "image_format", cleaned_format)
        object.__setattr__(self, "width", cleaned_width)
        object.__setattr__(self, "height", cleaned_height)
        object.__setattr__(self, "decode_failed", decode_failed)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _clean_positive_int(value: object, *, field: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or isinstance(value, bool) or value <= 0:
        raise _invalid(field, _REASON_MEDIA_FACT_INVALID,
                       f"{field} must be a positive integer or None")
    return value


# ---------------------------------------------------------------------------
# 显式正式身份/代码映射（编译输入；不由 AI/时钟生成）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class StyleIdentity:
    """一条 Style 显式映射：临时 ``draft_style_id`` → 正式身份/代码。

    - ``style_id``：正式 style_id；``style_key``：正式 style_key
      （新商品单 Style 必须为 ``DEFAULT``（core.v2 ``DEFAULT_KEY``），多 Style
      时各命名 Style 使用唯一稳定 key；规范/唯一性由 core 校验兜底）。
    - ``style_code``：确认的 SKU style 特征代码（命名 Style 必须非 None；
      ``DEFAULT`` Style 必须为 None —— 该约束在 SKU basis 装配时强制，
      不在此猜测）。``style_code`` 只来自显式已确认映射。
    """

    draft_style_id: str
    style_id: str
    style_key: str
    style_code: str | None = None

    def __init__(
        self,
        draft_style_id: object,
        style_id: object,
        style_key: object,
        style_code: object = None,
    ) -> None:
        _require_identity_str(draft_style_id, "draft_style_id")
        _require_identity_str(style_id, "style_id")
        _require_identity_str(style_key, "style_key")
        if style_code is not None and not isinstance(style_code, str):
            raise _invalid("style_code", _REASON_IDENTITY_CONFLICT,
                           "style_code must be a string or None")
        object.__setattr__(self, "draft_style_id", draft_style_id)
        object.__setattr__(self, "style_id", style_id)
        object.__setattr__(self, "style_key", style_key)
        object.__setattr__(self, "style_code", style_code)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class VariantIdentity:
    """一条 Variant 显式映射：临时 ``draft_variant_id`` → 正式身份/key/代码。

    - ``variant_id``：正式 variant_id；``variant_key``：正式 variant_key。
    - ``color_code`` / ``size_code``：确认的 SKU color/size 特征代码。Variant
      的 color/size **事实**来自审核稿维度当前值（经 core 规范化后权威值）；
      特征代码与事实必须成对（事实存在 ⇔ 代码存在），配对约束在 SKU basis
      装配时强制，不在此猜测。``variant_key`` 的 core 规范（无维度 DEFAULT
      Style 基础 Variant 用 ``DEFAULT_KEY`` 等）由 core 校验兜底。
    """

    draft_variant_id: str
    variant_id: str
    variant_key: str
    color_code: str | None = None
    size_code: str | None = None

    def __init__(
        self,
        draft_variant_id: object,
        variant_id: object,
        variant_key: object,
        color_code: object = None,
        size_code: object = None,
    ) -> None:
        _require_identity_str(draft_variant_id, "draft_variant_id")
        _require_identity_str(variant_id, "variant_id")
        _require_identity_str(variant_key, "variant_key")
        for attr, value in (("color_code", color_code), ("size_code", size_code)):
            if value is not None and not isinstance(value, str):
                raise _invalid(attr, _REASON_IDENTITY_CONFLICT,
                               f"{attr} must be a string or None")
        object.__setattr__(self, "draft_variant_id", draft_variant_id)
        object.__setattr__(self, "variant_id", variant_id)
        object.__setattr__(self, "variant_key", variant_key)
        object.__setattr__(self, "color_code", color_code)
        object.__setattr__(self, "size_code", size_code)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _require_identity_str(value: object, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(field, _REASON_IDENTITY_CONFLICT,
                       f"{field} must be a non-empty string")
    if _FILENAME_CONTROL_RE.search(value) is not None:
        raise _invalid(field, _REASON_IDENTITY_CONFLICT,
                       f"{field} must not contain control characters")


def _require_hero_version_name(value: object) -> None:
    """V2 10.3 初始主图版本名：严格 1–60 字符，仅 Unicode 字母/数字/'-'/'_'。

    对输入**原样校验，不 strip、不 normalize**：长度按原始字符计数；只允许
    Unicode 字母（``L*``）、十进制数字（``Nd``）与 ASCII ``-``/``_``。因此一切
    Unicode 空白（半/全角空格、Tab/换行/CR、NBSP、行/段分隔符等）与标点、符号、
    emoji、组合变音符一律拒绝。错误详情不含任何输入值（不回显名称）。
    """
    if not isinstance(value, str):
        raise _invalid("version_name", _REASON_HERO_VERSION_NAME_INVALID,
                       "hero version name must be a string")
    if len(value) < 1 or len(value) > _MAX_HERO_VERSION_NAME_LENGTH:
        raise _invalid("version_name", _REASON_HERO_VERSION_NAME_INVALID,
                       "hero version name must be 1 to 60 characters")
    for char in value:
        if char == "-" or char == "_":
            continue
        category = unicodedata.category(char)
        if category[0] == "L" or category == "Nd":
            continue
        raise _invalid("version_name", _REASON_HERO_VERSION_NAME_INVALID,
                       "hero version name may contain only Unicode letters, "
                       "digits, '-' and '_'")


@dataclass(frozen=True, slots=True, init=False, repr=False)
class IntakeIdentityPlan:
    """一次编译的显式正式身份计划（product_id / revision_id / Style/Variant 映射）。

    - ``product_id``：正式 product_id；``revision_id``：首个正式 Revision ID。
    - ``hero_version_id``：初始主图版本正式 version_id（V2 10.3；S3-03D 提交为
      ``READY`` 的身份）。全部正式 hero 身份只来自本显式计划，编译不生成。
    - ``styles`` / ``variants``：临时 → 正式的**已确认**映射行；draft id 在本
      计划内必须唯一（与 Proposal 的一一覆盖在编译时校验）。
    - 全部正式身份只来自本显式计划；AI 临时 ID 只作为 ``draft_*_id`` 映射键。
    """

    product_id: str
    revision_id: str
    hero_version_id: str
    styles: tuple[StyleIdentity, ...] = ()
    variants: tuple[VariantIdentity, ...] = ()

    def __init__(
        self,
        product_id: object,
        revision_id: object,
        hero_version_id: object,
        styles: object = (),
        variants: object = (),
    ) -> None:
        _require_identity_str(product_id, "product_id")
        _require_identity_str(revision_id, "revision_id")
        _require_identity_str(hero_version_id, "hero_version_id")
        cleaned_styles = _coerce_rows(styles, StyleIdentity, field="styles")
        cleaned_variants = _coerce_rows(variants, VariantIdentity, field="variants")
        _ensure_unique_row_ids(cleaned_styles, field="styles")
        _ensure_unique_row_ids(cleaned_variants, field="variants")
        object.__setattr__(self, "product_id", product_id)
        object.__setattr__(self, "revision_id", revision_id)
        object.__setattr__(self, "hero_version_id", hero_version_id)
        object.__setattr__(self, "styles", cleaned_styles)
        object.__setattr__(self, "variants", cleaned_variants)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _coerce_rows(value: object, cls: type, *, field: str) -> tuple:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise _invalid(field, _REASON_IDENTITY_CONFLICT,
                       f"{field} must be an iterable of confirmed mappings")
    cleaned = tuple(value)
    for index, item in enumerate(cleaned):
        if not isinstance(item, cls):
            raise _invalid(f"{field}[{index}]", _REASON_IDENTITY_CONFLICT,
                           f"{field} must contain only confirmed mapping rows")
    return cleaned


def _ensure_unique_row_ids(rows: Iterable, *, field: str) -> None:
    seen: set[str] = set()
    for row in rows:
        draft_id = row.draft_style_id if field == "styles" else row.draft_variant_id
        if draft_id in seen:
            raise _invalid(field, _REASON_IDENTITY_DUPLICATE,
                           f"{field} draft ids must be unique within the plan")
        seen.add(draft_id)


# ---------------------------------------------------------------------------
# 编译请求（不可变输入快照）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class IntakeCompileRequest:
    """一次 Intake Apply 编译请求（不可变输入；构造即类型校验）。

    - ``session``：必须为 REVIEW ``IntakeSession``（带 Proposal）。
    - ``mutation_id``：正式 mutation_id（S3-03D 编排身份；显式输入）。
    - ``context``：执行上下文（编译只透传进 ``ProductApplyRequest``，不做授权）。
    - ``identity_plan``：显式正式身份/代码计划（§S3-03C）。
    - ``media_facts``：脱敏媒体事实表（§S3-03C）；同 id 唯一性在编译时校验。
    - ``warnings_confirmed``：Proposal 存在 warnings 时必须为 True。
    - ``change_reason``：可选变更原因（进 Revision metadata；不携带业务正文）。
    """

    session: IntakeSession
    mutation_id: str
    context: ExecutionContext
    identity_plan: IntakeIdentityPlan
    media_facts: tuple[MediaFact, ...]
    warnings_confirmed: bool
    change_reason: str | None = None

    def __init__(
        self,
        *,
        session: object,
        mutation_id: object,
        context: object,
        identity_plan: object,
        media_facts: object,
        warnings_confirmed: object,
        change_reason: object = None,
    ) -> None:
        if not isinstance(session, IntakeSession):
            raise _invalid("session", _REASON_REQUEST_INVALID,
                           "session must be an IntakeSession")
        if not isinstance(mutation_id, str):
            raise _invalid("mutation_id", _REASON_REQUEST_INVALID,
                           "mutation_id must be a string")
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID,
                           "context must be an ExecutionContext")
        if not isinstance(identity_plan, IntakeIdentityPlan):
            raise _invalid("identity_plan", _REASON_REQUEST_INVALID,
                           "identity_plan must be an IntakeIdentityPlan")
        if isinstance(media_facts, (str, bytes, Mapping)) \
                or not isinstance(media_facts, Iterable):
            raise _invalid("media_facts", _REASON_REQUEST_INVALID,
                           "media_facts must be an iterable of MediaFact")
        cleaned_facts = tuple(media_facts)
        for index, item in enumerate(cleaned_facts):
            if not isinstance(item, MediaFact):
                raise _invalid(f"media_facts[{index}]", _REASON_REQUEST_INVALID,
                               "media_facts must contain only MediaFact values")
        if type(warnings_confirmed) is not bool:
            raise _invalid("warnings_confirmed", _REASON_REQUEST_INVALID,
                           "warnings_confirmed must be a boolean")
        if change_reason is not None and not isinstance(change_reason, str):
            raise _invalid("change_reason", _REASON_REQUEST_INVALID,
                           "change_reason must be a string or None")
        object.__setattr__(self, "session", session)
        object.__setattr__(self, "mutation_id", mutation_id)
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "identity_plan", identity_plan)
        object.__setattr__(self, "media_facts", cleaned_facts)
        object.__setattr__(self, "warnings_confirmed", warnings_confirmed)
        object.__setattr__(self, "change_reason", change_reason)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 注入确定性 Port（编译不自行发明正式身份 / key / codec）
# ---------------------------------------------------------------------------


@runtime_checkable
class ProductTypeResolver(Protocol):
    """按 ``(product_type_key, adapter_version)`` **精确**解析 Definition。

    消费面为 ``core.product_types.ProductTypeRegistry.require``；返回必须为
    **exact ``ProductTypeDefinition``**（本层 exact-type fail-closed）。未知
    类型/版本必须抛 product-core ``InvalidArgumentError``（本层映射为稳定
    ``product_type_not_registered``）；不自动回退 latest/current。注入方抛出的
    任何其它异常都被包装为稳定 ``dependency_invalid``，不向外泄露异常正文。
    """

    def require(
        self, product_type_key: str, adapter_version: str,
    ) -> ProductTypeDefinition:
        """精确解析；未知组合抛 product-core InvalidArgumentError。"""
        ...


@runtime_checkable
class ProductKeyAllocator(Protocol):
    """确定性 product_key allocator（根据 candidate 解析权威 key）。

    重复 candidate 的确定性追加序号等策略由实现（S3-03D 编排持有 Repository
    读面的确定性 Port）决定；**不由 AI 或时钟决定**。返回小写 ASCII
    kebab-case 的正式 product_key。
    """

    def resolve(self, candidate: str) -> str:
        """candidate → 正式 product_key（小写 ASCII kebab-case）。"""
        ...


@runtime_checkable
class SnapshotFactory(Protocol):
    """``ProductCoreRevisionAdapter.make_snapshot`` 同签名 Revision 快照工厂。

    生成首个 RevisionSnapshot（product.json + media-manifest 由注入 codec
    确定性派生，本模块不复制 revision codec）。
    """

    def __call__(self, product: Product, revision_id: str) -> RevisionSnapshot:
        """product + revision_id → 已校验 RevisionSnapshot（无 IO）。"""
        ...


# ---------------------------------------------------------------------------
# 编译输出（不可变计划）
# ---------------------------------------------------------------------------

_CLEANUP_KINDS: Final[frozenset[str]] = frozenset({"media"})


@dataclass(frozen=True, slots=True, init=False, repr=False)
class CleanupRef:
    """一条 Apply 成功后的清理引用（``kind`` 固定 ``media``；``ref`` 为临时媒体 ID）。

    只在正式 Revision / 媒体 manifest durable 且 Session 记录 APPLIED 之后由
    S3-03D best-effort 执行；任何失败都不清理。``ref`` 为 Intake 临时媒体 ID
    （映射键），不含文件路径或媒体正文。
    """

    kind: str
    ref: str

    def __init__(self, kind: object, ref: object) -> None:
        if not isinstance(kind, str) or kind not in _CLEANUP_KINDS:
            raise _invalid("kind", "cleanup_kind_invalid",
                           "cleanup ref kind is not supported")
        if not isinstance(ref, str) or _OPAQUE_TOKEN_RE.fullmatch(ref) is None:
            raise _invalid("ref", "cleanup_ref_invalid",
                           "cleanup ref must be an opaque token")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "ref", ref)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroVersionBinding:
    """活动 Variant 的一条内容寻址 hero 绑定（正式 variant_id + sha256）。"""

    variant_id: str
    sha256: str

    def __init__(self, variant_id: object, sha256: object) -> None:
        if not isinstance(variant_id, str) or not variant_id.strip():
            raise _invalid("variant_id", _REASON_HERO_INTENT_INVALID,
                           "binding variant_id must be a non-empty string")
        if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
            raise _invalid("sha256", _REASON_HERO_INTENT_INVALID,
                           "binding sha256 must be 64 lowercase hex characters")
        object.__setattr__(self, "variant_id", variant_id)
        object.__setattr__(self, "sha256", sha256)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class InitialHeroVersionIntent:
    """初始主图版本 intent（独立于严格 Product Revision manifest；自包含身份）。

    - ``hero_version_id``：正式版本 ID，只来自 ``IntakeIdentityPlan``（S3-03D 提交
      为 ``READY`` 时使用；编译不生成、不临时发明）。
    - ``product_key``：所属 Product 的正式 product_key。
    - ``version_name``：审核稿命名（``ProposalDraft.initial_hero_version_name``）；
      构造即执行 V2 10.3 名称规则：严格 1–60 字符、只允许 Unicode 字母/数字/
      ``-``/``_``、拒绝一切 Unicode 空白；**不 strip、不 normalize**，错误不回显
      名称。
    - ``bindings``：按 Product 遍历顺序的每活动 Variant 恰好一条内容寻址 hero
      绑定。

    S3-03 不实现版本切换/编辑/归档/渠道发送（Stage 4 职责）。
    """

    hero_version_id: str
    product_key: str
    version_name: str
    bindings: tuple[HeroVersionBinding, ...]

    def __init__(
        self,
        hero_version_id: object,
        product_key: object,
        version_name: object,
        bindings: object,
    ) -> None:
        _require_identity_str(hero_version_id, "hero_version_id")
        _require_identity_str(product_key, "product_key")
        _require_hero_version_name(version_name)
        cleaned = tuple(bindings) if isinstance(bindings, Sequence) else None
        if cleaned is None:
            raise _invalid("bindings", _REASON_HERO_INTENT_INVALID,
                           "hero version bindings must be a sequence")
        for index, item in enumerate(cleaned):
            if not isinstance(item, HeroVersionBinding):
                raise _invalid(f"bindings[{index}]", _REASON_HERO_INTENT_INVALID,
                               "bindings must contain HeroVersionBinding values")
        object.__setattr__(self, "hero_version_id", hero_version_id)
        object.__setattr__(self, "product_key", product_key)
        object.__setattr__(self, "version_name", version_name)
        object.__setattr__(self, "bindings", tuple(cleaned))

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class PreparedIntakeApply:
    """编译输出计划（不可变；构造即交叉校验内部一致性）。

    成员：``session_id`` / ``mutation_id`` / ``product_key`` / ``revision_id`` /
    ``hero_version_id`` 顶层标量 + ``apply_request``（ProductApplyRequest，含
    core.v2 Product、首个 RevisionSnapshot、全量活动 Variant SkuAllocationRequest）
    / ``hero_version_intent`` / ``media_evidence`` / ``cleanup_refs``。

    构造交叉校验：

    - 类型与顶层身份一致：``product_key`` / ``revision_id`` / ``mutation_id``
      必须分别等于 ``apply_request`` 内 Product / snapshot / mutation 的身份；
    - hero 身份一致：顶层 ``hero_version_id`` 必须等于
      ``hero_version_intent.hero_version_id``（两者都来自 ``IntakeIdentityPlan``，
      编译不生成）；
    - product 身份一致：``hero_version_intent.product_key`` 必须等于顶层
      ``product_key`` 与 ``apply_request`` 内 Product 的 ``product_key``；
    - hero intent：每个 binding 的 ``variant_id`` 必须命中 Product 的一个活动
      Variant 且与 ``media_evidence.hero_images`` **一一对应**（顺序一致、sha
      一致；等价于每活动 Variant 恰好一条绑定，ProductValidator 已保证）；
      且 bindings 必须不重复并**恰好覆盖全量活动 Variant**；
    - 只有成功 Apply 后使用的清理引用（media 级）。

    本对象是 Application ↔ 编排内部合同值，不经 Web/CLI 公开序列化；
    ``repr`` 恒为 ``<redacted>``。
    """

    session_id: str
    mutation_id: str
    product_key: str
    revision_id: str
    hero_version_id: str
    apply_request: ProductApplyRequest
    hero_version_intent: InitialHeroVersionIntent
    media_evidence: ProductMediaEvidence
    cleanup_refs: tuple[CleanupRef, ...]

    def __init__(
        self,
        *,
        session_id: object,
        mutation_id: object,
        product_key: object,
        revision_id: object,
        hero_version_id: object,
        apply_request: object,
        hero_version_intent: object,
        media_evidence: object,
        cleanup_refs: object,
    ) -> None:
        if not isinstance(session_id, str) or not session_id.strip():
            raise _invalid("session_id", _REASON_HERO_INTENT_INVALID,
                           "session_id must be a non-empty string")
        if not isinstance(apply_request, ProductApplyRequest):
            raise _invalid("apply_request", _REASON_HERO_INTENT_INVALID,
                           "apply_request must be a ProductApplyRequest")
        if not isinstance(hero_version_intent, InitialHeroVersionIntent):
            raise _invalid("hero_version_intent", _REASON_HERO_INTENT_INVALID,
                           "hero_version_intent must be an "
                           "InitialHeroVersionIntent")
        if type(media_evidence) is not ProductMediaEvidence:
            raise _invalid("media_evidence", _REASON_HERO_INTENT_INVALID,
                           "media_evidence must be a ProductMediaEvidence")
        if isinstance(cleanup_refs, (str, bytes)) \
                or not isinstance(cleanup_refs, Iterable):
            raise _invalid("cleanup_refs", _REASON_HERO_INTENT_INVALID,
                           "cleanup_refs must be an iterable of CleanupRef")
        cleaned_cleanup = tuple(cleanup_refs)
        for index, item in enumerate(cleaned_cleanup):
            if not isinstance(item, CleanupRef):
                raise _invalid(f"cleanup_refs[{index}]",
                               _REASON_HERO_INTENT_INVALID,
                               "cleanup_refs must contain only CleanupRef values")

        product = apply_request.product
        snapshot = apply_request.snapshot
        if product_key != product.product_key \
                or mutation_id != apply_request.mutation_id \
                or revision_id != snapshot.revision_id:
            raise _invalid("apply_request", _REASON_HERO_INTENT_INVALID,
                           "prepared apply top-level identity must match the "
                           "apply request")
        if not isinstance(hero_version_id, str) or not hero_version_id.strip():
            raise _invalid("hero_version_id", _REASON_HERO_INTENT_INVALID,
                           "hero_version_id must be a non-empty string")
        # intent 自包含身份与顶层/apply 计划全交叉校验（不从任何一侧猜测）。
        if hero_version_id != hero_version_intent.hero_version_id:
            raise _invalid("hero_version_id", _REASON_HERO_INTENT_INVALID,
                           "prepared apply hero version identity must match "
                           "the hero version intent")
        if product_key != hero_version_intent.product_key:
            raise _invalid("product_key", _REASON_HERO_INTENT_INVALID,
                           "prepared apply product identity must match the "
                           "hero version intent")

        hero_shas = tuple(item.sha256 for item in media_evidence.hero_images)
        hero_variant_ids = tuple(
            item.variant_id for item in media_evidence.hero_images)
        bindings = hero_version_intent.bindings
        if len(bindings) != len(media_evidence.hero_images):
            raise _invalid("hero_version_intent", _REASON_HERO_INTENT_INVALID,
                           "hero intent bindings must match the hero media "
                           "evidence one-to-one")
        for index, binding in enumerate(bindings):
            if binding.variant_id != hero_variant_ids[index] \
                    or binding.sha256 != hero_shas[index]:
                raise _invalid("hero_version_intent",
                               _REASON_HERO_INTENT_INVALID,
                               "hero intent bindings must match the hero "
                               "media evidence order and content")
        # bindings 必须不重复并恰好覆盖 Product 的全量活动 Variant（含空集拒绝：
        # 首次 Apply 的 Product 至少有一个活动 Variant）。
        active_ids = _active_variant_ids(product)
        seen_binding_ids: set[str] = set()
        for binding in bindings:
            if binding.variant_id not in active_ids:
                raise _invalid("hero_version_intent",
                               _REASON_HERO_INTENT_INVALID,
                               "hero intent binding must reference an "
                               "active variant of the product")
            if binding.variant_id in seen_binding_ids:
                raise _invalid("hero_version_intent",
                               _REASON_HERO_INTENT_INVALID,
                               "hero intent bindings must not repeat a "
                               "variant")
            seen_binding_ids.add(binding.variant_id)
        if len(seen_binding_ids) != len(active_ids):
            raise _invalid("hero_version_intent", _REASON_HERO_INTENT_INVALID,
                           "hero intent bindings must cover every active "
                           "variant of the product exactly once")

        object.__setattr__(self, "session_id", session_id)
        object.__setattr__(self, "mutation_id", mutation_id)
        object.__setattr__(self, "product_key", product_key)
        object.__setattr__(self, "revision_id", revision_id)
        object.__setattr__(self, "hero_version_id", hero_version_id)
        object.__setattr__(self, "apply_request", apply_request)
        object.__setattr__(self, "hero_version_intent", hero_version_intent)
        object.__setattr__(self, "media_evidence", media_evidence)
        object.__setattr__(self, "cleanup_refs", cleaned_cleanup)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 编译主入口
# ---------------------------------------------------------------------------


def compile_intake_apply(
    *,
    request: object,
    product_types: object,
    product_keys: object,
    snapshot_factory: object,
) -> PreparedIntakeApply:
    """把 REVIEW Session + 显式身份计划 + 脱敏媒体证据编译为 ``PreparedIntakeApply``。

    纯只读、确定性、零 IO/时间/随机；任何阻断抛稳定 commerce-ops 错误
    （``InvalidStateError`` / ``InvalidArgumentError`` /
    ``ValidationFailedError``），不回显业务正文。
    """
    if not isinstance(request, IntakeCompileRequest):
        raise _invalid("request", _REASON_REQUEST_INVALID,
                       "request must be an IntakeCompileRequest")
    _require_resolver(product_types, ProductTypeResolver, "product_types")
    _require_resolver(product_keys, ProductKeyAllocator, "product_keys")
    _require_resolver(snapshot_factory, SnapshotFactory, "snapshot_factory")

    session = request.session
    proposal = _require_review_session(session, request.warnings_confirmed)
    definition = _resolve_definition(
        product_types, proposal.product_type_key, proposal.adapter_version)
    product_key = _resolve_product_key(
        product_keys, proposal.product_key_candidate)
    facts = _media_fact_index(request.media_facts)
    _check_bound_media(proposal, facts)
    style_rows, variant_rows = _identity_rows(
        request.identity_plan, proposal)

    product_doc = _build_product_document(
        proposal=proposal,
        product_key=product_key,
        identity_plan=request.identity_plan,
        style_rows=style_rows,
        variant_rows=variant_rows,
        facts=facts,
    )
    product = _parse_product(product_doc)
    evidence = _build_media_evidence(proposal, product, facts)
    _validate_product(product, definition, evidence)

    sku_request = _build_sku_request(
        proposal=proposal,
        product=product,
        definition=definition,
        style_rows=style_rows,
        variant_rows=variant_rows,
    )
    snapshot = _make_snapshot(snapshot_factory, product,
                              request.identity_plan.revision_id)
    apply_request = ProductApplyRequest(
        mutation_id=request.mutation_id,
        context=request.context,
        product=product,
        snapshot=snapshot,
        sku_request=sku_request,
        change_reason=request.change_reason,
    )
    hero_intent = _build_hero_intent(
        proposal, product, facts,
        hero_version_id=request.identity_plan.hero_version_id,
        product_key=product_key,
    )
    cleanup_refs = _build_cleanup_refs(proposal)
    return PreparedIntakeApply(
        session_id=session.session_id,
        mutation_id=request.mutation_id,
        product_key=product_key,
        revision_id=request.identity_plan.revision_id,
        hero_version_id=request.identity_plan.hero_version_id,
        apply_request=apply_request,
        hero_version_intent=hero_intent,
        media_evidence=evidence,
        cleanup_refs=cleanup_refs,
    )


# ---------------------------------------------------------------------------
# 门禁（在任何 Port 写调用之前拒绝）
# ---------------------------------------------------------------------------


def _require_review_session(
    session: IntakeSession, warnings_confirmed: bool,
) -> ProposalDraft:
    """REVIEW 状态门禁 + errors/warnings 确认门禁。"""
    if session.status is not IntakeSessionStatus.REVIEW:
        raise _invalid_state("session", _REASON_REQUIRES_REVIEW,
                             "intake apply requires a REVIEW session")
    proposal = session.proposal
    if proposal is None:
        raise _invalid_state("proposal", _REASON_MISSING_PROPOSAL,
                             "a REVIEW session must carry a proposal")
    if session.source_revision_id is not None:
        raise _invalid_state("source_revision_id",
                             _REASON_SOURCE_REVISION_NOT_ALLOWED,
                             "a first product apply for a new product must "
                             "not carry a source revision")
    if proposal.errors:
        raise _invalid_state("proposal", _REASON_PROPOSAL_HAS_ERRORS,
                             "the proposal still has unresolved errors")
    if proposal.warnings and not warnings_confirmed:
        raise _invalid_state("warnings_confirmed",
                             _REASON_WARNINGS_NOT_CONFIRMED,
                             "proposal warnings must be explicitly confirmed")
    return proposal


def _require_resolver(value: object, protocol: type, field: str) -> None:
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       f"{field} must satisfy the injected protocol")


def _resolve_definition(
    product_types: object, product_type_key: str, adapter_version: str,
) -> ProductTypeDefinition:
    """Product Type Registry 精确命中（不自动回退其它版本）。

    注入方抛出的任何异常正文都不回显：product-core 的 ``InvalidArgumentError``
    （如 ``not_registered``）映射为稳定 ``product_type_not_registered``；其余异常
    统一映射为 ``dependency_invalid``。返回值必须为 **exact ``ProductTypeDefinition``**
    （拒绝子类/任意对象），否则 fail-closed。
    """
    try:
        resolved = product_types.require(product_type_key, adapter_version)  # type: ignore[attr-defined]
    except CoreInvalidArgumentError:
        # 只暴露静态 reason；不把注入方 details.reason / message 动态回显。
        raise InvalidArgumentError(
            "product type version is not registered",
            details={"field": "product_type_key",
                     "reason": _REASON_PRODUCT_TYPE_NOT_REGISTERED},
        ) from None
    except Exception:
        raise _invalid("product_types", _REASON_DEPENDENCY_INVALID,
                       "product type resolution failed") from None
    if type(resolved) is not ProductTypeDefinition:
        raise _invalid("product_types", _REASON_PRODUCT_TYPE_INVALID_RESULT,
                       "product_types must return an exact "
                       "ProductTypeDefinition") from None
    return resolved


def _resolve_product_key(
    product_keys: object, candidate: str,
) -> str:
    """key allocator 解析正式 product_key（小写 ASCII kebab-case）。

    注入 allocator 抛出的异常正文不回显，统一映射为稳定 ``dependency_invalid``。
    """
    try:
        resolved = product_keys.resolve(candidate)  # type: ignore[attr-defined]
    except Exception:
        raise _invalid("product_keys", _REASON_DEPENDENCY_INVALID,
                       "the injected product key allocator failed") from None
    if not isinstance(resolved, str) \
            or len(resolved) > 200 \
            or _KEBAB_TOKEN_RE.fullmatch(resolved) is None:
        raise _invalid("product_key", _REASON_PRODUCT_KEY_INVALID,
                       "the product key allocator must return a lowercase "
                       "ASCII kebab-case product_key")
    return resolved


# ---------------------------------------------------------------------------
# 媒体事实表
# ---------------------------------------------------------------------------


def _media_fact_index(
    media_facts: tuple[MediaFact, ...],
) -> dict[str, MediaFact]:
    """media_id → MediaFact；重复 media_id fail-closed（不猜测）。"""
    index: dict[str, MediaFact] = {}
    for fact in media_facts:
        if fact.media_id in index:
            raise _invalid("media_facts", _REASON_MEDIA_DUPLICATE_ID,
                           "media facts must not repeat a media id")
        index[fact.media_id] = fact
    return index


def _check_bound_media(
    proposal: ProposalDraft, facts: Mapping[str, MediaFact],
) -> None:
    """每个被绑定的媒体 ID（hero/detail）必须在事实表唯一解析。"""
    for style in proposal.styles:
        for variant in style.variants:
            for media_id in (*variant.hero_media_ids,
                             *variant.detail_media_ids):
                if media_id not in facts:
                    raise _invalid("media_facts", _REASON_MEDIA_UNRESOLVED_ID,
                                   "a bound media id has no sanitized media "
                                   "fact")


# ---------------------------------------------------------------------------
# 身份映射
# ---------------------------------------------------------------------------


def _identity_rows(
    identity_plan: IntakeIdentityPlan, proposal: ProposalDraft,
) -> tuple[dict[str, StyleIdentity], dict[str, VariantIdentity]]:
    """draft id → 映射行；与 Proposal 的 Style/Variant 双向一一覆盖。

    覆盖不到或多余的行 fail-closed（AI 临时 ID 只作为映射键）。
    """
    style_by_id = {row.draft_style_id: row for row in identity_plan.styles}
    variant_by_id = {row.draft_variant_id: row for row in identity_plan.variants}
    if len(style_by_id) != len(identity_plan.styles):
        raise _invalid("identity_plan", _REASON_IDENTITY_DUPLICATE,
                       "identity plan styles must not repeat a draft style id")
    if len(variant_by_id) != len(identity_plan.variants):
        raise _invalid("identity_plan", _REASON_IDENTITY_DUPLICATE,
                       "identity plan variants must not repeat a draft "
                       "variant id")
    draft_styles = {style.style_id for style in proposal.styles}
    draft_variants: set[str] = set()
    for style in proposal.styles:
        for variant in style.variants:
            draft_variants.add(variant.variant_id)
    if set(style_by_id) != draft_styles:
        raise _invalid("identity_plan", _REASON_IDENTITY_MISSING,
                       "identity plan styles must cover the proposal styles "
                       "one-to-one")
    if set(variant_by_id) != draft_variants:
        raise _invalid("identity_plan", _REASON_IDENTITY_MISSING,
                       "identity plan variants must cover the proposal "
                       "variants one-to-one")
    return style_by_id, variant_by_id


# ---------------------------------------------------------------------------
# canonical product dict（构造后经 product-core 公开 parser 严格解析）
# ---------------------------------------------------------------------------


def _formal_text_doc(value: str) -> dict[str, str]:
    return {"locale": "es-CL", "value": value}


def _field_value_docs(fields: Iterable[ProposalField]) -> dict[str, object]:
    """容器字段 → {field_key: canonical FieldValue 文档}。

    ``ProposalField.value_json`` 已被 S3-03A 冻结为 canonical JSON object 文本；
    本层把它**原样**解释为 product-core canonical FieldValue 文档并解包成
    dict（不复制 product-core parser；形状/值语义由 ``product_from_dict``
    严格校验）。
    """
    result: dict[str, object] = {}
    for field in fields:
        try:
            doc = json.loads(field.value_json)
        except json.JSONDecodeError:
            raise _invalid("fields", _REASON_PRODUCT_DOCUMENT_INVALID,
                           "a field value document is not valid JSON") from None
        result[field.field_key] = doc
    return result


def _build_product_document(
    *,
    proposal: ProposalDraft,
    product_key: str,
    identity_plan: IntakeIdentityPlan,
    style_rows: Mapping[str, StyleIdentity],
    variant_rows: Mapping[str, VariantIdentity],
    facts: Mapping[str, MediaFact],
) -> dict[str, object]:
    """由审核稿 + 显式身份计划 + 媒体事实装配完整 canonical core.v2 product dict。

    Style/Variant 顺序 = 审核稿顺序（用户审核顺序）；fields 键序由 parser
    规范。正式 ID/key 全部来自显式计划；AI 临时 ID 只在装配期作映射键。
    """
    styles_doc: list[dict[str, object]] = []
    for style in proposal.styles:
        style_row = style_rows[style.style_id]
        variants_doc: list[dict[str, object]] = []
        for variant in style.variants:
            variant_row = variant_rows[variant.variant_id]
            detail_refs_doc: list[dict[str, object]] = []
            for media_id in variant.detail_media_ids:
                fact = facts[media_id]
                detail_refs_doc.append(
                    {"sha256": fact.sha256, "filename": fact.filename})
            color_doc: str | None = None
            if variant.color_dimension is not None \
                    and variant.color_dimension.current is not None:
                color_doc = variant.color_dimension.current.code
            size_doc: str | None = None
            if variant.size_dimension is not None \
                    and variant.size_dimension.current is not None:
                size_doc = variant.size_dimension.current.code
            variants_doc.append({
                "variant_id": variant_row.variant_id,
                "variant_key": variant_row.variant_key,
                "legacy_key": False,
                "status": "active",
                "dimensions": {"color": color_doc, "size": size_doc},
                "sku": None,
                "fields": _field_value_docs(variant.fields),
                "detail_media_refs": detail_refs_doc,
            })
        styles_doc.append({
            "style_id": style_row.style_id,
            "style_key": style_row.style_key,
            "name": _formal_text_doc(style.name_es),
            "status": "active",
            "fields": _field_value_docs(style.fields),
            "variants": variants_doc,
        })
    return {
        "product_id": identity_plan.product_id,
        "product_key": product_key,
        "legacy_key": False,
        "product_type_key": proposal.product_type_key,
        "adapter_version": proposal.adapter_version,
        "name": _formal_text_doc(proposal.name_es),
        "status": "active",
        "fields": _field_value_docs(proposal.product_fields),
        "styles": styles_doc,
        "supplementary_facts": [],
    }


def _parse_product(document: Mapping[str, object]) -> Product:
    """product-core 公开严格 parser；任何解析失败 fail-closed（稳定 issue）。"""
    try:
        return product_from_dict(document)
    except CoreValidationFailedError as exc:
        raise InvalidArgumentError(
            "the compiled product document is invalid",
            details={
                "field": "product",
                "reason": _REASON_PRODUCT_DOCUMENT_INVALID,
                "issues": [
                    {"field": issue.field, "code": issue.code,
                     "message": issue.message}
                    for issue in exc.issues
                ],
            },
        ) from None
    except CoreInvalidArgumentError as exc:
        raise InvalidArgumentError(
            "the compiled product document is invalid",
            details={
                "field": exc.field or "product",
                "reason": _REASON_PRODUCT_DOCUMENT_INVALID,
                "issue_code": exc.details.get("reason", "invalid_value"),
            },
        ) from None


# ---------------------------------------------------------------------------
# 媒体证据 + ProductValidator 全量校验
# ---------------------------------------------------------------------------


def _build_media_evidence(
    proposal: ProposalDraft, product: Product, facts: Mapping[str, MediaFact],
) -> ProductMediaEvidence:
    """按解析后 Product（与审核稿同序）生成脱敏媒体证据。

    ``images`` 按 (variant_id, sha256) 去重（避免 Validator 误报重复证据）；
    hero 指派每活动 Variant 一条，且 hero sha 同时进入 evidence.images 以覆盖
    Validator 的 ``covered_pairs`` 检查。媒体 ID 全部经事实表映射；MediaRef
    filename 只使用脱敏 basename。Variant/hero 顺序确定性 = Product 顺序。
    """
    hero_items: list[HeroImageEvidence] = []
    image_items: list[ImageEvidence] = []
    seen_pairs: set[tuple[str, str]] = set()

    def add_image(variant_id: str, fact: MediaFact) -> None:
        pair = (variant_id, fact.sha256)
        if pair in seen_pairs:
            return
        seen_pairs.add(pair)
        if fact.decode_failed:
            image_items.append(ImageEvidence(
                variant_id=variant_id, sha256=fact.sha256,
                decode_failed=True))
            return
        image_items.append(ImageEvidence(
            variant_id=variant_id,
            sha256=fact.sha256,
            image_format=fact.image_format,
            width=fact.width,
            height=fact.height,
        ))

    if len(proposal.styles) != len(product.styles):
        raise _invalid("product", _REASON_MEDIA_EVIDENCE_INVALID,
                       "compiled product lost the proposal style order")
    # Product 与审核稿按同一次装配同序；正式 id 与临时 id 不同，只能按序对齐。
    for style_index, style in enumerate(product.styles):
        draft_style = proposal.styles[style_index]
        if len(draft_style.variants) != len(style.variants):
            raise _invalid("product", _REASON_MEDIA_EVIDENCE_INVALID,
                           "compiled product lost the proposal variant order")
        for variant_index, variant in enumerate(style.variants):
            draft_variant = draft_style.variants[variant_index]
            for media_id in draft_variant.hero_media_ids:
                fact = facts[media_id]
                hero_items.append(HeroImageEvidence(
                    variant_id=variant.variant_id, sha256=fact.sha256))
                add_image(variant.variant_id, fact)
            for media_id in draft_variant.detail_media_ids:
                add_image(variant.variant_id, facts[media_id])
    return ProductMediaEvidence(hero_images=hero_items, images=image_items)


def _validate_product(
    product: Product, definition: ProductTypeDefinition,
    media_evidence: ProductMediaEvidence,
) -> None:
    """ProductValidator 全量校验；有 issue 即以稳定 ``ValidationFailedError`` 阻断。"""
    result = ProductValidator().validate(product, definition, media_evidence)
    if result.ok:
        return
    raise ValidationFailedError(
        "the compiled product does not satisfy the product type",
        issues=[
            FieldIssue(field=issue.field, code=issue.code,
                       message=issue.message)
            for issue in result.issues
        ],
    )


# ---------------------------------------------------------------------------
# SKU 请求（只分配身份；无库存/价格/成本/发布）
# ---------------------------------------------------------------------------


def _build_sku_request(
    *,
    proposal: ProposalDraft,
    product: Product,
    definition: ProductTypeDefinition,
    style_rows: Mapping[str, object],
    variant_rows: Mapping[str, object],
) -> SkuAllocationRequest:
    """构建覆盖全量活动 Variant 的 SkuAllocationRequest（不生成 internal_sku）。

    basis 事实 = 解析后 Product 的 canonical 身份维度值；特征代码 = 显式映射
    （成对约束由 ``SkuGenerationBasis`` 构造强制，破坏即抛稳定错误）。默认 Style
    （core ``DEFAULT_KEY``）在 SKU basis 中翻译为 S2-02A 默认 Style 事实键
    ``default``（``style_code=None``，Style 段从 SKU 省略）——显式常量映射，
    不改写 Product 的 style_key。
    """
    variant_items: list[SkuVariantRequest] = []
    for style_index, style in enumerate(product.styles):
        draft_style = proposal.styles[style_index]
        style_row = style_rows[draft_style.style_id]
        for variant_index, variant in enumerate(style.variants):
            draft_variant = draft_style.variants[variant_index]
            variant_row = variant_rows[draft_variant.variant_id]
            if style.style_key == DEFAULT_KEY:
                # 默认 Style 从 SKU 省略 Style 段（style_code=None），但 color/size
                # 维度事实与已确认代码仍必须随 basis 保留（成对规则由构造器强制）。
                basis = SkuGenerationBasis(
                    style_key=DEFAULT_STYLE_KEY,
                    color=variant.dimensions.color,
                    color_code=variant_row.color_code,  # type: ignore[attr-defined]
                    size=variant.dimensions.size,
                    size_code=variant_row.size_code,  # type: ignore[attr-defined]
                )
            else:
                basis = SkuGenerationBasis(
                    style_key=style.style_key,
                    style_code=style_row.style_code,  # type: ignore[attr-defined]
                    color=variant.dimensions.color,
                    color_code=variant_row.color_code,  # type: ignore[attr-defined]
                    size=variant.dimensions.size,
                    size_code=variant_row.size_code,  # type: ignore[attr-defined]
                )
            variant_items.append(SkuVariantRequest(
                variant_id=variant.variant_id,
                variant_key=variant.variant_key,
                basis=basis,
                variant_legacy_key=False,
            ))
    try:
        return SkuAllocationRequest(
            product_id=product.product_id,
            product_key=product.product_key,
            product_type_key=product.product_type_key,
            category_code=definition.sku_category_code,
            variants=variant_items,
            product_legacy_key=False,
        )
    except InvalidArgumentError:
        raise _invalid("sku_request", _REASON_SKU_REQUEST_INVALID,
                       "the sku allocation request is inconsistent with the "
                       "compiled product") from None


# ---------------------------------------------------------------------------
# Revision 快照（经注入 codec 工厂；不复制 revision codec）
# ---------------------------------------------------------------------------


def _make_snapshot(
    snapshot_factory: object, product: Product, revision_id: str,
) -> RevisionSnapshot:
    """经注入工厂生成 RevisionSnapshot；工厂违约/抛错一律稳定 fail-closed。

    注入方是第三方边界：其抛出的任何异常正文（可能含业务内容）都**不**回显，
    统一转为固定 ``snapshot_factory_invalid``；返回类型必须为 ``RevisionSnapshot``。
    """
    try:
        snapshot = snapshot_factory(product, revision_id)  # type: ignore[call-arg]
    except Exception:
        raise _invalid("snapshot_factory", _REASON_SNAPSHOT_FACTORY_INVALID,
                       "the injected snapshot factory failed") from None
    if not isinstance(snapshot, RevisionSnapshot):
        raise _invalid("snapshot", _REASON_SNAPSHOT_FACTORY_INVALID,
                       "the snapshot factory must return a RevisionSnapshot")
    return snapshot


# ---------------------------------------------------------------------------
# Hero intent / cleanup refs
# ---------------------------------------------------------------------------


def _build_hero_intent(
    proposal: ProposalDraft, product: Product, facts: Mapping[str, MediaFact],
    *, hero_version_id: str, product_key: str,
) -> InitialHeroVersionIntent:
    """每个活动 Variant 恰好一条内容寻址 hero 绑定（自包含正式身份 + 审核稿命名）。

    ``hero_version_id`` / ``product_key`` 只来自 ``IntakeIdentityPlan``（编译不
    生成正式身份）；``version_name`` 来自审核稿并在意图构造时执行 V2 10.3 名称
    规则（失败抛稳定错误，不回显名称）。

    ProductValidator 已保证每活动 Variant 恰一条 hero 证据；此处按 Product
    遍历顺序装配正式 variant_id + sha256 绑定。
    """
    bindings: list[HeroVersionBinding] = []
    if len(proposal.styles) != len(product.styles):
        raise _invalid("media", _REASON_HERO_INTENT_INVALID,
                       "compiled product lost the proposal style order")
    # Product 与审核稿按同一次装配同序；正式 id 与临时 id 不同，只能按序对齐。
    for style_index, style in enumerate(product.styles):
        draft_style = proposal.styles[style_index]
        if len(draft_style.variants) != len(style.variants):
            raise _invalid("media", _REASON_HERO_INTENT_INVALID,
                           "compiled product lost the proposal variant order")
        for variant_index, variant in enumerate(style.variants):
            draft_variant = draft_style.variants[variant_index]
            if len(draft_variant.hero_media_ids) != 1:
                raise _invalid("media", _REASON_HERO_INTENT_INVALID,
                               "every active variant must have exactly one "
                               "hero image")
            bindings.append(HeroVersionBinding(
                variant_id=variant.variant_id,
                sha256=facts[draft_variant.hero_media_ids[0]].sha256,
            ))
    version_name = proposal.initial_hero_version_name
    return InitialHeroVersionIntent(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,
        bindings=bindings,
    )


def _build_cleanup_refs(proposal: ProposalDraft) -> tuple[CleanupRef, ...]:
    """成功清理引用：审核稿出现过的全部临时媒体 ID（保序去重）。

    S3-03D 在正式数据 durable 后把这些媒体 id 映射到临时资料并 best-effort
    清理；失败不清理。
    """
    refs: list[CleanupRef] = []
    seen: set[str] = set()
    for style in proposal.styles:
        for variant in style.variants:
            for media_id in (*variant.hero_media_ids,
                             *variant.detail_media_ids):
                if media_id not in seen:
                    seen.add(media_id)
                    refs.append(CleanupRef(kind="media", ref=media_id))
    for media_id in proposal.unused_media_ids:
        if media_id not in seen:
            seen.add(media_id)
            refs.append(CleanupRef(kind="media", ref=media_id))
    return tuple(refs)


def _active_variant_ids(product: Product) -> frozenset[str]:
    from core.v2 import ItemStatus
    active: set[str] = set()
    for style in product.styles:
        for variant in style.variants:
            if variant.status is ItemStatus.ACTIVE \
                    and style.status is ItemStatus.ACTIVE:
                active.add(variant.variant_id)
    return frozenset(active)


__all__ = [
    # 稳定 reason（供调用方/测试引用）
    "MediaFact",
    "StyleIdentity",
    "VariantIdentity",
    "IntakeIdentityPlan",
    "IntakeCompileRequest",
    # 注入确定性 Port
    "ProductTypeResolver",
    "ProductKeyAllocator",
    "SnapshotFactory",
    # 编译输出
    "CleanupRef",
    "HeroVersionBinding",
    "InitialHeroVersionIntent",
    "PreparedIntakeApply",
    # 主入口
    "compile_intake_apply",
]
