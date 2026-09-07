"""SQLiteProductGalleryRepository 实现（S4-02C1，migration 9
``create-product-gallery-assets``）。

实现 ``application.media.assets.ProductGalleryRepository`` Protocol（V2 10.1/10.2
正式 Product Gallery 素材元数据存储），把 S4-02B1 纯内存 ``ProductGalleryAsset``
安全接入 migration 9 两张 immutable 表（全局 ``media_asset_facts`` +
``product_gallery_assets`` Product 关联）：

- **读路径**（``get`` / ``list``）：无写事务只读查询；每行素材 = Product 关联行 +
  sha256 对应的全局事实行，**严格解码**为不可变 ``ProductGalleryAsset`` —— 任何
  非 canonical 文本（空/首尾空白）、坏整数、非定宽 UTC 时间、非法 sha/格式码、
  **缺失全局事实（孤儿关联行）**等一律 fail-closed 为稳定 ``ConfigurationError``
  （reason ``corrupt_stored_record``），不猜测、不静默归一化，公开错误不回显行值。
  ``list`` 固定 ``created_at`` 升序、相同时按 ``sha256`` 升序（确定性），返回不可变
  tuple；空 = 该 Product 尚无素材。查询键在触碰存储前稳定校验：``product_key`` 按
  token 规则，``get`` 的 ``sha256`` 按**严格 64 位小写 hex**（违规一律稳定
  ``InvalidArgumentError``，零 SQL 读取）。
- **写路径**：``register_locked(conn, asset)`` 是公开**事务内登记原语**——调用方
  连接必须已处于**显式事务**（原语自身不 begin/commit/rollback/close、不读时钟/
  环境，非事务调用稳定拒绝 ``not_in_transaction``）；``register(asset)`` 是同一
  原语的**独立事务包装**（单个 ``SQLiteDatabase.transaction``（``BEGIN
  IMMEDIATE``）内委托，任一步失败整体回滚）。两条入口共用同一套登记分支与错误
  映射，**不保留两套漂移的登记逻辑**：
  - 新 ``(product_key, sha256)`` 且全局事实不存在 → **先登记全局事实**再登记
    Product 关联（同事务，外键先建后引用）；
  - 关联已存在且与输入 **canonical 完全一致**（DTO 全字段相等）→ 幂等返回既有行
    （零写入、不推进时间戳）；
  - 关联已存在但任一事实不同 → 稳定 ``ConflictError``（全局内容事实
    image_format/width/height/byte_size 冲突 reason ``media_asset_fact_conflict``；
    同身份其余字段漂移 reason ``gallery_asset_conflict``），数据库零变化，
    **绝不 last-write-wins**；
  - 关联不存在但全局事实已存在（另一 Product 先登记同一 sha）→ 内容事实逐字段
    一致才追加关联行复用同一份事实；不一致 → ``media_asset_fact_conflict`` 零写入。
  冲突分类一律经**事务内确定性探测**，**不解析 SQLite 异常正文**（IntegrityError
  防御路径在失败语句原子中止后按同一顺序重新探测；``BEGIN IMMEDIATE`` 已把并发
  写方串行化，失败语句未写任何行，探测读到的提交状态与回滚后一致）；探测查询的
  sqlite3 故障向外传播并由本层统一映射为固定 ``ConfigurationError``（reason
  ``storage_failure``），绝不把真实存储故障吞掉或误分类为不存在/冲突。
- 时间一律经 ``_time`` 定宽 UTC 文本（``encode_datetime`` / ``decode_datetime``），
  读侧严格回解；``created_at``/``created_by`` 由调用方显式提供，本模块不读时钟。
- **不含**：尺寸/方向/最小边录入门槛（``gallery_entry_issue``，V2 10.4 属上传
  Application 门禁，Repository 不重复执行；但 DTO 自身完整事实校验在构造期生效）、
  Blob IO、审计、删除、角色绑定或渠道逻辑（素材绑定归属由 Hero/详情图显式引用
  表达，V2 10.2）。

本模块只依赖标准库 ``sqlite3`` 与既有 Application 合同（``application.contracts`` /
``application.media.assets``）和既有 SQLite 基础设施；不修改 migration 1-8（含
migration 9 两表 DDL）、SQLiteDatabase、``infrastructure.sqlite`` 公共面或任何
Application 合同。``register_locked`` 让 Repository 的登记可被统一媒体提交器在
同一显式事务内与其他写（媒体账本/Hero 等）组合；独立事务入口 ``register`` 保持
既有基础设施能力不变。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.media.assets import ProductGalleryAsset

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

#: 本 Repository 读写涉及的表（schema 门禁用；须 +1 与 schema_migrations 匹配）。
_REPO_TABLES = ("media_asset_facts", "product_gallery_assets")

#: Product 关联行读取列（显式列清单，严格解码；不含 SELECT *）。
_ASSOCIATION_SELECT = (
    "SELECT product_key, sha256, basename, created_by, created_at"
    " FROM product_gallery_assets"
)
#: 全局事实行读取列。
_FACTS_SELECT = (
    "SELECT sha256, image_format, width, height, byte_size, created_at"
    " FROM media_asset_facts"
)

# ---------------------------------------------------------------- 稳定错误


def _storage_error() -> ConfigurationError:
    """存储层故障（sqlite3 非冲突错误）：稳定 ConfigurationError。"""
    return ConfigurationError(
        "gallery asset storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    """存储行损坏/篡改：稳定 ConfigurationError，不回显行值。"""
    return ConfigurationError(
        "a stored gallery asset record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _schema_not_initialized() -> CommerceOpsError:
    return CommerceOpsError(
        "database schema is not initialized; run migrate() first",
        code=ErrorCode.CONFIGURATION,
        details={"reason": "schema_not_initialized"},
    )


def _media_fact_conflict() -> ConflictError:
    """同 SHA 的全局内容事实冲突（跨 Product / 同 Product 一致）：稳定冲突。"""
    return ConflictError(
        "the stored facts for this asset content conflict with the registration",
        details={"reason": "media_asset_fact_conflict"},
    )


def _gallery_asset_conflict() -> ConflictError:
    """同 (product_key, sha256) 已登记且事实不同：稳定冲突，零写入。"""
    return ConflictError(
        "this product already registered a different gallery asset with the"
        " same content",
        details={"reason": "gallery_asset_conflict"},
    )


def _register_conflict() -> ConflictError:
    """IntegrityError 防御分类的兜底：无法归因到上述确定冲突之一。"""
    return ConflictError(
        "gallery asset registration conflicted with existing storage state",
        details={"reason": "gallery_register_conflict"},
    )


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _clean_key(value: object, *, field: str) -> str:
    """查询/引用 token：非空字符串、拒绝控制字符（strip 后返回，与既有
    Repository 读取键约定一致）；错误不回显输入值。"""
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        raise _invalid(field, "control_characters",
                       f"{field} must not contain control characters")
    return stripped


#: sha256 查询键的稳定拒绝 reason（与 ProductGalleryAsset 构造校验同值）。
_REASON_INVALID_SHA256 = "invalid_sha256"


def _require_sha256_query_key(value: object) -> str:
    """``get`` 的 sha256 查询键：必须严格 64 位小写十六进制（与素材构造规则
    同值；长度错/大写/非 hex/空/控制字符/非字符串一律拒绝）。

    在触碰存储前完成校验（零 SQL 读取），错误稳定 ``InvalidArgumentError``
    （details 只含 field=sha256/reason=invalid_sha256，不回显输入值）。
    """
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(ch not in "0123456789abcdef" for ch in value)
    ):
        raise _invalid(
            "sha256", _REASON_INVALID_SHA256,
            "sha256 query key must be 64 lowercase hex characters",
        )
    return value


# ---------------------------------------------------------------- schema 门禁


def _require_schema(conn: sqlite3.Connection) -> None:
    """读/写前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    placeholders = ", ".join("?" for _ in (*_REPO_TABLES, "schema_migrations"))
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        f" AND name IN ({placeholders})",
        (*_REPO_TABLES, "schema_migrations"),
    ).fetchone()
    if int(row[0]) != len(_REPO_TABLES) + 1:
        raise _schema_not_initialized()


