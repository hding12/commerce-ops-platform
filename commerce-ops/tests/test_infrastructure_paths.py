"""DataPaths 数据根真实布局测试（S1-03）。

覆盖：构造零写副作用、真实布局固定、显式 initialize()（幂等 / 限制性权限 / fsync
父目录）、data_root 与 secrets_root 真实路径相同/嵌套 fail-closed、受管目录与后代
符号链接拒绝、真实路径收口、安全路径组件与不透明 token 校验、错误不泄漏路径/输入值、
secrets_root 从不被创建。测试只用 tmp_path，不触碰任何正式数据。
"""

from __future__ import annotations

import os
import stat

import pytest

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.paths import (
    DB_RELATIVE,
    MEDIA_BLOBS_RELATIVE,
    REVISIONS_RELATIVE,
    STAGING_INTAKE_RELATIVE,
    STAGING_RELATIVE,
    STAGING_REVISIONS_RELATIVE,
    DataPaths,
    create_directory,
    validate_opaque_ref,
    validate_single_component,
)

DATA = "data"
SECRETS = "secrets"


def _config(tmp_path, data: str = DATA, secrets: str = SECRETS) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / data),
        secrets_root=str(tmp_path / secrets),
    )


def _paths(tmp_path, data: str = DATA, secrets: str = SECRETS) -> DataPaths:
    return DataPaths(_config(tmp_path, data=data, secrets=secrets))


def test_construction_has_no_filesystem_side_effects(tmp_path) -> None:
    dp = _paths(tmp_path)
    # 构造后：data_root 与 secrets_root 及其全部受管路径都不存在
    assert not os.path.exists(dp.data_root)
    assert not os.path.exists(dp.secrets_root)
    for directory in dp.managed_dirs:
        assert not os.path.exists(directory)
    # 只读属性访问不创建任何东西
    _ = dp.db_path
    _ = dp.revisions_root
    _ = dp.media_blobs_root
    _ = dp.staging_revisions_root
    _ = dp.intake_staging_root
    _ = dp.intake_session_root("isn-0001")
    _ = dp.real_data_root
    _ = dp.real_secrets_root
    assert not os.path.exists(dp.data_root)
    assert not os.path.exists(dp.db_path)
    assert dp.real_secrets_root == os.path.realpath(str(tmp_path / SECRETS))


def test_managed_layout_is_fixed_and_under_real_data_root(tmp_path) -> None:
    dp = _paths(tmp_path)
    assert dp.real_data_root == os.path.realpath(str(tmp_path / DATA))
    assert dp.db_path == os.path.join(dp.real_data_root, DB_RELATIVE)
    assert dp.revisions_root == os.path.join(dp.real_data_root, REVISIONS_RELATIVE)
    assert dp.media_blobs_root == os.path.join(dp.real_data_root, MEDIA_BLOBS_RELATIVE)
    assert dp.staging_revisions_root == os.path.join(
        dp.real_data_root, STAGING_REVISIONS_RELATIVE
    )
    assert dp.intake_staging_root == os.path.join(
        dp.real_data_root, STAGING_INTAKE_RELATIVE
    )
    # 全部受管路径都位于真实 data_root 之下
    for directory in dp.managed_dirs:
        assert os.path.commonpath([dp.real_data_root, directory]) == dp.real_data_root


def test_initialize_creates_managed_dirs_with_restrictive_modes(tmp_path) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    expected = {
        os.path.dirname(dp.db_path),  # db
        dp.revisions_root,
        dp.media_blobs_root,
        os.path.dirname(dp.staging_revisions_root),  # staging
        dp.staging_revisions_root,
        dp.intake_staging_root,
    }
    assert set(dp.managed_dirs) == expected
    assert os.path.isdir(dp.real_data_root)
    for directory in expected | {dp.real_data_root}:
        assert os.path.isdir(directory)
        assert stat.S_IMODE(os.stat(directory).st_mode) & 0o077 == 0
    # SQLite 文件本体不由本层创建（S1-02 打开时创建）
    assert not os.path.exists(dp.db_path)
    assert os.path.isdir(os.path.dirname(dp.db_path))


def test_initialize_idempotent_and_preserves_content_and_modes(tmp_path) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    marker = os.path.join(dp.revisions_root, "marker.txt")
    with open(marker, "wb") as handle:
        handle.write(b"keep me")
    os.chmod(dp.revisions_root, 0o755)
    dp.initialize()  # 幂等：不报错、不删除、不改权限
    dp.initialize()
    with open(marker, "rb") as handle:
        assert handle.read() == b"keep me"
    assert stat.S_IMODE(os.stat(dp.revisions_root).st_mode) == 0o755


