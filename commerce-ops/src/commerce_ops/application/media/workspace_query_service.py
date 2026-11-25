"""``commerce_ops.application.media.workspace_query_service``：媒体工作区只读查询
服务（S4-02H1，纯 Application，只读、零写入）。

为中文图片管理页提供**只读媒体工作区查询**：一次 ``query(product_key, context)``
返回该 Product **最新 Revision** 的安全公开摘要 —— 商品级 Revision 概览
（revision_id / revision_number / product_key / product_name /
product_status / product_type_key）、款式与变体身份（style_id/style_key/name/
status、variant_id/variant_key/status、非空 color/size 维度、可空
``internal_sku``）以及各 Variant 的**有序详情图引用**（只含 sha256 + 可空
filename，顺序 = Product 原顺序）。

读取链路（只读、确定性、fail-closed）：

- 构造注入 ``RevisionMetadataRepository``（只调用其 ``latest``）与最小
  ``ProductRevisionReader``（按 ``(product_key, revision_id)`` 严格读取
  ``core.v2 Product``；签名与 ``ProductCoreRevisionAdapter.get`` 对齐，组合根
  可直接注入该适配器）；**本服务不读取环境/路径、不写任何存储**。
- ``query(product_key, context)`` 先校验 ``ExecutionContext`` 与
  ``Capability.READ``（授权先于任何 IO），再调用 ``latest`` **一次**；latest
  缺失（该 Product 无任何修订 = 不存在）返回稳定 ``NotFoundError``
  （``product_missing``）。
- latest 存在时先核验 ``metadata.product_key`` 与请求一致，再**只**用
  ``metadata.revision_id`` 经注入 reader 严格读取 Product；reader 返回 None
  （权威 Revision 缺失）、坏类型或解码 Product 的 ``product_key`` 与元数据
  不一致（身份漂移）一律 fail-closed 抛稳定 ``InvalidStateError``，**绝不**
  伪装成「Product 不存在」或继续用漂移行读 Product。
- 解码后做严格结构投影：保留 ``core.v2`` styles / variants /
  ``detail_media_refs`` 的**权威顺序**；计数（style_count / variant_count /
  active_variant_count）由**同一已解码 Product** 严格派生；
  ``active_variant_count`` 与既有 ``HeroProductContext.active_variant_ids`` 同
  义 —— 只统计 Style 与 Variant 均为 ``ItemStatus.ACTIVE`` 的「有效活动」
  Variant（归档 Style 的子项被父级遮蔽）。重复 style_id / variant_id、坏状态 /
  坏名字 / 坏 MediaRef / 结构违约一律 fail-closed，**不**静默跳过、去重、排序
  或修复。

公开投影 DTO（不可变、JSON 安全、``repr`` 恒为 ``<redacted>``）：

- 顶层 ``MediaWorkspaceView``：product_key、product_name、product_status、
  product_type_key、revision_id、revision_number、style_count、
  variant_count、active_variant_count、styles、``product_facts``（从已解析
  ``Product.fields`` 提取的安全文本事实：``field_key → 展示文本``，确定性升序，
  只含 ``FieldState.VALUE`` 且可确定性展示的值；供渠道内容预填消费）。
- ``MediaWorkspaceStyleView``：style_id / style_key / name / status / variants。
- ``MediaWorkspaceVariantView``：variant_id / variant_key / status / dimensions
  （只含非空 color/size，color → size 固定顺序）/ internal_sku（可空）/
  detail_media（Product 原顺序）。
- ``MediaWorkspaceMediaView``：detail 图单项，只含 sha256（小写 64 位十六进
  制）与可空 filename。
- **不含** 绝对路径、bytes、style/variant 字段正文、``SupplementalFact``、actor、
  Repository、渠道概念、SKU basis、时间或任何非公开内部结构（``product_facts``
  只含已解析 product 级事实的文本展示，不含路径/结构值/codec 正文）。

依赖纪律（与 ``application.media.detail_service`` 同层）：

- 本模块只导入 Python 标准库 + product-core ``core.v2``（领域模型，只读）+
  ``application.contracts``（含 ``_tokens`` 内部清洗）；**不导入**
  infrastructure / adapters / web / cli / worker / sqlite / files / 路径 /
  环境变量 / 网络库。
- 错误全部为既有稳定 ``CommerceOpsError``：message 静态文本、details 只含固定
  field + reason，公开输出（str/to_public/repr）**不回显**非法 product_key /
  revision_id / style_id / variant_id / sha / filename / 底层异常文本；
  依赖抛出的既有稳定 ``CommerceOpsError`` 原样透传，其余异常（含 product-core
  DomainError 与原始运行时错误）统一转为固定稳定 ``InvalidStateError``（原异常
  经 ``__cause__`` 保留给受控日志）。

本服务无任何写方法，不读时钟、不生成 ID / 时间。
"""

from __future__ import annotations

from core.v2.media_identity import media_group_id

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

from core.v2 import (
    DecimalValue,
    DurationValue,
    EnumValue,
    FieldState,
    FieldValue,
    FormalText,
    IdentifierValue,
    ItemStatus,
    MeasurementValue,
    MediaRef,
    MultiEnumValue,
    Product,
    ProductStatus,
    RangeValue,
    SkuRef,
    Style,
    Variant,
    VariantDims,
)

from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    RevisionMetadata,
    RevisionMetadataRepository,
)
from commerce_ops.application.contracts._tokens import clean_required_token