# ---------------------------------------------------------------- 行解码


def _require_canonical_text(value: object) -> str:
    """存储文本列：非空字符串且无首尾空白（规范存储值；异常抛 ValueError，
    由解码方统一转 corrupt_stored_record）。"""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("non-canonical stored text")
    return value


def _require_row_text(row: sqlite3.Row, column: str) -> str:
    return _require_canonical_text(row[column])


def _require_row_int(row: sqlite3.Row, column: str) -> int:
    """整数列：真 int（拒绝 bool/浮点/文本），调用方再校验范围语义。"""
    value = row[column]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("invalid stored integer")
    return value


def _decode_facts(facts_row: sqlite3.Row) -> tuple[str, str, int, int, int]:
    """把 ``media_asset_facts`` 行严格解码为 ``(sha256, image_format, width,
    height, byte_size)``（读侧/写侧复用）。

    任何损坏/篡改（sha/格式码非 canonical 文本、宽高/字节数非正整数、时间非定宽
    UTC 文本）一律抛 ValueError，由调用方统一转 ``corrupt_stored_record``；
    sha256 的 64 位小写 hex 与格式码形状随后由 ``ProductGalleryAsset`` 构造器
    复核（此处先做列级最小核验）。
    """
    sha256 = _require_row_text(facts_row, "sha256")
    image_format = _require_row_text(facts_row, "image_format")
    width = _require_row_int(facts_row, "width")
    height = _require_row_int(facts_row, "height")
    byte_size = _require_row_int(facts_row, "byte_size")
    if width < 1 or height < 1 or byte_size < 1:
        raise ValueError("invalid stored facts dimension")
    decode_datetime(_require_row_text(facts_row, "created_at"))
    return (sha256, image_format, width, height, byte_size)


