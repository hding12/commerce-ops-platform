"""Product-core/Files 媒体选择解析器（S7-01g5，``PlanMediaSelectionResolver`` 真实适配）。

把 commerce-ops 渠道侧冻结的 Listing Plan（``source_revision_id`` +
``hero_version_refs`` + members）解析为覆盖每个 member SKU 的不可变
``PlanMediaSelection``：每个变体恰一张主图（来自该 member **对应** hero 版本
绑定）与独立有序详情图（来自源 Revision 该 Variant 冻结的
``detail_media_refs`` 列表），输出 ``media_id + sha256`` 的不可变素材引用。

数据纪律与复用：

- **只复用既有只读 Port 与 codec，不重复解析**：Product Revision 经注入最小
  ``ProductRevisionReader``（真实对象 = ``ProductCoreRevisionAdapter.get`` /
  组合绑定 reader）以 product-core 严格解码读取（``core.v2`` 模型 + canonical
  product.json/media-manifest 四方一致校验全部发生在 reader 内部，本模块不再
  解析 product.json / media-manifest.json）；hero 版本经注入最小
  ``HeroVersionReader``（真实对象 = ``HeroVersionRepository.get``）读取不可变
  ``HeroVersion`` 快照。不解析网页、不猜图片、不从目录名推断 SKU，不读取原图
  bytes、不写数据库/Files、不上传、不访问渠道。
- **依赖全部构造期显式注入**并按 runtime_checkable Protocol 校验；模块导入与
  构造零文件 IO / 零环境 / 零网络。
- **``media_id`` 语义**：V2 内容寻址媒体域（blob store / hero 绑定 / Gallery /
  ``MediaRef`` / media-manifest）中本地不可变媒体的**唯一稳定身份即内容
  SHA-256**（``media-blobs/<sha256>`` 内容寻址单份存储，无其它媒体 ID）。因此本
  适配器输出的 ``PlanMediaAssetRef.media_id == sha256``（同值、构造一致）；同一
  媒体跨 Variant 复用 = 相同 sha 的多条绑定/引用，账号级上传按内容哈希天然去重。
  该结论也受结构约束：同一 sha 可对应多个 filename（media-manifest
  ``blobs[].filenames`` 集合），media_id 不得取 filename，否则跨 Variant 复用会
  被误判为 media 漂移。

解析与归属规则（全部 fail-closed，绝不返回部分选择；错误 message 为静态文本、
details 只含固定 field + reason，不回显 plan/product/revision/variant/sku/版本/
sha 值、路径或商品自由文本）：

- 按 ``(plan.product_key, plan.source_revision_id)`` 读取源 Revision Product；
  缺失 → ``NotFoundError``；坏类型 / product_key 漂移 → 稳定 ``InvalidStateError``。
- 每个 member 只消费**自己**的数据：经 ``member.variant_key`` 在源 Revision 定位
  Variant（缺失/重复 → 阻断），并复核 ``variant.sku`` 的 ``internal_sku`` 与
  ``member.internal_sku`` 一致（SKU 归属；未分配 SKU 的 Variant 阻断）。
- **主图**：member 的对应 hero 版本按 plan 冻结的 refs 布局确定 —— refs 恰 1 个
  （单 Listing 共享主图版本，如 ``ONE_LISTING_WITH_VARIATIONS``）时全部 member
  共享该版本；refs 数 == members 数（每 SKU 独立 Listing，如
  ``ONE_LISTING_PER_SKU``）时按计划顺序一一对应；其它数量 fail-closed
  （``hero_refs_ambiguous``，不猜测归属）。每个被使用的版本必须：存在
  （``NotFoundError``）、``product_key`` == plan 的 product（归属漂移阻断）、状态
  为 READY/ARCHIVED（DRAFT 属**未批准版本**，阻断）。member 的 Variant 在该版本
  无绑定（缺主图）→ 阻断。主图 ordinal 固定 0。
- **详情图**：该 member 的 Variant 在源 Revision 中冻结的 ``detail_media_refs``
  **原序**（每图独立条目，同一 sha 可跨 Variant 复用），ordinal 从 0 递增；空
  列表（少于 1 张详情图）→ 阻断。详情媒体属于源 Revision 由严格解码保证
  （manifest blob 集合即全部 Variant 引用并集），本模块不重复解析清单。
- 同一 member 失败 → 整体失败；相同输入重复调用结果完全一致（确定性）。

错误与 repr 纪律：本模块类只保留注入依赖引用；异常一律为既有 ``CommerceOpsError``
子类（message 静态、details 只含固定 field+reason），依赖抛出的既有稳定错误原样
透传，其余异常（含 product-core 错误）包装为稳定 ``InvalidStateError`` 并经
``__cause__`` 保留给受控日志；任何 repr / str / details 不含本地路径或商品自由
文本。本模块不执行任何 I/O，可安全导入；运行时数据根与写门禁由上层编排。
"""

