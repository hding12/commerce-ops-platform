"""SQLiteHeroVersionRepository 实现（S4-01c migration 8 hero 表 + migration 10 演进）。

实现 ``application.media.repository.HeroVersionRepository`` Protocol，把 S4-01b
纯内存 ``HeroVersion`` 状态机安全接入 ``hero_versions`` /
``hero_version_bindings`` schema（migration 8 建表；migration 10
``enable-independent-media-mutations`` 无损重建后来源二选一）：

- **读路径**（``get`` / ``list``）：无写事务只读查询；存储行**严格解码**为不可变
  ``HeroVersion`` —— 任何坏状态、坏时间、重复绑定、非法 sha/name、``name_key``
  与 ``version_name.casefold()`` 漂移、终态（READY/ARCHIVED）零绑定、**零来源/
  双来源**（migration 10 后每行必须恰好一个来源：Product Apply
  ``source_mutation_id`` XOR 独立 Hero mutation ``source_hero_mutation_id``）、
  **独立 Hero 来源无法回溯到同 product_key/object_id 的 media.hero.mutate
  completed create_draft/clone_draft 终态台账**等一律 fail-closed 为稳定
  ``ConfigurationError``（reason ``corrupt_stored_record``），不猜测、不静默
  归一化，公开错误不回显行值。来源 provenance 只用于读侧校验，**不进入**公开
  ``HeroVersion`` 领域快照。绑定顺序为领域 canonical ``variant_id`` 升序；
  ``list`` 固定 ``created_at``、``hero_version_id`` 升序。
- **写路径**：``create_draft``（DRAFT 版本行 + 全部绑定同一 ``BEGIN IMMEDIATE``
  事务；来源 ``source_mutation_id`` 必须指向已存在 ``mutation_intents`` 行，
  版本 ID / (product_key, name_key) / source_mutation_id 冲突确定性探测并
  fail-closed，同内容重放不伪装新建成功）**仍只走 Product Apply 来源**（行为/错误码
  与既有调用兼容；独立 Hero mutation 来源行由后续 Infrastructure 提交器经
  ``media_mutations`` 台账写入，不在此伪造 ``mutation_intents``）、CAS
  ``save(previous, current)``
  （先在同一事务内逐字段确认数据库快照与 ``previous`` 完全一致，再只允许
  DRAFT->DRAFT / DRAFT->READY / READY->ARCHIVED 单向写入；READY/ARCHIVED 终态
  不改名/改绑定；并发与旧快照稳定 ``ConflictError`` / ``NotFoundError``，
  绝不 last-write-wins）、CAS ``delete_draft(previous)``（与 ``previous`` 精确
  一致的 DRAFT 才在同一事务**先删绑定再删版本行**；READY/ARCHIVED、旧快照、
  不存在一律 fail-closed）。
- **显式事务内原语**（S4-02F3，供后续独立媒体提交器在同一 ``BEGIN IMMEDIATE``
  事务内复用）：``create_draft_locked(conn, version, source_hero_mutation_id=...)``
  / ``save_locked(conn, previous, current)`` /
  ``delete_draft_locked(conn, previous)`` —— 调用方连接**必须已处于显式事务**
  （``SQLiteDatabase.transaction`` 的 ``BEGIN IMMEDIATE``），方法自身不
  begin/commit/rollback/close、不读时钟、不读环境；无 sqlite3 事务语义或伪
  ``in_transaction=True`` 但无 callable ``execute`` 的（伪）连接稳定拒绝
  （``InvalidArgumentError`` field=conn reason=invalid_type，零 SQL），真连接非
  事务稳定拒绝（``InvalidStateError``，reason ``requires_transaction``）。独立
  create 只写
  ``source_hero_mutation_id``（``source_mutation_id`` 恒为 NULL），在同事务内
  确定性确认来源 ``media_mutations`` 行**存在**且满足 migration 10 来源约束
  （hero mutate + create_draft/clone_draft + completed + 同 product_key/object_id），
  并维持版本 ID / 同商品 name_key / 来源唯一性的稳定冲突分类；
  ``save_locked`` / ``delete_draft_locked`` 复用 ``save`` / ``delete_draft`` 的
  完整快照 CAS、状态转换、绑定替换与 DRAFT 删除规则（同一套核心，无两套漂移
  路径）。
- 数据库层 trigger/CHECK（只允许 DRAFT 插入、draft->ready/ready->archived 单向
  迁移、终态行不可删除、绑定行不可 UPDATE、绑定只随 DRAFT 父版本增删）由本实现
  通过先探测后写入的方式遵守；**不解析 SQLite 异常正文**做分类（IntegrityError
  一律经确定性存在性探测转稳定错误）。schema CHECK 已保证 identity/name 文本列
  不含空白与控制字符（created_by 除外，其 DB 层只拒绝空串；读侧语义校验由
  ``HeroVersion`` 构造器执行）。
- 存储时间一律经 ``_time`` 定宽 UTC 文本（``encode_datetime`` / ``decode_datetime``），
  读侧严格回解。本实现**不读时钟、不读环境变量、不自判授权或运行模式**（S1-05
  写门禁属 Application/Mutation 层）；只消费注入的 ``SQLiteDatabase``。

本模块只依赖标准库 ``sqlite3`` 与既有 Application DTO/Protocol/纯领域
（``application.contracts`` / ``application.media.hero`` /
``application.product.hero``）；不修改 migration 8、SQLiteDatabase、Mutation UoW、
SKU/Intake Repository 或任何 Application 合同。Repository 的 standalone 事务为
基础设施能力；与 Mutation UoW / Apply 的同事务组合留给后续编排任务。
"""