__all__ = [
    "MediaWorkspaceMediaView",
    "MediaWorkspaceQueryService",
    "MediaWorkspaceStyleView",
    "MediaWorkspaceVariantView",
    "MediaWorkspaceView",
    "ProductRevisionReader",
]


# ---------------------------------------------------------------------------
# 冻结常量 / 稳定 reason / 静态 message（追加须 Codex 审核；不回显输入正文）
# ---------------------------------------------------------------------------

#: 命令/context/依赖/返回在构造期或调用期形状违约。
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
#: 缺少 read 能力（查询唯一授权基础）。
_REASON_READ_REQUIRED: Final[str] = "read_required"
#: 注入依赖在构造期不满足合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: Product 无任何修订（不存在）。
_REASON_PRODUCT_MISSING: Final[str] = "product_missing"
#: latest 返回类型违约（非 RevisionMetadata）。
_REASON_METADATA_INVALID: Final[str] = "metadata_invalid"
#: metadata.product_key / 解码 Product.product_key 与预期身份不一致（漂移）。
_REASON_PRODUCT_KEY_MISMATCH: Final[str] = "product_key_mismatch"
#: latest 存在但权威 Product Revision 缺失（reader 返回 None）。
_REASON_REVISION_MISSING: Final[str] = "revision_missing"
#: reader 返回类型违约（非 core.v2 Product）。
_REASON_PRODUCT_INVALID: Final[str] = "product_invalid"
#: 解码 Product 内部结构违约（子对象类型/集合违约）。
_REASON_INVALID_STRUCTURE: Final[str] = "invalid_structure"
#: 解码 Product 出现重复 style_id。
_REASON_DUPLICATE_STYLE_ID: Final[str] = "duplicate_style_id"
#: 解码 Product 出现重复 variant_id。
_REASON_DUPLICATE_VARIANT_ID: Final[str] = "duplicate_variant_id"
#: 解码 Product 的状态不是 ProductStatus/ItemStatus 成员。
_REASON_INVALID_STATUS: Final[str] = "invalid_status"
#: 依赖调用抛出的非稳定异常（原异常经 __cause__ 保留给受控日志）。
_REASON_DEPENDENCY_FAILURE: Final[str] = "dependency_failure"
#: 公开投影值形状违约（视图构造/内容不一致）。
_REASON_VIEW_INVALID: Final[str] = "view_invalid"

#: sha256：64 位小写十六进制（与统一内容寻址 MediaBlob 引用一致）。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

#: 名字文本最大长度（与 core.v2 FormalText 上限一致，防伪造超长输入）。
_TEXT_MAX: Final[int] = 20000

#: 商品事实（product_facts）单值最大长度（渠道属性值上限内；超出 skip，不截断）。
_FACT_TEXT_MAX: Final[int] = 2000
#: 商品事实 field_key 受控形态（core.v2 合同：lowercase snake_case token）。
_FACT_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: 商品事实文本中的空白字符（含换行/制表）：归一为单个普通空格（不丢描述）。
_FACT_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"[\s\u00a0]+")
#: 商品事实文本中的**其它**控制字符（空字符/退格/垂直制表等）：拒绝该事实。
_FACT_OTHER_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")

#: ProductStatus / ItemStatus 公开值的稳定字面量（View 校验用固定集合）。
_PRODUCT_STATUS_VALUES: Final[frozenset[str]] = frozenset(
    member.value for member in ProductStatus)
_ITEM_STATUS_VALUES: Final[frozenset[str]] = frozenset(
    member.value for member in ItemStatus)

#: 固定公开 message（不含任何用户输入/内容；保持稳定便于消费方匹配）。
_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_READ_CAPABILITY: Final[str] = "actor lacks the read capability"
_MSG_PRODUCT_MISSING: Final[str] = "the requested product does not exist"
_MSG_METADATA_TYPE: Final[str] = \
    "the revision metadata repository returned an invalid value"
_MSG_METADATA_MISMATCH: Final[str] = \
    "the latest revision metadata does not match the requested product"
_MSG_REVISION_MISSING: Final[str] = \
    "the authoritative product revision is missing for the latest metadata"
_MSG_PRODUCT_TYPE: Final[str] = \
    "the product revision reader returned an invalid value"
_MSG_PRODUCT_DRIFT: Final[str] = \
    "the decoded product identity does not match its revision metadata"
_MSG_STRUCTURE: Final[str] = "the decoded product structure is invalid"
_MSG_DUPLICATE_STYLE: Final[str] = \
    "the decoded product contains duplicate style identifiers"
_MSG_DUPLICATE_VARIANT: Final[str] = \
    "the decoded product contains duplicate variant identifiers"
_MSG_STATUS: Final[str] = "the decoded product contains an invalid status"
_MSG_DEPENDENCY_FAILURE: Final[str] = "the media workspace query dependency failed"
_MSG_VIEW_INVALID: Final[str] = \
    "the media workspace public projection is invalid"
_MSG_DIMENSIONS_INVALID: Final[str] = \
    "variant dimensions must map color/size to non-empty tokens"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field,
                                                  "reason": reason})


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖违约/身份漂移；details 只含固定 field+reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(
            field, _REASON_DEPENDENCY_INVALID,
            f"the media workspace query service requires a {field} dependency")


def _measure_text(amount: object, unit_code: object) -> str:
    """数值（DecimalValue）+ 可选单位 → 展示文本（单位缺失时只输出数值；不伪造单位）。"""
    amount_text = str(amount.value) if isinstance(amount, DecimalValue) else str(amount)
    if isinstance(unit_code, str) and unit_code.strip():
        return f"{amount_text} {unit_code.strip()}"
    return amount_text


