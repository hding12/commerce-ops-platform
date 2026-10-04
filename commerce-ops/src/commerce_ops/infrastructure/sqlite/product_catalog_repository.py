"""``commerce_ops.infrastructure.sqlite.product_catalog_repository``（S7 商品库修复新增）。

在既有 ``product_revisions`` 表之上实现 ``application.product.catalog``
``ProductCatalogRepository`` 只读 Port：每个商品返回其**活动** Revision 元数据
（同 ``product_key`` 下 ``revision_number`` 最大的行）。

语义与边界（与冻结合同一致）：

- **唯一权威依据是 ``revision_number``**（V2 6.3：同商品内递增序号）。本实现
  **不**按 ``revision_id`` 字典序、内容 SHA-256 或任何文件属性推断“最新”；
  ``ORDER BY revision_number`` / ``MAX(revision_number)`` 是唯一比较。
- 每个 ``product_key`` 恰好一行（``UNIQUE (product_key, revision_number)`` 保证
  同一商品同一序号唯一），结果按 ``product_key`` 升序稳定返回；空库返回空元组。
- 只读：不写文件、不建目录、不改 schema、不读时钟、不读环境变量/路径。
- 行解析复用 ``repositories`` 模块的行 ↔ DTO 解码与 schema 门禁 helper（同一包内
  模块级复用，与 ``reallocation_store`` 复用 ``allocation_repository`` helper 同一
  纪律）；损坏行 fail-closed（稳定 ``internal_error``，不回显 SQL/SQLite 文本）。

本模块只使用 Python 标准库 ``sqlite3`` 与既有 Application 合同；不含业务规则、
不复制 Product 解码、不接触 Files/媒体/渠道。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from commerce_ops.application.contracts.revisions import RevisionMetadata

from .database import SQLiteDatabase
from .repositories import _parse_revision_row, _require_schema, _storage_error

__all__ = ["SQLiteProductCatalogRepository"]


# 每个 product_key 取 revision_number 最大的活动 Revision；结果按 product_key 升序。
# 相关子查询（而不是窗口函数）以兼容更窄的 SQLite 版本，且直接命中
# UNIQUE (product_key, revision_number) 索引。
_LIST_ACTIVE_REVISIONS_SQL = """
SELECT * FROM product_revisions AS current
WHERE current.revision_number = (
    SELECT MAX(candidate.revision_number)
    FROM product_revisions AS candidate
    WHERE candidate.product_key = current.product_key
)
ORDER BY current.product_key ASC
"""

# 首次入库时间按最小 revision_number 定义，与活动 Revision 查询彼此独立。
_LIST_INITIAL_REVISION_CREATED_AT_SQL = """
SELECT * FROM product_revisions AS initial
WHERE initial.revision_number = (
    SELECT MIN(candidate.revision_number)
    FROM product_revisions AS candidate
    WHERE candidate.product_key = initial.product_key
)
ORDER BY initial.product_key ASC
"""


class SQLiteProductCatalogRepository:
    """``product_revisions`` 表上的活动 Revision 只读查询实现。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化（未迁移时 fail-closed
    抛 configuration 错误，不泄漏底层 'no such table' 细节）。本类只暴露只读查询。
    """

    _TABLE = "product_revisions"

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def list_active_revisions(self) -> tuple[RevisionMetadata, ...]:
        """返回每个商品的活动 Revision 元数据（``product_key`` 升序）。

        活动 = 同 ``product_key`` 下 ``revision_number`` 最大；每个商品恰好一行；
        空库返回空元组。损坏行稳定 fail-closed。
        """
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            rows = conn.execute(_LIST_ACTIVE_REVISIONS_SQL).fetchall()
            return tuple(_parse_revision_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_initial_revision_created_at(self) -> dict[str, datetime]:
        """批量返回每个商品首次入库 Revision 的 created_at；不影响活动列表排序。"""
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            rows = conn.execute(_LIST_INITIAL_REVISION_CREATED_AT_SQL).fetchall()
            metadata = tuple(_parse_revision_row(row) for row in rows)
            return {row.product_key: row.created_at for row in metadata}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()