from __future__ import annotations

from commerce_ops.application.media.hero import HeroGroupBinding

import sqlite3
from collections.abc import Sequence

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.product.hero import (
    HeroVersionBinding,
    derive_hero_version_name_key,
)

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

#: 本 Repository 读写涉及的表（schema 门禁用；须 +1 与 schema_migrations 匹配）。
#: 读路径对独立 Hero mutation 来源行做来源身份复核，因此也需要 media_mutations。
_REPO_TABLES = (
    "hero_versions",
    "hero_version_bindings",
    "hero_color_media_bindings",
    "mutation_intents",
    "media_mutations",
)

#: 版本行读取列（显式列清单，严格解码；不含 SELECT *）。migration 10 后
#: source_mutation_id 可空，另含可空的 source_hero_mutation_id（两列恰好一个非空）。
_VERSION_SELECT = (
    "SELECT hero_version_id, product_key, version_name, name_key,"
    " source_mutation_id, source_hero_mutation_id, status, created_by,"
    " created_at, updated_at"
    " FROM hero_versions"
)
#: 绑定行读取列。
_BINDING_SELECT = (
    "SELECT hero_version_id, variant_id, sort_order, media_sha256, created_at"
    " FROM hero_version_bindings"
)

#: 独立 Hero mutation 来源复核：source_hero_mutation_id 非空行必须能回溯到同
#: product_key / 同 object_id（= 本版本 hero_version_id）的 media.hero.mutate
#: completed create_draft / clone_draft 终态台账行（读侧复核；写侧由数据库 trigger
#: 与 FK 共同保证）。不存在/不匹配一律视为损坏（corrupt_stored_record）。
_HERO_SOURCE_PROVENANCE_SELECT = (
    "SELECT 1 FROM media_mutations"
    " WHERE mutation_id = ? AND operation = 'media.hero.mutate'"
    " AND action IN ('create_draft', 'clone_draft') AND status = 'completed'"
    " AND product_key = ? AND object_id = ? LIMIT 1"
)

# 状态文本 <-> 领域枚举（机器值对齐 schema CHECK）。
_STATUS_BY_TEXT = {
    HeroVersionStatus.DRAFT.value: HeroVersionStatus.DRAFT,
    HeroVersionStatus.READY.value: HeroVersionStatus.READY,
    HeroVersionStatus.ARCHIVED.value: HeroVersionStatus.ARCHIVED,
}


# ---------------------------------------------------------------- 稳定错误


