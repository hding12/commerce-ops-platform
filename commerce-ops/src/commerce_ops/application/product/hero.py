"""``commerce_ops.application.product.hero``：共享 Hero 主图版本纯 Application 合同（S3-03D1a）。

本模块是初始主图版本相关符号的**唯一权威实现位置**（S3-03D1a 冻结；原 S3-03C2
位于 ``intake.compile`` 的 ``HeroVersionBinding`` / ``InitialHeroVersionIntent``
定义整体迁移至此，供 ``application.product.apply``（S3-03D Product Apply 扩展）
与 ``application.intake.compile``（S3-03C Intake 编译器）复用）：

- ``HeroVersionBinding``：活动 Variant 的一条内容寻址 hero 绑定（正式
  ``variant_id`` + 小写 64 位 hex SHA-256；``sha256`` 引用统一 MediaBlob）。
- ``InitialHeroVersionIntent``：初始主图版本 intent —— 自包含 ``hero_version_id`` /
  ``product_key`` / ``version_name`` / 有序 bindings；S3-03D 把它作为
  ``ProductApplyRequest`` 的可选附加意图（None = 普通/迁移 Product Apply 无初始
  主图版本），并与 Mutation intent / SKU intent 一同纳入同一 ``mutation_id`` 的
  pending 持久化。
- ``ReadyHeroVersion``：首次 Apply 提交为 ``READY`` 的**不可变版本记录**（V2
  10.3 数据合同）：``version_name`` + ``name_key``（Unicode ``casefold()`` 派生，
  数据库强制 ``(product_key, name_key)`` 唯一）+ 有序 bindings + ``created_by`` +
  ``created_at``。状态机 ``DRAFT -> READY -> ARCHIVED`` 中 S3-03 只落 READY 终态；
  DRAFT 编辑与 ARCHIVED 操作属于 Stage 4，本模块/本阶段不实现。
- ``encode_initial_hero_version_intent`` / ``decode_initial_hero_version_intent`` /
  ``encode_ready_hero_version`` / ``decode_ready_hero_version``：**严格 canonical
  JSON** 编解码（与 ``apply.encode_sku_allocation_request`` 同一纪律：紧凑、键排序、
  ASCII 转义、拒绝重复键/非有限常量/未知键/顶层非 object/非 canonical 文本/损坏
  DTO；解码后 re-encode 逐字节复核；错误 details 只含固定 ``field`` + ``reason``）。

纪律（V2 10.3 + S3-03D 合同 §7.1）：

- 版本名规则（DTO 构造即执行，与 S3-03C 编译期同一规则，两处共用本模块）：
  严格 1–60 字符；只允许 Unicode 字母 / 十进制数字 / ``-`` / ``_``；拒绝一切
  Unicode 空白（半/全角空格、Tab/换行/CR、NBSP、行/段分隔符等）与标点/符号/emoji/
  组合变音符；**不 strip、不 normalize**；公开错误不回显名称值。
- ``name_key = version_name.casefold()``（应用层 Unicode casefold；``ReadyHeroVersion``
  构造时强制一致性，值永不漂移）。
- 动态值永不进入 ``repr`` 或公开错误：``repr`` 恒为 ``<redacted>``；错误 message
  为静态文本，details 只含固定 ``field``/``reason``。
- 只做纯内存/纯转换：本模块不实现 SQL、文件 IO、网络、时钟、随机 ID、Repository、
  Intake Session 状态编排或 Stage 4 克隆/编辑/归档。只用 Python 标准库 +
  ``application.contracts``；不导入 infrastructure / adapters / cli / web。
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final

from commerce_ops.application.contracts import InvalidArgumentError
from .gallery import GalleryAssetFact

# ---------------------------------------------------------------------------
# 稳定 details.reason / 常量（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: hero intent DTO/装配形状非法（bindings 类型/身份/内容破坏）
_REASON_HERO_INTENT_INVALID = "hero_intent_invalid"
#: 版本名违反 V2 10.3 规则（1–60 字符；仅 Unicode 字母/数字/'-'/'_'；无任何空白）
_REASON_HERO_VERSION_NAME_INVALID = "hero_version_name_invalid"
#: READY 记录 DTO 非法
_REASON_READY_HERO_INVALID = "ready_hero_invalid"
#: name_key 与 version_name.casefold() 不一致
_REASON_NAME_KEY_MISMATCH = "name_key_mismatch"
#: created_at 缺失 / 类型错 / naive
_REASON_CREATED_AT_INVALID = "created_at_invalid"

#: V2 10.3 初始主图版本名最大长度（严格 1–60）。
_MAX_HERO_VERSION_NAME_LENGTH: Final[int] = 60
#: sha256：64 位小写十六进制。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
#: 控制字符（任意 C0 + DEL）。
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")

#: InitialHeroVersionIntent canonical JSON 根键。
_INTENT_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {"hero_version_id", "product_key", "version_name", "bindings", "gallery_assets"}
)
#: ReadyHeroVersion canonical JSON 根键。
_RECORD_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {"hero_version_id", "product_key", "version_name", "name_key",
     "bindings", "created_by", "created_at"}
)
#: binding canonical JSON 键。
_BINDING_KEYS: Final[frozenset[str]] = frozenset({"variant_id", "sha256"})


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _require_identity(value: object, field: str) -> None:
    """身份/token 字段：非空、无控制字符（原样保留，不 strip、不 normalize）。

    与 S3-03C 编译器迁移前语义一致：只拒绝非字符串、空/纯空白与控制字符；合法值
    原样存入 DTO。``details`` 只含固定 field/reason，不回显输入值。
    """
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string")
    if not value.strip():
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _CONTROL_RE.search(value) is not None:
        raise _invalid(field, "control_characters",
                       f"{field} must not contain control characters")


def require_hero_version_name(value: object) -> None:
    """V2 10.3 主图版本名规则：严格 1–60 字符，仅 Unicode 字母/数字/'-'/'_'。

    对输入**原样校验，不 strip、不 normalize**：长度按原始字符计数；只允许 Unicode
    字母（``L*``）、十进制数字（``Nd``）与 ASCII ``-``/``_``。因此一切 Unicode
    空白（半/全角空格、Tab/换行/CR、NBSP、行/段分隔符等）与标点、符号、emoji、
    组合变音符一律拒绝。公开错误不回显名称值。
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


