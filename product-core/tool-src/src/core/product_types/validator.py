"""core.product_types 纯确定性 Product Validator（S2-01B3）。

冻结内容（依据任务合同 S2-01B3、V2 设计 8.1/8.2/8.3/8.5、10.4 与 Stage 2
实施计划 B3 节；消费面为 S2-01A/A2/B1/B2 冻结合同）：

- ``ImageEvidence``/``HeroImageEvidence``/``ProductMediaEvidence``：只读媒体
  证据（frozen+slots、纯标准库）。证据只含**脱敏声明事实**：variant_id +
  sha256 稳定引用、声明格式、宽高、解码失败标记；不含文件名、路径、图片
  二进制或任何媒体正文。Validator 不读取文件/图片/环境/网络/SQLite。
- ``ProductValidationResult``：frozen+slots；``issues`` 恒为按
  (field, code, message) 稳定排序的 ``FieldIssue`` 元组；``ok`` 布尔语义
  （无任何 issue 才为 True）；公开内容不回显任何值/键/文件名/正文。
- ``ProductValidator``：无状态；``validate(product, definition,
  media_evidence)`` 首步要求 product 的 ``product_type_key`` 与
  ``adapter_version`` 与 definition **精确匹配**：任一不匹配只输出稳定
  mismatch issue（不回退 latest/current、不做近似选择、不做隐式升级），
  并**跳过全部 schema 校验**。

声明值校验语义（B3 决策，与 core.v2 resolver 一致）：

- 只允许 Definition 在对应 scope 声明的 field_key：definition 之外的键 →
  ``unknown_field``（不回显键正文）；definition 已知但该 entity scope 无
  策略 → ``missing_scope_policy``；声明状态不在策略 ``allowed_states`` 且
  非 VALUE → ``state_not_allowed``（VALUE 恒允许）。
- 必填与继承按 Product→Style→Variant 用 ``resolve_field_chain`` 解析：
  缺失声明视为 UNSET；UNSET 不穿透父级；INHERIT 才沿父链解析；required 在
  每个活动实体（PRODUCT 作用域：商品；STYLE/VARIANT：ACTIVE 且商品在
  ACTIVE/STOPPING 生命周期）的最终有效值必须为 VALUE —— UNSET 与
  NOT_APPLICABLE 均阻断并产生 ``required_value_missing``。
- VALUE 载荷执行**精确类型**校验（TEXT=FormalText、INTEGER=int 且拒绝
  bool、DECIMAL=DecimalValue、BOOLEAN=bool、ENUM=EnumValue、
  MULTI_ENUM=MultiEnumValue、MEASUREMENT=MeasurementValue、
  RANGE=RangeValue、DURATION=DurationValue、IDENTIFIER=IdentifierValue，
  一律 ``type(x) is``，拒绝可携带可变状态的子类），再做内容校验：TEXT 最大
  长度；INTEGER/DECIMAL 最小/最大边界；ENUM/MULTI_ENUM 的 code 必须存在且
  label_es 与定义逐字一致；MEASUREMENT/RANGE/DURATION 的正式值必须使用定义
  ``unit_code`` 标准单位（不做换算）；IDENTIFIER 非空 scheme 必须在白名单。
- 维度首版只处理 color/size：REQUIRED 维度必须存在、NOT_USED 维度必须不
  存在、OPTIONAL 可有可无；``multiple_styles_allowed=false`` 时活动 Style
  不得超过一个。Validator 不创建/修正/猜测维度。
- 媒体门槛（见 ``_check_media``）：每个有效活动 Variant 恰 1 个 hero SHA、
  Product 中该 Variant 的有序 ``detail_media_refs`` 数量达到定义门槛；所有
  hero/detail SHA 必须被唯一 ImageEvidence 覆盖，格式仅 jpeg/png/webp、
  宽高为正整数、最小边达到定义门槛、方向满足 square_or_portrait 或
  square_only。归档 Variant 不要求当前 hero/detail 最低数量，但其证据若
  出现仍不得指向未知 Variant（metadata 质量校验对出现的证据恒执行）。
  同一 (variant_id, sha256) 的**重复证据**恒拒绝——即使商品已
  STOPPED/ARCHIVED（无当前媒体最低数量要求）。
- 生命周期门：商品 STOPPED/ARCHIVED 时跳过必填/维度/单款式/媒体最低数量
  与覆盖要求（结构化声明校验与证据表质量/重复/未知 Variant 检查仍执行）；
  归档 Style 遮蔽其 ACTIVE 子 Variant。
- 本模块不实现 loader/Registry 语义（定义由调用方给定）、Product 修改、
  单位换算、SKU 分配、持久化、文件扫描、图片解码、渠道映射或 AI Proposal；
  不导入 runtime/Application/Infrastructure/SQLite/网络模块。

issue 位置纪律：``field`` 只使用结构位置（``styles[i]``、``variants[j]``、
``fields.<schema-known-key>``、``dimensions.color``）与证据索引
（``media_evidence.images[k]``）；绝不拼接 product name、style/variant key、
任意字段值、未知字段键、文件名、路径、异常 repr 或媒体正文。唯一允许回显的
标识为 definition 已知字段键与稳定结构位置。sha256 为内容寻址稳定引用，
可出现在公开 issue 的 field 路径中（不带文件名）。

示例：

    from core.product_types import ProductValidator, ProductMediaEvidence

    result = ProductValidator().validate(product, definition, evidence)
    if not result.ok:
        for issue in result.issues:
            print(issue.field, issue.code, issue.message)
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from core.v2.enums import (
    EffectiveState,
    FieldScope,
    FieldState,
    ItemStatus,
    ProductStatus,
)
from core.v2.errors import (
    FieldIssue,
    InvalidArgumentError,
)
from core.v2.fields import FieldValue, FormalText, resolve_field_chain
from core.v2.models import Product, Style, Variant
from core.v2.values import (
    DecimalValue,
    DurationValue,
    EnumValue,
    IdentifierValue,
    MeasurementValue,
    MultiEnumValue,
    RangeValue,
)

from .definition import (
    BASE_IMAGE_FORMATS,
    DimensionUsage,
    FieldDefinition,
    FieldType,
    ImageOrientationPolicy,
    ProductTypeDefinition,
    ScopeFieldPolicy,
)

# ---------------------------------------------------------------------------
# 稳定基础校验助手（不回显输入正文）
# ---------------------------------------------------------------------------

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_ID_MAX: Final[int] = 128
#: 稳定小写代码（image_format 原样合同，与 B1/B2 ``_LOWER_CODE_RE`` 一致）。
_FORMAT_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

#: 生命周期内“商品仍具市场有效性”的状态：ACTIVE / STOPPING。
_LIVE_PRODUCT_STATUSES: Final[frozenset[ProductStatus]] = frozenset(
    (ProductStatus.ACTIVE, ProductStatus.STOPPING))


def _raise_invalid(reason: str, message: str) -> None:
    raise InvalidArgumentError(message, field="",
                               details={"reason": reason})


def _clean_variant_id(value: object) -> str:
    """variant_id 稳定 identity token：**原样**校验，不做 strip/归一。

    variant_id 必须已经满足 core.v2 稳定 identity token 合同（无空白/控制/
    路径分隔符、非空、限长），因此首尾空白等任何非 canonical 输入直接拒绝，
    绝不 trim 后静默接受（避免证据与 Product 的 variant_id 静默错配）。
    """
    if not isinstance(value, str):
        _raise_invalid("invalid_type", "variant_id must be a string")
    if not value:
        _raise_invalid("empty", "variant_id must not be empty")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value) \
            or any(ch.isspace() for ch in value):
        _raise_invalid("invalid_chars",
                       "variant_id must be a canonical identity token "
                       "without whitespace or control characters")
    if "/" in value or "\\" in value:
        _raise_invalid("invalid_chars",
                       "variant_id must not contain path separators")
    if len(value) > _ID_MAX:
        _raise_invalid("too_long", "variant_id is too long")
    return value


def _clean_sha256(value: object) -> str:
    if not isinstance(value, str):
        _raise_invalid("invalid_type", "sha256 must be a string")
    if not _SHA256_RE.fullmatch(value):
        _raise_invalid("invalid_format",
                       "sha256 must be 64 lowercase hex characters")
    return value


def _clean_image_format(value: object) -> str | None:
    """image_format：**原样**稳定小写代码，不做 trim/大小写归一。

    只要求 canonical lowercase code 形态（``^[a-z][a-z0-9_]{0,63}$``）；
    ``" jpeg "``/``"JPEG"`` 等非 canonical 输入直接拒绝。合法集合
    （jpeg/png/webp）与具体门槛仍由 Validator 依据 Definition 判断。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        _raise_invalid("invalid_type", "image format must be a string or null")
    if not _FORMAT_CODE_RE.fullmatch(value):
        _raise_invalid(
            "invalid_format",
            "image format must be a canonical lowercase code "
            "(no trimming or case normalization)")
    return value


