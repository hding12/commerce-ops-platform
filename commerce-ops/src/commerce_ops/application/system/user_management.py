"""S7-01 用户管理可恢复事务内核（Application 纯编排，S7-01a6a）。

在冻结的 ``application.system.users`` 用户权威存储合同之上，实现跨
**SQLite（权威身份）** 与 **users.caddy（Caddy Basic Auth 凭据 snippet）**
两侧的用户变更**可恢复事务内核**：后续 CLI/Web 入口（另接线）调用
``UserManagementService`` 即可获得以下确定性语义：

    ① 一致性自检 + SQLite 显式事务 begin（未提交）
    ② SQLite 写新角色/启用态（同一事务内，未提交）
    ③ 原子重写 users.caddy（候选 snippet）
    ④ 候选组合 Caddy validate（先于任何 reload）
    ⑤ Caddy active 时受管 reload；inactive 时记 ``pending_apply``（不 reload）
    ⑥ SQLite commit（最后一步）

②-⑥ 任一失败执行**补偿恢复**：回滚未提交 DB（真实 ROLLBACK，绝不用 DELETE
补偿新用户）+ 原子恢复旧 snippet（原缺失则删除回）+ 字节 hash 复验 + 必要时
reload 旧配置 + 对恢复后的候选组合再次 validate；任何失败点都**不记
pending_apply、绝不伪称成功**。补偿恢复本身失败 ⇒ 稳定 ``ConfigurationError``
（``user_compensation_failed``），此后任何写入口前的一致性自检 fail-closed
（``users_inconsistent``）拒绝，直到人工修复 / 幂等重跑收敛。

设计约束（与 S7-01 权威合同一致）：

- **Application 层只依赖 Port/DTO**：本模块不导入 SQLite、不直接读写文件、不
  调用 subprocess；存储与 Caddy 全部经注入 Port（``UserTransaction`` /
  ``CaddyUsersStore`` / ``CaddyLifecycle``）。实现位于
  ``infrastructure.sqlite`` / ``infrastructure.caddy``。
- **只接受预先生成的密码 hash**：``add``/``update`` 收到的是调用方预先算好的
  Basic-Auth hash 派生值；本模块及错误/结果/repr **绝不包含 hash、密码、路径或
  命令输出**（``SnippetRow`` 等值对象 repr 对 hash 打码）。
- **users.caddy 只保存 Caddy Basic Auth snippet 行**：每行 ``username hash``，
  只允许冻结 username 规则与受限单行 hash token，确定性排序（按 username 字节
  升序），无注释/无其它内容；hash 与密码**不写 SQLite**。
- **disable 只更新 SQLite enabled=false**：不删除/不修改 snippet 行（Basic Auth
  凭据保留；Web 身份 resolver 每请求现读 SQLite，禁用即时拒绝）。
- 时间由调用方显式提供（缺省取 ``utc_now``）；公开错误只含稳定 message 与
  reason token，不回显路径/hash/命令输出。

本模块只用 Python 标准库与已冻结 ``application`` 合同；不读取环境变量、不执行
真实 Caddy/systemctl。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import parse_role
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
    NotFoundError,
)

from .users import UserAccount, clean_actor, clean_username

# ---------------------------------------------------------------------------
# users.caddy snippet 行合同（本模块冻结；存储实现复用同一规则）
# ---------------------------------------------------------------------------

# 受限单行 hash token（S7-01 合同）：必须以 ``$`` 开头，只含 ASCII 字母/数字与
# Caddy 口令 hash 家族字符（``$`` ``.`` ``/`` ``+`` ``=``），长度 10–1024；无
# 空白/控制字符 ⇒ 天然单行，无法注入换行或 Caddyfile 元字符。
_HASH_TOKEN_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789$./+="
)
_HASH_TOKEN_MIN_LENGTH = 10
_HASH_TOKEN_MAX_LENGTH = 1024


def is_valid_hash_token(value: object) -> bool:
    """判断给定值是否为受限单行 hash token（冻结规则；只判型，不抛错）。"""
    if not isinstance(value, str):
        return False
    length = len(value)
    if length < _HASH_TOKEN_MIN_LENGTH or length > _HASH_TOKEN_MAX_LENGTH:
        return False
    if not value.startswith("$"):
        return False
    return all(ch in _HASH_TOKEN_CHARS for ch in value)


def clean_hash_token(value: object) -> str:
    """清洗并校验 hash token：必须是受限单行 hash，返回原值（不回显内容）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "a password hash is required",
            details={"reason": "invalid_hash_token"},
        )
    if not is_valid_hash_token(value):
        raise InvalidArgumentError(
            "password hash must be a single-line restricted hash token",
            details={"reason": "invalid_hash_token"},
        )
    return value