def test_initialize_never_touches_secrets_root(tmp_path) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    assert not os.path.exists(dp.secrets_root)
    assert not os.path.lexists(str(tmp_path / SECRETS))


def test_require_ready_fails_closed_before_initialize(tmp_path) -> None:
    dp = _paths(tmp_path)
    for relative in (
        REVISIONS_RELATIVE,
        MEDIA_BLOBS_RELATIVE,
        STAGING_REVISIONS_RELATIVE,
        STAGING_INTAKE_RELATIVE,
    ):
        with pytest.raises(ConfigurationError) as exc_info:
            dp.require_ready(relative)
        assert exc_info.value.public_code == "configuration_error"
        assert exc_info.value.details["reason"] == "not_initialized"
        value = str(tmp_path)
        assert value not in str(exc_info.value)
        assert value not in str(exc_info.value.to_public())


def test_require_ready_returns_real_path_after_initialize(tmp_path) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    assert dp.require_ready(REVISIONS_RELATIVE) == dp.revisions_root
    assert dp.require_ready(STAGING_REVISIONS_RELATIVE) == dp.staging_revisions_root
    assert dp.require_ready(STAGING_INTAKE_RELATIVE) == dp.intake_staging_root
    assert dp.require_ready(MEDIA_BLOBS_RELATIVE) == dp.media_blobs_root
    assert dp.require_ready(os.path.dirname(DB_RELATIVE)) == os.path.dirname(dp.db_path)


@pytest.mark.parametrize(
    "relative",
    [
        "..",
        "../secrets",
        "../x",
        "../../etc",
        "../revisions",
        "/etc",
        "/",
        ".",
        "./revisions",
        "staging/../revisions",
        "revisions/",
        "staging//revisions",
        "secrets",
        "db/../revisions",
        "unknown",
        "a/b/c",
        "..\\revisions",
        "revisions\0",
        " ",
    ],
)
def test_require_ready_rejects_escape_absolute_dot_and_unknown(tmp_path, relative) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    with pytest.raises(ConfigurationError) as exc_info:
        dp.require_ready(relative)
    assert exc_info.value.public_code == "configuration_error"
    assert exc_info.value.details["reason"] == "invalid_relative"
    # 公开错误不泄漏输入值
    text = f"{exc_info.value} {exc_info.value.to_public()}"
    if relative.strip():
        assert relative not in text
    # 即便 escape 形如 ../.. 也不可能在根外创建/解析任何东西
    assert not os.path.lexists(os.path.join(dp.real_data_root, "secrets"))


def test_require_ready_rejects_non_string_input(tmp_path) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    for bad in (None, 42, b"revisions"):
        with pytest.raises(ConfigurationError) as exc_info:
            dp.require_ready(bad)  # type: ignore[arg-type]
        assert exc_info.value.details["reason"] == "invalid_relative"
        assert str(bad) not in f"{exc_info.value} {exc_info.value.to_public()}"


def test_initialize_rejects_symlinked_managed_dir_without_following(tmp_path) -> None:
    dp = _paths(tmp_path)
    os.makedirs(dp.real_data_root)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(outside), os.path.join(dp.real_data_root, REVISIONS_RELATIVE))
    with pytest.raises(ConfigurationError) as exc_info:
        dp.initialize()
    assert exc_info.value.details["reason"] in ("symlink_managed_dir", "not_a_directory")
    # 符号链接未被跟随：outside 没有被写入任何受管内容
    assert os.listdir(outside) == []
    # require_ready 对符号链接受管目录同样 fail-closed
    with pytest.raises(ConfigurationError):
        dp.require_ready(REVISIONS_RELATIVE)


def test_initialize_rejects_file_occupied_data_root(tmp_path) -> None:
    occupied = tmp_path / DATA
    occupied.write_bytes(b"not a directory")
    dp = DataPaths(
        RuntimeConfig(
            data_root=str(occupied),
            secrets_root=str(tmp_path / SECRETS),
        )
    )
    with pytest.raises(ConfigurationError):
        dp.initialize()


