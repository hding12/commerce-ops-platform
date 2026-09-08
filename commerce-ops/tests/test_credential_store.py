"""统一安全 Credential File Store / Resolver 测试（S7-01c1）。

只使用 ``tmp_path`` 与测试自建的**假凭证**；不读取任何真实 secrets/环境变量/
正式运行态。覆盖：ref 单路径组件与唯一映射、initialize 安全（symlink/属主/
权限 fail-closed）、64 KiB 上限与严格文档校验（UTF-8/重复键/未知键/schema/kind/
secret 漂移）、FileCredentialResolver 三个窄接口与稳定错误脱敏、put/rotate
原子提交与失败恢复、inspect 与 repr 不泄漏 secret。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import stat
from pathlib import Path

import pytest

from commerce_ops.application.ai.contracts import (
    CredentialResolver as AiCredentialResolverPort,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    NotFoundError,
)
from commerce_ops.infrastructure.credentials import (
    AICredential,
    CREDENTIAL_SCHEMA,
    CredentialKind,
    CredentialMetadata,
    CredentialStore,
    FileCredentialResolver,
    MercadoToken,
    ParisCredential,
)
from commerce_ops.infrastructure.credentials.resolver import (
    AICredentialResolver,
    MercadoTokenProvider,
    ParisCredentialResolver,
)

# 测试自建假凭证值（明确标注合成，非真实 secret）
FAKE_AI_KEY = "sk-test-credential-store-0001"
FAKE_AI_KEY_2 = "sk-test-credential-store-0002"
FAKE_ML_ACCESS = "APP_USR-0000000000000000-test-access"
FAKE_ML_REFRESH = "TG-0000000000000000-test-refresh"
FAKE_PARIS_KEY = "pk-test-paris-0001"

_FUTURE = _dt.datetime(2099, 1, 1, tzinfo=_dt.timezone.utc)
_PAST = _dt.datetime(2020, 1, 1, tzinfo=_dt.timezone.utc)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _secrets_root(tmp_path: Path, name: str = "secrets") -> str:
    root = tmp_path / name
    root.mkdir()
    os.chmod(root, 0o700)
    return str(root)


def _store(tmp_path: Path) -> CredentialStore:
    return _store_root(_secrets_root(tmp_path))


def _store_root(root: str) -> CredentialStore:
    store = CredentialStore(root)
    store.initialize()
    return store


def _credentials_dir(root: str) -> str:
    return os.path.join(root, "credentials")


def _entries(directory: str) -> set[str]:
    return set(os.listdir(directory))


def _file_mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _write_raw(store: CredentialStore, ref: str, content: bytes) -> str:
    """直接向已初始化 store 的 credentials 目录写入原始字节（模拟篡改/外部文件）。"""
    path = os.path.join(_credentials_dir(store._secrets_root), f"{ref}.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    return path


def _raw_doc(document: dict[str, object]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _error_public(error: BaseException) -> str:
    """错误公开文本合集（message + repr + to_public + details），用于脱敏断言。"""
    parts: list[str] = [str(error), repr(error)]
    public = error.to_public() if hasattr(error, "to_public") else {}
    parts.append(json.dumps(public, sort_keys=True))
    parts.append(json.dumps(getattr(error, "details", {}), sort_keys=True))
    return "\n".join(parts)


def _assert_reason(error: BaseException, reason: str) -> None:
    assert isinstance(error, ConfigurationError)
    assert error.public_code == "configuration_error"
    assert error.details.get("reason") == reason


def _ai() -> AICredential:
    return AICredential(api_key=FAKE_AI_KEY)


def _mercado(access: str = FAKE_ML_ACCESS, **kwargs: object) -> MercadoToken:
    return MercadoToken(access_token=access, **kwargs)


def _paris() -> ParisCredential:
    return ParisCredential(api_key=FAKE_PARIS_KEY)


# ---------------------------------------------------------------------------
# 1) credential_ref：单路径组件 + 唯一映射
# ---------------------------------------------------------------------------

_VALID_REFS = ["a", "cred1", "x.y_z-1", "A0-B_2", "mercado_main", "x" * 250]


@pytest.mark.parametrize("ref", _VALID_REFS)
def test_valid_refs_round_trip_and_unique_mapping(tmp_path, ref: str) -> None:
    store = _store(tmp_path)
    store.put(ref, _ai())
    # 唯一映射：credentials/<ref>.json，无第二个文件、无临时残留
    assert store.read(ref) == _ai()
    assert repr(store.read(ref)) == "AICredential()"  # secret 不进 repr
    # 文件内容为冻结 schema 白名单字段（不含任何额外键）
    path = os.path.join(_credentials_dir(store._secrets_root), f"{ref}.json")
    assert os.path.isfile(path)
    assert os.path.basename(path) == f"{ref}.json"
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    assert set(data) == {"schema", "kind", "api_key"}
    assert data["schema"] == CREDENTIAL_SCHEMA
    assert data["kind"] == "ai"
    assert data["api_key"] == FAKE_AI_KEY
    assert _entries(_credentials_dir(store._secrets_root)) == {f"{ref}.json"}


_BAD_REFS = [
    "",                 # 空
    "a/b",              # 斜杠（穿越）
    "a\\b",             # 反斜杠
    "../x",             # 目录穿越
    "..",               # 穿越形态（首字符非字母数字）
    ".",                # 同上
    "/abs",             # 绝对路径
    "a b",              # 空白
    " a",               # 首尾空白（不裁剪，直接拒绝）
    "a\tb",             # 控制字符
    "a\nb",             # 控制字符
    "a:b",              # 冒号
    "x" * 251,          # 超长（上限 250；251 超限，映射文件名超 NAME_MAX）
    "x" * 500,
    "a\u00a0b",         # unicode 空白
]


@pytest.mark.parametrize("ref", _BAD_REFS)
def test_invalid_refs_rejected_without_side_effects(tmp_path, ref) -> None:
    store = _store(tmp_path)
    before = _entries(_credentials_dir(store._secrets_root))
    with pytest.raises(InvalidArgumentError) as exc:
        store.put(ref, _ai())
    assert exc.value.public_code == "invalid_argument"
    # 不含空格的非法 ref 不得出现在任何公开错误输出中（空/空白型 ref 不做文本
    # 包含断言：空串恒为任意文本子串，纯空白/单词片段会与静态 message 重合）
    if ref and " " not in ref:
        assert ref not in _error_public(exc.value)
    assert _entries(_credentials_dir(store._secrets_root)) == before  # 无任何写入

    # read/inspect/rotate 同样拒绝
    with pytest.raises(InvalidArgumentError):
        store.read(ref)
    with pytest.raises(InvalidArgumentError):
        store.inspect(ref)
    with pytest.raises(InvalidArgumentError):
        store.rotate(ref, _ai())


@pytest.mark.parametrize("ref", _BAD_REFS)
def test_resolver_invalid_ref_is_stable_configuration_error(tmp_path, ref) -> None:
    store = _store(tmp_path)
    resolver = FileCredentialResolver(store)
    for call in (resolver.resolve, resolver.token_for, resolver.paris_credentials_for):
        with pytest.raises(ConfigurationError) as exc:
            call(ref)
        assert exc.value.public_code == "configuration_error"
        if ref and " " not in ref:
            assert ref not in _error_public(exc.value)


@pytest.mark.parametrize("ref", [None, 123, b"x", ["x"]])
def test_non_string_refs_rejected(tmp_path, ref) -> None:
    store = _store(tmp_path)
    with pytest.raises(InvalidArgumentError) as exc:
        store.put(ref, _ai())  # type: ignore[arg-type]
    assert exc.value.public_code == "invalid_argument"


def test_store_constructor_requires_absolute_lexical_root() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        CredentialStore("relative/secrets")
    assert exc.value.public_code == "invalid_argument"
    with pytest.raises(InvalidArgumentError):
        CredentialStore("")
    with pytest.raises(InvalidArgumentError):
        CredentialStore("\x00/path")  # 控制字符


# ---------------------------------------------------------------------------
# 2) initialize：0700、仅存在于已存在且安全的 secrets_root、fail-closed
# ---------------------------------------------------------------------------


def test_initialize_creates_0700_credentials_directory(tmp_path) -> None:
    root = _secrets_root(tmp_path)
    store = CredentialStore(root)
    store.initialize()
    creds = _credentials_dir(root)
    assert _entries(root) == {"credentials"}
    assert stat.S_ISDIR(os.lstat(creds).st_mode)
    assert _file_mode(creds) == 0o700
    assert os.lstat(creds).st_uid == os.geteuid()
    # 幂等
    store.initialize()
    assert _entries(root) == {"credentials"}


def test_initialize_requires_existing_secrets_root(tmp_path) -> None:
    root = _secrets_root(tmp_path)
    missing = os.path.join(root, "does-not-exist")
    store = CredentialStore(missing)
    with pytest.raises(ConfigurationError) as exc:
        store.initialize()
    _assert_reason(exc.value, "secrets_root_missing")
    assert missing not in _error_public(exc.value)
    assert not os.path.exists(missing)


def test_initialize_refuses_symlink_secrets_root(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    os.chmod(real, 0o700)
    link = tmp_path / "linkroot"
    link.symlink_to(real.name)
    store = CredentialStore(str(link))
    with pytest.raises(ConfigurationError) as exc:
        store.initialize()
    _assert_reason(exc.value, "unsafe_symlink")


def test_initialize_refuses_mid_chain_symlink(tmp_path) -> None:
    real = tmp_path / "realdir"
    sub = real / "sub"
    sub.mkdir(parents=True)
    os.chmod(sub, 0o700)
    os.chmod(real, 0o700)
    link = tmp_path / "chainlink"
    link.symlink_to(real.name)
    store = CredentialStore(str(link / "sub"))
    with pytest.raises(ConfigurationError) as exc:
        store.initialize()
    _assert_reason(exc.value, "unsafe_symlink")


def test_initialize_refuses_secrets_root_that_is_a_file(tmp_path) -> None:
    root = _secrets_root(tmp_path)
    blocker = os.path.join(root, "notadir")
    Path(blocker).write_text("x")
    store = CredentialStore(blocker)
    with pytest.raises(ConfigurationError) as exc:
        store.initialize()
    assert exc.value.details.get("reason") in {"not_a_directory", "not_a_regular_file"}


def test_initialize_refuses_overwide_secrets_root_permissions(tmp_path) -> None:
    root = tmp_path / "secrets"
    root.mkdir()
    os.chmod(root, 0o755)  # 过宽：组/其他可读
    store = CredentialStore(str(root))
    with pytest.raises(ConfigurationError) as exc:
        store.initialize()
    _assert_reason(exc.value, "unsafe_permissions")
    assert not os.path.exists(_credentials_dir(str(root)))


def test_initialize_refuses_credentials_dir_symlink(tmp_path) -> None:
    root = _secrets_root(tmp_path)
    store = CredentialStore(root)
    store.initialize()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.chmod(elsewhere, 0o700)
    creds = _credentials_dir(root)
    os.rmdir(creds)
    os.symlink(str(elsewhere), creds)
    with pytest.raises(ConfigurationError) as exc:
        store.initialize()
    _assert_reason(exc.value, "unsafe_symlink")


def test_operations_without_initialize_fail_closed(tmp_path) -> None:
    root = _secrets_root(tmp_path)
    store = CredentialStore(root)
    for operation in (store.read, store.inspect, store.put, store.rotate):
        with pytest.raises(ConfigurationError) as exc:
            operation("cred_1", _ai()) if operation in (store.put, store.rotate) else operation(
                "cred_1"
            )
        _assert_reason(exc.value, "not_initialized")
    # 未初始化时绝不允许任何隐式创建
    assert not os.path.exists(_credentials_dir(root))


def test_symlinked_credentials_dir_rejected_on_operations(tmp_path) -> None:
    store = _store(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.chmod(elsewhere, 0o700)
    creds = _credentials_dir(store._secrets_root)
    os.rmdir(creds)
    os.symlink(str(elsewhere), creds)
    with pytest.raises(ConfigurationError) as exc:
        store.put("cred_1", _ai())
    _assert_reason(exc.value, "unsafe_symlink")
    assert _entries(str(elsewhere)) == set()  # 链接目标未被写入


def test_overwide_credentials_dir_rejected_on_operations(tmp_path) -> None:
    store = _store(tmp_path)
    creds = _credentials_dir(store._secrets_root)
    os.chmod(creds, 0o755)
    with pytest.raises(ConfigurationError) as exc:
        store.put("cred_1", _ai())
    _assert_reason(exc.value, "unsafe_permissions")


def test_wrong_owner_fails_closed(tmp_path, monkeypatch) -> None:
    root = _secrets_root(tmp_path)
    real_euid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real_euid + 1)
    # 目录属主（真实 euid）≠ 当前（假 euid）→ initialize 拒绝
    store = CredentialStore(root)
    with pytest.raises(ConfigurationError) as exc:
        store.initialize()
    _assert_reason(exc.value, "unsafe_owner")


def test_wrong_owner_on_credentials_dir_rejected_on_read(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    real_euid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real_euid + 1)
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "unsafe_owner")


def test_initialize_writes_nothing_outside_secrets_root(tmp_path) -> None:
    root = _secrets_root(tmp_path)
    store = CredentialStore(root)
    store.initialize()
    assert _entries(str(tmp_path)) == {"secrets"}
    assert not os.path.exists(os.path.join(root, "data"))


# ---------------------------------------------------------------------------
# 3) 读取限制与严格文档校验
# ---------------------------------------------------------------------------


def test_read_rejects_file_over_64kib(tmp_path) -> None:
    store = _store(tmp_path)
    _write_raw(store, "big", b"x" * (64 * 1024 + 1))
    with pytest.raises(ConfigurationError) as exc:
        store.read("big")
    _assert_reason(exc.value, "too_large")


def test_read_rejects_invalid_utf8(tmp_path) -> None:
    store = _store(tmp_path)
    _write_raw(store, "cred_1", b'{"schema":"commerce-ops.credential.v1","kind":"ai","api_key":"\xff\xfe"}')
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "invalid_utf8")


def test_read_rejects_invalid_json(tmp_path) -> None:
    store = _store(tmp_path)
    _write_raw(store, "cred_1", b'{"schema": ')
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "invalid_json")


@pytest.mark.parametrize("raw", [b"[1,2]", b'"text"', b"42", b"null", b"true"])
def test_read_rejects_non_object_documents(tmp_path, raw: bytes) -> None:
    store = _store(tmp_path)
    _write_raw(store, "cred_1", raw)
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "not_object")


def test_read_rejects_duplicate_keys(tmp_path) -> None:
    store = _store(tmp_path)
    raw = (
        b'{"schema":"commerce-ops.credential.v1","kind":"ai","schema":"dup",'
        b'"api_key":"k"}'
    )
    _write_raw(store, "cred_1", raw)
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "duplicate_key")


def test_read_rejects_unknown_field(tmp_path) -> None:
    store = _store(tmp_path)
    doc = {"schema": CREDENTIAL_SCHEMA, "kind": "ai", "api_key": "k", "bogus": "v"}
    _write_raw(store, "cred_1", _raw_doc(doc))
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "unknown_field")


def test_read_rejects_missing_required_field(tmp_path) -> None:
    store = _store(tmp_path)
    _write_raw(store, "cred_1", _raw_doc({"schema": CREDENTIAL_SCHEMA, "kind": "ai"}))
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "missing_field")


def test_read_rejects_schema_drift(tmp_path) -> None:
    store = _store(tmp_path)
    doc = {"schema": "commerce-ops.credential.v2", "kind": "ai", "api_key": "k"}
    _write_raw(store, "cred_1", _raw_doc(doc))
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "unknown_schema")


def test_read_rejects_kind_drift(tmp_path) -> None:
    store = _store(tmp_path)
    doc = {"schema": CREDENTIAL_SCHEMA, "kind": "google", "api_key": "k"}
    _write_raw(store, "cred_1", _raw_doc(doc))
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "unknown_kind")


def test_read_rejects_wrong_kind_for_field_set(tmp_path) -> None:
    """ai 文档混入 mercado 字段（kind 漂移 / 字段集合错配一律拒绝）。"""
    store = _store(tmp_path)
    doc = {
        "schema": CREDENTIAL_SCHEMA,
        "kind": "ai",
        "api_key": "k",
        "access_token": "x",
    }
    _write_raw(store, "cred_1", _raw_doc(doc))
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "unknown_field")


@pytest.mark.parametrize(
    ("field_value", "reason"),
    [
        (42, "invalid_type"),
        (["k"], "invalid_type"),
        ({"k": 1}, "invalid_type"),
        (None, "invalid_type"),
    ],
)
def test_read_rejects_secret_type_drift(tmp_path, field_value, reason: str) -> None:
    store = _store(tmp_path)
    doc = {"schema": CREDENTIAL_SCHEMA, "kind": "ai", "api_key": field_value}
    _write_raw(store, "cred_1", _raw_doc(doc))
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, reason)


def test_read_rejects_secret_with_whitespace(tmp_path) -> None:
    store = _store(tmp_path)
    doc = {"schema": CREDENTIAL_SCHEMA, "kind": "ai", "api_key": "sk has space"}
    _write_raw(store, "cred_1", _raw_doc(doc))
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "invalid_characters")


def test_read_rejects_empty_and_overlong_secret(tmp_path) -> None:
    store = _store(tmp_path)
    _write_raw(store, "empty", _raw_doc({"schema": CREDENTIAL_SCHEMA, "kind": "ai", "api_key": ""}))
    with pytest.raises(ConfigurationError) as exc:
        store.read("empty")
    _assert_reason(exc.value, "empty")
    _write_raw(
        store, "long", _raw_doc({"schema": CREDENTIAL_SCHEMA, "kind": "ai", "api_key": "k" * 5000})
    )
    with pytest.raises(ConfigurationError) as exc:
        store.read("long")
    _assert_reason(exc.value, "too_long")


def test_read_rejects_bad_mercado_expires_at(tmp_path) -> None:
    store = _store(tmp_path)
    for bad in ("not-a-date", "2026-01-01T00:00:00"):  # 后者缺时区（naive）
        _write_raw(
            store,
            "cred_1",
            _raw_doc(
                {
                    "schema": CREDENTIAL_SCHEMA,
                    "kind": "mercado",
                    "access_token": "at",
                    "expires_at": bad,
                }
            ),
        )
        with pytest.raises(ConfigurationError) as exc:
            store.read("cred_1")
        _assert_reason(exc.value, "invalid_datetime")


def test_read_accepts_semantically_equivalent_non_canonical_json(tmp_path) -> None:
    """读取不要求规范序列化形态（键序/空白差异），但字段集合与值必须一致。"""
    store = _store(tmp_path)
    pretty = (
        '{\n  "kind": "ai",\n  "api_key": "k-value",\n  '
        '"schema": "commerce-ops.credential.v1"\n}'
    ).encode("utf-8")
    _write_raw(store, "cred_1", pretty)
    assert store.read("cred_1") == AICredential(api_key="k-value")


def test_tampered_document_kept_untouched_after_failed_read(tmp_path) -> None:
    store = _store(tmp_path)
    _write_raw(store, "cred_1", _raw_doc({"schema": CREDENTIAL_SCHEMA, "kind": "ai", "api_key": "k"}))
    tampered = _raw_doc({"schema": CREDENTIAL_SCHEMA, "kind": "ai", "api_key": "k", "x": 1})
    _write_raw(store, "cred_1", tampered)
    with pytest.raises(ConfigurationError):
        store.read("cred_1")
    assert Path(os.path.join(_credentials_dir(store._secrets_root), "cred_1.json")).read_bytes() == tampered
    assert _entries(_credentials_dir(store._secrets_root)) == {"cred_1.json"}


# ---------------------------------------------------------------------------
# 4) FileCredentialResolver：resolve / token_for / paris_credentials_for
# ---------------------------------------------------------------------------


def test_resolver_narrow_round_trips(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ai_1", _ai())
    store.put("ml_1", _mercado(refresh_token=FAKE_ML_REFRESH, expires_at=_FUTURE))
    store.put("pa_1", _paris())
    resolver = FileCredentialResolver(store)
    assert resolver.resolve("ai_1") == FAKE_AI_KEY
    token = resolver.token_for("ml_1")
    assert isinstance(token, MercadoToken)
    assert token.access_token == FAKE_ML_ACCESS
    assert token.refresh_token == FAKE_ML_REFRESH
    assert token.expires_at == _FUTURE.astimezone(_dt.timezone.utc)
    paris = resolver.paris_credentials_for("pa_1")
    assert isinstance(paris, ParisCredential)
    assert paris.api_key == FAKE_PARIS_KEY
    # 窄接口结构性满足
    assert isinstance(resolver, AICredentialResolver)
    assert isinstance(resolver, MercadoTokenProvider)
    assert isinstance(resolver, ParisCredentialResolver)
    assert isinstance(resolver, AiCredentialResolverPort)


def test_resolver_missing_ref_is_stable_configuration_error(tmp_path) -> None:
    resolver = FileCredentialResolver(_store(tmp_path))
    with pytest.raises(ConfigurationError) as exc:
        resolver.token_for("never_stored")
    _assert_reason(exc.value, "missing")
    assert "never_stored" not in _error_public(exc.value)


@pytest.mark.parametrize(
    ("call", "ref"),
    [
        ("resolve", "ml_1"),
        ("resolve", "pa_1"),
        ("token_for", "ai_1"),
        ("token_for", "pa_1"),
        ("paris_credentials_for", "ai_1"),
        ("paris_credentials_for", "ml_1"),
    ],
)
def test_resolver_kind_mismatch(tmp_path, call: str, ref: str) -> None:
    store = _store(tmp_path)
    store.put("ai_1", _ai())
    store.put("ml_1", _mercado())
    store.put("pa_1", _paris())
    resolver = FileCredentialResolver(store)
    with pytest.raises(ConfigurationError) as exc:
        getattr(resolver, call)(ref)
    assert exc.value.details.get("reason") == "kind_mismatch"
    assert "expected" in exc.value.details and "actual" in exc.value.details
    assert ref not in _error_public(exc.value)


def test_resolver_expired_token(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_expired", _mercado(expires_at=_PAST))
    store.put("ml_future", _mercado(expires_at=_FUTURE))
    store.put("ml_no_expiry", _mercado())
    resolver = FileCredentialResolver(store)
    with pytest.raises(ConfigurationError) as exc:
        resolver.token_for("ml_expired")
    _assert_reason(exc.value, "expired")
    assert resolver.token_for("ml_future").access_token == FAKE_ML_ACCESS
    assert resolver.token_for("ml_no_expiry").access_token == FAKE_ML_ACCESS


def test_resolver_corrupt_document_is_stable_configuration_error(tmp_path) -> None:
    store = _store(tmp_path)
    _write_raw(store, "corrupt", b'{"schema": ')
    resolver = FileCredentialResolver(store)
    with pytest.raises(ConfigurationError) as exc:
        resolver.resolve("corrupt")
    assert exc.value.public_code == "configuration_error"
    assert "corrupt" not in _error_public(exc.value)


def test_resolver_errors_never_leak_ref_or_secret(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_expired", _mercado(expires_at=_PAST))
    store.put("ai_1", _ai())
    resolver = FileCredentialResolver(store)
    failures: list[BaseException] = []
    for call in (
        lambda: resolver.token_for("ml_expired"),
        lambda: resolver.token_for("missing_ref_zz"),
        lambda: resolver.resolve("ml_expired"),
    ):
        with pytest.raises(ConfigurationError) as exc:
            call()
        failures.append(exc.value)
    for error in failures:
        text = _error_public(error)
        assert "ml_expired" not in text and "missing_ref_zz" not in text
        assert FAKE_ML_ACCESS not in text and FAKE_AI_KEY not in text


# ---------------------------------------------------------------------------
# 5) put/rotate：原子提交与失败恢复
# ---------------------------------------------------------------------------


def test_put_creates_0600_file_with_canonical_document(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _mercado(refresh_token=FAKE_ML_REFRESH, expires_at=_FUTURE))
    creds = _credentials_dir(store._secrets_root)
    assert _entries(creds) == {"cred_1.json"}  # 无临时残留
    path = os.path.join(creds, "cred_1.json")
    assert _file_mode(path) == 0o600
    assert os.lstat(path).st_uid == os.geteuid()
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    assert set(data) == {"schema", "kind", "access_token", "refresh_token", "expires_at"}
    assert data["kind"] == "mercado"
    assert data["expires_at"].endswith("+00:00")


def test_put_is_idempotent_for_identical_content(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    store.put("cred_1", _ai())  # 幂等：同内容不冲突
    assert _entries(_credentials_dir(store._secrets_root)) == {"cred_1.json"}
    assert store.read("cred_1") == _ai()


def test_put_conflicts_on_different_content_keeps_old_file(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    with pytest.raises(ConflictError) as exc:
        store.put("cred_1", AICredential(api_key=FAKE_AI_KEY_2))
    assert exc.value.public_code == "conflict"
    assert exc.value.details.get("reason") == "already_exists"
    assert store.read("cred_1") == _ai()  # 旧内容原样保留
    assert _entries(_credentials_dir(store._secrets_root)) == {"cred_1.json"}


def test_rotate_replaces_in_place_and_preserves_0600(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    store.rotate("cred_1", AICredential(api_key=FAKE_AI_KEY_2))
    assert store.read("cred_1") == AICredential(api_key=FAKE_AI_KEY_2)
    creds = _credentials_dir(store._secrets_root)
    assert _entries(creds) == {"cred_1.json"}
    assert _file_mode(os.path.join(creds, "cred_1.json")) == 0o600


def test_rotate_missing_ref_is_not_found(tmp_path) -> None:
    store = _store(tmp_path)
    with pytest.raises(NotFoundError) as exc:
        store.rotate("never_stored", _ai())
    assert exc.value.public_code == "not_found"


def test_atomic_replace_failure_leaves_old_file_and_no_temp(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    old_raw = Path(
        os.path.join(_credentials_dir(store._secrets_root), "cred_1.json")
    ).read_bytes()
    real_replace = os.replace

    def failing_replace(src: str, dst: str) -> None:
        if src.endswith(".tmp"):
            raise OSError("injected replace failure")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(CommerceOpsError) as exc:
        store.rotate("cred_1", AICredential(api_key=FAKE_AI_KEY_2))
    assert exc.value.public_code == "internal_error"
    creds = _credentials_dir(store._secrets_root)
    assert Path(os.path.join(creds, "cred_1.json")).read_bytes() == old_raw  # 旧文件不变
    assert _entries(creds) == {"cred_1.json"}  # 无临时残留


def test_pre_replace_write_failure_creates_nothing(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    real_fsync = os.fsync

    def failing_fsync(fd: int) -> None:
        raise OSError("injected fsync failure")

    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(CommerceOpsError):
        store.put("cred_1", _ai())
    creds = _credentials_dir(store._secrets_root)
    assert _entries(creds) == set()  # 未落位、无临时残留
    assert store.read("cred_1") is None


def test_operations_do_not_touch_sibling_credentials(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("a", _ai())
    store.put("b", _paris())
    path_a = os.path.join(_credentials_dir(store._secrets_root), "a.json")
    raw_a = Path(path_a).read_bytes()
    store.rotate("b", ParisCredential(api_key="pk-rotated"))
    assert Path(path_a).read_bytes() == raw_a
    assert store.read("a") == _ai()
    assert store.read("b") == ParisCredential(api_key="pk-rotated")


def test_put_rejects_symlink_target_file(tmp_path) -> None:
    store = _store(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "victim.json").write_text('{"schema":"x"}')
    os.symlink(
        str(elsewhere / "victim.json"),
        os.path.join(_credentials_dir(store._secrets_root), "cred_1.json"),
    )
    with pytest.raises(ConfigurationError) as exc:
        store.put("cred_1", _ai())
    _assert_reason(exc.value, "unsafe_symlink")
    assert (elsewhere / "victim.json").read_text() == '{"schema":"x"}'  # 链接目标未受影响


def test_read_rejects_symlink_target_file(tmp_path) -> None:
    store = _store(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    victim = elsewhere / "victim.json"
    victim.write_text(_raw_doc({"schema": CREDENTIAL_SCHEMA, "kind": "ai", "api_key": "k"}).decode())
    os.symlink(
        str(victim),
        os.path.join(_credentials_dir(store._secrets_root), "cred_1.json"),
    )
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "unsafe_symlink")


def test_read_rejects_overwide_file_permissions(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    path = os.path.join(_credentials_dir(store._secrets_root), "cred_1.json")
    os.chmod(path, 0o644)
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    _assert_reason(exc.value, "unsafe_permissions")


def test_three_kinds_strict_whitelists_through_put_and_read(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ai_1", _ai())
    store.put("ml_1", _mercado())
    store.put("pa_1", _paris())
    assert store.read("ai_1") == _ai()
    assert store.read("ml_1") == _mercado()
    assert store.read("pa_1") == _paris()
    # mercado 可选字段缺失与带全部字段都可读写
    store.rotate("ml_1", _mercado(refresh_token=FAKE_ML_REFRESH, expires_at=_FUTURE))
    token = store.read("ml_1")
    assert isinstance(token, MercadoToken)
    assert token.refresh_token == FAKE_ML_REFRESH and token.expires_at is not None


# ---------------------------------------------------------------------------
# 6) inspect 与 repr 脱敏
# ---------------------------------------------------------------------------


def test_inspect_returns_non_sensitive_metadata_only(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_1", _mercado(refresh_token=FAKE_ML_REFRESH, expires_at=_FUTURE))
    metadata = store.inspect("ml_1")
    assert isinstance(metadata, CredentialMetadata)
    assert metadata.kind is CredentialKind.MERCADO
    assert metadata.schema == CREDENTIAL_SCHEMA
    assert metadata.byte_size > 0
    assert metadata.modified_at.tzinfo is not None
    # 不返回 secret/ref/路径
    public_text = repr(metadata)
    for forbidden in (FAKE_ML_ACCESS, FAKE_ML_REFRESH, "ml_1", store._secrets_root, "credentials"):
        assert forbidden not in public_text


def test_inspect_missing_ref_returns_none(tmp_path) -> None:
    store = _store(tmp_path)
    assert store.inspect("never_stored") is None


def test_inspect_fails_closed_on_corrupt_document(tmp_path) -> None:
    store = _store(tmp_path)
    _write_raw(store, "bad", b"{oops")
    with pytest.raises(ConfigurationError) as exc:
        store.inspect("bad")
    assert exc.value.public_code == "configuration_error"


def test_reprs_never_leak_secret_or_path(tmp_path) -> None:
    ai = AICredential(api_key=FAKE_AI_KEY)
    ml = _mercado(refresh_token=FAKE_ML_REFRESH, expires_at=_FUTURE)
    pa = ParisCredential(api_key=FAKE_PARIS_KEY)
    assert repr(ai) == "AICredential()"
    assert FAKE_AI_KEY not in repr(ai)
    assert FAKE_ML_ACCESS not in repr(ml) and FAKE_ML_REFRESH not in repr(ml)
    assert FAKE_PARIS_KEY not in repr(pa)
    root = _secrets_root(tmp_path)
    store = CredentialStore(root)
    assert root not in repr(store)
    assert repr(store) == "CredentialStore()"
    resolver_root = _secrets_root(tmp_path, name="secrets_r")
    resolver = FileCredentialResolver(_store_root(resolver_root))
    assert root not in repr(resolver)
    assert resolver_root not in repr(resolver)
    assert repr(resolver) == "FileCredentialResolver()"


def test_constructor_rejects_malformed_secret_values(tmp_path) -> None:
    with pytest.raises(InvalidArgumentError):
        AICredential(api_key="")
    with pytest.raises(InvalidArgumentError):
        AICredential(api_key="has space")
    with pytest.raises(InvalidArgumentError):
        MercadoToken(access_token="")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        MercadoToken(access_token="at", expires_at=_dt.datetime(2026, 1, 1))  # naive
    with pytest.raises(InvalidArgumentError):
        MercadoToken(access_token="at", refresh_token=123)  # type: ignore[arg-type]


def test_typed_objects_reject_wrong_kind_fields(tmp_path) -> None:
    """窄 DTO 构造即校验：mercado 语义只允许其自身字段，secret 类型必须匹配。"""
    store = _store(tmp_path)
    store.put("ml_1", _mercado())
    with pytest.raises(TypeError):
        store.put("x", object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        FileCredentialResolver(object())  # type: ignore[arg-type]