def derive_hero_version_name_key(version_name: str) -> str:
    """``version_name`` 的权威 ``name_key``：应用层 Unicode ``casefold()``。

    V2 10.3：单 Product 内名称不区分大小写唯一；数据库以 ``(product_key,
    name_key)`` 强制唯一。调用方必须先经 ``require_hero_version_name`` 校验。
    """
    return version_name.casefold()


# ---------------------------------------------------------------------------
# HeroVersionBinding
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroVersionBinding:
    """活动 Variant 的一条内容寻址 hero 绑定（正式 ``variant_id`` + sha256）。

    构造即校验：``variant_id`` 为非空身份 token；``sha256`` 为小写 64 位十六进制
    （与统一内容寻址 MediaBlob 引用一致）。``repr`` 恒为 ``<redacted>``；失败抛
    稳定 ``InvalidArgumentError``（details 只含 field/reason，不回显输入值）。
    """

    variant_id: str
    sha256: str

    def __init__(self, variant_id: object, sha256: object) -> None:
        _require_identity(variant_id, "variant_id")
        if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
            raise _invalid("sha256", _REASON_HERO_INTENT_INVALID,
                           "binding sha256 must be 64 lowercase hex characters")
        object.__setattr__(self, "variant_id", variant_id)
        object.__setattr__(self, "sha256", sha256)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# InitialHeroVersionIntent
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class InitialHeroVersionIntent:
    """初始主图版本 intent（独立于严格 Product Revision manifest；自包含身份）。

    - ``hero_version_id``：正式版本 ID（S3-03D 提交为 ``READY`` 时使用；只来自
      调用方显式计划，本模块不生成、不临时发明）。
    - ``product_key``：所属 Product 的正式 product_key。
    - ``version_name``：审核稿命名（``ProposalDraft.initial_hero_version_name``）；
      构造即执行 V2 10.3 名称规则（``require_hero_version_name``）。
    - ``bindings``：按 Product 遍历顺序的每活动 Variant 恰一条内容寻址 hero
      绑定（全量覆盖由 ``apply.ProductApplyRequest`` 与 Intake 编译器双重校验）。

    S3-03 不实现版本切换/编辑/归档/渠道发送（Stage 4 职责）。``repr`` 恒为
    ``<redacted>``；失败抛稳定 ``InvalidArgumentError``，不回显输入值。
    """

    hero_version_id: str
    product_key: str
    version_name: str
    bindings: tuple[HeroVersionBinding, ...]
    gallery_assets: tuple[GalleryAssetFact, ...]

    def __init__(
        self,
        hero_version_id: object,
        product_key: object,
        version_name: object,
        bindings: object,
        gallery_assets: object = (),
    ) -> None:
        _require_identity(hero_version_id, "hero_version_id")
        _require_identity(product_key, "product_key")
        require_hero_version_name(version_name)
        if not isinstance(bindings, (list, tuple)):
            raise _invalid("bindings", _REASON_HERO_INTENT_INVALID,
                           "hero version bindings must be a sequence")
        cleaned: list[HeroVersionBinding] = []
        for index, item in enumerate(bindings):
            if not isinstance(item, HeroVersionBinding):
                raise _invalid(f"bindings[{index}]", _REASON_HERO_INTENT_INVALID,
                               "bindings must contain HeroVersionBinding values")
            cleaned.append(item)
        object.__setattr__(self, "hero_version_id", hero_version_id)
        object.__setattr__(self, "product_key", product_key)
        object.__setattr__(self, "version_name", version_name)
        object.__setattr__(self, "bindings", tuple(cleaned))
        if not isinstance(gallery_assets, (list, tuple)):
            raise _invalid("gallery_assets", _REASON_HERO_INTENT_INVALID,
                           "gallery assets must be a sequence")
        assets = tuple(gallery_assets)
        if any(not isinstance(item, GalleryAssetFact) for item in assets):
            raise _invalid("gallery_assets", _REASON_HERO_INTENT_INVALID,
                           "gallery assets must contain GalleryAssetFact values")
        if len({item.sha256 for item in assets}) != len(assets):
            raise _invalid("gallery_assets", _REASON_HERO_INTENT_INVALID,
                           "gallery assets must not repeat a sha256")
        object.__setattr__(self, "gallery_assets", assets)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# ReadyHeroVersion（READY 记录）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class ReadyHeroVersion:
    """一次首次 Apply 提交为 ``READY`` 的不可变主图版本记录（V2 10.3 数据合同）。

    - ``hero_version_id`` / ``product_key``：版本身份（自包含；product_key 标识
      所属 Product）。
    - ``version_name`` / ``name_key``：用户自定义版本名 + 应用层 Unicode
      ``casefold()`` 派生的 ``name_key``（构造强制 ``name_key ==
      version_name.casefold()``；数据库强制 ``(product_key, name_key)`` 唯一）。
    - ``bindings``：初始版本的有序内容寻址 hero 绑定（S3-03 每条绑定固定
      ``sort_order=0``；完整覆盖由编译器/UoW 双重校验，不在本 DTO 猜测 Product）。
    - ``created_by``：创建者（从持久 MutationIntent 的 ``ExecutionContext.actor``
      派生；S3-03D 不在 Repository 内另读时钟/身份）。
    - ``created_at``：显式完成时刻（timezone-aware；构造时规范化为 UTC）。

    状态固定为 ``READY``（S3-03 不公开 DRAFT 编辑或 ARCHIVED 操作）。``repr``
    恒为 ``<redacted>``；失败抛稳定 ``InvalidArgumentError``，不回显输入值。
    """

    hero_version_id: str
    product_key: str
    version_name: str
    name_key: str
    bindings: tuple[HeroVersionBinding, ...]
    created_by: str
    created_at: datetime

    def __init__(
        self,
        hero_version_id: object,
        product_key: object,
        version_name: object,
        name_key: object,
        bindings: object,
        created_by: object,
        created_at: object,
    ) -> None:
        _require_identity(hero_version_id, "hero_version_id")
        _require_identity(product_key, "product_key")
        require_hero_version_name(version_name)
        if not isinstance(name_key, str) or not name_key.strip():
            raise _invalid("name_key", _REASON_NAME_KEY_MISMATCH,
                           "name_key must be a non-empty string")
        expected_key = derive_hero_version_name_key(version_name)
        if name_key != expected_key:
            raise _invalid("name_key", _REASON_NAME_KEY_MISMATCH,
                           "name_key must equal the version name casefold")
        if not isinstance(bindings, (list, tuple)):
            raise _invalid("bindings", _REASON_READY_HERO_INVALID,
                           "hero version bindings must be a sequence")
        cleaned: list[HeroVersionBinding] = []
        for index, item in enumerate(bindings):
            if not isinstance(item, HeroVersionBinding):
                raise _invalid(f"bindings[{index}]", _REASON_READY_HERO_INVALID,
                               "bindings must contain HeroVersionBinding values")
            cleaned.append(item)
        _require_identity(created_by, "created_by")
        if not isinstance(created_at, datetime):
            raise _invalid("created_at", _REASON_CREATED_AT_INVALID,
                           "created_at must be a datetime")
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise _invalid("created_at", _REASON_CREATED_AT_INVALID,
                           "created_at must be timezone-aware")
        object.__setattr__(self, "hero_version_id", hero_version_id)
        object.__setattr__(self, "product_key", product_key)
        object.__setattr__(self, "version_name", version_name)
        object.__setattr__(self, "name_key", name_key)
        object.__setattr__(self, "bindings", tuple(cleaned))
        object.__setattr__(self, "created_by", created_by)
        object.__setattr__(self, "created_at", created_at.astimezone(timezone.utc))

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 严格 canonical JSON 编解码（与 apply.encode_sku_allocation_request 同一纪律）
# ---------------------------------------------------------------------------