@dataclass(frozen=True, slots=True)
class SnippetRow:
    """users.caddy 的一行：冻结 username + 受限单行 hash（构造即校验）。

    ``repr``/``str`` 对 hash 打码，绝不外泄 hash 值。
    """

    username: str
    hash: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "username", clean_username(self.username))
        object.__setattr__(self, "hash", clean_hash_token(self.hash))

    def __repr__(self) -> str:
        return f"SnippetRow(username={self.username!r}, hash=<redacted>)"

    def __str__(self) -> str:
        return f"{self.username} <redacted>"


@dataclass(frozen=True, slots=True)
class SnippetSnapshot:
    """users.caddy 在某个时刻的确定性快照（行 + 内容 SHA-256）。

    ``present=False`` 表示文件尚不存在（首次 add 之前 / 恢复删除回）。``rows``
    为按 username 升序的规范序；``sha256`` 为文件实际字节的 SHA-256 十六进制
    （``present=False`` 时为 ``""``）。repr 不含路径与 hash 内容。
    """

    present: bool
    rows: tuple[SnippetRow, ...]
    sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.present, bool):
            raise InvalidArgumentError(
                "present must be a boolean",
                details={"field": "present", "reason": "invalid_type"},
            )
        rows = tuple(self.rows)
        if not all(isinstance(row, SnippetRow) for row in rows):
            raise InvalidArgumentError(
                "rows must be SnippetRow values",
                details={"field": "rows", "reason": "invalid_type"},
            )
        # 确定性规范序：按 username 字节升序；重复 username 一律拒绝。
        if any(
            rows[i].username == rows[i - 1].username for i in range(1, len(rows))
        ):
            raise InvalidArgumentError(
                "snippet rows must not contain duplicate usernames",
                details={"field": "rows", "reason": "duplicate_username"},
            )
        if rows and tuple(row.username for row in rows) != tuple(
            sorted(row.username for row in rows)
        ):
            raise InvalidArgumentError(
                "snippet rows must be sorted by username",
                details={"field": "rows", "reason": "unsorted_rows"},
            )
        if not isinstance(self.sha256, str) or (self.present and not self.sha256):
            raise InvalidArgumentError(
                "snapshot sha256 is invalid",
                details={"field": "sha256", "reason": "invalid_sha256"},
            )
        object.__setattr__(self, "rows", rows)

    def __repr__(self) -> str:
        return (
            f"SnippetSnapshot(present={self.present}, rows={len(self.rows)!r},"
            f" sha256={self.sha256!r})"
        )


def canonical_rows(rows: Sequence[SnippetRow]) -> tuple[SnippetRow, ...]:
    """把行序列规范化为确定性序（按 username 字节升序；重复 username 拒绝）。"""
    result = tuple(sorted(rows, key=lambda row: row.username))
    if any(
        result[i].username == result[i - 1].username
        for i in range(1, len(result))
    ):
        raise InvalidArgumentError(
            "snippet rows must not contain duplicate usernames",
            details={"field": "rows", "reason": "duplicate_username"},
        )
    return result


# ---------------------------------------------------------------------------
# Ports（本模块只依赖这些注入接口；实现位于 infrastructure.*）
# ---------------------------------------------------------------------------


