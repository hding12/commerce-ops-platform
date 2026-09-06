"""``commerce_ops.application.media.assets``：Product Gallery 正式素材合同（S4-02B1）。

本模块建立 V2 **正式 Product Gallery**（V2 10.1/10.2）的纯内存素材元数据合同：
不可变 ``ProductGalleryAsset``（product_key + 内容寻址 sha256 为产品内稳定身份）、
基础录入门槛的纯派生校验（``gallery_entry_issue``，V2 10.4 最小 800 边/方向规则）与
最小 ``ProductGalleryRepository`` Port。它**不复用** Intake 临时 ``media_id`` 映射键
（``application.intake`` 编译输入的临时事实；正式素材不带临时 ID），也**不恢复**旧
product-core ``media_assets`` 的 ``asset_key``/目录路径/角色子列表语义（旧素材行以
``style-<N>``/``variant`` 路径与 ``sub_role``/``role`` 表达归属；正式 Gallery 只把
素材作为 Product 级显式关联的不可变事实，归属绑定由 Hero/详情图显式引用表达）。

与存储的边界：

- 素材**字节**以 SHA-256 内容寻址单份存放于 ``MediaBlobRepository``（V2 10.1）：
  Blob 的写入/存在性校验由上传/迁移服务先行完成，同一 sha 可被多 Product、被主图
  与详情图、被多个 Hero 版本/ Variant 绑定**复用而不复制**。本模块只承载素材的
  脱敏元数据事实，**不读写路径、环境变量、媒体 bytes 或真实数据**。
- 物理 Blob **无 delete**（仍有引用时禁止物理清理，V2 10.1）；素材元数据行同样
  只增不删。正式素材**允许**后续同时绑定主图与详情图；Gallery 自身**不表达**
  当前/默认、角色、顺序或发布资格（V2 10.2：Product → Gallery 只浏览素材）。

纪律：本模块只用 Python 标准库 + ``application.contracts``（含其内部
``_tokens`` 清洗工具，与 ``application.media.detail_service`` 同一复用方式），
不导入 infrastructure / web / intake 私有实现 / product-core runtime；不读时钟、
不生成 ID——``created_at``/``created_by`` 由调用方显式提供，时间一律 timezone-aware
并规范化为 UTC。动态值（product_key / sha / basename / actor / 时间正文等）永不
进入 ``repr`` 或公开错误；``repr`` 恒为 ``<redacted>``，错误 message 为静态文本，
details 只含固定 ``field`` + ``reason``。

本模块不实现 SQLite、审计或上传服务；实现与导出属后续阶段，须 Codex 审核。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Final, Protocol, runtime_checkable

from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.application.contracts._tokens import clean_required_token

# ---------------------------------------------------------------------------
# 冻结常量 / 稳定 reason（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 素材身份/尺寸字段的构造期校验 reason。
_REASON_INVALID_TYPE: Final[str] = "invalid_type"
_REASON_EMPTY: Final[str] = "empty"
_REASON_CONTROL_CHARACTERS: Final[str] = "control_characters"
_REASON_INVALID_SHA256: Final[str] = "invalid_sha256"
_REASON_INVALID_CHARS: Final[str] = "invalid_chars"
_REASON_TOO_LONG: Final[str] = "too_long"
_REASON_INVALID_FORMAT: Final[str] = "invalid_format"
_REASON_NOT_POSITIVE: Final[str] = "not_positive"
_REASON_INVALID_DATETIME: Final[str] = "invalid_datetime"

#: 正式素材 basename 最大长度（与 core.v2 ``MediaRef.filename`` 同一上限）。
_BASENAME_MAX: Final[int] = 255

#: 基础录入门槛：最小边（px）。方图或竖图且最小边 >= 800（V2 10.4 最小 800×800
#: 规则的 Gallery 级基础版本；具体平台不得在此引入，见 ``gallery_entry_issue``）。
GALLERY_ENTRY_MIN_SIDE: Final[int] = 800

#: 录入门槛 issue：横图（width > height）—— Gallery 基础门槛只允许方图或竖图。
GALLERY_ENTRY_ISSUE_ORIENTATION: Final[str] = "not_square_or_portrait"
#: 录入门槛 issue：最小边 < ``GALLERY_ENTRY_MIN_SIDE``。
GALLERY_ENTRY_ISSUE_MIN_SIDE: Final[str] = "below_min_side"

#: sha256 严格小写 64 位十六进制（不接受大写输入；与 core.v2 MediaRef /
#: Intake MediaFact 同一严格规则）。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
#: image_format：稳定小写图片格式代码（与 Intake MediaFact 同一代码形状规则；
#: 具体格式词表由解码层确定，本层只冻结"稳定小写代码"形状）。
_FORMAT_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: 任意 C0 + DEL 控制字符（basename/路径分隔符防护用）。
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# 字段清洗（本地短助手；token 清洗复用 application.contracts._tokens）
# ---------------------------------------------------------------------------


def _require_sha256(value: object) -> str:
    """sha256：严格 64 位小写十六进制（大写/非法字符/长度错误一律拒绝）。"""
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise _invalid("sha256", _REASON_INVALID_SHA256,
                       "gallery asset sha256 must be 64 lowercase hex characters")
    return value


def _require_basename(value: object) -> str:
    """脱敏 basename：非空、去首尾空白、禁止路径分隔符/控制字符、限制长度。

    规则与 core.v2 ``MediaRef.filename`` / Intake ``MediaFact.filename`` 对齐：
    只拒绝非字符串、空/纯空白、``/``、``\\``、任意 C0/DEL 控制字符与超长；
    其余字符（含中文、空格）原样保留。校验通过返回剥离后的值。
    """
    if not isinstance(value, str):
        raise _invalid("basename", _REASON_INVALID_TYPE,
                       "gallery asset basename must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid("basename", _REASON_EMPTY,
                       "gallery asset basename must not be empty")
    if "/" in stripped or "\\" in stripped \
            or _CONTROL_RE.search(stripped) is not None:
        raise _invalid("basename", _REASON_INVALID_CHARS,
                       "gallery asset basename must be a plain basename "
                       "without path separators or control characters")
    if len(stripped) > _BASENAME_MAX:
        raise _invalid("basename", _REASON_TOO_LONG,
                       "gallery asset basename is too long")
    return stripped


def _require_image_format(value: object) -> str:
    """image_format：稳定小写图片格式代码（形状 ``^[a-z][a-z0-9_]{0,63}$``）。"""
    if not isinstance(value, str) or _FORMAT_CODE_RE.fullmatch(value) is None:
        raise _invalid("image_format", _REASON_INVALID_FORMAT,
                       "gallery asset image_format must be a stable lowercase "
                       "image code")
    return value


def _require_positive_int(value: object, *, field: str) -> int:
    """width/height/byte_size：正整数；拒绝 bool/float/非 int/<=0（不回显输入）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, _REASON_INVALID_TYPE,
                       f"gallery asset {field} must be a positive integer")
    if value <= 0:
        raise _invalid(field, _REASON_NOT_POSITIVE,
                       f"gallery asset {field} must be a positive integer")
    return value