from __future__ import annotations

from typing import Any, Final, Protocol, runtime_checkable

from core.v2 import MediaRef, Product, Style, Variant

from commerce_ops.application.channel.media_preparation import (
    MediaRole,
    PlanMediaAssetRef,
    PlanMediaSelection,
    build_media_selection,
)
from commerce_ops.application.channel.plans import ListingPlan
from commerce_ops.application.channel.fixed_bundle import PACKAGING_KIND_FIXED_BUNDLE
from commerce_ops.application.contracts import (
    CommerceOpsError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media.hero import (
    HeroVersion,
    HeroVersionStatus,
)

# ---------------------------------------------------------------------------
# 稳定 reason（固定 token；追加须 Codex 审核；错误不回显任何输入正文）
# ---------------------------------------------------------------------------

#: 构造期依赖不满足注入合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: 输入 plan 类型违约。
_REASON_PLAN_INVALID: Final[str] = "invalid_plan"
#: plan 未冻结任何 hero 版本引用。
_REASON_HERO_REFS_EMPTY: Final[str] = "hero_refs_empty"
#: hero refs 数量无法确定 member 归属（非 1、非 members 数）。
_REASON_HERO_REFS_AMBIGUOUS: Final[str] = "hero_refs_ambiguous"
#: 源 Revision Product 缺失（reader 返回 None）。
_REASON_REVISION_NOT_FOUND: Final[str] = "revision_not_found"
#: reader 返回类型违约（非 core.v2 Product）。
_REASON_PRODUCT_INVALID: Final[str] = "product_invalid"
#: 解码 Product 的 product_key 与 plan 不一致（漂移）。
_REASON_PRODUCT_KEY_MISMATCH: Final[str] = "product_key_mismatch"
#: 解码 Product 内部结构违约（子对象类型/集合违约）。
_REASON_INVALID_STRUCTURE: Final[str] = "invalid_structure"
#: Product 内 variant_key 重复（引用无法定位）。
_REASON_DUPLICATE_VARIANT_KEY: Final[str] = "duplicate_variant_key"
#: plan member 的 variant_key 在源 Revision 中不存在（revision 漂移）。
_REASON_MEMBER_VARIANT_MISSING: Final[str] = "member_variant_missing"
#: member 对应 Variant 尚未分配 SKU（无法核对归属）。
_REASON_VARIANT_SKU_MISSING: Final[str] = "variant_sku_missing"
#: Variant 的 SKU 与 plan member 的 internal_sku 不一致（归属漂移）。
_REASON_MEMBER_SKU_MISMATCH: Final[str] = "member_sku_mismatch"
#: hero 版本引用不存在（reader 返回 None）。
_REASON_HERO_VERSION_NOT_FOUND: Final[str] = "hero_version_not_found"
#: hero reader 返回类型违约（非 HeroVersion）。
_REASON_HERO_VERSION_INVALID: Final[str] = "hero_version_invalid"
#: hero 版本所属 Product 与 plan 不一致（归属漂移）。
_REASON_HERO_PRODUCT_MISMATCH: Final[str] = "hero_version_product_mismatch"
#: hero 版本不是已批准（READY/ARCHIVED）版本（DRAFT 阻断）。
_REASON_HERO_VERSION_NOT_APPROVED: Final[str] = "hero_version_not_approved"
#: member 的 Variant 在该 hero 版本缺少主图绑定（缺主图）。
_REASON_HERO_BINDING_MISSING: Final[str] = "hero_binding_missing"
#: member 的 Variant 详情图列表为空（少于 1 张详情图）。
_REASON_DETAIL_MEDIA_MISSING: Final[str] = "detail_media_missing"
#: 依赖调用抛出非稳定异常（原异常经 __cause__ 保留给受控日志）。
_REASON_DEPENDENCY_FAILURE: Final[str] = "dependency_failure"

#: 固定公开 message（静态文本；不回显 plan/product/revision/variant/sku/版本值）。
_MSG_PLAN_TYPE: Final[str] = \
    "the media selection resolver requires a ListingPlan"
_MSG_HERO_REFS_EMPTY: Final[str] = \
    "the plan froze no hero version refs"
_MSG_HERO_REFS_AMBIGUOUS: Final[str] = \
    "hero version refs cannot be assigned to plan members"
_MSG_REVISION_MISSING: Final[str] = \
    "the source product revision is missing"
_MSG_PRODUCT_TYPE: Final[str] = \
    "the product revision reader returned an invalid value"
_MSG_PRODUCT_DRIFT: Final[str] = \
    "the decoded product identity does not match the plan"
_MSG_STRUCTURE: Final[str] = \
    "the decoded product structure is invalid"
_MSG_DUPLICATE_VARIANT: Final[str] = \
    "the decoded product contains duplicate variant keys"
_MSG_MEMBER_VARIANT_MISSING: Final[str] = \
    "a plan member variant is absent from the source revision"
_MSG_VARIANT_SKU_MISSING: Final[str] = \
    "a plan member variant has no allocated internal sku"
_MSG_SKU_MISMATCH: Final[str] = \
    "a plan member sku does not match its variant allocation"
_MSG_HERO_VERSION_MISSING: Final[str] = \
    "a selected hero version does not exist"
_MSG_HERO_VERSION_TYPE: Final[str] = \
    "the hero version reader returned an invalid value"
_MSG_HERO_PRODUCT_MISMATCH: Final[str] = \
    "a selected hero version belongs to another product"
_MSG_HERO_NOT_APPROVED: Final[str] = \
    "a selected hero version is not approved"
_MSG_HERO_BINDING_MISSING: Final[str] = \
    "a plan member variant lacks a hero binding in its hero version"
_MSG_DETAIL_MISSING: Final[str] = \
    "a plan member variant has no ordered detail media"
_MSG_DEPENDENCY_FAILURE: Final[str] = \
    "the media selection dependency failed"


@runtime_checkable
class ProductRevisionReader(Protocol):
    """最小 Product Revision 只读 reader Port（组合根注入；只读、无写入）。

    ``get`` 签名与 ``ProductCoreRevisionAdapter.get`` 对齐：按
    ``(product_key, revision_id)`` 返回**严格解码**的 ``core.v2 Product``
    （canonical 两份文档 + product_key + 逐 sha filename 集合一致，损坏
    fail-closed）；不存在返回 None。本模块不导入具体实现。
    """

    def get(self, product_key: str, revision_id: str) -> Product | None:
        """读取指定 Revision 的严格 Product；不存在返回 None。"""


@runtime_checkable
class HeroVersionReader(Protocol):
    """最小 Hero 版本只读 reader Port（组合根注入；只读、无写入）。

    ``get`` 签名与 ``HeroVersionRepository.get`` 对齐：按 ``hero_version_id``
    返回不可变 ``HeroVersion`` 快照（含全部绑定与状态）；不存在返回 None，
    损坏行由实现 fail-closed。本模块只使用该只读方法。
    """

    def get(self, hero_version_id: str) -> HeroVersion | None:
        """读取一个 Hero 版本的完整不可变快照；不存在返回 None。"""


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含固定 field + reason，不回显值）。"""
    return InvalidArgumentError(message, details={"field": field,
                                                   "reason": reason})


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（漂移/状态阻断；details 只含固定 field + reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(
            field, _REASON_DEPENDENCY_INVALID,
            f"the media selection resolver requires a {field} dependency")


class ProductCorePlanMediaSelectionResolver:
    """Plan → ``PlanMediaSelection`` 的 product-core/Files 只读解析器（无自有 IO）。

    构造注入两个最小只读 Port：

    - ``products``：``ProductRevisionReader`` —— 按冻结 Revision 严格读取
      ``core.v2 Product``（含 Variant ``detail_media_refs``）。
    - ``heroes``：``HeroVersionReader`` —— 按冻结 ``hero_version_refs`` 读取
      ``HeroVersion``（每 Variant 一条内容寻址主图绑定）。

    ``resolve_media_selection(plan)`` 为确定性只读解析：每个 plan member 恰一张
    主图（hero ordinal 0，来自该 member 对应已批准 hero 版本对该 Variant 的
    绑定）+ 至少一张有序详情图（detail ordinal 从 0 递增，来自源 Revision 该
    Variant 冻结列表）；任何缺失/重复/漂移/未批准版本/少于 1 主图或 1 详情图
    都以稳定 ``CommerceOpsError`` 阻断，**绝不返回部分选择**；不读原图 bytes、
    不写数据库/Files、不访问渠道。同一实例无状态，重复调用结果一致。
    """

    __slots__ = ("_products", "_heroes")

    def __init__(
        self,
        *,
        products: ProductRevisionReader,
        heroes: HeroVersionReader,
    ) -> None:
        _require_dependency(products, ProductRevisionReader, "products")
        _require_dependency(heroes, HeroVersionReader, "heroes")
        self._products = products
        self._heroes = heroes

    # ------------------------------------------------------------ 入口

    def resolve_media_selection(self, plan: ListingPlan) -> PlanMediaSelection:
        """把 Listing Plan 解析为媒体选择（只读；不执行任何上传/存储）。

        返回覆盖每个 plan member 的不可变 ``PlanMediaSelection``；数据源缺失、
        归属漂移、未批准 hero 版本或成员媒体不完整（缺主图 / 缺详情图）一律
        fail-closed 抛稳定 ``CommerceOpsError``。
        """
        if not isinstance(plan, ListingPlan):
            raise _invalid("plan", _REASON_PLAN_INVALID, _MSG_PLAN_TYPE)
        product = self._load_source_product(plan)
        variants = _index_variants(product)
        from core.v2.media_identity import product_media_groups
        assets = self._resolve_assets(plan, variants, product_media_groups(product))
        return build_media_selection(plan=plan, assets=assets)

    # ------------------------------------------------------------ 读取链路

    def _load_source_product(self, plan: ListingPlan) -> Product:
        """按 ``(plan.product_key, plan.source_revision_id)`` 严格读取源 Product。

        reader 返回 None（源 Revision 缺失）→ ``NotFoundError``；返回类型违约
        或解码 Product 的 ``product_key`` 与 plan 不一致（身份漂移）→ 稳定
        ``InvalidStateError``，绝不伪装成「无 Revision」也不继续用漂移数据解析。
        """
        value = self._call(
            self._products.get,
            plan.product_key,
            plan.source_revision_id,
            field="products",
        )
        if value is None:
            raise NotFoundError(
                _MSG_REVISION_MISSING,
                details={"field": "products", "reason": _REASON_REVISION_NOT_FOUND},
            )
        if not isinstance(value, Product):
            raise _state("products", _REASON_PRODUCT_INVALID, _MSG_PRODUCT_TYPE)
        decoded_key = getattr(value, "product_key", None)
        if not isinstance(decoded_key, str) or decoded_key != plan.product_key:
            raise _state("product", _REASON_PRODUCT_KEY_MISMATCH, _MSG_PRODUCT_DRIFT)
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
            raise InvalidStateError(
                _MSG_DEPENDENCY_FAILURE,
                details={"field": field, "reason": _REASON_DEPENDENCY_FAILURE},
            ) from exc

    # ------------------------------------------------------------ 解析

    def _resolve_assets(
        self,
        plan: ListingPlan,
        variants: dict[str, Variant],
        variant_groups: dict[str, str],
    ) -> tuple[PlanMediaAssetRef, ...]:
        """逐 plan member（计划顺序）解析 hero + detail 素材（首个失败整体阻断）。

        hero 版本布局：refs 恰 1 个 → 全部 member 共享（单 Listing）；refs 数
        等于 members 数 → 按计划顺序一一对应（每 SKU 独立 Listing）；其余数量
        fail-closed，不猜测 member 归属。每个被使用版本做归属/批准核对，缺绑定
        或缺详情图即阻断；素材完整覆盖与 canonical 顺序由 ``PlanMediaSelection``
        构造统一校验。
        """
        refs = plan.hero_version_refs
        if plan.members[0].packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
            if len(plan.members) != 1:
                raise _state("members", "bundle_member_count", "a fixed bundle must have one plan member")
            member = plan.members[0]
            if member.hero_sha256 is None or not member.detail_sha256s:
                raise _state("media", "fixed_bundle_media_incomplete", "a fixed bundle requires a hero and detail media")
            assets = [PlanMediaAssetRef(
                internal_sku=None,
                sale_key=member.sale_key,
                media_id=member.hero_sha256,
                sha256=member.hero_sha256,
                role=MediaRole.HERO,
                ordinal=0,
            )]
            assets.extend(
                PlanMediaAssetRef(
                    internal_sku=None,
                    sale_key=member.sale_key,
                    media_id=sha,
                    sha256=sha,
                    role=MediaRole.DETAIL,
                    ordinal=ordinal,
                )
                for ordinal, sha in enumerate(member.detail_sha256s)
            )
            return tuple(assets)
        if not refs:
            raise _state("hero_version_refs", _REASON_HERO_REFS_EMPTY,
                         _MSG_HERO_REFS_EMPTY)
        member_count = len(plan.members)
        if len(refs) == 1:
            # 单 Listing（典型 ONE_LISTING_WITH_VARIATIONS）：全部 member 共享
            # 这一个主图版本（各 member 只取该版本对自身 Variant 的绑定）。
            refs_for_members = (refs[0],) * member_count
        elif len(refs) == member_count:
            # 每 SKU 独立 Listing：plan 冻结的 refs 顺序 == members 顺序。
            refs_for_members = tuple(refs)
        else:
            raise _state(
                "hero_version_refs", _REASON_HERO_REFS_AMBIGUOUS,
                _MSG_HERO_REFS_AMBIGUOUS)

        loaded_versions: dict[str, HeroVersion] = {}
        assets: list[PlanMediaAssetRef] = []
        for member, hero_ref in zip(plan.members, refs_for_members):
            variant = self._member_variant(member, variants)
            version = self._load_hero_version(plan, hero_ref, loaded_versions)
            from dataclasses import replace
            resolved = replace(version, bindings=version.resolved_bindings(variant_groups))
            hero_sha = self._hero_sha_for(variant, resolved)
            detail_refs = getattr(variant, "detail_media_refs", None)
            if not isinstance(detail_refs, tuple) or not detail_refs:
                raise _state(
                    "detail_media_refs", _REASON_DETAIL_MEDIA_MISSING,
                    _MSG_DETAIL_MISSING)
            # 主图：恰一张、ordinal 0；media_id == sha256（内容寻址唯一媒体身份）。
            assets.append(PlanMediaAssetRef(
                internal_sku=member.internal_sku,
                media_id=hero_sha,
                sha256=hero_sha,
                role=MediaRole.HERO,
                ordinal=0,
            ))
            # 详情图：源 Revision 冻结的该 Variant 独立有序列表，ordinal 从 0
            # 递增；同一 sha 可跨 Variant 复用（各自独立条目，不上传层去重）。
            for ordinal, ref in enumerate(detail_refs):
                if not isinstance(ref, MediaRef):
                    raise _state("product", _REASON_INVALID_STRUCTURE,
                                 _MSG_STRUCTURE)
                sha = ref.sha256
                assets.append(PlanMediaAssetRef(
                    internal_sku=member.internal_sku,
                    media_id=sha,
                    sha256=sha,
                    role=MediaRole.DETAIL,
                    ordinal=ordinal,
                ))
        return tuple(assets)

    @staticmethod
    def _member_variant(
        member: Any,
        variants: dict[str, Variant],
    ) -> Variant:
        """按 ``member.variant_key`` 定位 Variant 并复核 SKU 归属（fail-closed）。

        Variant 缺失（源 Revision 与 plan 漂移）→ 稳定阻断；Variant 未分配 SKU
        → 稳定阻断；``variant.sku.internal_sku`` 与 ``member.internal_sku`` 不
        一致（归属漂移）→ 稳定阻断。任何错误不回显 member/sku/variant 值。
        """
        variant = variants.get(member.variant_key)
        if variant is None:
            raise _state("variant_key", _REASON_MEMBER_VARIANT_MISSING,
                         _MSG_MEMBER_VARIANT_MISSING)
        sku_ref = getattr(variant, "sku", None)
        if sku_ref is None:
            raise _state("sku", _REASON_VARIANT_SKU_MISSING,
                         _MSG_VARIANT_SKU_MISSING)
        variant_sku = getattr(sku_ref, "internal_sku", None)
        if not isinstance(variant_sku, str) or variant_sku != member.internal_sku:
            raise _state("sku", _REASON_MEMBER_SKU_MISMATCH, _MSG_SKU_MISMATCH)
        return variant

    def _load_hero_version(
        self,
        plan: ListingPlan,
        hero_ref: str,
        loaded: dict[str, HeroVersion],
    ) -> HeroVersion:
        """读取并核对一个 hero 版本引用（存在/类型/归属/已批准；fail-closed）。

        ``loaded`` 为本轮解析的按 ref 缓存（同 ref 只读取一次）。版本缺失 →
        ``NotFoundError``；返回类型违约 → 稳定阻断；``product_key`` 与 plan
        不一致（归属漂移）→ 稳定阻断；非 READY/ARCHIVED（DRAFT = 未批准版本）
        → 稳定阻断。
        """
        cached = loaded.get(hero_ref)
        if cached is not None:
            return cached
        value = self._call(self._heroes.get, hero_ref, field="heroes")
        if value is None:
            raise NotFoundError(
                _MSG_HERO_VERSION_MISSING,
                details={"field": "heroes",
                         "reason": _REASON_HERO_VERSION_NOT_FOUND},
            )
        if not isinstance(value, HeroVersion):
            raise _state("heroes", _REASON_HERO_VERSION_INVALID,
                         _MSG_HERO_VERSION_TYPE)
        if value.product_key != plan.product_key:
            raise _state("heroes", _REASON_HERO_PRODUCT_MISMATCH,
                         _MSG_HERO_PRODUCT_MISMATCH)
        if value.status not in (HeroVersionStatus.READY,
                                HeroVersionStatus.ARCHIVED):
            raise _state("heroes", _REASON_HERO_VERSION_NOT_APPROVED,
                         _MSG_HERO_NOT_APPROVED)
        loaded[hero_ref] = value
        return value

    @staticmethod
    def _hero_sha_for(variant: Variant, version: HeroVersion) -> str:
        """该 member 在其对应 hero 版本中的主图 sha256（缺绑定即阻断）。

        按 ``variant.variant_id`` 在版本绑定中定位**恰一条**主图引用；绑定缺失
        （该 Variant 无主图）→ 稳定阻断。绑定 sha 由 ``HeroVersionBinding``
        构造保证为小写 64 位十六进制。错误不回显 variant/sha 值。
        """
        variant_id = getattr(variant, "variant_id", None)
        bindings = getattr(version, "bindings", None)
        if not isinstance(variant_id, str) or not isinstance(bindings, tuple):
            raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        for binding in bindings:
            if getattr(binding, "variant_id", None) == variant_id:
                sha = getattr(binding, "sha256", None)
                if not isinstance(sha, str):
                    raise _state("product", _REASON_INVALID_STRUCTURE,
                                 _MSG_STRUCTURE)
                return sha
        raise _state("heroes", _REASON_HERO_BINDING_MISSING,
                     _MSG_HERO_BINDING_MISSING)


def _index_variants(product: Product) -> dict[str, Variant]:
    """索引 Product 全部 Style/Variant（variant_key → Variant；结构违约 fail-closed）。

    解码 Product 已保证 Style/Variant 类型与 key 唯一，这里做防御性复核：坏结构
    或重复 ``variant_key`` 一律稳定阻断，不静默跳过/去重/修复。
    """
    styles = getattr(product, "styles", None)
    if not isinstance(styles, tuple):
        raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
    index: dict[str, Variant] = {}
    for style in styles:
        if not isinstance(style, Style):
            raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        variant_items = getattr(style, "variants", None)
        if not isinstance(variant_items, tuple):
            raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        for variant in variant_items:
            if not isinstance(variant, Variant):
                raise _state("product", _REASON_INVALID_STRUCTURE,
                             _MSG_STRUCTURE)
            key = getattr(variant, "variant_key", None)
            if not isinstance(key, str) or key in index:
                raise _state("variant_key", _REASON_DUPLICATE_VARIANT_KEY,
                             _MSG_DUPLICATE_VARIANT)
            index[key] = variant
    return index


__all__ = [
    "HeroVersionReader",
    "ProductCorePlanMediaSelectionResolver",
    "ProductRevisionReader",
]