def _normalize_fact_text(text: object) -> str:
    """商品事实展示文本归一：空白（含换行/制表）折叠为单个空格；拒绝其它控制字符。

    保留整段文本（如商品描述）而不因换行被丢弃；空值/超长/剩余控制字符一律返回
    空串（调用方 skip 该事实，绝不截断或伪造）。
    """
    if not isinstance(text, str):
        return ""
    normalized = _FACT_WHITESPACE_RE.sub(" ", text).strip()
    if not normalized or _FACT_OTHER_CONTROL_RE.search(normalized) is not None:
        return ""
    if len(normalized) > _FACT_TEXT_MAX:
        return ""
    return normalized


def _enum_label(item: EnumValue) -> str:
    """EnumValue → 展示标签（label_es 为 FormalText；无标签回退 code）。"""
    label = item.label_es
    if isinstance(label, FormalText):
        return label.value
    if isinstance(label, str):
        return label
    return item.code if isinstance(item.code, str) else ""


def _fact_value_text(value: object) -> str:
    """把已解析 ``FieldValue.value`` 渲染为**安全展示文本**（不支持类型返回空串）。

    只做确定性渲染，不做翻译/推断/本地化；控制字符/空值/超长值一律返回空串
    （调用方 skip 该事实，绝不截断或伪造）。
    """
    if isinstance(value, FormalText):
        text = value.value
    elif isinstance(value, IdentifierValue):
        text = value.value
    elif isinstance(value, EnumValue):
        text = _enum_label(value)
    elif isinstance(value, MultiEnumValue):
        text = "、".join(_enum_label(item) for item in value.items)
    elif isinstance(value, DecimalValue):
        text = str(value.value)
    elif isinstance(value, MeasurementValue):
        text = _measure_text(value.amount, value.unit_code)
    elif isinstance(value, DurationValue):
        text = _measure_text(value.amount, value.unit_code)
    elif isinstance(value, RangeValue):
        lower = _measure_text(value.minimum, value.unit_code)
        upper = _measure_text(value.maximum, value.unit_code)
        text = f"{lower} - {upper}"
    else:
        return ""
    return _normalize_fact_text(text)


def _product_facts(product: Product) -> tuple[tuple[str, str], ...]:
    """从已解析 ``Product.fields`` 提取**安全文本商品事实**（确定性、只读）。

    - 只取 product 级字段（不含 style/variant 字段与 ``supplementary_facts``）；
    - 只取 ``FieldState.VALUE``（unset/inherit/not_applicable 一律跳过）；
    - 只渲染可确定性展示的值类型（文本/标识/枚举/数值/测量/区间）；未知类型、
      控制字符、空值、超长值一律跳过（绝不伪造或截断）；
    - ``field_key`` 必须是受控 lowercase snake_case token，否则跳过；
    - 按 field_key 升序返回不可变键值对（渠道内容预填直接消费）。
    """
    fields = getattr(product, "fields", None)
    if not isinstance(fields, Mapping):
        raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
    pairs: list[tuple[str, str]] = []
    for key, field_value in fields.items():
        if not isinstance(key, str) or _FACT_KEY_RE.fullmatch(key) is None:
            continue
        if not isinstance(field_value, FieldValue):
            continue
        if field_value.state is not FieldState.VALUE:
            continue
        text = _fact_value_text(field_value.value)
        if text:
            pairs.append((key, text))
    pairs.sort(key=lambda item: item[0])
    return tuple(pairs)


# ---------------------------------------------------------------------------
# 最小注入 Port（runtime_checkable；组合根注入结构 conform 的真实对象）
# ---------------------------------------------------------------------------


@runtime_checkable
class ProductRevisionReader(Protocol):
    """最小 Product Revision 只读 reader Port（组合根注入）。

    ``get`` 签名与 ``ProductCoreRevisionAdapter.get`` 对齐：按
    ``(product_key, revision_id)`` 返回严格解码的 ``core.v2 Product``；不存在
    返回 None，损坏/身份违约由实现 fail-closed（本服务仍复核返回值类型与
    ``product_key`` 身份）。只读、无写入；本服务不导入具体实现。
    """

    def get(self, product_key: str, revision_id: str) -> Product | None:
        """读取指定 Revision 的严格 Product；不存在返回 None。"""


# ---------------------------------------------------------------------------
# 不可变公开投影 DTO（JSON 安全；构造即校验；repr 恒为 <redacted>）
# ---------------------------------------------------------------------------


def _require_sha256(value: object, *, field: str = "sha256") -> str:
    """sha256：小写 64 位十六进制（稳定拒绝，不回显输入值）。"""
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise _invalid(field, _REASON_VIEW_INVALID,
                       "media sha256 must be 64 lowercase hex characters")
    return value