def _require_utc_created_at(value: object) -> datetime:
    """created_at：timezone-aware datetime → 规范化为 UTC；naive/非 datetime 拒绝。"""
    if not isinstance(value, datetime):
        raise _invalid("created_at", _REASON_INVALID_DATETIME,
                       "gallery asset created_at must be a timezone-aware "
                       "datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise _invalid("created_at", _REASON_INVALID_DATETIME,
                       "gallery asset created_at must be timezone-aware")
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# ProductGalleryAsset
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class ProductGalleryAsset:
    """Product Gallery 的不可变素材元数据（正式 V2 素材合同，S4-02B1）。

    身份：``(product_key, sha256)`` 为**产品内稳定身份**——素材与所属 Product
    显式关联（本快照自包含 ``product_key``），同一 sha256 内容可被多 Product 复用
    （各 Product 一行，物理 Blob 仍只存一份，经 ``MediaBlobRepository`` 内容寻址）。

    事实字段（正式 Gallery 只接受**可解码图片的完整事实**，无 decode 失败/缺元数据
    形态）：脱敏 ``basename``（无路径分隔符/控制字符、限长）、稳定小写
    ``image_format``、正整数 ``width``/``height``/``byte_size``（内容字节数）、
    调用方显式提供的 ``created_by`` 与 timezone-aware ``created_at``（构造即规范化
    为 UTC）。

    **不含**：媒体 bytes、``Path``/客户端路径、Intake 临时 ``media_id``、旧
    ``asset_key``、角色（主图/详情图/hero/detail）或顺序——绑定归属由 Hero/详情图
    显式引用表达；同一素材后续可同时绑定主图与详情图，Gallery 自身不表达当前/
    默认、角色、排序或发布资格，也不删除物理 Blob。

    构造即校验（fail-closed）：sha256 严格 64 位小写 hex、basename 规则、格式代码
    形状、三个正整数、身份 token 与 UTC 时间。``repr`` 恒为 ``<redacted>``；失败抛
    稳定 ``InvalidArgumentError``（details 只含 field/reason，不回显输入值）。
    尺寸/方向录入门槛不在构造内执行（属 ``gallery_entry_issue`` 纯派生）。
    """

    product_key: str
    sha256: str
    basename: str
    image_format: str
    width: int
    height: int
    byte_size: int
    created_by: str
    created_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key",
                           clean_required_token(self.product_key,
                                                field="product_key"))
        object.__setattr__(self, "sha256", _require_sha256(self.sha256))
        object.__setattr__(self, "basename", _require_basename(self.basename))
        object.__setattr__(self, "image_format",
                           _require_image_format(self.image_format))
        object.__setattr__(self, "width",
                           _require_positive_int(self.width, field="width"))
        object.__setattr__(self, "height",
                           _require_positive_int(self.height, field="height"))
        object.__setattr__(self, "byte_size",
                           _require_positive_int(self.byte_size,
                                                 field="byte_size"))
        object.__setattr__(self, "created_by",
                           clean_required_token(self.created_by,
                                                field="created_by"))
        object.__setattr__(self, "created_at",
                           _require_utc_created_at(self.created_at))

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 基础录入门槛（纯派生；V2 10.4，Gallery 级，不引入平台/Channel 概念）
# ---------------------------------------------------------------------------