class _StrictJsonError(Exception):
    """内部：严格 JSON 校验失败。只携带稳定 reason，不携带正文内容。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _reject_json_constant(constant: str) -> Any:
    """``parse_constant``：任何非有限常量（NaN/Infinity/-Infinity）一律拒绝。"""
    raise _StrictJsonError("non_finite")


def _unique_key_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook``：任意层级重复键直接失败（不 last-key-wins）。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictJsonError("duplicate_key")
        result[key] = value
    return result


def _reject_non_finite_values(value: Any) -> None:
    """递归拒绝解析结果中的非有限 float（如 ``1e999`` 溢出产生的 inf）。"""
    if isinstance(value, dict):
        for item in value.values():
            _reject_non_finite_values(item)
    elif isinstance(value, list):
        for item in value:
            _reject_non_finite_values(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise _StrictJsonError("non_finite")


def _codec_error(field: str, reason: str, message: str) -> InvalidArgumentError:
    """canonical 编解码稳定错误：不回显正文/输入值。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _reject_unknown_keys(value: dict[str, Any], allowed: frozenset[str],
                         *, field: str, message: str) -> None:
    for key in value:
        if key not in allowed:
            raise _codec_error(field, "unknown_key", message)


def _decode_bindings(raw: object, *, field: str,
                     message: str) -> tuple[HeroVersionBinding, ...]:
    """解码 canonical ``bindings`` 数组（形状/未知键 fail-closed；DTO 语义由
    构造器二次校验并传播其稳定 details）。"""
    if not isinstance(raw, list):
        raise _codec_error(field, "invalid_bindings", message)
    bindings: list[HeroVersionBinding] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise _codec_error(field, "invalid_binding", message)
        _reject_unknown_keys(item, _BINDING_KEYS, field=field, message=message)
        bindings.append(HeroVersionBinding(
            variant_id=item.get("variant_id"),
            sha256=item.get("sha256"),
        ))
    return tuple(bindings)