def _require_optional_filename(value: object) -> str | None:
    """可空 plain basename：None 或非空无路径分隔符/控制字符的 basename。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid("filename", _REASON_VIEW_INVALID,
                       "media filename must be a string or null")
    stripped = value.strip()
    if not stripped:
        raise _invalid("filename", _REASON_VIEW_INVALID,
                       "media filename must not be empty")
    if "/" in stripped or "\\" in stripped:
        raise _invalid("filename", _REASON_VIEW_INVALID,
                       "media filename must not contain path separators")
    for ch in stripped:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise _invalid("filename", _REASON_VIEW_INVALID,
                           "media filename must not contain control characters")
    if len(stripped) > 255:
        raise _invalid("filename", _REASON_VIEW_INVALID,
                       "media filename is too long")
    return stripped


def _require_text(value: object, *, field: str) -> str:
    """必填正式文本（商品/款式名）：非空字符串，无控制字符（保留换行段）。"""
    if not isinstance(value, str):
        raise _invalid(field, _REASON_VIEW_INVALID,
                       f"{field} must be a string")
    if not value.strip():
        raise _invalid(field, _REASON_VIEW_INVALID,
                       f"{field} must not be empty")
    for ch in value:
        if (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in "\t\n\r":
            raise _invalid(field, _REASON_VIEW_INVALID,
                           f"{field} must not contain control characters")
    if len(value) > _TEXT_MAX:
        raise _invalid(field, _REASON_VIEW_INVALID,
                       f"{field} is too long")
    return value


def _require_optional_sku(value: object) -> str | None:
    """可空 internal_sku：None 或非空无控制字符字符串。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid("internal_sku", _REASON_VIEW_INVALID,
                       "internal_sku must be a string or null")
    return clean_required_token(value, field="internal_sku")


def _require_non_negative_int(value: object, *, field: str) -> int:
    """非负 int（拒绝 bool/非 int/负数，不回显输入）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, _REASON_VIEW_INVALID,
                       f"{field} must be an integer")
    if value < 0:
        raise _invalid(field, _REASON_VIEW_INVALID,
                       f"{field} must not be negative")
    return value


def _require_positive_int(value: object, *, field: str) -> int:
    """正整数（revision_number >= 1）。"""
    result = _require_non_negative_int(value, field=field)
    if result < 1:
        raise _invalid(field, _REASON_VIEW_INVALID,
                       f"{field} must be >= 1")
    return result


def _require_status(value: object, *, field: str, allowed: frozenset[str]) -> str:
    """状态公开值：必须是冻结集合内的稳定字面量。"""
    if not isinstance(value, str) or value not in allowed:
        raise _invalid(field, _REASON_VIEW_INVALID,
                       f"{field} is not a known status value")
    return value


@dataclass(frozen=True, slots=True, init=False, repr=False)
class MediaWorkspaceMediaView:
    """Variant 有序详情图单项的安全**公开投影**。

    只含内容寻址 ``sha256`` 与可空 ``filename``（plain basename）；**不含**
    路径、bytes、manifest 或 Repository。顺序由上层 Variant 视图保持，本对象
    不排序。``repr`` 恒为 ``<redacted>``；公开投影走 ``to_public()``。
    """

    sha256: str
    filename: str | None

    def __init__(
        self,
        *,
        sha256: object,
        filename: object = None,
    ) -> None:
        object.__setattr__(self, "sha256", _require_sha256(sha256))
        object.__setattr__(
            self, "filename", _require_optional_filename(filename))

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（全部字段为 JSON 安全标量）。"""
        return {
            "sha256": self.sha256,
            "filename": self.filename,
        }