def gallery_dimensions_issue(width: int, height: int) -> str | None:
    """基础录入门槛的**纯尺寸派生**：给定像素宽高返回稳定 issue 或 None。

    只允许**方图或竖图**（``width <= height``）且**最小边 >= 800**
    （``GALLERY_ENTRY_MIN_SIDE``）。不满足时返回一个稳定 issue 代码（优先报告
    方向违规，其次报告最小边不足；两个都成立时只返回方向 issue，判定确定无歧义），
    全部满足返回 None。本函数是**纯内存派生**：不修改对象、不构造新对象、不读写
    IO/时钟/环境；调用方必须传入正整数（拒绝 bool/非 int/``<= 0``，稳定
    ``InvalidArgumentError``，不回显输入值）。

    本门槛是上层确定性门禁：Gallery 上传/登记服务在把素材写入 Blob / ``register``
    **之前**调用并拒绝不合规素材（也可用于界面显示稳定 issue）；它**不混入
    ``MediaBlobRepository``**（Blob 存储按内容寻址，不做格式/尺寸/方向判定），也
    不属于本模块的存储实现。基础版本不限制为某个平台、不引入 Channel 概念；具体
    平台门槛如有追加，属上层派生层。素材级入口 ``gallery_entry_issue`` 委托本函数。
    """
    clean_width = _require_positive_int(width, field="width")
    clean_height = _require_positive_int(height, field="height")
    if clean_width > clean_height:
        return GALLERY_ENTRY_ISSUE_ORIENTATION
    if min(clean_width, clean_height) < GALLERY_ENTRY_MIN_SIDE:
        return GALLERY_ENTRY_ISSUE_MIN_SIDE
    return None


def gallery_entry_issue(asset: ProductGalleryAsset) -> str | None:
    """基础录入门槛的**纯派生**校验：素材能否作为正式 Gallery 素材登记。

    委托 ``gallery_dimensions_issue(asset.width, asset.height)``（尺寸/方向判定
    的唯一权威实现；``ProductGalleryAsset`` 构造已保证两个尺寸为正整数，故本函数
    对任何合法素材**只读派生、不抛异常**）。不满足时返回一个稳定 issue 代码（优先
    报告方向违规，其次报告最小边不足；两个都成立时只返回方向 issue，判定确定无歧
    义），全部满足返回 None。

    本门槛是上层确定性门禁：上传/登记服务在 ``register`` **之前**调用并拒绝不合规
    素材（也可用于界面显示稳定 issue）；它**不混入 ``MediaBlobRepository``**（Blob
    存储按内容寻址，不做格式/尺寸/方向判定），也不属于本模块的存储实现。基础版本
    不限制为某个平台、不引入 Channel 概念；具体平台门槛如有追加，属上层派生层。
    """
    return gallery_dimensions_issue(asset.width, asset.height)


