"""RuntimeConfig 数据根配置测试（S1-01，V2 4.2 / 16.2）。

覆盖两条构造路径的同一套 fail-closed 校验：``from_env`` 与直接构造
（``RuntimeConfig(data_root=..., secrets_root=...)``），且均不触碰文件系统。
"""

from __future__ import annotations

import os
from collections.abc import Callable

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.config import (
    DEFAULT_RUNTIME_MODE,
    ENV_DATA_ROOT,
    ENV_SECRETS_ROOT,
    REASON_EMPTY,
    REASON_IDENTICAL,
    REASON_INVALID,
    REASON_MISSING,
    REASON_NESTED,
    REASON_NOT_ABSOLUTE,
    RuntimeConfig,
    RuntimeMode,
)

DATA = "/srv/commerce/data"
SECRETS = "/srv/commerce/secrets"


def _env(data: str = DATA, secrets: str = SECRETS) -> dict[str, str]:
    return {ENV_DATA_ROOT: data, ENV_SECRETS_ROOT: secrets}


def _from_env(data: str = DATA, secrets: str = SECRETS) -> Callable[[], object]:
    return lambda: RuntimeConfig.from_env(_env(data=data, secrets=secrets))


def test_parses_valid_roots_and_ignores_unrelated_vars() -> None:
    env = _env()
    env["PYTHONPATH"] = "/whatever"
    env["COMMERCE_OPS_RUNTIME_MODE"] = "write_enabled"
    cfg = RuntimeConfig.from_env(env)
    assert cfg.data_root == DATA
    assert cfg.secrets_root == SECRETS
    assert cfg.runtime_mode is RuntimeMode.MAINTENANCE_READ_ONLY
    assert DEFAULT_RUNTIME_MODE is RuntimeMode.MAINTENANCE_READ_ONLY
    assert cfg.data_root_path.as_posix() == DATA


def test_normalizes_redundant_separators_and_parent_segments() -> None:
    cfg = RuntimeConfig.from_env(
        _env(data="/srv//commerce/data/../data", secrets="/srv/commerce/secrets/")
    )
    assert cfg.data_root == "/srv/commerce/data"
    assert cfg.secrets_root == "/srv/commerce/secrets"


def test_runtime_mode_values_are_frozen() -> None:
    assert {mode.value for mode in RuntimeMode} == {
        "maintenance_read_only",
        "write_enabled",
    }
    assert RuntimeConfig.from_env(_env()).runtime_mode == RuntimeMode.MAINTENANCE_READ_ONLY


def test_does_not_touch_filesystem(tmp_path) -> None:
    missing_data = tmp_path / "does-not-exist-data"
    missing_secrets = tmp_path / "does-not-exist-secrets"
    cfg = RuntimeConfig.from_env(_env(data=str(missing_data), secrets=str(missing_secrets)))
    # 只做词法解析：目录/文件均不被创建
    assert not missing_data.exists()
    assert not missing_secrets.exists()
    assert cfg.data_root_path == missing_data


def test_reads_from_real_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_DATA_ROOT, DATA)
    monkeypatch.setenv(ENV_SECRETS_ROOT, SECRETS)
    cfg = RuntimeConfig.from_env()
    assert cfg.data_root == DATA


def _assert_config_error(factory: Callable[[], object], *, reason: str) -> ConfigurationError:
    with pytest.raises(ConfigurationError) as exc_info:
        factory()
    error = exc_info.value
    assert error.public_code == "configuration_error"
    assert error.details["reason"] == reason
    return error


# ---------- from_env 路径 ----------


def test_missing_variables_fail_closed() -> None:
    error = _assert_config_error(lambda: RuntimeConfig.from_env({}), reason=REASON_MISSING)
    assert sorted(error.details["variables"]) == [ENV_DATA_ROOT, ENV_SECRETS_ROOT]
    error = _assert_config_error(
        lambda: RuntimeConfig.from_env({ENV_DATA_ROOT: DATA}), reason=REASON_MISSING
    )
    assert error.details["variables"] == [ENV_SECRETS_ROOT]
    # 键存在但值为 None 也视为缺失
    _assert_config_error(
        lambda: RuntimeConfig.from_env({ENV_DATA_ROOT: DATA, ENV_SECRETS_ROOT: None}),  # type: ignore[dict-item]
        reason=REASON_MISSING,
    )


def test_from_env_empty_value_fails_closed() -> None:
    _assert_config_error(_from_env(data=""), reason=REASON_EMPTY)
    _assert_config_error(_from_env(data="   "), reason=REASON_EMPTY)


def test_from_env_relative_path_fails_closed() -> None:
    _assert_config_error(_from_env(data="relative/path"), reason=REASON_NOT_ABSOLUTE)


def test_from_env_identical_roots_fail_closed() -> None:
    _assert_config_error(_from_env(data=DATA, secrets=DATA), reason=REASON_IDENTICAL)
    # 词法等价（多余分隔符）也必须拒绝
    _assert_config_error(_from_env(data=DATA, secrets=DATA + "/"), reason=REASON_IDENTICAL)