def _storage_error() -> ConfigurationError:
    """存储层故障（sqlite3 非冲突错误）：稳定 ConfigurationError。"""
    return ConfigurationError(
        "hero version storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    """存储行损坏/篡改：稳定 ConfigurationError，不回显行值。"""
    return ConfigurationError(
        "a stored hero version record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _schema_not_initialized() -> CommerceOpsError:
    return CommerceOpsError(
        "database schema is not initialized; run migrate() first",
        code=ErrorCode.CONFIGURATION,
        details={"reason": "schema_not_initialized"},
    )


def _duplicate_hero_version_id() -> ConflictError:
    return ConflictError(
        "a hero version with this id already exists",
        details={"reason": "duplicate_hero_version_id"},
    )


def _duplicate_hero_version_name() -> ConflictError:
    return ConflictError(
        "a hero version with this name already exists for the product",
        details={"reason": "duplicate_hero_version_name"},
    )


def _source_mutation_not_found() -> NotFoundError:
    return NotFoundError(
        "the source mutation for this hero version does not exist",
        details={"reason": "source_mutation_not_found"},
    )


def _source_mutation_already_used() -> ConflictError:
    return ConflictError(
        "the source mutation already produced a hero version",
        details={"reason": "source_mutation_already_used"},
    )


def _hero_source_mutation_mismatch() -> ConflictError:
    """来源台账行存在但**不是**本版本自己的 create/clone 来源（migration 10 来源
    约束：错商品/错 object/错 action/错 operation/非 completed）：稳定冲突。"""
    return ConflictError(
        "the source media mutation did not create this hero version",
        details={"reason": "hero_source_mutation_mismatch"},
    )


def _transaction_required() -> InvalidStateError:
    """transaction-only 原语门禁：调用方连接未处于显式事务。"""
    return InvalidStateError(
        "hero version locked writes require an active explicit transaction"
        " on the connection",
        details={"reason": "requires_transaction"},
    )


def _version_not_found() -> NotFoundError:
    return NotFoundError(
        "hero version not found",
        details={"reason": "hero_version_not_found"},
    )


def _version_changed() -> ConflictError:
    return ConflictError(
        "the hero version changed since it was read",
        details={"reason": "hero_version_changed"},
    )


def _creation_conflict() -> ConflictError:
    return ConflictError(
        "hero version creation conflicted with existing storage state",
        details={"reason": "hero_version_creation_conflict"},
    )


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _invalid_state(field: str, reason: str, message: str) -> InvalidStateError:
    return InvalidStateError(message, details={"field": field, "reason": reason})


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


def _require_optional_canonical_text(value: object) -> str | None:
    """可空存储文本列：NULL 原样返回；非 NULL 必须为非空无首尾空白文本。"""
    if value is None:
        return None
    return _require_canonical_text(value)


def _decode_version(conn: sqlite3.Connection, row: sqlite3.Row,
                    binding_rows: Sequence[sqlite3.Row]) -> HeroVersion:
    """把 ``hero_versions`` 行 + 全部 ``hero_version_bindings`` 行严格解码为
    ``HeroVersion``（不可变快照）。

    任何损坏/篡改（身份/名称/来源文本非 canonical、**零来源或双来源**（migration
    10 后两种来源必须恰好一个非空）、**独立 Hero 来源不可回溯到同商品/同版本/同
    action 的 completed 终态台账**、状态非三值、时间非定宽 UTC 文本、``name_key``
    与版本名 casefold 漂移、绑定行含非法 variant/sha/sort_order/时间、同一 Variant
    重复绑定、终态 READY/ARCHIVED 零绑定、无法通过领域构造校验的任何语义）一律
    fail-closed 抛稳定 ``ConfigurationError``（``corrupt_stored_record``），不猜测、
    不静默归一化，公开输出不回显行值。公开 ``HeroVersion`` 领域对象不暴露来源
    provenance（两种来源只用于读侧校验，不进入领域快照）。
    """
    try:
        hero_version_id = _require_row_text(row, "hero_version_id")
        product_key = _require_row_text(row, "product_key")
        version_name = _require_row_text(row, "version_name")
        name_key = _require_row_text(row, "name_key")
        source_mutation_id = _require_optional_canonical_text(
            row["source_mutation_id"]
        )
        source_hero_mutation_id = _require_optional_canonical_text(
            row["source_hero_mutation_id"]
        )
        if (source_mutation_id is None) == (source_hero_mutation_id is None):
            # 恰好一个来源（Product Apply mutation_intents XOR media_mutations）。
            raise ValueError("stored hero version must have exactly one source")
        created_by = row["created_by"]
        if not isinstance(created_by, str) or not created_by:
            raise ValueError("invalid stored created_by")
        status_text = _require_row_text(row, "status")
        if status_text not in _STATUS_BY_TEXT:
            raise ValueError("invalid stored status")
        created_at = decode_datetime(_require_row_text(row, "created_at"))
        updated_at = decode_datetime(_require_row_text(row, "updated_at"))
        # name_key 为应用层派生列：与存储 version_name 的 casefold 不一致即漂移。
        if derive_hero_version_name_key(version_name) != name_key:
            raise ValueError("stored name_key drifted from the version name")
        if source_hero_mutation_id is not None:
            # 独立 Hero 来源行：读侧复核台账身份（同 mutation、同商品、同版本、
            # hero mutate + create_draft/clone_draft + completed）。复核查询的 sqlite3
            # 故障向外传播，由调用方统一映射为固定 storage_failure。
            if conn.execute(
                _HERO_SOURCE_PROVENANCE_SELECT,
                (source_hero_mutation_id, product_key, hero_version_id),
            ).fetchone() is None:
                raise ValueError("stored hero source is not its own create/"
                                 "clone media mutation")
        status = _STATUS_BY_TEXT[status_text]
        bindings: list[HeroVersionBinding] = []
        for binding_row in binding_rows:
            # 绑定行文本/整数列逐一严格核验（媒体 sha/名称语义由绑定构造器校验）。
            _require_canonical_text(binding_row["hero_version_id"])
            variant_id = _require_canonical_text(binding_row["variant_id"])
            media_sha256 = _require_canonical_text(binding_row["media_sha256"])
            sort_order = _require_row_int(binding_row, "sort_order")
            if sort_order < 0:
                raise ValueError("invalid stored binding sort order")
            decode_datetime(_require_canonical_text(binding_row["created_at"]))
            bindings.append(
                HeroVersionBinding(variant_id=variant_id, sha256=media_sha256)
            )
        # 终态 READY/ARCHIVED 至少绑定一个 Variant（初始 Apply 与 promote 不变量；
        # 零绑定只允许出现在 DRAFT）。
        groups = tuple(HeroGroupBinding(media_group_id=r[0], sha256=r[1]) for r in conn.execute(
            "SELECT media_group_id, media_sha256 FROM hero_color_media_bindings WHERE hero_version_id=? ORDER BY media_group_id", (hero_version_id,)))
        if status in (HeroVersionStatus.READY, HeroVersionStatus.ARCHIVED):
            if not bindings and not any(b.sha256 is not None for b in groups):
                raise ValueError("terminal hero version without bindings")
        return HeroVersion(
            hero_version_id=hero_version_id,
            product_key=product_key,
            version_name=version_name,
            created_by=created_by,
            created_at=created_at,
            status=status,
            bindings=bindings,
            group_bindings=groups,
            updated_at=updated_at,
        )
    except ConfigurationError:
        raise
    except (TypeError, ValueError, InvalidArgumentError) as exc:
        # HeroVersion/HeroVersionBinding 构造器抛 InvalidArgumentError（如名称违反
        # V2 10.3、重复绑定、非法时间线）同样视为存储行损坏。
        raise _corrupt_record() from exc


def _fetch_version_row(conn: sqlite3.Connection,
                       hero_version_id: str) -> sqlite3.Row | None:
    return conn.execute(
        _VERSION_SELECT + " WHERE hero_version_id = ?", (hero_version_id,)
    ).fetchone()


def _fetch_binding_rows(conn: sqlite3.Connection,
                        hero_version_id: str) -> list[sqlite3.Row]:
    """一个版本的全部绑定行，按领域 canonical variant_id 升序返回。"""
    return list(
        conn.execute(
            _BINDING_SELECT + " WHERE hero_version_id = ? ORDER BY variant_id",
            (hero_version_id,),
        )
    )


def _load_snapshot(conn: sqlite3.Connection,
                   hero_version_id: str) -> HeroVersion | None:
    """同连接读取并严格解码一个版本的快照；不存在返回 None；损坏 fail-closed。"""
    row = _fetch_version_row(conn, hero_version_id)
    if row is None:
        return None
    return _decode_version(conn, row, _fetch_binding_rows(conn, hero_version_id))


# ---------------------------------------------------------------- 探测助手


def _exists(conn: sqlite3.Connection, sql: str, params: tuple[object, ...]) -> bool:
    """只读存在性探测（写入前预探测 / IntegrityError 后分类共用）。

    探测查询的 sqlite3 故障**必须向外传播**：真实存储故障由方法外层统一映射为
    固定 ``ConfigurationError``（reason ``storage_failure``，不回显底层正文），
    **绝不**把存储故障误分类为“不存在”（``NotFoundError``）或“冲突”
    （``ConflictError``）。
    """
    return conn.execute(sql, params).fetchone() is not None


def _version_id_exists(conn: sqlite3.Connection, hero_version_id: str) -> bool:
    return _exists(
        conn,
        "SELECT 1 FROM hero_versions WHERE hero_version_id = ? LIMIT 1",
        (hero_version_id,),
    )


def _name_exists(conn: sqlite3.Connection, product_key: str,
                 name_key: str) -> bool:
    return _exists(
        conn,
        "SELECT 1 FROM hero_versions WHERE product_key = ? AND name_key = ? LIMIT 1",
        (product_key, name_key),
    )


def _name_exists_excluding(conn: sqlite3.Connection, product_key: str,
                           name_key: str, hero_version_id: str) -> bool:
    return _exists(
        conn,
        "SELECT 1 FROM hero_versions WHERE product_key = ? AND name_key = ?"
        " AND hero_version_id <> ? LIMIT 1",
        (product_key, name_key, hero_version_id),
    )


def _source_mutation_exists(conn: sqlite3.Connection,
                            source_mutation_id: str) -> bool:
    return _exists(
        conn,
        "SELECT 1 FROM mutation_intents WHERE mutation_id = ? LIMIT 1",
        (source_mutation_id,),
    )


def _source_mutation_used(conn: sqlite3.Connection,
                          source_mutation_id: str) -> bool:
    return _exists(
        conn,
        "SELECT 1 FROM hero_versions WHERE source_mutation_id = ? LIMIT 1",
        (source_mutation_id,),
    )


def _source_hero_mutation_exists(conn: sqlite3.Connection,
                                 source_hero_mutation_id: str) -> bool:
    """来源台账行（media_mutations）是否**存在**（任意 operation/action/状态）。"""
    return _exists(
        conn,
        "SELECT 1 FROM media_mutations WHERE mutation_id = ? LIMIT 1",
        (source_hero_mutation_id,),
    )


def _source_hero_mutation_used(conn: sqlite3.Connection,
                               source_hero_mutation_id: str) -> bool:
    """来源台账行是否已被任一版本行占用（UNIQUE(source_hero_mutation_id) 探测）。"""
    return _exists(
        conn,
        "SELECT 1 FROM hero_versions WHERE source_hero_mutation_id = ? LIMIT 1",
        (source_hero_mutation_id,),
    )


def _source_hero_mutation_eligible(conn: sqlite3.Connection,
                                   source_hero_mutation_id: str,
                                   product_key: str,
                                   hero_version_id: str) -> bool:
    """来源台账行是否可回溯为「本版本自己的 completed create_draft/clone_draft」
    （operation = media.hero.mutate、action 为 create_draft/clone_draft、
    status = completed、同 product_key、同 object_id）。谓词与 migration 10
    来源身份 trigger 及读侧 provenance（``_HERO_SOURCE_PROVENANCE_SELECT``）
    严格一致。"""
    return _exists(
        conn,
        _HERO_SOURCE_PROVENANCE_SELECT,
        (source_hero_mutation_id, product_key, hero_version_id),
    )


def _require_transaction(conn: object) -> None:
    """transaction-only 原语门禁：``conn`` 必须暴露处于**显式事务**中的 sqlite3
    连接语义（真实 ``sqlite3.Connection`` 或透明代理——含测试故障注入代理）以及
    后续 SQL 实际依赖的最小能力（callable ``execute``），否则稳定拒绝且不触碰
    任何 SQL（零写入、不隐式开/关事务）：

    - 不暴露 ``in_transaction`` 状态或暴露非 bool（任意对象）→
      ``InvalidArgumentError``（field=conn, reason=invalid_type）；
    - 伪造 ``in_transaction=True`` 但**无 callable ``execute``** 的对象 → 同样
      ``InvalidArgumentError``（field=conn, reason=invalid_type），防止后续
      ``conn.execute`` 泄漏原始 ``AttributeError``；
    - 读取连接状态/能力遇到 sqlite3 故障（如连接已关闭）→ 固定
      ``storage_failure``；
    - 连接有效但**未处于显式事务** → ``InvalidStateError``（reason
      ``requires_transaction``）。

    门禁与已修正的 Gallery ``register_locked`` 原语语义一致；只做状态/能力判定，
    自身不 begin/commit/rollback/close，事务生命周期与写锁全归调用方。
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
        raise _transaction_required()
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


def _insert_version_row(
    conn: sqlite3.Connection, version: HeroVersion, *,
    source_mutation_id: str | None = None,
    source_hero_mutation_id: str | None = None,
) -> None:
    """插入 DRAFT 版本行（schema trigger：版本只能以 draft 插入）。

    两种来源列**恰好一个非空**（migration 10 行级 CHECK
    ``(source_mutation_id IS NULL) <> (source_hero_mutation_id IS NULL)``
    兜底）：Product Apply 来源写 ``source_mutation_id``（另一列 NULL）；独立
    Hero mutation 来源写 ``source_hero_mutation_id``（另一列 NULL）。内部防御：
    两列全空或全非空抛 ``ValueError``（调用方探测契约被破坏，属编程错误）。
    """
    if (source_mutation_id is None) == (source_hero_mutation_id is None):
        raise ValueError("exactly one hero version source must be provided")
    conn.execute(
        "INSERT INTO hero_versions (hero_version_id, product_key, version_name,"
        " name_key, source_mutation_id, source_hero_mutation_id, status,"
        " created_by, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?)",
        (
            version.hero_version_id,
            version.product_key,
            version.version_name,
            version.name_key,
            source_mutation_id,
            source_hero_mutation_id,
            version.created_by,
            encode_datetime(version.created_at),
            encode_datetime(version.updated_at),
        ),
    )


def _replace_bindings(conn: sqlite3.Connection, version: HeroVersion) -> None:
    """DRAFT 内容更新：删除该版本全部绑定行后按 canonical 顺序重建（同事务）。

    绑定行不可 UPDATE（schema trigger），编辑 = DRAFT 期删除后重建；``sort_order``
    取 canonical 顺序下标（0 起），``created_at`` 记录本次落库时间。
    """
    conn.execute(
        "DELETE FROM hero_version_bindings WHERE hero_version_id = ?",
        (version.hero_version_id,),
    )
    encoded_at = encode_datetime(version.updated_at)
    for sort_order, binding in enumerate(version.bindings):
        conn.execute(
            "INSERT INTO hero_version_bindings (hero_version_id, variant_id,"
            " sort_order, media_sha256, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                version.hero_version_id,
                binding.variant_id,
                sort_order,
                binding.sha256,
                encoded_at,
            ),
        )
    conn.execute("DELETE FROM hero_color_media_bindings WHERE hero_version_id=?", (version.hero_version_id,))
    for binding in version.group_bindings:
        conn.execute("INSERT INTO hero_color_media_bindings(hero_version_id,media_group_id,media_sha256) VALUES (?,?,?)",
                     (version.hero_version_id, binding.media_group_id, binding.sha256))