def _decode_asset(assoc_row: sqlite3.Row,
                  facts_row: sqlite3.Row) -> ProductGalleryAsset:
    """把 Product 关联行 + 全局事实行严格解码为不可变 ``ProductGalleryAsset``。

    任何损坏/篡改（关联行 product_key/sha256/basename/created_by 非 canonical、
    created_at 非定宽 UTC 文本、事实行损坏、组合后无法通过领域构造校验的任何
    语义）一律 fail-closed 抛稳定 ``ConfigurationError``
    （``corrupt_stored_record``），不猜测、不静默归一化，公开输出不回显行值。
    """
    try:
        product_key = _require_row_text(assoc_row, "product_key")
        sha256 = _require_row_text(assoc_row, "sha256")
        basename = _require_row_text(assoc_row, "basename")
        created_by = _require_row_text(assoc_row, "created_by")
        created_at = decode_datetime(_require_row_text(assoc_row, "created_at"))
        facts_sha256, image_format, width, height, byte_size = _decode_facts(
            facts_row
        )
        if facts_sha256 != sha256:
            raise ValueError("gallery association sha drifted from stored facts")
        return ProductGalleryAsset(
            product_key=product_key,
            sha256=sha256,
            basename=basename,
            image_format=image_format,
            width=width,
            height=height,
            byte_size=byte_size,
            created_by=created_by,
            created_at=created_at,
        )
    except ConfigurationError:
        raise
    except (TypeError, ValueError, InvalidArgumentError) as exc:
        # ProductGalleryAsset 构造器抛 InvalidArgumentError（如坏 sha/格式码/
        # basename/时间）同样视为存储行损坏。
        raise _corrupt_record() from exc