def _parse_common_json(text: object, *, field: str,
                       message: str) -> dict[str, Any]:
    """严格 JSON 文本解析（形状/常量/重复键；返回顶层 object）。"""
    if not isinstance(text, str):
        raise _codec_error(field, "invalid_type", message)
    if not text or not text.strip():
        raise _codec_error(field, "empty", message)
    if text != text.strip():
        raise _codec_error(field, "not_canonical", message)
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_unique_key_object,
            parse_constant=_reject_json_constant,
        )
        _reject_non_finite_values(parsed)
    except _StrictJsonError as exc:
        raise _codec_error(field, exc.reason, message) from None
    except json.JSONDecodeError:
        raise _codec_error(field, "invalid_json", message) from None
    if not isinstance(parsed, dict):
        raise _codec_error(field, "not_object", message)
    return parsed


# ---------------------------------------------------------------- intent codec


def encode_initial_hero_version_intent(intent: object) -> str:
    """把已校验 ``InitialHeroVersionIntent`` 编码为严格 canonical JSON 文本。

    确定性：紧凑（``separators=(",", ":")``）、键排序（``sort_keys=True``）、
    ASCII 转义（``ensure_ascii=True``）、拒绝非有限数值（``allow_nan=False``）；
    同输入恒得同文本。``version_name`` 不在此重复校验（构造期已执行 V2 10.3）。
    """
    if not isinstance(intent, InitialHeroVersionIntent):
        raise InvalidArgumentError(
            "intent must be a validated InitialHeroVersionIntent",
            details={"field": "hero_intent", "reason": "invalid_type"},
        )
    payload: dict[str, Any] = {
        "hero_version_id": intent.hero_version_id,
        "product_key": intent.product_key,
        "version_name": intent.version_name,
        "bindings": [
            {"variant_id": binding.variant_id, "sha256": binding.sha256}
            for binding in intent.bindings
        ],
    }
    if intent.gallery_assets:
        payload["gallery_assets"] = [
            {"sha256": item.sha256, "basename": item.basename,
             "image_format": item.image_format, "width": item.width,
             "height": item.height, "byte_size": item.byte_size}
            for item in intent.gallery_assets
        ]
    try:
        return json.dumps(
            payload,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError(
            "hero intent encoding failed",
            details={"field": "hero_intent_json", "reason": "encoding_failed"},
        ) from exc


def decode_initial_hero_version_intent(text: object) -> InitialHeroVersionIntent:
    """严格解码 canonical Hero intent 文本回 ``InitialHeroVersionIntent``。

    拒绝（全部稳定 reason，不回显正文/名称）：非字符串（``invalid_type``）、
    空串（``empty``）、首尾空白（``not_canonical``）、非法 JSON
    （``invalid_json``）、非有限常量与溢出形态（``non_finite``）、任意层级重复键
    （``duplicate_key``）、顶层非 object（``not_object``）、未知键
    （``unknown_key``）、bindings 形状损坏（``invalid_bindings`` /
    ``invalid_binding``）与无法 roundtrip 的乱序/非紧凑/转义非规范形态
    （``not_canonical``）。字段语义（版本名 V2 10.3、身份 token、sha256）由
    ``InitialHeroVersionIntent`` / ``HeroVersionBinding`` 构造器二次校验，其稳定
    details 原样传播（不回显输入值）。
    """
    message = "hero_intent_json is not a strictly canonical initial hero version intent"
    parsed = _parse_common_json(text, field="hero_intent_json", message=message)
    _reject_unknown_keys(parsed, _INTENT_ROOT_KEYS, field="hero_intent_json",
                         message=message)
    bindings = _decode_bindings(parsed.get("bindings"), field="hero_intent_json",
                                message=message)
    raw_assets = parsed.get("gallery_assets", [])
    if not isinstance(raw_assets, list):
        raise _codec_error("hero_intent_json", "invalid_gallery_assets", message)
    assets: list[GalleryAssetFact] = []
    asset_keys = frozenset({"sha256", "basename", "image_format", "width", "height", "byte_size"})
    for item in raw_assets:
        if not isinstance(item, dict) or set(item) != asset_keys:
            raise _codec_error("hero_intent_json", "invalid_gallery_asset", message)
        try:
            assets.append(GalleryAssetFact(**item))
        except InvalidArgumentError as exc:
            raise _codec_error("hero_intent_json", "invalid_gallery_asset", message) from exc
    intent = InitialHeroVersionIntent(
        hero_version_id=parsed.get("hero_version_id"),
        product_key=parsed.get("product_key"),
        version_name=parsed.get("version_name"),
        bindings=bindings,
        gallery_assets=assets,
    )
    if encode_initial_hero_version_intent(intent) != text:
        raise _codec_error("hero_intent_json", "not_canonical", message)
    return intent


# ---------------------------------------------------------------- ready codec


def _decode_iso_datetime(value: object, *, field: str,
                         message: str) -> datetime:
    """canonical ``created_at``：ISO-8601 aware datetime → UTC（非法稳定拒绝）。"""
    if not isinstance(value, str):
        raise _codec_error(field, "invalid_datetime", message)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _codec_error(field, "invalid_datetime", message) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _codec_error(field, "invalid_datetime", message)
    return parsed.astimezone(timezone.utc)


def encode_ready_hero_version(record: object) -> str:
    """把已校验 ``ReadyHeroVersion`` 编码为严格 canonical JSON 文本。

    ``created_at`` 规范化为 UTC ISO-8601（``+00:00``）；同输入恒得同文本。
    """
    if not isinstance(record, ReadyHeroVersion):
        raise InvalidArgumentError(
            "record must be a validated ReadyHeroVersion",
            details={"field": "hero_record", "reason": "invalid_type"},
        )
    payload: dict[str, Any] = {
        "hero_version_id": record.hero_version_id,
        "product_key": record.product_key,
        "version_name": record.version_name,
        "name_key": record.name_key,
        "bindings": [
            {"variant_id": binding.variant_id, "sha256": binding.sha256}
            for binding in record.bindings
        ],
        "created_by": record.created_by,
        "created_at": record.created_at.astimezone(timezone.utc).isoformat(),
    }
    try:
        return json.dumps(
            payload,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError(
            "hero record encoding failed",
            details={"field": "hero_record_json", "reason": "encoding_failed"},
        ) from exc


def decode_ready_hero_version(text: object) -> ReadyHeroVersion:
    """严格解码 canonical READY Hero 记录文本回 ``ReadyHeroVersion``。

    拒绝规则同 ``decode_initial_hero_version_intent``；额外要求 ``created_at`` 为
    合法 timezone-aware ISO-8601 且非 UTC 偏移会在 roundtrip 复核中拒绝
    （``invalid_datetime`` / ``not_canonical``）；``name_key`` 与
    ``version_name.casefold()`` 不一致由 ``ReadyHeroVersion`` 构造器拒绝（稳定
    ``name_key_mismatch``，不回显名称）。
    """
    message = "hero_record_json is not a strictly canonical ready hero version record"
    parsed = _parse_common_json(text, field="hero_record_json", message=message)
    _reject_unknown_keys(parsed, _RECORD_ROOT_KEYS, field="hero_record_json",
                         message=message)
    bindings = _decode_bindings(parsed.get("bindings"), field="hero_record_json",
                                message=message)
    created_at = _decode_iso_datetime(parsed.get("created_at"),
                                      field="hero_record_json", message=message)
    record = ReadyHeroVersion(
        hero_version_id=parsed.get("hero_version_id"),
        product_key=parsed.get("product_key"),
        version_name=parsed.get("version_name"),
        name_key=parsed.get("name_key"),
        bindings=bindings,
        created_by=parsed.get("created_by"),
        created_at=created_at,
    )
    if encode_ready_hero_version(record) != text:
        raise _codec_error("hero_record_json", "not_canonical", message)
    return record


__all__ = [
    "HeroVersionBinding",
    "InitialHeroVersionIntent",
    "ReadyHeroVersion",
    "require_hero_version_name",
    "derive_hero_version_name_key",
    "encode_initial_hero_version_intent",
    "decode_initial_hero_version_intent",
    "encode_ready_hero_version",
    "decode_ready_hero_version",
]
