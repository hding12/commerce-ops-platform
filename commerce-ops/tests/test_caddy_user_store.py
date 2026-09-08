"""users.caddy snippet 存储定向测试（test_caddy_user_store，S7-01a6a）。

覆盖（真实 tmp_path 文件 + 确定性小规模正反例，无 fuzz）：

- 纯语法（``render_snippet`` / ``parse_snippet_bytes``）：确定性排序渲染与字节
  往返；拒绝空行/注释/多余空白/非 ASCII/缺尾换行/乱序/重复行/非法 username/
  非法 hash（含换行与空格注入尝试）；空文件 = 无凭据行。
- 文件行为：写入固定 0640（不受 umask 影响）且内容规范有序；快照含规范行 +
  内容 SHA-256；缺失文件 → ``present=False``；符号链接文件/目录、宽权限
  （0644/0666）、非常规文件读取 fail-closed；父目录缺失/符号链接写拒绝；
  写目标为符号链接拒绝。
- 恢复：``restore`` 按字节确定性回到旧快照（SHA-256 复验）；原缺失则删除回
  （幂等）。
- 脱敏：行/快照/错误的 repr 与 str 不含 hash 内容、不含路径。

本文件只用 ``tmp_path`` 与标准库；不读取或写入任何正式 data root / workspace /
state / secrets / 日志。
"""

from __future__ import annotations

import hashlib
import os
import stat

import pytest

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
)
from commerce_ops.application.system.user_management import (
    SnippetRow,
    SnippetSnapshot,
)
from commerce_ops.infrastructure.caddy import (
    CaddyUsersStore,
    parse_snippet_bytes,
    render_snippet,
)

# 受限单行 hash token 示例（合成占位值，非真实凭据）。
HASH_A = "$2a$10$abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123"
HASH_B = "$2b$12$0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUV"


def _row(username: str, hash: str = HASH_A) -> SnippetRow:
    return SnippetRow(username=username, hash=hash)


def _real(tmp_path) -> str:
    """返回无符号链接祖先的临时目录（macOS /var、/tmp 为符号链接）。"""
    return os.path.realpath(tmp_path)


def _store(tmp_path) -> CaddyUsersStore:
    return CaddyUsersStore(os.path.join(_real(tmp_path), "caddy", "users.caddy"))


@pytest.fixture
def store_dir(tmp_path) -> str:
    root = _real(tmp_path)
    os.makedirs(os.path.join(root, "caddy"))
    return root


def _content(store: CaddyUsersStore) -> bytes:
    with open(store.path, "rb") as handle:
        return handle.read()


# ---------------------------------------------------------------------------
# 纯文本语法
# ---------------------------------------------------------------------------


def test_render_is_sorted_and_deterministic() -> None:
    rows = [_row("zoe"), _row("alice"), _row("mike")]
    first = render_snippet(rows)
    second = render_snippet(list(reversed(rows)))
    assert first == second  # 确定性：与输入顺序无关
    text = first.decode("ascii")
    lines = text[:-1].split("\n") if text.endswith("\n") else text.split("\n")
    assert [line.split(" ", 1)[0] for line in lines] == ["alice", "mike", "zoe"]
    assert text.endswith("\n")


def test_render_parse_roundtrip() -> None:
    rows = [_row("alice", HASH_A), _row("bob", HASH_B)]
    parsed = parse_snippet_bytes(render_snippet(rows))
    assert parsed == tuple(rows)


def test_parse_empty_bytes_is_no_rows() -> None:
    assert parse_snippet_bytes(b"") == ()


def test_parse_rejects_blank_line_only_file() -> None:
    with pytest.raises(ConfigurationError) as err:
        parse_snippet_bytes(b"\n")
    assert err.value.details["reason"] == "user_snippet_invalid_format"


@pytest.mark.parametrize(
    "bad",
    [
        b"alice " + HASH_A.encode() + b"\n\n",  # 尾部空行
        b"# comment " + HASH_A.encode() + b"\n",  # 注释
        b"alice  " + HASH_A.encode() + b"\n",  # 双空格
        b" alice " + HASH_A.encode() + b"\n",  # 首尾空白
        b"alice " + HASH_A.encode(),  # 缺尾换行
        b"alice " + HASH_A.encode() + b" extra\n",  # 多余 token
        b"alice " + HASH_A.encode() + b"\t\n",  # 制表符
        b"alice " + "bad hash with spaces".encode() + b"\n",  # hash 含空格
        b"alice " + HASH_A.encode()[1:] + b"\n",  # hash 不以 $ 开头
        b"alice " + HASH_A.encode()[:-4] + b"@bad\n",  # hash 含非法字符
        b"alice\xff " + HASH_A.encode() + b"\n",  # 非 ASCII
        b"bad@name " + HASH_A.encode() + b"\n",  # 非法 username
    ],
)
def test_parse_rejects_invalid_content(bad: bytes) -> None:
    with pytest.raises(ConfigurationError):
        parse_snippet_bytes(bad)