def test_real_path_alias_identical_fails_closed(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    cfg = RuntimeConfig(data_root=str(alias), secrets_root=str(real))
    with pytest.raises(ConfigurationError) as exc_info:
        DataPaths(cfg)
    assert exc_info.value.details["reason"] == "identical"
    text = f"{exc_info.value} {exc_info.value.to_public()}"
    # 路径值不回显进公开错误
    assert str(real) not in text
    assert str(alias) not in text


def test_real_path_alias_nested_fails_closed(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    nested = real / "sub-secrets"
    nested.mkdir()
    cfg = RuntimeConfig(data_root=str(alias), secrets_root=str(nested))
    with pytest.raises(ConfigurationError) as exc_info:
        DataPaths(cfg)
    assert exc_info.value.details["reason"] == "nested"


def test_real_paths_without_alias_are_accepted(tmp_path) -> None:
    dp = _paths(tmp_path)  # 词法上既不相等也不嵌套，realpath 后同样成立
    dp.initialize()
    assert os.path.isdir(dp.revisions_root)


def test_repr_does_not_leak_paths(tmp_path) -> None:
    dp = _paths(tmp_path)
    rendered = repr(dp)
    assert str(tmp_path) not in rendered
    assert "data" not in rendered


# --------------------------------------------------- intake 会话暂存解析（S3-04）


def test_intake_session_root_resolves_under_staging_intake(tmp_path) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    assert dp.require_ready(STAGING_INTAKE_RELATIVE) == dp.intake_staging_root
    resolved = dp.intake_session_root("isn-0001")
    assert resolved == os.path.join(dp.intake_staging_root, "isn-0001")
    # 解析方法只返回路径，不创建目录
    assert not os.path.exists(resolved)
    assert os.path.dirname(resolved) == dp.intake_staging_root
    assert os.path.commonpath([dp.real_data_root, resolved]) == dp.real_data_root


def test_intake_session_root_accepts_valid_opaque_tokens(tmp_path) -> None:
    dp = _paths(tmp_path)
    for value in ("isn-0001", "ISN-0001", "a", "x.y_1", "a" * 256, "abc-1_2.3"):
        assert dp.intake_session_root(value) == os.path.join(
            dp.intake_staging_root, value
        )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        ".",
        "..",
        "../x",
        "a/b",
        "a\\b",
        "a:b",
        "a b",
        " a",
        "a\n",
        "a\x00b",
        "café",
        "商品",
        "-lead",
        ".dotlead",
        "a" * 257,
    ],
)
def test_intake_session_root_rejects_unsafe_tokens_without_creating(tmp_path, value) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    assert os.listdir(dp.intake_staging_root) == []
    with pytest.raises(InvalidArgumentError) as exc_info:
        dp.intake_session_root(value)
    error = exc_info.value
    assert error.public_code == "invalid_argument"
    # 解析失败零写副作用：即便 value 形如 "." / ".." 词法折叠到已存在祖先，
    # intake 根下也不会新增任何条目（方法从不创建目录）
    assert os.listdir(dp.intake_staging_root) == []


def test_intake_session_root_reject_error_does_not_echo_input_or_path(tmp_path) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    distinctive = "../etc/secret-name-xyz"
    with pytest.raises(InvalidArgumentError) as exc_info:
        dp.intake_session_root(distinctive)
    error = exc_info.value
    text = f"{error} {error.to_public()}"
    assert distinctive not in text
    assert str(dp.intake_staging_root) not in text
    assert str(dp.real_data_root) not in text


def test_intake_session_root_rejects_non_string_and_no_write_side_effect(tmp_path) -> None:
    dp = _paths(tmp_path)
    dp.initialize()
    before = sorted(os.listdir(dp.intake_staging_root))
    for bad in (None, 42, b"isn-0001", ["x"]):
        with pytest.raises(InvalidArgumentError) as exc_info:
            dp.intake_session_root(bad)  # type: ignore[arg-type]
        assert exc_info.value.details["reason"] in ("invalid_type", "empty", "invalid_token")
    # 失败调用零写副作用：受管 intake 根无任何新增条目
    assert sorted(os.listdir(dp.intake_staging_root)) == before


def test_intake_session_root_does_not_touch_revision_staging_layout(tmp_path) -> None:
    """新增 intake 布局不影响既有 revision staging 行为。"""
    dp = _paths(tmp_path)
    dp.initialize()
    assert dp.require_ready(STAGING_REVISIONS_RELATIVE) == dp.staging_revisions_root
    # 两者是 staging 下的独立同级目录（互不嵌套）
    assert dp.intake_staging_root != dp.staging_revisions_root
    assert os.path.dirname(dp.intake_staging_root) == os.path.dirname(
        dp.staging_revisions_root
    ) == os.path.join(dp.real_data_root, STAGING_RELATIVE)
    assert os.path.basename(dp.staging_revisions_root) == "revisions"
    assert os.path.basename(dp.intake_staging_root) == "intake"
    # 已有 revision 暂存布局不受新增 intake 影响
    assert sorted(os.listdir(dp.staging_revisions_root)) == []


# ------------------------------------------------------------ 路径组件校验