def _facts_of(asset: ProductGalleryAsset) -> tuple[str, int, int, int]:
    """DTO 的全局内容事实子集（跨 Product 复用/冲突比较的确定性子集；basename /
    created_by / created_at 属单条 Product 关联行，不参与全局复用比较）。"""
    return (asset.image_format, asset.width, asset.height, asset.byte_size)


# ---------------------------------------------------------------- 读取原语


def _fetch_association_row(conn: sqlite3.Connection, product_key: str,
                           sha256: str) -> sqlite3.Row | None:
    return conn.execute(
        _ASSOCIATION_SELECT
        + " WHERE product_key = ? AND sha256 = ?",
        (product_key, sha256),
    ).fetchone()


def _fetch_facts_row(conn: sqlite3.Connection, sha256: str) -> sqlite3.Row | None:
    return conn.execute(
        _FACTS_SELECT + " WHERE sha256 = ?", (sha256,)
    ).fetchone()


def _require_facts_row(conn: sqlite3.Connection, sha256: str) -> sqlite3.Row:
    """关联行必须存在对应全局事实（FK 失效/被外部删除 = 孤儿行 → 损坏）。"""
    facts_row = _fetch_facts_row(conn, sha256)
    if facts_row is None:
        raise _corrupt_record()
    return facts_row


def _load_stored_asset(conn: sqlite3.Connection,
                       assoc_row: sqlite3.Row) -> ProductGalleryAsset:
    """同连接读取并严格解码一条已存素材（关联 + 全局事实）；缺失事实/损坏
    fail-closed 为 corrupt_stored_record。"""
    return _decode_asset(assoc_row, _require_facts_row(conn, assoc_row["sha256"]))


#: ``register_locked`` 非事务调用的稳定拒绝 reason（与 database 层
#: ``nested_transaction`` 同风格的连接状态错误）。
_REASON_NOT_IN_TRANSACTION = "not_in_transaction"


# ---------------------------------------------------------------- 事务门禁


def _require_locked_connection(conn: object) -> None:
    """``register_locked`` 的连接门禁：``conn`` 必须暴露处于**显式事务**中的
    sqlite3 连接语义（真实 ``sqlite3.Connection`` 或透明代理）以及后续逻辑实际
    依赖的最小连接能力（callable ``execute``），否则稳定拒绝且不触碰任何业务表
    （零 SQL、不隐式开/关事务）：

    - 不暴露 ``in_transaction`` 状态（任意对象/错误类型）→
      ``InvalidArgumentError``（field=conn, reason=invalid_type）；
    - 伪造 ``in_transaction=True`` 但**无 callable ``execute``** 的对象 → 同样
      ``InvalidArgumentError``（field=conn, reason=invalid_type），防止后续
      ``conn.execute`` 泄漏原始 ``AttributeError``；
    - 读取连接状态/能力遇到 sqlite3 故障（如连接已关闭）→ 固定
      ``storage_failure``；
    - 连接有效但**未处于显式事务** → ``InvalidStateError``（reason
      ``not_in_transaction``）。
    """
    try:
        in_transaction = getattr(conn, "in_transaction", None)
    except sqlite3.Error as exc:
        raise _storage_error() from exc
    if not isinstance(in_transaction, bool):
        raise _invalid(
            "conn", "invalid_type",
            "conn must be a sqlite3 connection inside an explicit transaction",
        )
    if not in_transaction:
        raise InvalidStateError(
            "gallery asset registration requires an explicit transaction",
            details={"reason": _REASON_NOT_IN_TRANSACTION},
        )
    try:
        execute = getattr(conn, "execute", None)
    except sqlite3.Error as exc:
        raise _storage_error() from exc
    if not callable(execute):
        raise _invalid(
            "conn", "invalid_type",
            "conn must be a sqlite3 connection inside an explicit transaction",
        )


# ---------------------------------------------------------------- 写入原语