@dataclass(frozen=True, slots=True, init=False, repr=False)
class MediaWorkspaceVariantView:
    """Variant 的安全**公开投影**（不可变；构造即校验）。

    ``dimensions`` 只含**非空** color/size（固定 color → size 顺序）；``status``
    为 canonical ``active``/``archived``；``internal_sku`` 可空；``detail_media``
    按 Product 原顺序排列。``repr`` 恒为 ``<redacted>``；公开投影走 ``to_public()``。
    """

    variant_id: str
    variant_key: str
    status: str
    dimensions: tuple[tuple[str, str], ...]
    internal_sku: str | None
    detail_media: tuple[MediaWorkspaceMediaView, ...]
    name: str | None
    media_group_id: str | None
    shared_detail_media: bool

    def __init__(
        self,
        *,
        variant_id: object,
        variant_key: object,
        status: object,
        dimensions: object = None,
        internal_sku: object = None,
        detail_media: object = (),
        name: object = None,
        media_group_id: str | None = None,
        shared_detail_media: bool = False,
    ) -> None:
        object.__setattr__(
            self, "variant_id",
            clean_required_token(variant_id, field="variant_id"))
        object.__setattr__(
            self, "variant_key",
            clean_required_token(variant_key, field="variant_key"))
        object.__setattr__(
            self, "status",
            _require_status(status, field="status",
                            allowed=_ITEM_STATUS_VALUES))
        if dimensions is None:
            dimensions = {}
        if not isinstance(dimensions, Mapping):
            raise _invalid("dimensions", _REASON_VIEW_INVALID,
                           _MSG_DIMENSIONS_INVALID)
        if any(key not in ("color", "size") for key in dimensions):
            raise _invalid("dimensions", _REASON_VIEW_INVALID,
                           _MSG_DIMENSIONS_INVALID)
        pairs: list[tuple[str, str]] = []
        for key in ("color", "size"):
            raw = dimensions.get(key)
            if raw is None:
                continue
            value = clean_required_token(raw, field=f"dimensions.{key}")
            pairs.append((key, value))
        object.__setattr__(self, "dimensions", tuple(pairs))
        object.__setattr__(
            self, "internal_sku", _require_optional_sku(internal_sku))
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise _invalid("name", _REASON_VIEW_INVALID, "name must be a non-empty string")
        object.__setattr__(self, "name", name.strip() if isinstance(name, str) else None)
        if not isinstance(detail_media, Sequence) \
                or isinstance(detail_media, (str, bytes)):
            raise _invalid("detail_media", _REASON_VIEW_INVALID,
                           "detail_media must be a sequence of media views")
        items = tuple(detail_media)
        for index, item in enumerate(items):
            if not isinstance(item, MediaWorkspaceMediaView):
                raise _invalid(
                    f"detail_media[{index}]", _REASON_VIEW_INVALID,
                    "detail_media must contain only media views")
        object.__setattr__(self, "detail_media", items)
        if media_group_id is not None and (not isinstance(media_group_id, str) or re.fullmatch(r"mg-[a-f0-9]{64}", media_group_id) is None):
            raise _invalid("media_group_id", _REASON_VIEW_INVALID, "invalid media group identity")
        if type(shared_detail_media) is not bool:
            raise _invalid("shared_detail_media", _REASON_VIEW_INVALID, "invalid shared media flag")
        object.__setattr__(self, "media_group_id", media_group_id)
        object.__setattr__(self, "shared_detail_media", shared_detail_media)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（JSON 安全标量；dimensions 只含非空项）。"""
        result = {
            "variant_id": self.variant_id,
            "variant_key": self.variant_key,
            "status": self.status,
            "dimensions": dict(self.dimensions),
            "internal_sku": self.internal_sku,
            "detail_media": [item.to_public() for item in self.detail_media],
        }
        if self.media_group_id is not None:
            result["media_group_id"] = self.media_group_id
            result["shared_detail_media"] = self.shared_detail_media
        if self.name is not None:
            result["name"] = self.name
        return result


@dataclass(frozen=True, slots=True, init=False, repr=False)
class MediaWorkspaceStyleView:
    """Style 的安全**公开投影**（不可变；构造即校验）。

    ``name`` 为可编辑 es-CL 正式名称正文；``status`` 为 canonical
    ``active``/``archived``；``variants`` 按 Product 原顺序排列。``repr`` 恒为
    ``<redacted>``；公开投影走 ``to_public()``。
    """

    style_id: str
    style_key: str
    name: str
    status: str
    variants: tuple[MediaWorkspaceVariantView, ...]

    def __init__(
        self,
        *,
        style_id: object,
        style_key: object,
        name: object,
        status: object,
        variants: object = (),
    ) -> None:
        object.__setattr__(
            self, "style_id",
            clean_required_token(style_id, field="style_id"))
        object.__setattr__(
            self, "style_key",
            clean_required_token(style_key, field="style_key"))
        object.__setattr__(self, "name", _require_text(name, field="name"))
        object.__setattr__(
            self, "status",
            _require_status(status, field="status",
                            allowed=_ITEM_STATUS_VALUES))
        if not isinstance(variants, Sequence) \
                or isinstance(variants, (str, bytes)):
            raise _invalid("variants", _REASON_VIEW_INVALID,
                           "variants must be a sequence of variant views")
        items = tuple(variants)
        for index, item in enumerate(items):
            if not isinstance(item, MediaWorkspaceVariantView):
                raise _invalid(
                    f"variants[{index}]", _REASON_VIEW_INVALID,
                    "variants must contain only variant views")
        object.__setattr__(self, "variants", items)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（JSON 安全标量；顺序原样透传）。"""
        return {
            "style_id": self.style_id,
            "style_key": self.style_key,
            "name": self.name,
            "status": self.status,
            "variants": [variant.to_public() for variant in self.variants],
        }