# ---------------------------------------------------------------------------
# ProductGalleryRepository Port（仅合同，无实现）
# ---------------------------------------------------------------------------


@runtime_checkable
class ProductGalleryRepository(Protocol):
    """Product Gallery 素材元数据存储 Port（V2 10.1/10.2，S4-02B1）。

    只定义方法与调用语义（**本任务不实现 SQLite/审计/上传服务**；实现属后续阶段，
    由 Codex 审核后落 ``infrastructure``）：按 ``(product_key, sha256)`` 登记/查询
    Product 级不可变素材事实。语义边界：

    - **不可变、只增不删**：素材登记后不更新、不删除（Gallery 无编辑/清空/删除
      语义）；同一素材可被主图与详情图、多个 Variant/版本引用，本 Port **不复制、
      不删除物理 Blob**——Blob 内容寻址单份存储与存在性由 ``MediaBlobRepository``
      承担（调用方先行 put/contains 核对，V2 9.5/10.1）。
    - **显式 Product 关联**：每行携带 ``product_key``；同 sha256 内容可在不同
      Product 各登记一行（跨 Product 复用同一 Blob，不复制）。
    - **不含角色/顺序**：素材不带主图/详情图角色与显示顺序；Gallery 只浏览素材
      （V2 10.2），绑定归属由 Hero/详情图显式引用表达。
    - **录入门槛在上层**：尺寸/方向/最小边由 ``gallery_entry_issue`` 纯派生判定，
      上传/登记服务在 ``register`` 前执行；本 Port 与 ``MediaBlobRepository`` 都
      不内置该门槛。

    错误约定（实现抛出；码见 ``contracts.errors``，不新增全局 ErrorCode，details
    只含固定 field/reason，**永不回显** product_key / sha256 / basename / actor /
    时间正文 / 路径 / SQLite 正文）：

    - 参数/类型非法（查询键形状错、asset 非 ``ProductGalleryAsset`` 等）→
      ``InvalidArgumentError``。
    - 同 ``(product_key, sha256)`` 重放**完全相同事实** → 幂等返回既有行；
      同身份但任一事实不同 → ``ConflictError``（fail-closed，零写入，**绝不
      last-write-wins**）。
    - 存储行损坏/篡改（坏 sha/格式/尺寸、naive 时间、basename 违规等）→
      ``ConfigurationError``（reason ``corrupt_stored_record``），不静默修复；
      存储层故障 → ``ConfigurationError``（reason ``storage_failure``）。
    """

    def get(self, product_key: str, sha256: str) -> ProductGalleryAsset | None:
        """按 ``(product_key, sha256)`` 精确定位一条素材；不存在返回 None。

        只读、无副作用；返回对象与存储内容一致（不可变，不得修改）。
        """
        ...

    def list(self, product_key: str) -> Sequence[ProductGalleryAsset]:
        """列出指定 Product 的全部正式素材（不可变 ``Sequence``）。

        排序固定：``created_at`` 升序，相同时按 ``sha256`` 升序（确定性，与实现
        无关）；空序列 = 该 Product 尚无素材。素材本身**不带显示顺序/角色**。
        """
        ...

    def register(self, asset: ProductGalleryAsset) -> ProductGalleryAsset:
        """登记一条**完整已校验**素材事实并返回与落库一致、已规范化的素材。

        - 新 ``(product_key, sha256)`` → 新建行并返回（素材内容必须先以同 sha256
          存入 ``MediaBlobRepository``；本 Port 不复制/删除 Blob、不读媒体字节）。
        - 同 ``(product_key, sha256)`` 且**事实完全相同**（canonical 等价）→ 幂等
          返回既有行（无副作用、不推进时间戳）。
        - 同身份但任一事实不同 → ``ConflictError``，数据库零变化（fail-closed；
          Gallery 无更新/替换语义）。

        尺寸/方向/最小边录入门槛（``gallery_entry_issue``）由上层登记服务执行，
        不属本方法。
        """
        ...


__all__ = [
    "GALLERY_ENTRY_ISSUE_MIN_SIDE",
    "GALLERY_ENTRY_ISSUE_ORIENTATION",
    "GALLERY_ENTRY_MIN_SIDE",
    "ProductGalleryAsset",
    "ProductGalleryRepository",
    "gallery_dimensions_issue",
    "gallery_entry_issue",
]