@runtime_checkable
class UserTransaction(Protocol):
    """SQLite 用户**显式事务** Port（跨 Caddy 协调的可恢复事务边界）。

    与 ``application.system.users.UserRepository`` 的单写事务语义一致，但每个
    写操作都发生在显式 ``begin()`` 打开的**同一未提交事务**内，由协调方决定
    ``commit()``/``rollback()``：

    - ``begin()``：打开事务（此后写操作不得自动提交）。
    - ``add``/``update``/``disable``：同 Repository 语义（重复 add → 稳定
      ``ConflictError`` ``user_already_exists``；目标缺失 → ``NotFoundError``
      ``user_not_found``；无实际变化幂等 no-op；实际变化且 ``updated_at`` 早于
      存储行 → ``ConflictError`` ``stale_updated_at``）；操作不自动提交。
    - ``commit()``：提交；失败抛稳定存储错误且**绝不留下已提交的半变更**。
    - ``rollback()``：回滚未提交变更（真实 ROLLBACK；协调方禁止用 DELETE
      补偿新用户）。提交/回滚后事务结束，再次操作需重新 ``begin()``。
    - 未 ``begin()`` 时任何操作/提交 → ``InvalidStateError``
      （``user_transaction_not_active``）。
    """

    @property
    def active(self) -> bool: ...

    def begin(self) -> None: ...

    def add(self, user: UserAccount) -> UserAccount: ...

    def update(
        self,
        username: object,
        *,
        role: object | None = None,
        enabled: object | None = None,
        updated_at: object,
        updated_by: object,
    ) -> UserAccount: ...

    def disable(
        self,
        username: object,
        *,
        updated_at: object,
        updated_by: object,
    ) -> UserAccount: ...

    def get(self, username: object) -> UserAccount | None: ...

    def list(self) -> Sequence[UserAccount]: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...


@runtime_checkable
class CaddyUsersStore(Protocol):
    """users.caddy snippet 存储 Port（实现见 ``infrastructure.caddy``）。

    - ``snapshot()``：确定性读取当前文件（存在/缺失、规范行、内容 SHA-256）；
      文件为符号链接 / 宽权限 / 非规范格式时 fail-closed（稳定
      ``ConfigurationError``，不回显内容）。
    - ``write_rows(rows)``：把候选行**原子**写入（同目录 replace + fsync，
      0640）；任何失败不留下半成品。
    - ``restore(snapshot)``：把文件原子恢复到给定快照（原缺失则删除回）。
    """

    def snapshot(self) -> SnippetSnapshot: ...

    def write_rows(self, rows: Sequence[SnippetRow]) -> None: ...

    def restore(self, snapshot: SnippetSnapshot) -> None: ...


@dataclass(frozen=True, slots=True)
class CaddyRunResult:
    """一次 Caddy 命令的结果（validate / reload）。

    ``reason`` 只允许冻结 token（``None`` 表示成功）；实现方不得把命令输出、
    路径或 hash 放进结果或异常。
    """

    ok: bool
    reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise InvalidArgumentError(
                "ok must be a boolean",
                details={"field": "ok", "reason": "invalid_type"},
            )
        if self.reason is not None and (
            not isinstance(self.reason, str)
            or not self.reason
            or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in self.reason)
        ):
            raise InvalidArgumentError(
                "reason must be a stable token or None",
                details={"field": "reason", "reason": "invalid_reason"},
            )


@runtime_checkable
class CaddyLifecycle(Protocol):
    """受管 Caddy 生命周期 Port（实现方封装主配置路径；本模块不接触路径）。

    - ``validate()``：校验**磁盘上当前候选组合**（主配置 + 已替换的
      users.caddy）；必须先于任何 ``reload()``。
    - ``active()``：Caddy 是否已加载配置（active）；inactive 时协调方不 reload、
      结果记 ``pending_apply``。
    - ``reload()``：受管 reload（把磁盘当前配置加载到运行中的 Caddy）。
    """

    def validate(self) -> CaddyRunResult: ...

    def active(self) -> bool: ...

    def reload(self) -> CaddyRunResult: ...