def _insert_facts_row(conn: sqlite3.Connection, asset: ProductGalleryAsset) -> None:
    """登记全局内容事实行（仅新 SHA；同事务内先于关联行写入）。"""
    conn.execute(
        "INSERT INTO media_asset_facts (sha256, image_format, width, height,"
        " byte_size, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            asset.sha256,
            asset.image_format,
            asset.width,
            asset.height,
            asset.byte_size,
            encode_datetime(asset.created_at),
        ),
    )


def _insert_association_row(conn: sqlite3.Connection,
                            asset: ProductGalleryAsset) -> None:
    """登记一条 Product → Gallery 关联行。"""
    conn.execute(
        "INSERT INTO product_gallery_assets (product_key, sha256, basename,"
        " created_by, created_at) VALUES (?, ?, ?, ?, ?)",
        (
            asset.product_key,
            asset.sha256,
            asset.basename,
            asset.created_by,
            encode_datetime(asset.created_at),
        ),
    )


# ---------------------------------------------------------------- Repository


class SQLiteProductGalleryRepository:
    """``ProductGalleryRepository`` 的 SQLite 实现（S4-02C1，migration 9）。

    依赖注入：只接收 ``SQLiteDatabase``（调用方显式提供；本类不读取环境变量、
    不解析数据根、不自判授权/运行模式、不读时钟）。读路径为无写事务只读查询；
    写路径唯一入口是**事务内登记原语** ``register_locked(conn, asset)``（调用方
    连接必须已处于显式事务；原语自身不 begin/commit/rollback/close、不读时钟/环境），
    ``register`` 在单个 ``SQLiteDatabase.transaction``（``BEGIN IMMEDIATE``）内委托
    同一原语（新 SHA 先登记全局事实再登记 Product 关联；跨 Product 复用/冲突/幂等
    判定全部在事务内确定性探测），任一步失败整体回滚；冲突分类不解析 SQLite 异常
    正文；损坏行 fail-closed（reason ``corrupt_stored_record``），公开错误不回显
    动态值。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ get

    def get(self, product_key: object, sha256: object) -> ProductGalleryAsset | None:
        """按 ``(product_key, sha256)`` 精确定位一条素材；不存在返回 None。

        ``product_key`` 经 token 校验；``sha256`` 查询键经**严格 64 位小写 hex**
        校验（长度错/大写/非 hex 等一律稳定 ``InvalidArgumentError``，触碰存储
        前拒绝、零 SQL 读取）。
        """
        cleaned_product = _clean_key(product_key, field="product_key")
        cleaned_sha = _require_sha256_query_key(sha256)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = _fetch_association_row(conn, cleaned_product, cleaned_sha)
            if row is None:
                return None
            return _load_stored_asset(conn, row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ list

    def list(self, product_key: object) -> Sequence[ProductGalleryAsset]:
        """列出指定 Product 的全部正式素材；排序固定 ``created_at`` 升序、相同时
        按 ``sha256`` 升序（只读查询）；返回不可变 tuple。"""
        cleaned = _clean_key(product_key, field="product_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _ASSOCIATION_SELECT + " WHERE product_key = ?"
                " ORDER BY created_at ASC, sha256 ASC",
                (cleaned,),
            ).fetchall()
            assets: list[ProductGalleryAsset] = []
            for row in rows:
                assets.append(_load_stored_asset(conn, row))
            return tuple(assets)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ register_locked

    def register_locked(self, conn: sqlite3.Connection,
                        asset: object) -> ProductGalleryAsset:
        """公开**事务内登记原语**：在调用方已持有的显式事务内登记一条**完整已
        校验**素材事实并返回与落库一致、已规范化的素材。统一媒体提交器在同一
        事务内组合其他写（媒体账本/Hero 等）时复用本方法；``register`` 亦委托
        本方法，两条入口共用同一登记逻辑，不保留两套漂移实现。

        前置/契约：

        - ``conn`` 必须已处于调用方开启的**显式事务**（``BEGIN IMMEDIATE`` 或
          等价手动 BEGIN；读取事务状态零 SQL），并暴露后续登记依赖的最小连接
          能力（callable ``execute``）。非事务连接 → 稳定 ``InvalidStateError``
          （reason ``not_in_transaction``）；不暴露 sqlite3 事务语义或伪
          ``in_transaction=True`` 但无 callable ``execute`` 的对象 →
          ``InvalidArgumentError``（field=conn, reason=invalid_type，零 SQL、不
          泄漏原始 AttributeError）；读取事务状态遇 sqlite3 故障（连接已关闭）
          → ``storage_failure``。
        - 本方法**不** begin/commit/rollback/close ``conn``，也不读时钟/环境：
          提交或回滚完全由调用方事务上下文决定——成功只登记当前事务的未提交
          行，调用方 COMMIT 才可见；调用方 ROLLBACK 或异常退出（含本方法抛出的
          业务/存储错误）时整事务整体回滚、零残留。
        - asset 非 ``ProductGalleryAsset`` → ``InvalidArgumentError``（field=asset,
          reason=invalid_type；DTO 自身完整事实校验在构造期生效，录入门槛属上层）。

        登记分支（与 ``register`` 完全一致，reason 稳定无歧义）：

        - 新 ``(product_key, sha256)`` → 同一事务先登记全局事实再登记 Product 关联。
        - 同 ``(product_key, sha256)`` 且 **canonical 完全一致** → 幂等返回既有行
          （零写入、不推进时间戳）。
        - 同身份但任一事实不同 → ``ConflictError``（内容事实 ``media_asset_fact_``
          ``conflict`` / 关联事实 ``gallery_asset_conflict``），数据库零变化。
        - 关联不存在但全局事实已存在（跨 Product 同 SHA）→ 内容事实一致才追加
          关联行复用同一份事实；不一致 → ``media_asset_fact_conflict``。

        IntegrityError（防御路径，正常 BEGIN IMMEDIATE 路径依赖写前确定性探测
        关闭竞争窗口）在失败语句原子中止后经 ``_classify_register_conflict`` 按
        同一顺序确定性探测，**不解析 SQLite 异常正文**：归因到冲突 → 抛
        ``ConflictError``（``__cause__`` 保留原异常）；观察到既有行 canonical
        一致 → 幂等成功返回既有行。其余 sqlite3 故障（探测/写入/分类探测）统一
        映射为固定 ``ConfigurationError``（reason ``storage_failure``，``__cause__``
        保留原异常），不吞掉、不误分类为不存在/冲突。损坏既有行 fail-closed 为
        ``corrupt_stored_record``。公开错误一律不回显输入/SQLite 正文/路径。
        """
        if not isinstance(asset, ProductGalleryAsset):
            raise _invalid("asset", "invalid_type",
                           "asset must be a validated ProductGalleryAsset")
        _require_locked_connection(conn)
        try:
            _require_schema(conn)
            try:
                return self._register_in_transaction(conn, asset)
            except sqlite3.IntegrityError as exc:
                outcome = self._classify_register_conflict(conn, asset)
                if isinstance(outcome, ConflictError):
                    raise outcome from exc
                # 幂等分支：探测观察到既有行与输入 canonical 一致 → 直接成功。
                return outcome
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    # ------------------------------------------------------------ register

    def register(self, asset: object) -> ProductGalleryAsset:
        """登记一条**完整已校验**素材事实并返回与落库一致、已规范化的素材。

        - 类型/事实非法（asset 非 ``ProductGalleryAsset``）→ ``InvalidArgumentError``
          （DTO 自身完整事实校验在构造期生效；``gallery_entry_issue`` 方向/最小边
          门槛属上层上传门禁，本方法不重复执行）。
        - 本方法是 ``register_locked`` 的**独立事务包装**：在单个
          ``SQLiteDatabase.transaction``（``BEGIN IMMEDIATE``）内委托同一事务内
          原语，任一步失败整体回滚；返回/错误码/幂等/严格解码语义与原语一致，
          无第二套登记逻辑。
        - 新 ``(product_key, sha256)`` → 同一事务先登记全局事实再登记 Product 关联。
        - 同 ``(product_key, sha256)`` 且 **canonical 完全一致** → 幂等返回既有行
          （零写入、不推进时间戳）。
        - 同身份但任一事实不同 → ``ConflictError``（``media_asset_fact_conflict`` /
          ``gallery_asset_conflict``），数据库零变化（fail-closed，绝不
          last-write-wins）。
        """
        if not isinstance(asset, ProductGalleryAsset):
            raise _invalid("asset", "invalid_type",
                           "asset must be a validated ProductGalleryAsset")
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                return self.register_locked(conn, asset)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _register_in_transaction(
        conn: sqlite3.Connection, asset: ProductGalleryAsset,
    ) -> ProductGalleryAsset:
        """事务内确定性登记（探测与写入同事务、无窗口；IMMEDIATE 锁已串行化
        并发写入方）。

        分支顺序固定（错误 reason 确定无歧义）：

        1. 关联已存在 → 严格解码既有行；canonical 完全一致 → 幂等返回既有行；
           内容事实（image_format/width/height/byte_size）不同 → 事实冲突；
           其余字段（basename/created_by/created_at）不同 → 关联冲突。
        2. 关联不存在但全局事实已存在 → 内容事实逐字段一致才追加关联行复用
           同一份事实；不一致 → 事实冲突（零写入）。
        3. 两者都不存在 → 先登记全局事实，再登记 Product 关联。
        """
        assoc_row = _fetch_association_row(conn, asset.product_key, asset.sha256)
        if assoc_row is not None:
            stored = _load_stored_asset(conn, assoc_row)
            if stored == asset:
                return stored
            if _facts_of(stored) != _facts_of(asset):
                raise _media_fact_conflict()
            raise _gallery_asset_conflict()
        facts_row = _fetch_facts_row(conn, asset.sha256)
        if facts_row is not None:
            stored_facts = _decode_facts(facts_row)
            if stored_facts[1:] != _facts_of(asset):
                raise _media_fact_conflict()
        else:
            _insert_facts_row(conn, asset)
        _insert_association_row(conn, asset)
        return asset

    @staticmethod
    def _classify_register_conflict(
        conn: sqlite3.Connection, asset: ProductGalleryAsset,
    ) -> ProductGalleryAsset | ConflictError:
        """IntegrityError（防御路径）后的确定性分类；失败语句已原子中止、事务仍
        由调用方持有（``BEGIN IMMEDIATE`` 串行化保证探测读到的提交状态与回滚后
        一致），分类结果与回滚后重放同序探测一致。

        分支顺序与 ``_register_in_transaction`` 一致；探测查询的 sqlite3 故障
        **向外传播**（由 ``register_locked`` 统一映射为固定 storage_failure），不
        吞掉、不误分类为不存在/冲突。关联已存在且与输入 canonical 一致（写竞争
        由先到者完成后观察到）→ 幂等返回既有行；其余按内容事实 / 关联事实差异
        归因。
        """
        assoc_row = _fetch_association_row(conn, asset.product_key, asset.sha256)
        if assoc_row is not None:
            stored = _load_stored_asset(conn, assoc_row)
            if stored == asset:
                return stored
            if _facts_of(stored) != _facts_of(asset):
                return _media_fact_conflict()
            return _gallery_asset_conflict()
        facts_row = _fetch_facts_row(conn, asset.sha256)
        if facts_row is not None:
            stored_facts = _decode_facts(facts_row)
            if stored_facts[1:] != _facts_of(asset):
                return _media_fact_conflict()
        return _register_conflict()