@dataclass(frozen=True, slots=True, init=False, repr=False)
class MediaWorkspaceView:
    """媒体工作区的安全**公开投影**（顶层；不可变；构造即校验）。

    冻结公开 DTO：product_key / product_name / product_status /
    product_type_key / revision_id / revision_number / style_count /
    variant_count / active_variant_count / styles / product_facts。计数必须与本视图携带的
    style/variant 内容**自洽**（构造时复核，任一不一致 fail-closed）。
    ``product_facts`` 是从已解析 ``Product.fields`` 提取的**安全文本商品事实**
    （``field_key → 展示文本``；确定性升序；不含路径/结构值/未赋值状态）。
    ``repr`` 恒为 ``<redacted>``；公开投影走 ``to_public()``。
    """

    product_key: str
    product_name: str
    product_status: str
    product_type_key: str
    revision_id: str
    revision_number: int
    style_count: int
    variant_count: int
    active_variant_count: int
    styles: tuple[MediaWorkspaceStyleView, ...]
    product_facts: tuple[tuple[str, str], ...] = ()

    def __init__(
        self,
        *,
        product_key: object,
        product_name: object,
        product_status: object,
        product_type_key: object,
        revision_id: object,
        revision_number: object,
        style_count: object,
        variant_count: object,
        active_variant_count: object,
        styles: object = (),
        product_facts: object = (),
    ) -> None:
        object.__setattr__(
            self, "product_key",
            clean_required_token(product_key, field="product_key"))
        object.__setattr__(
            self, "product_name",
            _require_text(product_name, field="product_name"))
        object.__setattr__(
            self, "product_status",
            _require_status(product_status, field="product_status",
                            allowed=_PRODUCT_STATUS_VALUES))
        object.__setattr__(
            self, "product_type_key",
            clean_required_token(product_type_key, field="product_type_key"))
        object.__setattr__(
            self, "revision_id",
            clean_required_token(revision_id, field="revision_id"))
        object.__setattr__(
            self, "revision_number",
            _require_positive_int(revision_number, field="revision_number"))
        if not isinstance(styles, Sequence) \
                or isinstance(styles, (str, bytes)):
            raise _invalid("styles", _REASON_VIEW_INVALID,
                           "styles must be a sequence of style views")
        style_items = tuple(styles)
        for index, item in enumerate(style_items):
            if not isinstance(item, MediaWorkspaceStyleView):
                raise _invalid(
                    f"styles[{index}]", _REASON_VIEW_INVALID,
                    "styles must contain only style views")
        style_count = _require_non_negative_int(style_count, field="style_count")
        variant_count = _require_non_negative_int(variant_count,
                                                  field="variant_count")
        active_variant_count = _require_non_negative_int(
            active_variant_count, field="active_variant_count")
        # 计数自洽复核：style_count = style 数；variant_count = 全部 variant 数；
        # active_variant_count = 有效活动（style 与 variant 均为 active）数。
        if style_count != len(style_items):
            raise _invalid("style_count", _REASON_VIEW_INVALID,
                           _MSG_VIEW_INVALID)
        total_variants = sum(len(style_item.variants)
                             for style_item in style_items)
        if variant_count != total_variants:
            raise _invalid("variant_count", _REASON_VIEW_INVALID,
                           _MSG_VIEW_INVALID)
        active_count = sum(
            1
            for style_item in style_items
            if style_item.status == "active"
            for variant_item in style_item.variants
            if variant_item.status == "active")
        if active_variant_count != active_count:
            raise _invalid("active_variant_count", _REASON_VIEW_INVALID,
                           _MSG_VIEW_INVALID)
        object.__setattr__(self, "styles", style_items)
        object.__setattr__(self, "style_count", style_count)
        object.__setattr__(self, "variant_count", variant_count)
        object.__setattr__(self, "active_variant_count", active_variant_count)
        if isinstance(product_facts, Mapping):
            product_facts = tuple(product_facts.items())
        if isinstance(product_facts, (str, bytes)) \
                or not isinstance(product_facts, Sequence):
            raise _invalid("product_facts", _REASON_VIEW_INVALID,
                           "product_facts must be a sequence of key/value pairs")
        fact_pairs: list[tuple[str, str]] = []
        seen_keys: set[str] = set()
        for index, item in enumerate(tuple(product_facts)):
            if not isinstance(item, Sequence) or isinstance(item, (str, bytes)) \
                    or len(item) != 2:
                raise _invalid(f"product_facts[{index}]", _REASON_VIEW_INVALID,
                               _MSG_VIEW_INVALID)
            key, value = item[0], item[1]
            if not isinstance(key, str) or _FACT_KEY_RE.fullmatch(key) is None:
                raise _invalid(f"product_facts[{index}]", _REASON_VIEW_INVALID,
                               _MSG_VIEW_INVALID)
            if key in seen_keys:
                raise _invalid("product_facts", _REASON_VIEW_INVALID,
                               _MSG_VIEW_INVALID)
            seen_keys.add(key)
            normalized = _normalize_fact_text(value)
            if not isinstance(value, str) or not normalized:
                raise _invalid(f"product_facts[{index}]", _REASON_VIEW_INVALID,
                               _MSG_VIEW_INVALID)
            fact_pairs.append((key, normalized))
        fact_pairs.sort(key=lambda pair: pair[0])
        object.__setattr__(self, "product_facts", tuple(fact_pairs))

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（全部字段为 JSON 安全标量/嵌套结构）。"""
        return {
            "product_key": self.product_key,
            "product_name": self.product_name,
            "product_status": self.product_status,
            "product_type_key": self.product_type_key,
            "revision_id": self.revision_id,
            "revision_number": self.revision_number,
            "style_count": self.style_count,
            "variant_count": self.variant_count,
            "active_variant_count": self.active_variant_count,
            "styles": [style.to_public() for style in self.styles],
            "product_facts": dict(self.product_facts),
        }


# ---------------------------------------------------------------------------
# MediaWorkspaceQueryService（只读 query；授权先于 IO；fail-closed）
# ---------------------------------------------------------------------------


class MediaWorkspaceQueryService:
    """媒体工作区**只读**查询服务（渠道无关；安全稳定投影，零写入）。

    构造注入两个最小只读 Port：

    - ``metadata``：``RevisionMetadataRepository``（只读 ``latest``）。
    - ``products``：``ProductRevisionReader``（严格 Product Revision 解码）。

    每次 ``query`` 独立完成「latest 元数据 → 严格 Product 解码 → 身份核验 →
    结构投影」链路，不缓存、不共享状态。所有失败走稳定 ``CommerceOpsError``；
    本服务自身不执行任何写入、不读时钟。
    """

    __slots__ = ("_metadata", "_products")

    def __init__(
        self,
        *,
        metadata: object,
        products: object,
    ) -> None:
        _require_dependency(metadata, RevisionMetadataRepository, "metadata")
        _require_dependency(products, ProductRevisionReader, "products")
        self._metadata = metadata
        self._products = products

    # ------------------------------------------------------------ 查询入口

    def query(self, product_key: object, context: object) -> MediaWorkspaceView:
        """该 Product 最新 Revision 的媒体工作区公开投影。

        顺序：清洗 product_key → 校验 ExecutionContext 与 ``Capability.READ``
        （**授权先于任何 IO**）→ 调用 ``latest`` **一次** → 按
        ``metadata.revision_id`` 严格读取 core.v2 Product → 身份核验 → 结构
        投影。latest 缺失 → 稳定 ``NotFoundError``（``product_missing``）；其余
        违约（坏类型 / 漂移 / 缺 Revision / 结构非法）一律 fail-closed，**不**
        伪装成 Product 不存在、不静默跳过/去重/排序/修复。
        """
        key = clean_required_token(product_key, field="product_key")
        self._require_read(context)
        latest = self._load_latest(key)
        product = self._read_product(latest)
        return self._build_view(key, latest, product)

    # ------------------------------------------------------------ 读取链路

    def _load_latest(self, product_key: str) -> RevisionMetadata:
        """只读取一次该 Product 的 latest RevisionMetadata。

        返回 None = 无修订（Product 不存在）→ 稳定 ``NotFoundError``；latest
        返回类型违约或 ``product_key`` 与请求不一致（身份漂移）一律 fail-closed
        —— 漂移绝不伪装成「无修订」，也**不**继续用漂移行读取 Product。
        """
        value = self._call(self._metadata.latest, product_key, field="metadata")
        if value is None:
            raise NotFoundError(
                _MSG_PRODUCT_MISSING,
                details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
            )
        if not isinstance(value, RevisionMetadata):
            raise _state("metadata", _REASON_METADATA_INVALID, _MSG_METADATA_TYPE)
        if value.product_key != product_key:
            raise _state("metadata", _REASON_PRODUCT_KEY_MISMATCH,
                         _MSG_METADATA_MISMATCH)
        return value

    def _read_product(self, metadata: RevisionMetadata) -> Product:
        """用 ``metadata.revision_id`` 严格读取 Product（缺失/坏类型/漂移 fail-closed）。

        只信任 ``metadata.product_key`` / ``metadata.revision_id``（不使用调用方
        提供的修订身份）；reader 返回 None（权威 Revision 缺失）、非 core.v2
        Product 或解码 Product 的 ``product_key`` 与元数据不一致，都抛稳定
        ``InvalidStateError``，**不**伪装成 Product 不存在。
        """
        value = self._call(
            self._products.get,
            metadata.product_key,
            metadata.revision_id,
            field="products",
        )
        if value is None:
            raise _state("products", _REASON_REVISION_MISSING,
                         _MSG_REVISION_MISSING)
        if not isinstance(value, Product):
            raise _state("products", _REASON_PRODUCT_INVALID,
                         _MSG_PRODUCT_TYPE)
        decoded_key = getattr(value, "product_key", None)
        if not isinstance(decoded_key, str) \
                or decoded_key != metadata.product_key:
            raise _state("product", _REASON_PRODUCT_KEY_MISMATCH,
                         _MSG_PRODUCT_DRIFT)
        return value

    @staticmethod
    def _call(fn: Any, *args: object, field: str) -> Any:
        """依赖调用包装：既有稳定 CommerceOpsError 原样透传。

        其余任何异常（含 product-core DomainError 与原始运行时错误）一律转为
        固定稳定 ``InvalidStateError``（details 只含 field + reason，不回显底层
        异常文本），原异常保留为 ``__cause__`` 供受控日志；绝不把非稳定异常或
        其正文泄漏给调用方。
        """
        try:
            return fn(*args)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise _state(field, _REASON_DEPENDENCY_FAILURE,
                         _MSG_DEPENDENCY_FAILURE) from exc

    # ------------------------------------------------------------ 校验

    @staticmethod
    def _require_read(context: object) -> None:
        """固定要求 Capability.READ（查询的唯一授权基础；先于任何 IO）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                _MSG_READ_CAPABILITY,
                details={"reason": _REASON_READ_REQUIRED},
            )

    # ------------------------------------------------------------ 结构投影

    def _build_view(
        self,
        product_key: str,
        metadata: RevisionMetadata,
        product: Product,
    ) -> MediaWorkspaceView:
        """严格投影解码 Product → ``MediaWorkspaceView``（结构违约 fail-closed）。

        保留 core.v2 styles / variants / ``detail_media_refs`` 权威顺序；计数由
        同一已解码 Product 严格派生（``active_variant_count`` 只统计 Style 与
        Variant 均为 ``ItemStatus.ACTIVE`` 的有效活动 Variant）。重复 style_id /
        variant_id、坏状态/名字/MediaRef/结构一律抛稳定错误，不静默跳过、去重、
        排序或修复。投影构造失败（防御）同样 fail-closed 且不回显值。
        """
        try:
            return self._build_view_checked(product_key, metadata, product)
        except InvalidArgumentError as exc:
            # 防御：解码数据已逐字段校验，此处只可能是内部构造不一致；统一转为
            # 稳定 InvalidStateError，避免把构造错误暴露成客户端 4xx。
            raise _state("view", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID) from exc

    def _build_view_checked(
        self,
        product_key: str,
        metadata: RevisionMetadata,
        product: Product,
    ) -> MediaWorkspaceView:
        name = getattr(product, "name", None)
        if not isinstance(name, FormalText):
            raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        status = getattr(product, "status", None)
        if not isinstance(status, ProductStatus):
            raise _state("product", _REASON_INVALID_STATUS, _MSG_STATUS)
        product_type_key = getattr(product, "product_type_key", None)
        if not isinstance(product_type_key, str) or not product_type_key.strip():
            raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        styles = getattr(product, "styles", None)
        if not isinstance(styles, tuple):
            raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        if not styles:
            # 领域不变量：Product 至少含一个 Style；空 styles 只可能是坏结构。
            raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)

        style_views: list[MediaWorkspaceStyleView] = []
        seen_style_ids: set[str] = set()
        seen_variant_ids: set[str] = set()
        total_variants = 0
        active_variants = 0
        for style in styles:
            if not isinstance(style, Style):
                raise _state("product", _REASON_INVALID_STRUCTURE,
                             _MSG_STRUCTURE)
            style_id, style_key, style_status = _decode_style_identity(style)
            if style_id in seen_style_ids:
                raise _state("styles", _REASON_DUPLICATE_STYLE_ID,
                             _MSG_DUPLICATE_STYLE)
            seen_style_ids.add(style_id)
            variants = getattr(style, "variants", None)
            if not isinstance(variants, tuple):
                raise _state("styles", _REASON_INVALID_STRUCTURE,
                             _MSG_STRUCTURE)
            style_active = style_status is ItemStatus.ACTIVE
            variant_views: list[MediaWorkspaceVariantView] = []
            for variant in variants:
                if not isinstance(variant, Variant):
                    raise _state("styles", _REASON_INVALID_STRUCTURE,
                                 _MSG_STRUCTURE)
                (
                    variant_id,
                    variant_key,
                    variant_status,
                    dims,
                    sku,
                    media_views,
                    variant_name,
                ) = _decode_variant(variant)
                if variant_id in seen_variant_ids:
                    raise _state("variant_ids", _REASON_DUPLICATE_VARIANT_ID,
                                 _MSG_DUPLICATE_VARIANT)
                seen_variant_ids.add(variant_id)
                total_variants += 1
                if style_active and variant_status is ItemStatus.ACTIVE:
                    active_variants += 1
                variant_views.append(MediaWorkspaceVariantView(
                    variant_id=variant_id,
                    variant_key=variant_key,
                    status=variant_status.value,
                    dimensions=dict(_dimension_pairs(dims)),
                    internal_sku=sku,
                    detail_media=media_views,
                    name=variant_name,
                    media_group_id=media_group_id(style_id, variant),
                    shared_detail_media=media_group_id(style_id, variant) in getattr(style, "shared_detail_media", {}),
                ))
            style_views.append(MediaWorkspaceStyleView(
                style_id=style_id,
                style_key=style_key,
                name=name_value(style),
                status=style_status.value,
                variants=tuple(variant_views),
            ))
        return MediaWorkspaceView(
            product_key=product_key,
            product_name=name.value,
            product_status=status.value,
            product_type_key=product_type_key,
            revision_id=metadata.revision_id,
            revision_number=metadata.revision_number,
            style_count=len(styles),
            variant_count=total_variants,
            active_variant_count=active_variants,
            styles=tuple(style_views),
            product_facts=_product_facts(product),
        )