def test_from_env_nested_roots_fail_closed() -> None:
    _assert_config_error(_from_env(data=DATA, secrets=DATA + "/secrets"), reason=REASON_NESTED)
    _assert_config_error(_from_env(data=DATA + "/deeper", secrets=DATA), reason=REASON_NESTED)


def test_from_env_control_character_fails_closed() -> None:
    _assert_config_error(_from_env(data=" /srv\ndata"), reason=REASON_INVALID)


# ---------- 直接构造路径（与 from_env 同一套校验） ----------


def test_direct_construction_relative_paths_fail_closed() -> None:
    error = _assert_config_error(
        lambda: RuntimeConfig(data_root="relative", secrets_root="also-relative"),
        reason=REASON_NOT_ABSOLUTE,
    )
    assert error.details["field"] == ENV_DATA_ROOT
    assert "relative" not in error.message
    assert "/" not in error.message
    _assert_config_error(
        lambda: RuntimeConfig(data_root=DATA, secrets_root="sibling/relative"),
        reason=REASON_NOT_ABSOLUTE,
    )


def test_direct_construction_identical_roots_fail_closed() -> None:
    _assert_config_error(
        lambda: RuntimeConfig(data_root=DATA, secrets_root=DATA), reason=REASON_IDENTICAL
    )
    _assert_config_error(
        lambda: RuntimeConfig(data_root=DATA, secrets_root=DATA + "/"), reason=REASON_IDENTICAL
    )


def test_direct_construction_nested_roots_fail_closed() -> None:
    _assert_config_error(
        lambda: RuntimeConfig(data_root=DATA, secrets_root=DATA + "/secrets"),
        reason=REASON_NESTED,
    )
    _assert_config_error(
        lambda: RuntimeConfig(data_root=DATA + "/deeper", secrets_root=DATA),
        reason=REASON_NESTED,
    )


def test_direct_construction_control_characters_fail_closed() -> None:
    _assert_config_error(
        lambda: RuntimeConfig(data_root="/srv\ndata", secrets_root=SECRETS),
        reason=REASON_INVALID,
    )
    _assert_config_error(
        lambda: RuntimeConfig(data_root=DATA, secrets_root=SECRETS + "\x00"),
        reason=REASON_INVALID,
    )


def test_direct_construction_empty_or_non_string_fails_closed() -> None:
    _assert_config_error(lambda: RuntimeConfig(data_root="", secrets_root=SECRETS), reason=REASON_EMPTY)
    _assert_config_error(lambda: RuntimeConfig(data_root="  ", secrets_root=SECRETS), reason=REASON_EMPTY)
    _assert_config_error(
        lambda: RuntimeConfig(data_root=DATA, secrets_root=3),  # type: ignore[arg-type]
        reason=REASON_INVALID,
    )


def test_direct_construction_normalizes_and_does_not_touch_filesystem(tmp_path) -> None:
    missing_data = tmp_path / "nonexistent-data"
    missing_secrets = tmp_path / "nonexistent-secrets"
    cfg = RuntimeConfig(
        data_root=str(missing_data) + "/sub/..",
        secrets_root=str(missing_secrets) + "//",
    )
    assert cfg.data_root == str(missing_data)
    assert cfg.secrets_root == str(missing_secrets)
    assert cfg.runtime_mode is RuntimeMode.MAINTENANCE_READ_ONLY
    assert not missing_data.exists()
    assert not missing_secrets.exists()


def test_direct_construction_bad_runtime_mode_fails() -> None:
    _assert_config_error(
        lambda: RuntimeConfig(
            data_root=DATA, secrets_root=SECRETS, runtime_mode="write_enabled"  # type: ignore[arg-type]
        ),
        reason=REASON_INVALID,
    )


# ---------- 通用不变量 ----------


def test_error_messages_never_contain_path_values() -> None:
    secret_ish_path = "/private/var/secrets-root-with-token"
    for factory in (
        lambda: RuntimeConfig.from_env({ENV_DATA_ROOT: "relative", ENV_SECRETS_ROOT: secret_ish_path}),
        lambda: RuntimeConfig(data_root="relative", secrets_root=secret_ish_path),
    ):
        with pytest.raises(ConfigurationError) as exc_info:
            factory()
        text = f"{exc_info.value} {exc_info.value.to_public()}"
        assert secret_ish_path not in text
        assert "relative" not in text
        assert "/" not in exc_info.value.message


def test_config_is_immutable_and_redacts_paths_in_repr() -> None:
    cfg = RuntimeConfig(data_root=DATA, secrets_root=SECRETS)
    with pytest.raises(AttributeError):
        cfg.data_root = "/other"  # type: ignore[misc]
    # repr 不泄漏路径（dataclass field(repr=False)）
    assert DATA not in repr(cfg)
    assert SECRETS not in repr(cfg)


def test_accepts_roots_under_tmp_path(tmp_path) -> None:
    data = tmp_path / "data"
    secrets = tmp_path / "secrets"
    cfg = RuntimeConfig(data_root=str(data), secrets_root=str(secrets))
    assert cfg.data_root == os.path.normpath(str(data))
    assert cfg.runtime_mode is DEFAULT_RUNTIME_MODE