# ---------------------------------------------------------------------------
# 机器可读结果 / 一致性
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UsersConsistency:
    """SQLite 用户权威行与 users.caddy 的一致性机器判定（doctor 语义）。

    ``consistent`` 为 True 当且仅当 snippet 可读可解析、且两侧 username 集合
    完全一致（含已禁用账号——disable 不删除 snippet 行）。任何读取/格式故障
    或集合差异都给出确定性的不一致结论与可判定明细（不回显 hash/路径）。
    """

    consistent: bool
    snippet_unreadable: bool = False
    db_accounts_missing_snippet: tuple[str, ...] = ()
    snippet_rows_missing_db: tuple[str, ...] = ()
    db_account_count: int = 0
    snippet_row_count: int = 0

    def to_public(self) -> dict[str, object]:
        return {
            "consistent": self.consistent,
            "snippet_unreadable": self.snippet_unreadable,
            "db_accounts_missing_snippet": list(self.db_accounts_missing_snippet),
            "snippet_rows_missing_db": list(self.snippet_rows_missing_db),
            "db_account_count": self.db_account_count,
            "snippet_row_count": self.snippet_row_count,
        }


class UserChangeState:
    """成功结果的状态 token（机器可判定；冻结集合）。"""

    APPLIED = "applied"  # 变更已提交且无需/已完成 Caddy reload
    PENDING_APPLY = "pending_apply"  # 已提交；Caddy inactive，待 deploy apply 加载
    NOOP = "noop"  # 幂等 no-op：无任何持久化变化


@dataclass(frozen=True, slots=True)
class UserChangeResult:
    """一次用户变更成功后的确定性结果（失败以异常表示，绝不伪称成功）。

    字段全部为稳定标量，repr 不含 hash/密码/路径/命令输出。
    """

    action: str  # "add" | "update" | "disable"
    username: str
    state: str  # UserChangeState 之一
    changed: bool  # 是否有持久化变化（DB 或 snippet）
    snippet_updated: bool  # users.caddy 是否被原子改写（字节变化）并 validate
    reloaded: bool  # 是否执行了受管 Caddy reload
    consistent: bool  # 提交后两侧一致性复验通过
    snippet_sha256: str  # 提交后 snippet 文件内容 SHA-256（"" = 无文件）

    def to_public(self) -> dict[str, object]:
        return {
            "action": self.action,
            "username": self.username,
            "state": self.state,
            "changed": self.changed,
            "snippet_updated": self.snippet_updated,
            "reloaded": self.reloaded,
            "consistent": self.consistent,
            "snippet_sha256": self.snippet_sha256,
        }


# ---------------------------------------------------------------------------
# 稳定失败 reason token（details["reason"]；新增须 Codex 审核）
# ---------------------------------------------------------------------------

_REASON_USERS_INCONSISTENT = "users_inconsistent"
_REASON_USER_VALIDATE_FAILED = "user_validate_failed"
_REASON_USER_RELOAD_FAILED = "user_reload_failed"
_REASON_USER_FILE_WRITE_FAILED = "user_file_write_failed"
_REASON_USER_COMMIT_FAILED = "user_commit_failed"
_REASON_USER_COMPENSATION_FAILED = "user_compensation_failed"
_REASON_MISSING_CHANGE = "missing_change"
_REASON_INVALID_HASH = "invalid_hash_token"


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------