def _decode_style_identity(
    style: Style,
) -> tuple[str, str, ItemStatus]:
    """Style 稳定身份解码：style_id/style_key/status（违约 fail-closed）。"""
    style_id = getattr(style, "style_id", None)
    style_key = getattr(style, "style_key", None)
    style_status = getattr(style, "status", None)
    if not isinstance(style_id, str) or not style_id.strip() \
            or not isinstance(style_key, str) or not style_key.strip():
        raise _state("styles", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
    if not isinstance(style_status, ItemStatus):
        raise _state("styles", _REASON_INVALID_STATUS, _MSG_STATUS)
    return style_id, style_key, style_status


def _decode_variant(
    variant: Variant,
) -> tuple[str, str, ItemStatus, VariantDims, str | None,
          tuple[MediaWorkspaceMediaView, ...], str | None]:
    """Variant 稳定身份与媒体解码（违约 fail-closed）。

    返回 (variant_id, variant_key, status, dims, internal_sku, media views, name)；
    只读解引用，不复制详情图 mutation 逻辑。
    """
    variant_id = getattr(variant, "variant_id", None)
    variant_key = getattr(variant, "variant_key", None)
    variant_status = getattr(variant, "status", None)
    dims = getattr(variant, "dimensions", None)
    sku = getattr(variant, "sku", None)
    refs = getattr(variant, "detail_media_refs", None)
    name = getattr(variant, "name", None)
    if not isinstance(variant_id, str) or not variant_id.strip() \
            or not isinstance(variant_key, str) or not variant_key.strip():
        raise _state("variants", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
    if not isinstance(variant_status, ItemStatus):
        raise _state("variants", _REASON_INVALID_STATUS, _MSG_STATUS)
    if not isinstance(dims, VariantDims):
        raise _state("variants", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
    internal_sku: str | None = None
    if sku is not None:
        if not isinstance(sku, SkuRef) \
                or not isinstance(getattr(sku, "internal_sku", None), str) \
                or not sku.internal_sku.strip():
            raise _state("variants", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        internal_sku = sku.internal_sku
    if not isinstance(refs, tuple):
        raise _state("variants", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
    media_views: list[MediaWorkspaceMediaView] = []
    for ref in refs:
        if not isinstance(ref, MediaRef):
            raise _state("variants", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        media_views.append(MediaWorkspaceMediaView(
            sha256=ref.sha256,
            filename=ref.filename,
        ))
    if name is not None:
        name = getattr(name, "value", None)
        if not isinstance(name, str) or not name.strip():
            raise _state("variants", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        name = name.strip()
    return (variant_id, variant_key, variant_status, dims, internal_sku,
            tuple(media_views), name)


def _dimension_pairs(dims: VariantDims) -> tuple[tuple[str, str], ...]:
    """非空维度对：color → size 固定顺序（VariantDims.items 同款 canonical）。"""
    pairs: list[tuple[str, str]] = []
    for key, value in dims.items():
        pairs.append((key.value, value))
    return tuple(pairs)


def name_value(style: Style) -> str:
    """Style 正式名称正文：必须为 FormalText（违约 fail-closed）。"""
    name = getattr(style, "name", None)
    if not isinstance(name, FormalText):
        raise _state("styles", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
    return name.value