def _update_version_row(conn: sqlite3.Connection, current: HeroVersion,
                        old_status_text: str) -> None:
    """把版本行更新为 ``current`` 的可写字段（名称/name_key/状态/updated_at）。

    ``old_status_text`` 为守卫值（数据库快照 == ``previous`` 时的状态文本）；
    rowcount 非 1 说明快照在事务内漂移，fail-closed 转稳定冲突并整体回滚。
    """
    cursor = conn.execute(
        "UPDATE hero_versions SET version_name = ?, name_key = ?, status = ?,"
        " updated_at = ? WHERE hero_version_id = ? AND status = ?",
        (
            current.version_name,
            current.name_key,
            current.status.value,
            encode_datetime(current.updated_at),
            current.hero_version_id,
            old_status_text,
        ),
    )
    if cursor.rowcount != 1:
        raise _version_changed()


# ---------------------------------------------------------------- Repository


class SQLiteHeroVersionRepository:
    """``HeroVersionRepository`` 的 SQLite 实现（S4-01c，migration 8）。

    依赖注入：只接收 ``SQLiteDatabase``（调用方显式提供；本类不读取环境变量、
    不解析数据根、不自判授权/运行模式）。读路径为无写事务只读查询；写路径各自在
    单个 ``SQLiteDatabase.transaction``（``BEGIN IMMEDIATE``）内完成，任一步失败
    整体回滚；冲突分类一律经确定性存在性探测（探测查询的 sqlite3 故障**向外
    传播**并由本层统一映射为固定 ``storage_failure``，不吞掉、不误分类为
    不存在/冲突），不解析 SQLite 异常正文；损坏行
    fail-closed（reason ``corrupt_stored_record``），公开错误不回显动态值。

    显式事务内原语（``create_draft_locked`` / ``save_locked`` /
    ``delete_draft_locked``，S4-02F3）：供后续独立媒体提交器在调用方持有的
    ``BEGIN IMMEDIATE`` 事务内复用；调用方连接必须已处于显式事务，方法自身不
    begin/commit/rollback/close、不读时钟/环境；独立 create 经
    ``media_mutations`` 来源（``source_hero_mutation_id``，另一来源列 NULL）写
    入，save/delete 复用完整 CAS 核心（与 standalone ``create_draft``（Product
    Apply 来源）/ ``save`` / ``delete_draft`` 同源、无两套漂移路径）。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ get

    def get(self, hero_version_id: object) -> HeroVersion | None:
        """按 ``hero_version_id`` 读取完整快照；不存在返回 None（只读查询）。"""
        cleaned = _clean_key(hero_version_id, field="hero_version_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = _fetch_version_row(conn, cleaned)
            if row is None:
                return None
            return _decode_version(conn, row, _fetch_binding_rows(conn, cleaned))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ list

    def list(self, product_key: object) -> Sequence[HeroVersion]:
        """列出指定 Product 的全部版本快照；排序固定 ``created_at``、
        ``hero_version_id`` 升序（只读查询）。"""
        cleaned = _clean_key(product_key, field="product_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _VERSION_SELECT + " WHERE product_key = ?"
                " ORDER BY created_at ASC, hero_version_id ASC",
                (cleaned,),
            ).fetchall()
            versions: list[HeroVersion] = []
            for row in rows:
                hero_version_id = str(row["hero_version_id"])
                versions.append(
                    _decode_version(
                        conn, row, _fetch_binding_rows(conn, hero_version_id)
                    )
                )
            return tuple(versions)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_for_products(self, product_keys: Sequence[str]) -> dict[str, Sequence[HeroVersion]]:
        """批量读取商品全部 Hero 快照；共用连接，保留 list 的排序与严格解码。"""
        keys = tuple(dict.fromkeys(_clean_key(key, field="product_key") for key in product_keys))
        result: dict[str, list[HeroVersion]] = {key: [] for key in keys}
        if not keys:
            return result
        conn = self._database.connect()
        try:
            _require_schema(conn)
            conn.execute("BEGIN")
            for offset in range(0, len(keys), 800):
                chunk = keys[offset:offset + 800]
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(_VERSION_SELECT + f" WHERE product_key IN ({marks}) ORDER BY product_key ASC, created_at ASC, hero_version_id ASC", chunk).fetchall()
                for row in rows:
                    version_id = str(row["hero_version_id"])
                    bindings = _fetch_binding_rows(conn, version_id)
                    result[str(row["product_key"])].append(_decode_version(conn, row, bindings))
            conn.execute("COMMIT")
            return {key: tuple(values) for key, values in result.items()}
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise _storage_error() from exc
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------ create_draft

    def create_draft(self, version: HeroVersion, *,
                     source_mutation_id: object) -> HeroVersion:
        """新建并持久化 DRAFT 版本（版本行 + 全部绑定同一事务），返回该版本。

        冲突探测顺序固定（确定性，探测与写入同事务无窗口）：版本 ID 已存在 →
        同 Product 名称（casefold）已被占用 → 来源 mutation 不存在（外键） →
        来源 mutation 已被另一版本占用 → 写入；任一失败整体回滚、零残留。
        """
        if not isinstance(version, HeroVersion):
            raise _invalid("version", "invalid_type",
                           "version must be a validated HeroVersion")
        if version.status is not HeroVersionStatus.DRAFT:
            raise _invalid_state(
                "status", "create_requires_draft",
                "a new hero version must be created as draft",
            )
        source_mutation_id = _clean_key(source_mutation_id,
                                        field="source_mutation_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            try:
                with self._database.transaction(conn):
                    self._require_create_free(conn, version, source_mutation_id)
                    _insert_version_row(conn, version,
                                        source_mutation_id=source_mutation_id)
                    _replace_bindings(conn, version)
                return version
            except sqlite3.IntegrityError as exc:
                raise self._classify_create_conflict(
                    conn, version, source_mutation_id
                ) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _require_create_free(conn: sqlite3.Connection, version: HeroVersion,
                             source_mutation_id: str) -> None:
        """事务内确定性探测：任一占用即抛稳定冲突/缺失错误（零写入）。"""
        if _version_id_exists(conn, version.hero_version_id):
            raise _duplicate_hero_version_id()
        if _name_exists(conn, version.product_key, version.name_key):
            raise _duplicate_hero_version_name()
        if not _source_mutation_exists(conn, source_mutation_id):
            raise _source_mutation_not_found()
        if _source_mutation_used(conn, source_mutation_id):
            raise _source_mutation_already_used()

    def _classify_create_conflict(
        self, conn: sqlite3.Connection, version: HeroVersion,
        source_mutation_id: str,
    ) -> ConflictError | NotFoundError:
        """事务已回滚后按存在性探测稳定分类（不解析 SQLite 错误文本）。

        探测顺序与 ``_require_create_free`` 一致；探测查询的 sqlite3 故障**向外
        传播**（由外层统一映射为固定 storage_failure），不吞掉、不误分类为
        不存在/冲突。
        """
        if _version_id_exists(conn, version.hero_version_id):
            return _duplicate_hero_version_id()
        if _name_exists(conn, version.product_key, version.name_key):
            return _duplicate_hero_version_name()
        if not _source_mutation_exists(conn, source_mutation_id):
            return _source_mutation_not_found()
        if _source_mutation_used(conn, source_mutation_id):
            return _source_mutation_already_used()
        return _creation_conflict()

    # ------------------------------------------------- create_draft_locked

    def create_draft_locked(
        self, conn: sqlite3.Connection, version: HeroVersion, *,
        source_hero_mutation_id: object,
    ) -> HeroVersion:
        """显式事务内新建并持久化 DRAFT 版本（独立 Hero mutation 来源）。

        供后续媒体提交器在同一 ``BEGIN IMMEDIATE`` 事务（先经台账 resolve/insert
        ``media_mutations`` completed create_draft/clone_draft 行）内复用；调用方
        连接**必须已处于显式事务**（真连接非事务 → ``InvalidStateError``
        requires_transaction；无 sqlite3 语义/无 callable execute 的（伪）连接 →
        ``InvalidArgumentError`` field=conn reason=invalid_type，见
        ``_require_transaction``），本方法不 begin/commit/rollback/close、不读
        时钟、不读环境。只写 ``source_hero_mutation_id``，``source_mutation_id``
        恒为 NULL（migration 10 两类来源 XOR）。

        冲突探测顺序固定（确定性，探测与写入同事务、无窗口）：版本 ID 已存在 →
        同 Product 名称（casefold）已被占用 → 来源 ``media_mutations`` 行不存在
        （``NotFoundError`` source_mutation_not_found）→ 来源已被另一版本占用
        （``ConflictError`` source_mutation_already_used）→ 来源不满足 migration
        10 身份约束（错商品/错 object/错 action/错 operation/非 completed，
        ``ConflictError`` hero_source_mutation_mismatch）→ 写入；任一失败由调用方
        决定回滚，零残留。``IntegrityError``（防御路径：IMMEDIATE 串行化下正常
        冲突已被探测覆盖）统一映射固定 ``ConflictError``
        hero_version_creation_conflict，不做错误后查询。
        """
        if not isinstance(version, HeroVersion):
            raise _invalid("version", "invalid_type",
                           "version must be a validated HeroVersion")
        if version.status is not HeroVersionStatus.DRAFT:
            raise _invalid_state(
                "status", "create_requires_draft",
                "a new hero version must be created as draft",
            )
        source_hero_mutation_id = _clean_key(
            source_hero_mutation_id, field="source_hero_mutation_id"
        )
        _require_transaction(conn)
        try:
            _require_schema(conn)
            self._require_hero_source_free(
                conn, version, source_hero_mutation_id
            )
            _insert_version_row(conn, version,
                                source_hero_mutation_id=source_hero_mutation_id)
            _replace_bindings(conn, version)
            return version
        except sqlite3.IntegrityError as exc:
            raise _creation_conflict() from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    @staticmethod
    def _require_hero_source_free(
        conn: sqlite3.Connection, version: HeroVersion,
        source_hero_mutation_id: str,
    ) -> None:
        """事务内确定性探测：任一占用即抛稳定冲突/缺失错误（零写入）。

        顺序固定（见 ``create_draft_locked`` docstring）；探测查询的 sqlite3
        故障向外传播，由方法外层统一映射为固定 storage_failure。来源占用探测
        （第 4 步）先于身份约束探测（第 5 步）：同来源已被**另一版本**使用时
        稳定报 ``source_mutation_already_used``（与既有 Product Apply 来源占用
        同一 reason），只有来源空闲时才可能落到错商品/错 object/错 action 等
        身份约束冲突。
        """
        if _version_id_exists(conn, version.hero_version_id):
            raise _duplicate_hero_version_id()
        if _name_exists(conn, version.product_key, version.name_key):
            raise _duplicate_hero_version_name()
        if not _source_hero_mutation_exists(conn, source_hero_mutation_id):
            raise _source_mutation_not_found()
        if _source_hero_mutation_used(conn, source_hero_mutation_id):
            raise _source_mutation_already_used()
        if not _source_hero_mutation_eligible(
            conn, source_hero_mutation_id, version.product_key,
            version.hero_version_id,
        ):
            raise _hero_source_mutation_mismatch()

    # ------------------------------------------------------------ save

    def save(self, previous: HeroVersion, current: HeroVersion) -> HeroVersion:
        """CAS 保存（standalone 事务 API）：先做零 IO 输入校验，再在同一
        ``BEGIN IMMEDIATE`` 事务内委托 ``save_locked``；行为/错误与既有合同一致。"""
        self._validate_save_inputs(previous, current)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                self.save_locked(conn, previous, current)
            return current
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_locked(self, conn: sqlite3.Connection, previous: HeroVersion,
                    current: HeroVersion) -> HeroVersion:
        """显式事务内 CAS 保存（供媒体提交器复用；语义 = ``save``）。

        要求调用方连接已处于显式事务（真连接非事务 → ``InvalidStateError``
        requires_transaction；无 sqlite3 语义/无 callable execute 的（伪）连接 →
        ``InvalidArgumentError`` field=conn reason=invalid_type，见
        ``_require_transaction``）；方法自身不 begin/commit/rollback/close。输入
        校验（类型/身份/创建审计/时间线/状态机迁移/终态冻结）与落库核心
        ``_apply_save`` 与 standalone ``save`` 共用
        同一套代码：数据库快照与 ``previous`` 逐字段一致才写入 ``current``，旧快照
        （``ConflictError`` hero_version_changed）、缺失
        （``NotFoundError`` hero_version_not_found）与改名撞名
        （``ConflictError`` duplicate_hero_version_name）全部 fail-closed。
        ``IntegrityError``（防御路径，IMMEDIATE 串行化下正常冲突已被探测覆盖）
        统一映射固定 ``hero_version_changed``，不做错误后查询。"""
        self._validate_save_inputs(previous, current)
        _require_transaction(conn)
        try:
            _require_schema(conn)
            self._apply_save(conn, previous, current)
            return current
        except sqlite3.IntegrityError as exc:
            raise _version_changed() from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    @staticmethod
    def _validate_save_inputs(previous: HeroVersion,
                              current: HeroVersion) -> None:
        """零 IO 输入校验：类型、身份/创建审计不变、时间线、状态机迁移与终态
        内容冻结（存储快照一致性由事务内 CAS 保证）。"""
        if not isinstance(previous, HeroVersion):
            raise _invalid("previous", "invalid_type",
                           "previous must be a validated HeroVersion")
        if not isinstance(current, HeroVersion):
            raise _invalid("current", "invalid_type",
                           "current must be a validated HeroVersion")
        # 身份与创建审计不可变（领域编辑/迁移保留；改动 = 克隆新版本）。
        for field, old, new in (
            ("hero_version_id", previous.hero_version_id,
             current.hero_version_id),
            ("product_key", previous.product_key, current.product_key),
            ("created_by", previous.created_by, current.created_by),
            ("created_at", previous.created_at, current.created_at),
        ):
            if old != new:
                raise _invalid(field, "mismatch",
                               f"a hero version save must not change {field}")
        # 时间只允许单调推进（updated_at 不得倒退）。
        if current.updated_at < previous.updated_at:
            raise _invalid_state(
                "updated_at", "invalid_timeline",
                "hero version time must not move backwards",
            )
        transition = (previous.status, current.status)
        if transition not in (
            (HeroVersionStatus.DRAFT, HeroVersionStatus.DRAFT),
            (HeroVersionStatus.DRAFT, HeroVersionStatus.READY),
            (HeroVersionStatus.READY, HeroVersionStatus.ARCHIVED),
        ):
            raise _invalid_state(
                "status", "illegal_status_transition",
                "only draft content updates, draft promotion and ready"
                " archiving can be saved",
            )
        if previous.status in (HeroVersionStatus.READY,
                               HeroVersionStatus.ARCHIVED):
            # 终态内容冻结：READY -> ARCHIVED 不得改名或改绑定。
            if current.version_name != previous.version_name:
                raise _invalid_state(
                    "version_name", "rename_requires_draft",
                    "a hero version name can only change while the version"
                    " is a draft",
                )
            if (current.bindings, current.group_bindings) != (previous.bindings, previous.group_bindings):
                raise _invalid_state(
                    "bindings", "edit_requires_draft",
                    "hero version bindings can only change while the version"
                    " is a draft",
                )
        if current.status is HeroVersionStatus.READY and not current.bindings and not any(b.sha256 is not None for b in current.group_bindings):
            # 防止产生不可解码的"空 READY"行（有效 Product 至少一个活动 Variant）。
            raise _invalid_state(
                "bindings", "empty_bindings",
                "a ready hero version must bind at least one variant",
            )

    @staticmethod
    def _apply_save(conn: sqlite3.Connection, previous: HeroVersion,
                    current: HeroVersion) -> None:
        """事务内 CAS 落库：数据库快照与 ``previous`` 完全一致才写入 ``current``。"""
        snapshot = _load_snapshot(conn, previous.hero_version_id)
        if snapshot is None:
            raise _version_not_found()
        if snapshot != previous:
            raise _version_changed()
        if current == previous:
            return  # 无变化 CAS：幂等无操作，零写入。
        bindings_changed = (current.bindings, current.group_bindings) != (previous.bindings, previous.group_bindings)
        row_changed = (
            current.version_name != previous.version_name
            or current.status != previous.status
            or current.updated_at != previous.updated_at
        )
        old_status_text = previous.status.value
        if bindings_changed:
            _replace_bindings(conn, current)
        if current.version_name != previous.version_name:
            # 改名到同 Product 已被（其它版本）占用的名称 → 确定性冲突。
            if _name_exists_excluding(
                conn, current.product_key, current.name_key,
                current.hero_version_id,
            ):
                raise _duplicate_hero_version_name()
        if row_changed:
            _update_version_row(conn, current, old_status_text)

    # ------------------------------------------------------------ delete_draft

    def delete_draft(self, previous: HeroVersion) -> None:
        """CAS 删除（standalone 事务 API）：与 ``previous`` 精确一致的 DRAFT 才在
        同一事务先删绑定再删版本行；READY/ARCHIVED、旧快照或不存在一律
        fail-closed。本方法在同一 ``BEGIN IMMEDIATE`` 事务内委托
        ``delete_draft_locked``（同一 CAS/删除核心，行为不变）。"""
        if not isinstance(previous, HeroVersion):
            raise _invalid("previous", "invalid_type",
                           "previous must be a validated HeroVersion")
        if previous.status is not HeroVersionStatus.DRAFT:
            raise _invalid_state(
                "status", "delete_requires_draft",
                "only draft hero versions can be deleted",
            )
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                self.delete_draft_locked(conn, previous)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def delete_draft_locked(self, conn: sqlite3.Connection,
                            previous: HeroVersion) -> None:
        """显式事务内 CAS 删除（供媒体提交器复用；语义 = ``delete_draft``）。

        要求调用方连接已处于显式事务（真连接非事务 → ``InvalidStateError``
        requires_transaction；无 sqlite3 语义/无 callable execute 的（伪）连接 →
        ``InvalidArgumentError`` field=conn reason=invalid_type，见
        ``_require_transaction``）；方法自身不 begin/commit/rollback/close。与
        ``previous`` 精确一致的 DRAFT 才在同一
        事务**先删绑定再删版本行**；READY/ARCHIVED、旧快照
        （``ConflictError`` hero_version_changed）、不存在
        （``NotFoundError`` hero_version_not_found）或错误参数一律 fail-closed。
        ``IntegrityError``（防御路径）统一映射固定 ``hero_version_changed``，不做
        错误后查询。"""
        if not isinstance(previous, HeroVersion):
            raise _invalid("previous", "invalid_type",
                           "previous must be a validated HeroVersion")
        if previous.status is not HeroVersionStatus.DRAFT:
            raise _invalid_state(
                "status", "delete_requires_draft",
                "only draft hero versions can be deleted",
            )
        _require_transaction(conn)
        try:
            _require_schema(conn)
            snapshot = _load_snapshot(conn, previous.hero_version_id)
            if snapshot is None:
                raise _version_not_found()
            if snapshot != previous:
                raise _version_changed()
            conn.execute("DELETE FROM hero_color_media_bindings WHERE hero_version_id=?", (previous.hero_version_id,))
            # 先删绑定（解除 FK 引用），再删版本行（DRAFT 可删）。
            conn.execute(
                "DELETE FROM hero_version_bindings"
                " WHERE hero_version_id = ?",
                (previous.hero_version_id,),
            )
            cursor = conn.execute(
                "DELETE FROM hero_versions"
                " WHERE hero_version_id = ? AND status = 'draft'",
                (previous.hero_version_id,),
            )
            if cursor.rowcount != 1:
                raise _version_changed()
        except sqlite3.IntegrityError as exc:
            raise _version_changed() from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