class UserManagementService:
    """用户管理可恢复事务内核（Application 纯编排）。

    构造依赖注入三组 Port：``UserTransaction``（显式 SQLite 用户事务）、
    ``CaddyUsersStore``（users.caddy snippet 存储）、``CaddyLifecycle``（受管
    validate/reload/active）。实例**不跨线程共享**（同一时刻至多一个进行中的
    事务）。本服务不读环境变量、不执行真实 Caddy/systemctl。
    """

    def __init__(
        self,
        users: UserTransaction,
        snippet: CaddyUsersStore,
        caddy: CaddyLifecycle,
    ) -> None:
        if not isinstance(users, UserTransaction):
            raise TypeError("users must be a UserTransaction")
        if not isinstance(snippet, CaddyUsersStore):
            raise TypeError("snippet must be a CaddyUsersStore")
        if not isinstance(caddy, CaddyLifecycle):
            raise TypeError("caddy must be a CaddyLifecycle")
        self._users = users
        self._snippet = snippet
        self._caddy = caddy

    # ------------------------------------------------------------ add

    def add(
        self,
        username: object,
        *,
        role: object,
        hash: object,
        enabled: object = True,
        created_at: object = None,
        created_by: object = None,
        updated_at: object = None,
        updated_by: object = None,
    ) -> UserChangeResult:
        """新增用户：SQLite + users.caddy 行两侧可恢复事务（见模块 docstring）。

        只接受预先生成的 ``hash``（受限单行 token）；重复 username → 稳定
        ``ConflictError``（``user_already_exists``），此时两侧均无任何变化。
        """
        return self._coordinate(
            "add",
            username,
            hash=hash,
            role=role,
            enabled=enabled,
            created_at=created_at,
            created_by=created_by,
            updated_at=updated_at,
            updated_by=updated_by,
        )

    # ------------------------------------------------------------ update

    def update(
        self,
        username: object,
        *,
        role: object = None,
        enabled: object = None,
        hash: object = None,
        updated_at: object = None,
        updated_by: object = None,
    ) -> UserChangeResult:
        """更新用户角色/启用态与/或 Basic-Auth hash（可恢复事务）。

        ``role``/``enabled``/``hash`` 至少提供一项；无任何实际变化 → 幂等
        ``noop`` 结果（不写库、不碰 users.caddy、不调 validate/reload）。
        提供 ``hash`` 时原子改写对应 snippet 行；不提供则 snippet 不变（角色/
        启用态即时经 resolver 生效，无需 reload）。
        """
        return self._coordinate(
            "update",
            username,
            hash=hash,
            role=role,
            enabled=enabled,
            updated_at=updated_at,
            updated_by=updated_by,
        )

    # ------------------------------------------------------------ disable

    def disable(
        self,
        username: object,
        *,
        updated_at: object = None,
        updated_by: object = None,
    ) -> UserChangeResult:
        """禁用用户：只更新 SQLite ``enabled=false``，**不删除/不改写 snippet 行**。

        已禁用时幂等 ``noop``。Basic Auth 认证仍可通过，Web 身份 resolver
        每请求现读 SQLite 即时拒绝（S7-01 冻结语义）。
        """
        return self._coordinate(
            "disable", username, updated_at=updated_at, updated_by=updated_by
        )

    # ------------------------------------------------------------ consistency

    def check_consistency(self) -> UsersConsistency:
        """机器一致性判定（doctor ``users_consistency`` 语义）。

        只读：snippet 快照 vs SQLite 已提交用户集。**不修改任何一侧**。
        文件为符号链接/宽权限/非规范格式 → ``consistent=False``（
        ``snippet_unreadable=True``），不抛错（供 doctor 判定）；其它意外
        故障 fail-closed 抛稳定错误。
        """
        accounts = self._read_committed_accounts()
        try:
            snapshot = self._snippet.snapshot()
            unreadable = False
        except ConfigurationError:
            unreadable = True
            snapshot = SnippetSnapshot(present=False, rows=(), sha256="")
        return self._consistency_from_sources(
            accounts=accounts, snapshot=snapshot, unreadable=unreadable
        )

    # ------------------------------------------------------------ 内部编排

    def _coordinate(
        self,
        action: str,
        username: object,
        *,
        hash: object = None,
        role: object = None,
        enabled: object = None,
        created_at: object = None,
        created_by: object = None,
        updated_at: object = None,
        updated_by: object = None,
    ) -> UserChangeResult:
        """可恢复事务统一骨架（失败补偿后抛稳定错误，绝不伪称成功）。"""
        cleaned_username = clean_username(username)
        tx = self._users
        reloaded = False
        try:
            tx.begin()
            self._require_consistent_locked(tx)
            old = self._snippet.snapshot()
            if action == "add":
                changed_db = self._stage_add(
                    tx,
                    cleaned_username,
                    role=role,
                    enabled=enabled,
                    hash=hash,
                    created_at=created_at,
                    created_by=created_by,
                    updated_at=updated_at,
                    updated_by=updated_by,
                )
                new_rows = canonical_rows(
                    old.rows + (SnippetRow(cleaned_username, hash),)
                )
            elif action == "update":
                changed_db = self._stage_update(
                    tx,
                    cleaned_username,
                    role=role,
                    enabled=enabled,
                    hash=hash,
                    updated_at=updated_at,
                    updated_by=updated_by,
                )
                new_rows = self._rows_after_hash_change(old, cleaned_username, hash)
            else:  # disable
                changed_db = self._stage_disable(
                    tx,
                    cleaned_username,
                    updated_at=updated_at,
                    updated_by=updated_by,
                )
                new_rows = old.rows

            snippet_changed = new_rows != old.rows
            if not changed_db and not snippet_changed:
                # 幂等 no-op：不写库、不碰 snippet、不调 validate/reload。
                tx.rollback()
                return UserChangeResult(
                    action=action,
                    username=cleaned_username,
                    state=UserChangeState.NOOP,
                    changed=False,
                    snippet_updated=False,
                    reloaded=False,
                    consistent=self.check_consistency().consistent,
                    snippet_sha256=old.sha256 if old.present else "",
                )

            if snippet_changed:
                # ③ 原子替换 → ④ validate → ⑤（active 时）reload。
                try:
                    self._snippet.write_rows(new_rows)
                except ConfigurationError as exc:
                    self._compensate(
                        tx, old, reload_back=False, revalidate_old=old.present
                    )
                    raise _configuration_error(
                        _REASON_USER_FILE_WRITE_FAILED,
                        "failed to update the caddy users file",
                        compensation="ok",
                    ) from exc
                validate_result = self._caddy.validate()
                if not validate_result.ok:
                    self._compensate(
                        tx, old, reload_back=False, revalidate_old=old.present
                    )
                    raise _configuration_error(
                        _REASON_USER_VALIDATE_FAILED,
                        "caddy rejected the updated user configuration",
                        compensation="ok",
                    )
                if self._caddy.active():
                    reload_result = self._caddy.reload()
                    if not reload_result.ok:
                        self._compensate(
                            tx, old, reload_back=False, revalidate_old=old.present
                        )
                        raise _configuration_error(
                            _REASON_USER_RELOAD_FAILED,
                            "caddy failed to reload the updated user configuration",
                            compensation="ok",
                        )
                    reloaded = True
            # ⑥ SQLite commit（最后一步；失败 → 恢复旧 snippet 并 reload 回旧态）。
            try:
                tx.commit()
            except CommerceOpsError as exc:
                self._compensate(
                    tx,
                    old,
                    reload_back=reloaded and self._caddy.active(),
                    revalidate_old=old.present,
                )
                raise _configuration_error(
                    _REASON_USER_COMMIT_FAILED,
                    "failed to commit the user change",
                    compensation="ok",
                ) from exc

            if snippet_changed:
                snippet_sha = self._snippet.snapshot().sha256
            else:
                snippet_sha = old.sha256 if old.present else ""
            consistency = self.check_consistency()
            if not consistency.consistent:
                raise _configuration_error(
                    _REASON_USERS_INCONSISTENT,
                    "user storage and caddy users snippet are inconsistent",
                    compensation="none",
                    consistency=consistency,
                )
            if snippet_changed and not reloaded:
                state = UserChangeState.PENDING_APPLY
            else:
                state = UserChangeState.APPLIED
            return UserChangeResult(
                action=action,
                username=cleaned_username,
                state=state,
                changed=True,
                snippet_updated=snippet_changed,
                reloaded=reloaded,
                consistent=True,
                snippet_sha256=snippet_sha,
            )
        finally:
            if tx.active:
                try:
                    tx.rollback()
                except ConfigurationError:
                    pass

    def _compensate(
        self,
        tx: UserTransaction,
        old: SnippetSnapshot,
        *,
        reload_back: bool,
        revalidate_old: bool,
    ) -> None:
        """补偿恢复：回滚 DB → 原子恢复旧 snippet → 字节复验 → 恢复组合复验
        validate →（必要时）reload 旧配置。

        任一步失败抛 ``user_compensation_failed``（fail-closed，绝不伪称成功）。
        """
        if tx.active:
            try:
                tx.rollback()
            except ConfigurationError:
                pass
        snippet_restored = False
        restored_verified = False
        revalidate_ok = True
        reload_back_ok = True
        try:
            self._snippet.restore(old)
            snippet_restored = True
            after = self._snippet.snapshot()
            if old.present:
                restored_verified = after.present and after.sha256 == old.sha256
            else:
                restored_verified = not after.present
        except ConfigurationError:
            snippet_restored = False
        if revalidate_old and snippet_restored and restored_verified:
            revalidate_ok = self._caddy.validate().ok
        if reload_back and self._caddy.active():
            reload_back_ok = self._caddy.reload().ok
        if not (
            snippet_restored and restored_verified and revalidate_ok and reload_back_ok
        ):
            raise _configuration_error(
                _REASON_USER_COMPENSATION_FAILED,
                "failed to restore the previous user configuration",
                compensation="failed",
                extra={
                    "snippet_restored": snippet_restored,
                    "restored_bytes_verified": restored_verified,
                    "revalidate_ok": revalidate_ok,
                    "reload_back_ok": reload_back_ok,
                },
            )

    # ------------------------------------------------------------ staged 操作

    def _stage_add(
        self,
        tx: UserTransaction,
        username: str,
        *,
        role: object,
        enabled: object,
        hash: object,
        created_at: object,
        created_by: object,
        updated_at: object,
        updated_by: object,
    ) -> bool:
        """事务内 staged add（不提交）；重复 username → ConflictError。

        返回是否有 DB 写入（add 恒为 True）。
        """
        if hash is None:
            raise InvalidArgumentError(
                "a password hash is required to add a user",
                details={"reason": _REASON_INVALID_HASH},
            )
        clean_hash_token(hash)  # 提前校验（错误消息不回显内容）
        resolved_role = parse_role(role)
        if enabled is None:
            enabled = True
        if not isinstance(enabled, bool):
            raise InvalidArgumentError(
                "enabled must be a boolean",
                details={"field": "enabled", "reason": "invalid_type"},
            )
        now = utc_now() if created_at is None else created_at
        updated_at_value = now if updated_at is None else updated_at
        account = UserAccount(
            username=username,
            role=resolved_role,
            enabled=enabled,
            created_at=now,
            created_by=clean_actor(
                "system:user-management" if created_by is None else created_by,
                field="created_by",
            ),
            updated_at=updated_at_value,
            updated_by=clean_actor(
                "system:user-management" if updated_by is None else updated_by,
                field="updated_by",
            ),
        )
        tx.add(account)
        return True

    def _stage_update(
        self,
        tx: UserTransaction,
        username: str,
        *,
        role: object,
        enabled: object,
        hash: object,
        updated_at: object,
        updated_by: object,
    ) -> bool:
        """事务内 staged update（不提交）；角色/启用无实际变化幂等 no-op。

        返回是否有 DB 实际写入（角色/启用未变且只换 hash → False）。
        """
        if hash is not None:
            clean_hash_token(hash)
        if role is None and enabled is None and hash is None:
            raise InvalidArgumentError(
                "at least one of role, enabled or hash must be provided",
                details={"reason": _REASON_MISSING_CHANGE},
            )
        actor = clean_actor(
            "system:user-management" if updated_by is None else updated_by,
            field="updated_by",
        )
        aware_at = _resolve_now(updated_at)
        before = tx.get(username)
        if before is None:
            raise NotFoundError(
                "user does not exist",
                details={"field": "username", "reason": "user_not_found"},
            )
        if role is None and enabled is None:
            # 只换 hash：DB 无变化。
            return False
        after = tx.update(
            username,
            role=role,
            enabled=enabled,
            updated_at=aware_at,
            updated_by=actor,
        )
        # 无实际变化的幂等 update 不写库 → 返回 noop（不推进元数据）。
        return after != before

    def _stage_disable(
        self,
        tx: UserTransaction,
        username: str,
        *,
        updated_at: object,
        updated_by: object,
    ) -> bool:
        """事务内 staged disable（不提交）；已禁用幂等 no-op。

        返回是否有 DB 实际写入（enabled 由 True → False）。
        """
        actor = clean_actor(
            "system:user-management" if updated_by is None else updated_by,
            field="updated_by",
        )
        aware_at = _resolve_now(updated_at)
        before = tx.get(username)
        if before is None:
            raise NotFoundError(
                "user does not exist",
                details={"field": "username", "reason": "user_not_found"},
            )
        after = tx.disable(username, updated_at=aware_at, updated_by=actor)
        return before.enabled and not after.enabled

    @staticmethod
    def _rows_after_hash_change(
        old: SnippetSnapshot,
        username: str,
        hash: object,
    ) -> tuple[SnippetRow, ...]:
        """更新指定用户的 snippet 行 hash（不提供 hash 则原样返回）。"""
        if hash is None:
            return old.rows
        row = next((row for row in old.rows if row.username == username), None)
        if row is None:
            # 一致性自检已保证 DB 用户都有 snippet 行；到达此处说明文件侧在
            # 自检后被外部改动 —— fail-closed，不做任何猜测。
            raise _configuration_error(
                _REASON_USERS_INCONSISTENT,
                "the user is missing a caddy users snippet row",
                compensation="none",
            )
        return tuple(
            SnippetRow(r.username, hash if r.username == username else r.hash)
            for r in old.rows
        )

    # ------------------------------------------------------------ 一致性辅助

    def _require_consistent_locked(self, tx: UserTransaction) -> None:
        """写入口前的一致性自检（读已提交视图）：不一致 fail-closed。

        snippet 不可读（符号链接/宽权限/格式损坏）同样按不一致处理
        （``snippet_unreadable=True``），绝不静默继续。
        """
        try:
            snapshot = self._snippet.snapshot()
            unreadable = False
        except ConfigurationError:
            snapshot = SnippetSnapshot(present=False, rows=(), sha256="")
            unreadable = True
        verdict = self._consistency_from_sources(
            accounts=tuple(tx.list()),
            snapshot=snapshot,
            unreadable=unreadable,
        )
        if not verdict.consistent:
            raise _configuration_error(
                _REASON_USERS_INCONSISTENT,
                "user storage and caddy users snippet are inconsistent",
                compensation="none",
                consistency=verdict,
            )

    def _read_committed_accounts(self) -> Sequence[UserAccount]:
        tx = self._users
        try:
            tx.begin()
            accounts = tuple(tx.list())
            tx.rollback()
            return accounts
        except ConfigurationError:
            if tx.active:
                try:
                    tx.rollback()
                except ConfigurationError:
                    pass
            raise

    def _consistency_from_sources(
        self,
        *,
        accounts: Sequence[UserAccount],
        snapshot: SnippetSnapshot,
        unreadable: bool = False,
    ) -> UsersConsistency:
        db_names = {account.username for account in accounts}
        file_names = {row.username for row in snapshot.rows}
        return UsersConsistency(
            consistent=(
                not unreadable
                and db_names == file_names
                and len(accounts) == len(snapshot.rows)
            ),
            snippet_unreadable=unreadable,
            db_accounts_missing_snippet=tuple(sorted(db_names - file_names)),
            snippet_rows_missing_db=tuple(sorted(file_names - db_names)),
            db_account_count=len(accounts),
            snippet_row_count=len(snapshot.rows),
        )


def _resolve_now(value: object) -> datetime:
    """缺省时间取当前 UTC；显式时间原样返回（存储层再校验 aware）。"""
    return utc_now() if value is None else value


def _configuration_error(
    reason: str,
    message: str,
    *,
    compensation: str,
    consistency: UsersConsistency | None = None,
    extra: dict[str, object] | None = None,
) -> ConfigurationError:
    """构造稳定的 ConfigurationError（details 只含稳定 token 与判定标量）。"""
    details: dict[str, object] = {"reason": reason}
    if compensation != "none":
        details["compensation"] = compensation
    if consistency is not None:
        details["consistency"] = consistency.to_public()
    if extra:
        details.update(extra)
    return ConfigurationError(message, details=details)
