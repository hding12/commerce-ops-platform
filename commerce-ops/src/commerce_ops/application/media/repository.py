"""``commerce_ops.application.media.repository``：HeroVersionRepository Port（S4-01c）。

把 S4-01b 纯内存 ``HeroVersion`` 状态机（``application.media.hero``）接到 V2
``hero_versions`` / ``hero_version_bindings`` 存储（migration 8）的**只读合同层**
——本模块只定义 ``typing.Protocol`` 与调用语义，**不含任何实现**：

- 无 SQLite / ``sqlite3`` / Connection / 路径 / 环境变量 / 时钟 / IO；方法参数与
  返回值只使用纯领域对象（``HeroVersion``）与不透明字符串 token。
- 能力面**最小**：``get``、按 ``product_key`` 确定性 ``list``、``create_draft``、
  CAS ``save(previous, current)``、CAS ``delete_draft(previous)``。不存在 update-by-id、
  last-write-wins、批量写、激活/切换/回退语义（V2 10.3：无 current/default 状态）。
- ``create_draft`` / ``save`` / ``delete_draft`` 全部是**写边界**；写门禁
  （MAINTENANCE_READ_ONLY）属 Application/Mutation 层（S1-05），不在存储实现内
  自行判定——实现只要求调用方已通过上层门禁。

状态机与不可变语义（存储实现必须保证）：

- 只允许 ``DRAFT -> DRAFT``（内容更新：改名 / 绑定替换）、``DRAFT -> READY``
  （内容更新 + 转正式；READY 版本必须至少绑定一个 Variant）与
  ``READY -> ARCHIVED``（只改状态与时间，**不得改名或改绑定**）三种保存方向；
  其余状态组合一律 ``InvalidStateError``。READY/ARCHIVED 记录不可原地改名、
  改绑定或回退；改动 = 显式克隆新 DRAFT（S4-01b 域内操作）。
- ``save`` 是**乐观 CAS**：调用方给出 ``previous``（读到的完整快照）与 ``current``
  （期望落库的新快照）；实现必须在**同一事务**内先确认数据库快照与 ``previous``
  **逐字段完全一致**才允许写入；快照缺失或漂移一律 fail-closed
  （``NotFoundError`` / ``ConflictError``），**绝不 last-write-wins**。
- ``delete_draft`` 只允许删除与 ``previous`` 精确一致的 DRAFT（同一事务先删绑定
  再删版本行）；READY/ARCHIVED、旧快照或不存在一律 fail-closed。
- 时间不由本 Port/实现生成：``HeroVersion`` 的时间戳由调用方显式提供且必须
  timezone-aware；实现把它们规范化为 UTC 存储，并保证 ``updated_at`` 单调不减。
- 排序确定：绑定顺序为领域 canonical ``variant_id`` 升序；``list`` 固定按
  ``created_at``、``hero_version_id`` 升序。返回不可变 ``Sequence``。
- 唯一约束由实现保证：``hero_version_id`` 唯一、单 Product 内 ``name_key``
  （版本名 Unicode casefold）不区分大小写唯一（含 READY/ARCHIVED 行）、
  ``source_mutation_id`` 唯一；冲突抛 ``ConflictError``。

错误约定（实现抛出；码见 ``contracts.errors``，不新增全局 ErrorCode，details
只含固定 field/reason，**永不回显**版本名 / actor / variant_id / SHA / 版本 ID /
mutation ID / 时间正文 / SQLite 正文 / 路径）：

- 参数/类型非法 → ``InvalidArgumentError``（如空或含控制字符的查询键、
  ``create_draft`` 非 DRAFT、``previous``/``current`` 身份或创建审计不一致）。
- 状态机不允许的迁移 / 终态内容冻结 / 时间倒退 → ``InvalidStateError``。
- 新建与既有行冲突（重复版本 ID / 名称 / 来源 mutation）→ ``ConflictError``。
- ``create_draft`` 引用的 ``source_mutation_id`` 不存在 → ``NotFoundError``；
  ``save`` / ``delete_draft`` 的目标版本不存在 → ``NotFoundError``。
- 存储行损坏/篡改（坏状态、坏时间、重复绑定、非法 sha/name、name_key 漂移等）
  → ``ConfigurationError``（reason ``corrupt_stored_record``），不静默修复；
  存储层故障 → ``ConfigurationError``（reason ``storage_failure``）。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from .hero import HeroVersion


@runtime_checkable
class HeroVersionRepository(Protocol):
    """Hero 主图版本存储 Port（V2 10.3 DRAFT/READY/ARCHIVED，S4-01c）。

    ``create_draft`` / ``save`` / ``delete_draft`` 三个写方法的原子性、冲突与
    损坏 fail-closed 语义见模块 docstring 与本类各方法 docstring；实现为
    SQLite Adapter（``infrastructure.sqlite.hero_repository``）。读取方法不产生
    任何写入副作用；所有方法对存储行做**严格解码**，损坏行抛稳定错误而不是
    返回近似对象。
    """

    def get(self, hero_version_id: str) -> HeroVersion | None:
        """按 ``hero_version_id`` 读取一个版本的完整不可变快照；不存在返回 None。

        返回对象包含全部绑定（领域 canonical ``variant_id`` 升序）与显式 UTC
        时间；存储行损坏/篡改（含无法解码的行）抛稳定
        ``ConfigurationError``（``corrupt_stored_record``）。
        """
        ...

    def list(self, product_key: str) -> Sequence[HeroVersion]:
        """列出指定 Product 的全部 Hero 版本快照（DRAFT/READY/ARCHIVED 全含）。

        排序固定：``created_at`` 升序，相同时按 ``hero_version_id`` 升序（确定性，
        与实现无关）；返回不可变 ``Sequence``（空 = 该 Product 尚无版本）。
        """
        ...

    def create_draft(self, version: HeroVersion, *,
                     source_mutation_id: str) -> HeroVersion:
        """新建并持久化一个 DRAFT Hero 版本（版本行 + 全部绑定**同一事务**）。

        前置条件：``version`` 状态必须为 ``HeroVersionStatus.DRAFT``（否则
        ``InvalidStateError``）；``source_mutation_id`` 为显式非空 token 且
        ``mutation_intents`` 中**必须已存在**该 mutation（否则 ``NotFoundError``）
        —— ``hero_versions.source_mutation_id`` 外键来源。

        幂等与冲突（fail-closed，**同内容重放不得伪装为新建成功**）：版本 ID 已
        存在、同 Product 名称（不区分大小写）已被任一状态版本占用、来源 mutation
        已被另一版本占用时一律 ``ConflictError``，数据库零变化；成功后返回与输入
        逐字段一致、已规范化的 ``version``。
        """
        ...

    def save(self, previous: HeroVersion, current: HeroVersion) -> HeroVersion:
        """CAS 保存：数据库快照与 ``previous`` **逐字段完全一致**时才写入
        ``current``（同一事务）；快照缺失抛 ``NotFoundError``、漂移抛
        ``ConflictError``（并发/旧快照稳定失败，绝不 last-write-wins）。

        只允许 ``DRAFT -> DRAFT``、``DRAFT -> READY``、``READY -> ARCHIVED``
        三种方向；``READY -> ARCHIVED`` 不得改名/改绑定（终态内容冻结）；DRAFT
        内容更新（改名/绑定替换）在**一个事务**内完成并推进 ``updated_at``；
        ``DRAFT -> READY`` 产物必须至少绑定一个 Variant（否则 ``InvalidStateError``，
        防止产生不可解码的“空 READY”行）。``current.updated_at`` 不得早于
        ``previous.updated_at``。成功后返回与落库内容一致的 ``current``。
        """
        ...

    def delete_draft(self, previous: HeroVersion) -> None:
        """删除与 ``previous`` 精确一致的 DRAFT（同一事务**先删绑定再删版本行**）。

        ``previous`` 状态非 DRAFT、快照缺失（``NotFoundError``）或与数据库不一致
        （``ConflictError``）一律 fail-closed，数据库零变化；READY/ARCHIVED 终态
        行不可删除（V2 10.3：被引用/归档整理状态不可删）。
        """
        ...