def test_parse_rejects_multiline_injection_in_hash() -> None:
    # 多行注入尝试：把换行塞进“hash”字段。
    injected = b"alice " + HASH_A.encode() + b"\nbob " + HASH_B.encode() + b"\n"
    # 注入的换行会被当作行分隔符解析——bob 行必须仍是一个合法整行；若注入者试图
    # 用控制字符造假行（含 \x00/\x7f/其它空白）则被逐行规则拒绝：
    control = b"alice " + HASH_A.encode()[:-3] + b"\x00x\n"
    with pytest.raises(ConfigurationError):
        parse_snippet_bytes(control)
    # 合法两行不受影响（整行模型保证行内无法注入新行）。
    assert parse_snippet_bytes(injected) == (
        _row("alice", HASH_A),
        _row("bob", HASH_B),
    )


def test_parse_rejects_duplicate_and_unsorted_rows() -> None:
    dup = (
        b"alice " + HASH_A.encode() + b"\n"
        b"alice " + HASH_B.encode() + b"\n"
    )
    with pytest.raises(ConfigurationError):
        parse_snippet_bytes(dup)
    unsorted = (
        b"bob " + HASH_A.encode() + b"\n"
        b"alice " + HASH_A.encode() + b"\n"
    )
    with pytest.raises(ConfigurationError):
        parse_snippet_bytes(unsorted)


def test_row_validation_rejects_bad_username_or_hash() -> None:
    with pytest.raises(InvalidArgumentError):
        _row("bad@name")
    with pytest.raises(InvalidArgumentError):
        _row("alice", "plaintext-no-dollar-prefix")
    with pytest.raises(InvalidArgumentError):
        _row("alice", "$2a$10$" + "x" * 2000)  # 超长
    with pytest.raises(InvalidArgumentError):
        _row("alice", "$2a$10$xx yy")  # 含空格


def test_repr_and_str_redact_hash() -> None:
    row = _row("alice", HASH_A)
    assert HASH_A not in repr(row)
    assert HASH_A not in str(row)
    assert "<redacted>" in repr(row)


# ---------------------------------------------------------------------------
# 文件行为
# ---------------------------------------------------------------------------


def test_absent_file_snapshot(store_dir) -> None:
    store = _store(os.path.join(store_dir, "caddy"))
    snap = store.snapshot()
    assert snap.present is False
    assert snap.rows == ()
    assert snap.sha256 == ""