def _clean_positive_int(value: object, *, what: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or isinstance(value, bool):
        _raise_invalid("invalid_type",
                       f"{what} must be a positive integer or null")
    if value < 1:
        _raise_invalid("not_positive",
                       f"{what} must be a positive integer or null")
    return value


# ---------------------------------------------------------------------------
# 只读媒体证据（frozen+slots，纯标准库）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False)
class ImageEvidence:
    """单张图片的脱敏只读证据（variant_id + sha256 稳定引用 + 声明元数据）。

    ``variant_id`` 为稳定 identity token，必须**原样**满足 core.v2 合同（无
    空白/控制/路径分隔符、非空、限长），不做 strip/归一；``image_format``
    必须为**原样**稳定小写代码（不 trim、不大小写归一），合法格式集合仍由
    Validator 依据 Definition 判断。只承载脱敏声明事实，不含文件名/路径/
    媒体二进制/媒体正文；解码失败（``decode_failed``）与缺元数据
    （format/width/height 为 None）都是合法的可声明状态，由 Validator 依据
    定义门槛输出稳定 issue。
    """

    variant_id: str
    sha256: str
    image_format: str | None
    width: int | None
    height: int | None
    decode_failed: bool

    def __init__(self, variant_id: object, sha256: object,
                 image_format: object = None, width: object = None,
                 height: object = None,
                 decode_failed: object = False) -> None:
        if type(decode_failed) is not bool:
            _raise_invalid("invalid_type",
                           "decode_failed must be a boolean")
        object.__setattr__(self, "variant_id",
                           _clean_variant_id(variant_id))
        object.__setattr__(self, "sha256", _clean_sha256(sha256))
        object.__setattr__(self, "image_format",
                           _clean_image_format(image_format))
        object.__setattr__(self, "width",
                           _clean_positive_int(width, what="width"))
        object.__setattr__(self, "height",
                           _clean_positive_int(height, what="height"))
        object.__setattr__(self, "decode_failed", decode_failed)


@dataclass(frozen=True, slots=True, init=False)
class HeroImageEvidence:
    """活动 Variant 的 hero 主图指派（variant_id + sha256 稳定绑定）。

    ``variant_id`` 合同同 ``ImageEvidence``：原样稳定 identity token。
    """

    variant_id: str
    sha256: str

    def __init__(self, variant_id: object, sha256: object) -> None:
        object.__setattr__(self, "variant_id",
                           _clean_variant_id(variant_id))
        object.__setattr__(self, "sha256", _clean_sha256(sha256))


@dataclass(frozen=True, slots=True, init=False)
class ProductMediaEvidence:
    """一份商品的脱敏媒体证据包（hero 指派 + 图片证据表）。"""

    hero_images: tuple[HeroImageEvidence, ...]
    images: tuple[ImageEvidence, ...]

    def __init__(self, hero_images: object = (),
                 images: object = ()) -> None:
        heroes = _coerce_exact_tuple(
            hero_images, HeroImageEvidence, what="hero images")
        image_items = _coerce_exact_tuple(
            images, ImageEvidence, what="media images")
        object.__setattr__(self, "hero_images", heroes)
        object.__setattr__(self, "images", image_items)


def _coerce_exact_tuple(items: object, expected: type,
                        *, what: str) -> tuple:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        _raise_invalid("invalid_type",
                       f"{what} must be a sequence")
    cleaned: list = []
    for index, item in enumerate(items):
        if type(item) is not expected:
            _raise_invalid(
                "invalid_type",
                f"{what} must contain {expected.__name__} objects")
        cleaned.append(item)
    return tuple(cleaned)


# ---------------------------------------------------------------------------
# 校验结果（稳定排序 issue 元组 + ok）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False)
class ProductValidationResult:
    """字段级问题结果：issues 恒按 (field, code, message) 稳定排序。

    ``ok`` 为布尔语义：没有任何 issue 才为 True。
    """

    issues: tuple[FieldIssue, ...]

    def __init__(self, issues: object = ()) -> None:
        if isinstance(issues, (str, bytes)) or not isinstance(issues,
                                                              Iterable):
            _raise_invalid("invalid_type",
                           "issues must be an iterable of FieldIssue")
        cleaned: list[FieldIssue] = []
        for index, item in enumerate(issues):
            # 精确类型：只保存 FieldIssue 本体，绝不保存可携带可变状态/
            # 覆写行为的子类（长期保存对象必须无副作用面）。
            if type(item) is not FieldIssue:
                _raise_invalid(
                    "invalid_type",
                    "issues must contain FieldIssue objects")
            cleaned.append(item)
        cleaned.sort(key=lambda i: (i.field, i.code, i.message))
        object.__setattr__(self, "issues", tuple(cleaned))

    @property
    def ok(self) -> bool:
        return not self.issues


# ---------------------------------------------------------------------------
# 字段值精确类型 → 内容校验
# ---------------------------------------------------------------------------


class ProductValidator:
    """无状态纯确定性 Product Validator（不修改任何输入对象）。"""

    def validate(
        self,
        product: object,
        definition: object,
        media_evidence: object,
    ) -> ProductValidationResult:
        """按 Definition 校验 Product 与媒体证据，返回稳定排序 issue。

        精确类型边界：只接受 exact ``Product`` / ``ProductTypeDefinition`` /
        ``ProductMediaEvidence`` 本体，拒绝可覆写属性/行为的子类注入。
        """
        if type(product) is not Product:
            raise InvalidArgumentError(
                "product must be a Product instance",
                field="", details={"reason": "invalid_type"})
        if type(definition) is not ProductTypeDefinition:
            raise InvalidArgumentError(
                "definition must be a ProductTypeDefinition instance",
                field="", details={"reason": "invalid_type"})
        if type(media_evidence) is not ProductMediaEvidence:
            raise InvalidArgumentError(
                "media evidence must be a ProductMediaEvidence instance",
                field="", details={"reason": "invalid_type"})

        issues: list[FieldIssue] = []
        # 首步：精确版本匹配（fail-closed，无任何回退/近似/升级语义）。
        if product.product_type_key != definition.product_type_key:
            issues.append(FieldIssue(
                "product_type_key", "product_type_key_mismatch",
                "product type key does not match the product type "
                "definition"))
        if product.adapter_version != definition.adapter_version:
            issues.append(FieldIssue(
                "adapter_version", "adapter_version_mismatch",
                "adapter version does not match the product type "
                "definition"))
        if issues:
            # 定义不匹配 → 无法按该定义做任何 schema 校验，直接返回。
            return ProductValidationResult(issues=issues)

        live = product.status in _LIVE_PRODUCT_STATUSES
        self._check_declarations(product, definition, issues)
        self._check_required(product, definition, issues, live=live)
        self._check_dimensions_and_styles(product, definition, issues,
                                          live=live)
        self._check_media(product, definition, media_evidence, issues,
                          live=live)
        return ProductValidationResult(issues=issues)

    # -- 工具 -----------------------------------------------------------

    @staticmethod
    def _build_indexes(definition: ProductTypeDefinition
                       ) -> tuple[dict[str, FieldDefinition],
                                  dict[str, Mapping[FieldScope,
                                                    ScopeFieldPolicy]]]:
        by_key: dict[str, FieldDefinition] = {}
        policies_by_key: dict[str, Mapping[FieldScope,
                                           ScopeFieldPolicy]] = {}
        for item in definition.fields:
            by_key[item.field_key] = item
            policies_by_key[item.field_key] = {
                policy.scope: policy for policy in item.scope_policies}
        return by_key, policies_by_key

    @staticmethod
    def _entity_scopes() -> tuple[
            tuple[FieldScope, ...], tuple[FieldScope, ...],
            tuple[FieldScope, ...]]:
        return ((FieldScope.PRODUCT,),
                (FieldScope.PRODUCT, FieldScope.STYLE),
                (FieldScope.PRODUCT, FieldScope.STYLE,
                 FieldScope.VARIANT))

    # -- 声明结构校验：unknown / scope / state / 类型与内容 -----------------

    def _check_declarations(
        self, product: Product, definition: ProductTypeDefinition,
        issues: list[FieldIssue],
    ) -> None:
        by_key, policies_by_key = self._build_indexes(definition)

        self._check_entity_fields(product.fields, "fields",
                                  FieldScope.PRODUCT, by_key,
                                  policies_by_key, issues)
        for style_index, style_item in enumerate(product.styles):
            self._check_entity_fields(
                style_item.fields, f"styles[{style_index}].fields",
                FieldScope.STYLE, by_key, policies_by_key, issues)
            for variant_index, variant_item in enumerate(style_item.variants):
                self._check_entity_fields(
                    variant_item.fields,
                    f"styles[{style_index}].variants[{variant_index}].fields",
                    FieldScope.VARIANT, by_key, policies_by_key, issues)

    def _check_entity_fields(
        self, declared: Mapping[str, FieldValue], container: str,
        scope: FieldScope, by_key: dict[str, FieldDefinition],
        policies_by_key: dict[str, Mapping[FieldScope, ScopeFieldPolicy]],
        issues: list[FieldIssue],
    ) -> None:
        for key, declaration in declared.items():
            fd = by_key.get(key)
            if fd is None:
                # 未知字段：不回显键正文，只给结构位置。
                issues.append(FieldIssue(
                    container, "unknown_field",
                    "a declared field is not defined by the product type"))
                continue
            policy = policies_by_key[key].get(scope)
            if policy is None:
                issues.append(FieldIssue(
                    f"{container}.{key}", "missing_scope_policy",
                    "the field is not declared for this entity scope"))
                continue
            if declaration.state is not FieldState.VALUE \
                    and declaration.state not in policy.allowed_states:
                issues.append(FieldIssue(
                    f"{container}.{key}", "state_not_allowed",
                    "declared state is not allowed by the product type "
                    "at this scope"))
            if declaration.state is FieldState.VALUE:
                self._check_value(f"{container}.{key}", fd,
                                  declaration.value, issues)

    # -- 必填与继承 --------------------------------------------------------

    def _check_required(
        self, product: Product, definition: ProductTypeDefinition,
        issues: list[FieldIssue], *, live: bool,
    ) -> None:
        product_chain = (FieldScope.PRODUCT,)
        style_chain = (FieldScope.PRODUCT, FieldScope.STYLE)
        variant_chain = (FieldScope.PRODUCT, FieldScope.STYLE,
                         FieldScope.VARIANT)
        for fd in definition.fields:
            key = fd.field_key
            for policy in fd.scope_policies:
                if not policy.required:
                    continue
                if policy.scope is FieldScope.PRODUCT:
                    if not live:
                        continue
                    effective = self._resolve_required(
                        product_chain, product, None, None, key)
                    if effective.state is not EffectiveState.VALUE:
                        issues.append(FieldIssue(
                            f"fields.{key}", "required_value_missing",
                            "a required field must resolve to a concrete "
                            "es-CL value"))
                elif policy.scope is FieldScope.STYLE:
                    for style_index, style_item in enumerate(product.styles):
                        if style_item.status is not ItemStatus.ACTIVE:
                            continue
                        if not live:
                            continue
                        effective = self._resolve_required(
                            style_chain, product, style_item, None, key)
                        if effective.state is not EffectiveState.VALUE:
                            issues.append(FieldIssue(
                                f"styles[{style_index}].fields.{key}",
                                "required_value_missing",
                                "a required field must resolve to a "
                                "concrete es-CL value"))
                else:  # VARIANT
                    for style_index, style_item in enumerate(product.styles):
                        if style_item.status is not ItemStatus.ACTIVE:
                            continue
                        for variant_index, variant_item in enumerate(
                                style_item.variants):
                            if variant_item.status is not ItemStatus.ACTIVE:
                                continue
                            if not live:
                                continue
                            effective = self._resolve_required(
                                variant_chain, product, style_item,
                                variant_item, key)
                            if effective.state is not EffectiveState.VALUE:
                                issues.append(FieldIssue(
                                    f"styles[{style_index}]"
                                    f".variants[{variant_index}]"
                                    f".fields.{key}",
                                    "required_value_missing",
                                    "a required field must resolve to a "
                                    "concrete es-CL value"))

    @staticmethod
    def _resolve_required(
        chain: tuple[FieldScope, ...], product: Product,
        style_item: Style | None, variant_item: Variant | None,
        key: str,
    ):
        """构建 (product→style→variant) 声明映射并做确定性继承解析。"""
        declared: dict[FieldScope, FieldValue] = {}
        if product.fields:
            declaration = product.fields.get(key)
            if declaration is not None:
                declared[FieldScope.PRODUCT] = declaration
        if style_item is not None and style_item.fields:
            declaration = style_item.fields.get(key)
            if declaration is not None:
                declared[FieldScope.STYLE] = declaration
        if variant_item is not None and variant_item.fields:
            declaration = variant_item.fields.get(key)
            if declaration is not None:
                declared[FieldScope.VARIANT] = declaration
        return resolve_field_chain(declared, scopes=chain)

    # -- 维度与单款式唯一性 ------------------------------------------------

    def _check_dimensions_and_styles(
        self, product: Product, definition: ProductTypeDefinition,
        issues: list[FieldIssue], *, live: bool,
    ) -> None:
        if not live:
            return
        if not definition.uniqueness.multiple_styles_allowed:
            active_styles = sum(
                1 for style_item in product.styles
                if style_item.status is ItemStatus.ACTIVE)
            if active_styles > 1:
                issues.append(FieldIssue(
                    "styles", "multiple_styles_not_allowed",
                    "this product type allows at most one active style"))
        dimension_policy = definition.dimension_policy
        for style_index, style_item in enumerate(product.styles):
            if style_item.status is not ItemStatus.ACTIVE:
                continue
            for variant_index, variant_item in enumerate(style_item.variants):
                if variant_item.status is not ItemStatus.ACTIVE:
                    continue
                self._check_dimension(
                    f"styles[{style_index}].variants[{variant_index}]",
                    variant_item, "color", dimension_policy.color,
                    variant_item.dimensions.color, issues)
                self._check_dimension(
                    f"styles[{style_index}].variants[{variant_index}]",
                    variant_item, "size", dimension_policy.size,
                    variant_item.dimensions.size, issues)

    @staticmethod
    def _check_dimension(
        variant_path: str, variant_item: Variant, dimension: str,
        usage: DimensionUsage, value: str | None,
        issues: list[FieldIssue],
    ) -> None:
        if usage is DimensionUsage.REQUIRED and value is None:
            issues.append(FieldIssue(
                f"{variant_path}.dimensions.{dimension}",
                "dimension_required",
                "a required variant dimension is missing"))
        elif usage is DimensionUsage.NOT_USED and value is not None:
            issues.append(FieldIssue(
                f"{variant_path}.dimensions.{dimension}",
                "dimension_not_allowed",
                "the variant carries a dimension that the product type "
                "does not use"))

    # -- 字段 VALUE 精确类型与内容校验 --------------------------------------

    def _check_value(self, path: str, fd: FieldDefinition,
                     value: object, issues: list[FieldIssue]) -> None:
        field_type = fd.field_type
        if field_type is FieldType.INTEGER:
            # 精确 int：type(x) is int（bool 亦被排除：type(True) is bool）。
            if type(value) is not int:
                issues.append(FieldIssue(
                    path, "value_type_mismatch",
                    "field value type does not match the declared field "
                    "type"))
                return
        else:
            expected = {
                FieldType.TEXT: FormalText,
                FieldType.DECIMAL: DecimalValue,
                FieldType.BOOLEAN: bool,
                FieldType.ENUM: EnumValue,
                FieldType.MULTI_ENUM: MultiEnumValue,
                FieldType.MEASUREMENT: MeasurementValue,
                FieldType.RANGE: RangeValue,
                FieldType.DURATION: DurationValue,
                FieldType.IDENTIFIER: IdentifierValue,
            }[field_type]
            if type(value) is not expected:
                issues.append(FieldIssue(
                    path, "value_type_mismatch",
                    "field value type does not match the declared field "
                    "type"))
                return
        if field_type is FieldType.TEXT:
            self._check_text(path, fd, value, issues)
        elif field_type is FieldType.INTEGER:
            self._check_integer(path, fd, value, issues)
        elif field_type is FieldType.DECIMAL:
            self._check_decimal(path, fd, value, issues)
        elif field_type in (FieldType.ENUM, FieldType.MULTI_ENUM):
            self._check_enum(path, fd, value, issues)
        elif field_type in (FieldType.MEASUREMENT, FieldType.RANGE,
                            FieldType.DURATION):
            self._check_unit(path, fd, value, issues)
        elif field_type is FieldType.IDENTIFIER:
            self._check_identifier(path, fd, value, issues)
        # BOOLEAN 无附加内容约束。

    @staticmethod
    def _check_text(path: str, fd: FieldDefinition, value: object,
                    issues: list[FieldIssue]) -> None:
        text = value  # type: FormalText
        if len(text.value) > fd.constraints.max_length:  # type: ignore[attr-defined]  # noqa: E501
            issues.append(FieldIssue(
                path, "text_too_long",
                "text value exceeds the maximum length declared by the "
                "product type"))

    @staticmethod
    def _check_integer(path: str, fd: FieldDefinition, value: object,
                       issues: list[FieldIssue]) -> None:
        bounds = fd.constraints  # type: ignore[attr-defined]
        if bounds.minimum is not None and value < bounds.minimum:  # type: ignore[operator]  # noqa: E501
            issues.append(FieldIssue(
                path, "integer_out_of_bounds",
                "integer value is outside the declared bounds"))
        elif bounds.maximum is not None and value > bounds.maximum:  # type: ignore[operator]  # noqa: E501
            issues.append(FieldIssue(
                path, "integer_out_of_bounds",
                "integer value is outside the declared bounds"))

    @staticmethod
    def _check_decimal(path: str, fd: FieldDefinition, value: object,
                       issues: list[FieldIssue]) -> None:
        bounds = fd.constraints  # type: ignore[attr-defined]
        amount = value.value  # type: ignore[union-attr]
        if bounds.minimum is not None and \
                amount < bounds.minimum.value:  # type: ignore[attr-defined,operator]  # noqa: E501
            issues.append(FieldIssue(
                path, "decimal_out_of_bounds",
                "decimal value is outside the declared bounds"))
        elif bounds.maximum is not None and \
                amount > bounds.maximum.value:  # type: ignore[attr-defined,operator]  # noqa: E501
            issues.append(FieldIssue(
                path, "decimal_out_of_bounds",
                "decimal value is outside the declared bounds"))

    def _check_enum(self, path: str, fd: FieldDefinition, value: object,
                    issues: list[FieldIssue]) -> None:
        options = fd.constraints.options  # type: ignore[attr-defined]
        by_code = {option.code: option for option in options}
        if fd.field_type is FieldType.ENUM:
            self._check_enum_item(path, value, by_code, issues)
        else:
            for index, item in enumerate(value.items):  # type: ignore[attr-defined]  # noqa: E501
                self._check_enum_item(f"{path}.items[{index}]", item,
                                      by_code, issues)

    @staticmethod
    def _check_enum_item(path: str, item: object,
                         by_code: Mapping[str, object],
                         issues: list[FieldIssue]) -> None:
        enum_item = item  # type: EnumValue
        option = by_code.get(enum_item.code)
        if option is None:
            issues.append(FieldIssue(
                path, "enum_code_not_allowed",
                "enum code is not declared by the product type"))
            return
        if enum_item.label_es.value != option.label_es.value:  # type: ignore[attr-defined]  # noqa: E501
            issues.append(FieldIssue(
                path, "enum_label_mismatch",
                "enum label does not match the product type definition"))

    @staticmethod
    def _check_unit(path: str, fd: FieldDefinition, value: object,
                    issues: list[FieldIssue]) -> None:
        standard = fd.constraints.unit_code  # type: ignore[attr-defined]
        unit_code = getattr(value, "unit_code", None)  # type: ignore[union-attr]
        if unit_code != standard:
            issues.append(FieldIssue(
                path, "non_standard_unit",
                "value unit must be the standard unit declared by the "
                "product type"))

    @staticmethod
    def _check_identifier(path: str, fd: FieldDefinition, value: object,
                          issues: list[FieldIssue]) -> None:
        allowed = fd.constraints.allowed_schemes  # type: ignore[attr-defined]
        scheme = value.scheme  # type: ignore[union-attr]
        if scheme is not None and allowed and scheme not in allowed:
            issues.append(FieldIssue(
                path, "identifier_scheme_not_allowed",
                "identifier scheme is not allowed by the product type"))

    # -- 媒体证据校验 --------------------------------------------------------

    def _check_media(
        self, product: Product, definition: ProductTypeDefinition,
        media_evidence: ProductMediaEvidence, issues: list[FieldIssue],
        *, live: bool,
    ) -> None:
        requirements = definition.media_requirements
        # variant_id → (style_index, variant_index, style, variant)
        variants_by_id: dict[str, tuple[int, int, Style, Variant]] = {}
        for style_index, style_item in enumerate(product.styles):
            for variant_index, variant_item in enumerate(style_item.variants):
                variants_by_id[variant_item.variant_id] = (
                    style_index, variant_index, style_item, variant_item)

        # -- 证据表：未知 Variant / 重复 / 元数据质量（恒执行）。--
        covered_pairs: set[tuple[str, str]] = set()
        duplicate_pairs: set[tuple[str, str]] = set()
        for image_index, image_item in enumerate(media_evidence.images):
            image_path = f"media_evidence.images[{image_index}]"
            if image_item.variant_id not in variants_by_id:
                issues.append(FieldIssue(
                    image_path, "media_unknown_variant",
                    "media evidence references a variant that does not "
                    "exist in the product"))
                continue
            pair = (image_item.variant_id, image_item.sha256)
            if pair in covered_pairs:
                duplicate_pairs.add(pair)
            covered_pairs.add(pair)
            self._check_image_quality(image_path, image_item,
                                      requirements, issues)

        # -- hero 指派：未知 Variant 恒报；活动 Variant 计数与覆盖。--
        heroes_by_variant: dict[str, list[tuple[int, str]]] = {}
        for hero_index, hero_item in enumerate(media_evidence.hero_images):
            if hero_item.variant_id not in variants_by_id:
                issues.append(FieldIssue(
                    f"media_evidence.hero_images[{hero_index}]",
                    "media_unknown_variant",
                    "hero evidence references a variant that does not "
                    "exist in the product"))
                continue
            heroes_by_variant.setdefault(
                hero_item.variant_id, []).append((hero_index,
                                                  hero_item.sha256))

        # 重复证据（同一 (variant_id, sha256) 出现多次）恒拒绝：即使商品
        # 已 STOPPED/ARCHIVED（无当前媒体最低要求）也不允许重复证据表。
        for image_index, image_item in enumerate(media_evidence.images):
            if image_item.variant_id not in variants_by_id:
                continue
            if (image_item.variant_id,
                    image_item.sha256) in duplicate_pairs:
                issues.append(FieldIssue(
                    f"media_evidence.images[{image_index}]",
                    "media_duplicate_evidence",
                    "the same image evidence appears more than once"))

        if not live:
            return

        for (style_index, variant_index, style_item,
             variant_item) in variants_by_id.values():
            if style_item.status is not ItemStatus.ACTIVE \
                    or variant_item.status is not ItemStatus.ACTIVE:
                continue
            variant_path = f"styles[{style_index}].variants[{variant_index}]"
            heroes = heroes_by_variant.get(variant_item.variant_id, [])
            if not heroes:
                issues.append(FieldIssue(
                    f"{variant_path}.media", "media_hero_missing",
                    "every active variant must have exactly one hero "
                    "image"))
            elif len(heroes) > 1:
                issues.append(FieldIssue(
                    f"{variant_path}.media", "media_hero_duplicate",
                    "every active variant must have exactly one hero "
                    "image"))
            elif (variant_item.variant_id,
                  heroes[0][1]) not in covered_pairs:
                issues.append(FieldIssue(
                    f"{variant_path}.media.hero",
                    "media_missing_evidence",
                    "the hero image has no media evidence"))
            if len(variant_item.detail_media_refs) < \
                    requirements.min_detail_images:
                issues.append(FieldIssue(
                    f"{variant_path}.media",
                    "media_insufficient_details",
                    "the variant does not reach the minimum number of "
                    "detail images"))
            for ref in variant_item.detail_media_refs:
                if (variant_item.variant_id,
                        ref.sha256) not in covered_pairs:
                    issues.append(FieldIssue(
                        f"{variant_path}.media.detail",
                        "media_missing_evidence",
                        "a referenced detail image has no media evidence"))

    @staticmethod
    def _check_image_quality(path: str, image_item: object,
                             requirements: object,
                             issues: list[FieldIssue]) -> None:
        img = image_item  # type: ImageEvidence
        if img.decode_failed:
            issues.append(FieldIssue(
                path, "media_decode_failed",
                "the media file could not be decoded"))
            return
        if img.image_format is None or img.width is None \
                or img.height is None:
            issues.append(FieldIssue(
                path, "media_missing_metadata",
                "media evidence is missing image metadata"))
            return
        if img.image_format not in BASE_IMAGE_FORMATS:
            issues.append(FieldIssue(
                path, "media_invalid_format",
                "image format is not one of the allowed formats"))
        min_side = min(img.width, img.height)
        if min_side < requirements.min_image_side_px:  # type: ignore[attr-defined]  # noqa: E501
            issues.append(FieldIssue(
                path, "media_too_small",
                "image is smaller than the minimum side declared by the "
                "product type"))
        orientation = requirements.orientation  # type: ignore[attr-defined]
        if orientation is ImageOrientationPolicy.SQUARE_ONLY:
            if img.width != img.height:
                issues.append(FieldIssue(
                    path, "media_not_square",
                    "image must be square for this product type"))
        else:  # SQUARE_OR_PORTRAIT
            if img.width > img.height:
                issues.append(FieldIssue(
                    path, "media_landscape",
                    "landscape images are not allowed for this product "
                    "type"))


__all__ = [
    "HeroImageEvidence",
    "ImageEvidence",
    "ProductMediaEvidence",
    "ProductValidationResult",
    "ProductValidator",
]