def test_validate_single_component_accepts_safe_legacy_identifiers() -> None:
    for value in ("cal-0001", "rev-0001", "CAL-0001-AZO-UNI", "legacy_key.1", "a_b", "x"):
        assert validate_single_component(value, field="product_key") == value


@pytest.mark.parametrize(
    "value",
    ["", "   ", ".", "..", "a/b", "a\\b", "a b", "a\x00b", "a\nb", "café", "商品", "a" * 201],
)
def test_validate_single_component_rejects_unsafe_values(value: str) -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        validate_single_component(value, field="product_key")
    error = exc_info.value
    assert error.public_code == "invalid_argument"
    # 公开错误不回显输入值（空串是任意字符串子串，跳过该断言）
    if value:
        assert value not in str(error)
        assert value not in str(error.to_public())


def test_validate_single_component_rejects_non_string_and_empty() -> None:
    with pytest.raises(InvalidArgumentError):
        validate_single_component(None, field="product_key")
    with pytest.raises(InvalidArgumentError):
        validate_single_component(42, field="product_key")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        validate_single_component("", field="revision_id")


def test_validate_opaque_ref_pattern() -> None:
    assert validate_opaque_ref("stage-rev-0001", field="payload_ref") == "stage-rev-0001"
    assert validate_opaque_ref("a" * 256, field="payload_ref") == "a" * 256
    for value in ("", "../x", "/abs", "a/b", "a\\b", "a:b", "a b", " stage", "\x00", "-lead", "a" * 257):
        with pytest.raises(InvalidArgumentError):
            validate_opaque_ref(value, field="payload_ref")


def test_require_within_rejects_escape_through_symlink(tmp_path) -> None:
    from commerce_ops.infrastructure.paths import require_within

    dp = _paths(tmp_path)
    dp.initialize()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escaped.txt").write_bytes(b"x")
    # 受管根内出现指向外部的符号链接 → realpath 收口拒绝
    os.symlink(str(outside / "escaped.txt"), os.path.join(dp.media_blobs_root, "link"))
    with pytest.raises(InvalidStateError) as exc_info:
        require_within(dp.real_data_root, os.path.join(dp.media_blobs_root, "link"))
    assert exc_info.value.public_code == "invalid_state"
    assert str(outside) not in str(exc_info.value)


# ------------------------------------------------------------ create_directory 竞争复核


def test_create_directory_reexamines_competitor_regular_directory(tmp_path, monkeypatch) -> None:
    """os.mkdir 并发 FileExistsError：竞争者创建的是常规真实目录 → 幂等接受。"""
    target = tmp_path / "subdir"
    real_mkdir = os.mkdir

    def competitor_mkdir(path, mode):  # type: ignore[no-untyped-def]
        real_mkdir(path, mode)  # 竞争者抢先创建真实目录
        raise FileExistsError("competitor won")

    monkeypatch.setattr(os, "mkdir", competitor_mkdir)
    create_directory(str(target))
    monkeypatch.undo()
    assert target.is_dir()
    assert not target.is_symlink()


def test_create_directory_reexamines_competitor_file(tmp_path, monkeypatch) -> None:
    """os.mkdir 并发 FileExistsError：竞争者留下的是文件占位 → fail-closed。"""
    target = tmp_path / "subdir"

    def competitor_mkdir(path, mode):  # type: ignore[no-untyped-def]
        with open(path, "wb") as handle:
            handle.write(b"file, not directory")
        raise FileExistsError("competitor won")

    monkeypatch.setattr(os, "mkdir", competitor_mkdir)
    with pytest.raises(ConfigurationError) as exc_info:
        create_directory(str(target))
    monkeypatch.undo()
    assert exc_info.value.public_code == "configuration_error"
    assert exc_info.value.details["reason"] == "not_a_directory"
    assert target.is_file()  # 竞争者文件未被删除/跟随
    with open(target, "rb") as handle:
        assert handle.read() == b"file, not directory"


def test_create_directory_reexamines_competitor_symlink(tmp_path, monkeypatch) -> None:
    """os.mkdir 并发 FileExistsError：竞争者留下符号链接 → fail-closed，不跟随。"""
    target = tmp_path / "subdir"
    outside = tmp_path / "outside"
    outside.mkdir()

    def competitor_mkdir(path, mode):  # type: ignore[no-untyped-def]
        os.symlink(str(outside), path)
        raise FileExistsError("competitor won")

    monkeypatch.setattr(os, "mkdir", competitor_mkdir)
    with pytest.raises(ConfigurationError) as exc_info:
        create_directory(str(target))
    monkeypatch.undo()
    assert exc_info.value.details["reason"] == "symlink_managed_dir"
    assert target.is_symlink()
    assert os.listdir(outside) == []  # 未跟随写入