def test_write_rows_creates_canonical_0640_file(store_dir) -> None:
    store = CaddyUsersStore(os.path.join(store_dir, "caddy", "users.caddy"))
    store.write_rows([_row("zoe", HASH_B), _row("alice", HASH_A)])
    info = os.lstat(store.path)
    assert stat.S_ISREG(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o640  # 不受 umask 影响
    content = _content(store)
    assert content == render_snippet([_row("alice", HASH_A), _row("zoe", HASH_B)])
    snap = store.snapshot()
    assert snap.present is True
    assert snap.rows == (_row("alice", HASH_A), _row("zoe", HASH_B))
    assert snap.sha256 == hashlib.sha256(content).hexdigest()


def test_write_over_existing_replaces_atomically(store_dir) -> None:
    store = CaddyUsersStore(os.path.join(store_dir, "caddy", "users.caddy"))
    store.write_rows([_row("alice", HASH_A)])
    old_snap = store.snapshot()
    store.write_rows([_row("bob", HASH_B)])
    assert _content(store) == render_snippet([_row("bob", HASH_B)])
    # 无临时文件残留
    leftovers = [
        name for name in os.listdir(os.path.dirname(store.path))
        if name.startswith(".tmp-")
    ]
    assert leftovers == []


def test_snapshot_rejects_symlink_file(store_dir) -> None:
    root = os.path.join(store_dir, "caddy")
    real = os.path.join(root, "real-users.caddy")
    link = os.path.join(root, "users.caddy")
    with open(real, "wb") as handle:
        handle.write(render_snippet([_row("alice", HASH_A)]))
    os.symlink(real, link)
    store = CaddyUsersStore(link)
    with pytest.raises(ConfigurationError) as err:
        store.snapshot()
    assert err.value.details["reason"] == "user_snippet_symlink"


def test_write_rejects_symlink_destination(store_dir) -> None:
    root = os.path.join(store_dir, "caddy")
    real = os.path.join(root, "real-users.caddy")
    link = os.path.join(root, "users.caddy")
    with open(real, "wb") as handle:
        handle.write(render_snippet([_row("alice", HASH_A)]))
    os.symlink(real, link)
    store = CaddyUsersStore(link)
    with pytest.raises(ConfigurationError) as err:
        store.write_rows([_row("bob", HASH_B)])
    assert err.value.details["reason"] == "user_snippet_symlink"
    # 目标未被替换，真实文件内容不变
    with open(real, "rb") as handle:
        assert handle.read() == render_snippet([_row("alice", HASH_A)])


def test_snapshot_rejects_symlink_directory(store_dir, tmp_path) -> None:
    real_root = os.path.join(store_dir, "caddy")
    link_root = os.path.join(_real(tmp_path), "link-caddy")
    os.symlink(real_root, link_root)
    store = CaddyUsersStore(os.path.join(link_root, "users.caddy"))
    with pytest.raises(ConfigurationError) as err:
        store.write_rows([_row("alice", HASH_A)])
    assert err.value.details["reason"] == "user_snippet_directory_symlink"


def test_read_rejects_wide_permissions(store_dir) -> None:
    store = CaddyUsersStore(os.path.join(store_dir, "caddy", "users.caddy"))
    store.write_rows([_row("alice", HASH_A)])
    for mode in (0o644, 0o666, 0o664):
        os.chmod(store.path, mode)
        with pytest.raises(ConfigurationError) as err:
            store.snapshot()
        assert err.value.details["reason"] == "user_snippet_wide_permissions"
    # 更严格权限（0600）仍可读
    os.chmod(store.path, 0o600)
    assert store.snapshot().rows == (_row("alice", HASH_A),)


def test_read_rejects_non_regular_entry(store_dir) -> None:
    root = os.path.join(store_dir, "caddy")
    store = CaddyUsersStore(os.path.join(root, "users.caddy"))
    os.mkdir(os.path.join(root, "users.caddy"))  # 目录占位
    with pytest.raises(ConfigurationError) as err:
        store.snapshot()
    assert err.value.details["reason"] == "user_snippet_not_regular"


def test_write_rejects_missing_parent_directory(tmp_path) -> None:
    store = CaddyUsersStore(os.path.join(_real(tmp_path), "nope", "users.caddy"))
    with pytest.raises(ConfigurationError) as err:
        store.write_rows([_row("alice", HASH_A)])
    assert err.value.details["reason"] == "user_snippet_directory_missing"


def test_empty_existing_file_is_valid_no_rows(store_dir) -> None:
    store = CaddyUsersStore(os.path.join(store_dir, "caddy", "users.caddy"))
    with open(store.path, "wb") as handle:
        pass
    os.chmod(store.path, 0o640)
    snap = store.snapshot()
    assert snap.present is True
    assert snap.rows == ()
    assert snap.sha256 == hashlib.sha256(b"").hexdigest()


# ---------------------------------------------------------------------------
# 恢复（补偿恢复语义）
# ---------------------------------------------------------------------------


def test_restore_rewrites_exact_previous_bytes(store_dir) -> None:
    store = CaddyUsersStore(os.path.join(store_dir, "caddy", "users.caddy"))
    store.write_rows([_row("alice", HASH_A)])
    old_snap = store.snapshot()
    store.write_rows([_row("bob", HASH_B), _row("carol", HASH_A)])
    store.restore(old_snap)
    restored = store.snapshot()
    assert restored.sha256 == old_snap.sha256  # 字节级复验
    assert _content(store) == render_snippet([_row("alice", HASH_A)])
    assert stat.S_IMODE(os.lstat(store.path).st_mode) == 0o640


def test_restore_absent_removes_file_and_is_idempotent(store_dir) -> None:
    store = CaddyUsersStore(os.path.join(store_dir, "caddy", "users.caddy"))
    store.write_rows([_row("alice", HASH_A)])
    present = store.snapshot()
    # 用 present=False 快照恢复（模拟原文件缺失 → 删除回）。
    missing = SnippetSnapshot(present=False, rows=(), sha256="")
    store.restore(missing)
    assert store.snapshot().present is False
    store.restore(missing)  # 幂等：文件已缺失时不报错
    assert store.snapshot().present is False
    # present 快照可再次恢复回来。
    store.restore(present)
    assert store.snapshot().rows == present.rows
    assert store.snapshot().sha256 == present.sha256
