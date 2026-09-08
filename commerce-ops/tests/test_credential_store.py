"""统一安全 Credential File Store / Resolver 测试（S7-01c1，合同 §2）。

只使用 ``tmp_path`` 与测试自建假凭证；不读取真实 secrets/环境变量/正式运行态。
代表性正反例覆盖：ref 单路径组件与唯一映射、initialize 安全（symlink/属主/权限
fail-closed）、文档外壳与嵌套 secret 白名单（重复键/未知键/schema_version/kind/
字段漂移）、三类窄 Resolver 与稳定错误脱敏、put/rotate 原子提交与失败恢复、
inspect 合同 metadata（存在性/指纹/kind/schema/权限状态/更新时间）与 repr 脱敏。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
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
    CREDENTIAL_SCHEMA_VERSION,
    CredentialKind,
    CredentialMetadata,
    CredentialPermissionStatus,
    CredentialStore,
    FileCredentialResolver,
    MercadoToken,
    ParisCredential,
    parse_document,
)
from commerce_ops.infrastructure.credentials.model import kind_of
from commerce_ops.infrastructure.credentials.resolver import (
    AICredentialResolver,
    MercadoTokenProvider,
    ParisCredentialResolver,
)

# 测试自建假凭证值（合成，非真实 secret）
FAKE_AI = "sk-test-credential-store-0001"
FAKE_ML_ACCESS = "APP_USR-test-access-token"
FAKE_ML_REFRESH = "TG-test-refresh-token"
FAKE_ML_CLIENT_ID = "test-client-id"
FAKE_ML_CLIENT_SECRET = "test-client-secret"
FAKE_PARIS_PUBLIC = "pk-test-paris-public-0001"
FAKE_PARIS_PIM = "pk-test-paris-pim-0001"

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


def _creds(store: CredentialStore) -> str:
    return os.path.join(store._secrets_root, "credentials")


def _entries(store: CredentialStore) -> set[str]:
    return set(os.listdir(_creds(store)))


def _file_mode(store: CredentialStore, ref: str) -> int:
    return stat.S_IMODE(os.stat(os.path.join(_creds(store), f"{ref}.json")).st_mode)


def _shell(kind: str, secret: dict[str, object]) -> dict[str, object]:
    return {"schema_version": CREDENTIAL_SCHEMA_VERSION, "kind": kind, "secret": secret}


def _raw(doc: dict[str, object]) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _write_raw(store: CredentialStore, ref: str, content: bytes) -> Path:
    path = Path(_creds(store)) / f"{ref}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    return path


def _ai() -> AICredential:
    return AICredential(api_key=FAKE_AI)


def _mercado(**overrides: object) -> MercadoToken:
    values: dict[str, object] = {"access_token": FAKE_ML_ACCESS}
    values.update(overrides)
    return MercadoToken(**values)


def _paris(**overrides: object) -> ParisCredential:
    values: dict[str, object] = {"public_api_key": FAKE_PARIS_PUBLIC}
    values.update(overrides)
    return ParisCredential(**values)


def _public(error: BaseException) -> str:
    parts = [str(error), repr(error)]
    public = error.to_public() if hasattr(error, "to_public") else {}
    parts.append(json.dumps(public, sort_keys=True))
    parts.append(json.dumps(getattr(error, "details", {}), sort_keys=True))
    return "\n".join(parts)


def _reason(error: ConfigurationError) -> str:
    assert error.public_code == "configuration_error"
    return str(error.details.get("reason"))


# ---------------------------------------------------------------------------
# 1) credential_ref：单路径组件 + 唯一映射（合同 §2.1）
# ---------------------------------------------------------------------------

_VALID_REFS = ["a", "cred1", "x.y_z-1", "A0-B_2", "mercado_main", "x" * 128]


@pytest.mark.parametrize("ref", _VALID_REFS)
def test_valid_refs_round_trip_single_mapping(tmp_path, ref: str) -> None:
    store = _store(tmp_path)
    store.put(ref, _mercado(client_id=FAKE_ML_CLIENT_ID))
    assert store.read(ref) == _mercado(client_id=FAKE_ML_CLIENT_ID)
    path = os.path.join(_creds(store), f"{ref}.json")
    assert os.path.isfile(path) and os.path.basename(path) == f"{ref}.json"
    assert _entries(store) == {f"{ref}.json"}
    # 外壳与嵌套 secret 严格为合同形态
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    assert data == {
        "schema_version": 1,
        "kind": "mercado_libre_oauth",
        "secret": {"access_token": FAKE_ML_ACCESS, "client_id": FAKE_ML_CLIENT_ID},
    }


_BAD_REFS = [
    ".", "..", "",            # 精确穿越值 / 空
    "a/b", "a\\b", "../x", "/abs",  # 分隔符/绝对路径/穿越
    "a b", " a", "a\tb", "a\nb", "a\u00a0b",  # 空白/控制
    "a:b", "x" * 129,          # 冒号 / 超长（>128）
]


@pytest.mark.parametrize("ref", _BAD_REFS)
def test_invalid_refs_rejected_without_side_effects(tmp_path, ref) -> None:
    store = _store(tmp_path)
    before = _entries(store)
    with pytest.raises(InvalidArgumentError) as exc:
        store.put(ref, _ai())
    assert exc.value.public_code == "invalid_argument"
    if ref and " " not in ref:  # 空/空白型 ref 会与静态 message 文本重合，不做包含断言
        assert ref not in _public(exc.value)
    assert _entries(store) == before
    for call in (store.read, store.inspect):
        with pytest.raises(InvalidArgumentError):
            call(ref)
    with pytest.raises(InvalidArgumentError):
        store.rotate(ref, _ai())


@pytest.mark.parametrize("ref", _BAD_REFS)
def test_resolver_rejects_invalid_refs_stably(tmp_path, ref) -> None:
    resolver = FileCredentialResolver(_store(tmp_path))
    for call in (resolver.resolve, resolver.token_for, resolver.paris_credentials_for):
        with pytest.raises(ConfigurationError) as exc:
            call(ref)
        assert exc.value.public_code == "configuration_error"
        if ref and " " not in ref:
            assert ref not in _public(exc.value)


def test_store_constructor_requires_absolute_lexical_root() -> None:
    for bad in ("relative/secrets", "", "\x00/path"):
        with pytest.raises(InvalidArgumentError):
            CredentialStore(bad)
    for non_str in (None, 3, b"x"):
        with pytest.raises(InvalidArgumentError):
            CredentialStore(non_str)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2) initialize：0700、仅存在于已存在且安全的 secrets_root、fail-closed
# ---------------------------------------------------------------------------


def test_initialize_creates_0700_credentials_directory(tmp_path) -> None:
    root = _secrets_root(tmp_path)
    store = CredentialStore(root)
    store.initialize()
    assert os.listdir(root) == ["credentials"]
    creds = os.path.join(root, "credentials")
    assert stat.S_ISDIR(os.lstat(creds).st_mode)
    assert stat.S_IMODE(os.stat(creds).st_mode) == 0o700
    assert os.lstat(creds).st_uid == os.geteuid()
    store.initialize()  # 幂等


def test_initialize_requires_existing_secrets_root(tmp_path) -> None:
    missing = os.path.join(_secrets_root(tmp_path), "nope")
    with pytest.raises(ConfigurationError) as exc:
        CredentialStore(missing).initialize()
    assert _reason(exc.value) == "secrets_root_missing"
    assert missing not in _public(exc.value)
    assert not os.path.exists(missing)


def test_initialize_refuses_symlink_or_file_roots(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    os.chmod(real, 0o700)
    link = tmp_path / "linkroot"
    link.symlink_to(real.name)
    with pytest.raises(ConfigurationError) as exc:
        CredentialStore(str(link)).initialize()
    assert _reason(exc.value) == "unsafe_symlink"
    # 链中间元素为符号链接
    sub = real / "sub"
    sub.mkdir()
    os.chmod(sub, 0o700)
    mid = tmp_path / "chainlink"
    mid.symlink_to(real.name)
    with pytest.raises(ConfigurationError) as exc:
        CredentialStore(str(mid / "sub")).initialize()
    assert _reason(exc.value) == "unsafe_symlink"
    # 根是普通文件
    blocker = _secrets_root(tmp_path, name="secrets2") + "/file"
    Path(blocker).write_text("x")
    with pytest.raises(ConfigurationError) as exc:
        CredentialStore(blocker).initialize()
    assert _reason(exc.value) == "not_a_directory"


def test_initialize_refuses_overwide_or_foreign_owner(tmp_path, monkeypatch) -> None:
    root = tmp_path / "wide"
    root.mkdir()
    os.chmod(root, 0o755)
    with pytest.raises(ConfigurationError) as exc:
        CredentialStore(str(root)).initialize()
    assert _reason(exc.value) == "unsafe_permissions"
    # 属主非当前用户（模拟 euid 变化；先取真实 euid，避免自引用递归）
    real = _secrets_root(tmp_path, name="secrets3")
    real_euid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real_euid + 1)
    with pytest.raises(ConfigurationError) as exc:
        CredentialStore(real).initialize()
    assert _reason(exc.value) == "unsafe_owner"


def test_operations_require_initialize_and_safe_credentials_dir(tmp_path, monkeypatch) -> None:
    store = CredentialStore(_secrets_root(tmp_path))
    for call, needs_credential in ((store.read, False), (store.put, True), (store.rotate, True)):
        with pytest.raises(ConfigurationError) as exc:
            call("cred_1", _ai()) if needs_credential else call("cred_1")
        assert _reason(exc.value) == "not_initialized"
    # inspect 不抛：以 metadata 表达未初始化
    meta = store.inspect("cred_1")
    assert meta.exists is False and meta.permission_status is CredentialPermissionStatus.NOT_INITIALIZED
    assert not os.path.exists(_creds(store))
    # 目录被换为符号链接 / 权限过宽 → 后续操作 fail-closed
    store2 = _store_root(store._secrets_root)
    store2.put("cred_1", _ai())
    real_euid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real_euid + 1)
    with pytest.raises(ConfigurationError) as exc:
        store2.read("cred_1")
    assert _reason(exc.value) == "unsafe_owner"
    monkeypatch.undo()
    os.chmod(_creds(store2), 0o755)
    with pytest.raises(ConfigurationError) as exc:
        store2.read("cred_1")
    assert _reason(exc.value) == "unsafe_permissions"
    monkeypatch.undo()
    elsewhere = tmp_path / "else"
    elsewhere.mkdir()
    os.chmod(elsewhere, 0o700)
    os.unlink(os.path.join(_creds(store2), "cred_1.json"))
    os.rmdir(_creds(store2))
    os.symlink(str(elsewhere), _creds(store2))
    with pytest.raises(ConfigurationError) as exc:
        store2.put("cred_2", _ai())
    assert _reason(exc.value) == "unsafe_symlink"
    assert os.listdir(str(elsewhere)) == []


def test_initialize_writes_nothing_outside_secrets_root(tmp_path) -> None:
    root = _secrets_root(tmp_path)
    CredentialStore(root).initialize()
    assert os.listdir(str(tmp_path)) == ["secrets"]
    assert not os.path.exists(os.path.join(root, "data"))


def test_initialize_never_modifies_symlink_target_mode(tmp_path) -> None:
    """credentials 目录被符号链接占位时 initialize fail-closed，且绝不修改链接目标。"""
    root = _secrets_root(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    os.chmod(victim, 0o700)
    os.symlink(str(victim), os.path.join(root, "credentials"))
    store = CredentialStore(root)
    with pytest.raises(ConfigurationError) as exc:
        store.initialize()
    assert _reason(exc.value) == "unsafe_symlink"
    assert os.path.islink(os.path.join(root, "credentials"))  # 未被替换为真实目录
    assert stat.S_IMODE(os.stat(victim).st_mode) == 0o700  # 链接目标模式未被修改
    assert os.listdir(str(victim)) == []


def test_initialize_creates_exact_0700_under_tightening_umask(tmp_path) -> None:
    """mkdir(0o700) 受 umask 只会收紧：无按路径 chmod 也能落位 0700。"""
    root = _secrets_root(tmp_path, name="secrets_u")
    previous = os.umask(0o077)
    try:
        CredentialStore(root).initialize()
    finally:
        os.umask(previous)
    assert stat.S_IMODE(os.stat(os.path.join(root, "credentials")).st_mode) == 0o700


# ---------------------------------------------------------------------------
# 3) 文档外壳与嵌套 secret 白名单（合同 §2.2；64 KiB / UTF-8 / 重复键 / 漂移）
# ---------------------------------------------------------------------------


def test_read_rejects_size_and_encoding_faults(tmp_path) -> None:
    store = _store(tmp_path)
    _write_raw(store, "big", b"x" * (64 * 1024 + 1))
    with pytest.raises(ConfigurationError) as exc:
        store.read("big")
    assert _reason(exc.value) == "too_large"
    _write_raw(store, "utf", b'{"schema_version":1,"kind":"ai_api_key","secret":{"api_key":"\xff"}}')
    with pytest.raises(ConfigurationError) as exc:
        store.read("utf")
    assert _reason(exc.value) == "invalid_utf8"


@pytest.mark.parametrize("raw", [b"[1]", b'"s"', b"42", b"null", b"{bad"])
def test_read_rejects_bad_or_non_object_documents(tmp_path, raw: bytes) -> None:
    store = _store(tmp_path)
    _write_raw(store, "x", raw)
    with pytest.raises(ConfigurationError) as exc:
        store.read("x")
    assert _reason(exc.value) in {"invalid_json", "not_object"}


def test_read_rejects_duplicate_keys_at_any_level(tmp_path) -> None:
    store = _store(tmp_path)
    dup_top = (
        b'{"schema_version":1,"kind":"ai_api_key","schema_version":1,'
        b'"secret":{"api_key":"k"}}'
    )
    _write_raw(store, "t", dup_top)
    with pytest.raises(ConfigurationError) as exc:
        store.read("t")
    assert _reason(exc.value) == "duplicate_key"
    dup_nested = (
        b'{"schema_version":1,"kind":"ai_api_key",'
        b'"secret":{"api_key":"k","api_key":"k2"}}'
    )
    _write_raw(store, "n", dup_nested)
    with pytest.raises(ConfigurationError) as exc:
        store.read("n")
    assert _reason(exc.value) == "duplicate_key"


def test_read_rejects_unknown_keys_top_level_and_nested(tmp_path) -> None:
    store = _store(tmp_path)
    doc = _shell("ai_api_key", {"api_key": "k"})
    doc["extra"] = 1
    _write_raw(store, "t", _raw(doc))
    with pytest.raises(ConfigurationError) as exc:
        store.read("t")
    assert _reason(exc.value) == "unknown_field"
    doc = _shell("ai_api_key", {"api_key": "k", "bogus": "v"})
    _write_raw(store, "n", _raw(doc))
    with pytest.raises(ConfigurationError) as exc:
        store.read("n")
    assert _reason(exc.value) == "unknown_field"
    # paris 文档混入 ai 字段（secret 字段集合按 kind 严格）
    doc = _shell("paris_api", {"public_api_key": "k", "api_key": "x"})
    _write_raw(store, "m", _raw(doc))
    with pytest.raises(ConfigurationError) as exc:
        store.read("m")
    assert _reason(exc.value) == "unknown_field"


def test_read_rejects_missing_and_drifted_shell(tmp_path) -> None:
    store = _store(tmp_path)
    cases: list[tuple[dict[str, object], str]] = [
        ({"schema_version": 1, "kind": "ai_api_key"}, "missing_field"),  # 缺 secret
        ({"schema_version": 1, "kind": "ai_api_key", "secret": {}}, "missing_field"),
        (_shell("mercado_libre_oauth", {}), "missing_field"),  # 缺 access_token
        (_shell("paris_api", {}), "missing_field"),  # 缺 public_api_key
        ({"schema_version": "1", "kind": "ai_api_key", "secret": {"api_key": "k"}}, "invalid_type"),
        ({"schema_version": 2, "kind": "ai_api_key", "secret": {"api_key": "k"}}, "unknown_schema"),
        (_shell("google", {"api_key": "k"}), "unknown_kind"),
        (_shell("ai_api_key", "k"), "invalid_type"),  # secret 非 object
        (_shell("ai_api_key", ["k"]), "invalid_type"),
    ]
    for index, (doc, reason) in enumerate(cases):
        _write_raw(store, f"c{index}", _raw(doc))
        with pytest.raises(ConfigurationError) as exc:
            store.read(f"c{index}")
        assert _reason(exc.value) == reason, (index, doc)


def test_read_rejects_secret_value_drift(tmp_path) -> None:
    store = _store(tmp_path)
    bads: list[tuple[dict[str, object], str]] = [
        (_shell("ai_api_key", {"api_key": 42}), "invalid_type"),
        (_shell("ai_api_key", {"api_key": ["k"]}), "invalid_type"),
        (_shell("ai_api_key", {"api_key": None}), "invalid_type"),
        (_shell("ai_api_key", {"api_key": ""}), "empty"),
        (_shell("ai_api_key", {"api_key": "has space"}), "invalid_characters"),
        (_shell("ai_api_key", {"api_key": "k" * 5000}), "too_long"),
        (_shell("mercado_libre_oauth", {"access_token": "at", "expires_at": "not-a-date"}), "invalid_datetime"),
        (_shell("mercado_libre_oauth", {"access_token": "at", "expires_at": "2026-01-01T00:00:00"}), "invalid_datetime"),
        (_shell("mercado_libre_oauth", {"access_token": "at", "refresh_token": 7}), "invalid_type"),
    ]
    for index, (doc, reason) in enumerate(bads):
        _write_raw(store, f"c{index}", _raw(doc))
        with pytest.raises(ConfigurationError) as exc:
            store.read(f"c{index}")
        assert _reason(exc.value) == reason, (index, doc)


_OPTIONAL_SECRET_ROWS = [
    (CredentialKind.MERCADO_LIBRE_OAUTH, "refresh_token"),
    (CredentialKind.MERCADO_LIBRE_OAUTH, "expires_at"),
    (CredentialKind.MERCADO_LIBRE_OAUTH, "client_id"),
    (CredentialKind.MERCADO_LIBRE_OAUTH, "client_secret"),
    (CredentialKind.PARIS_API, "pim_bff_api_key"),
]

_REQUIRED_BY_KIND: dict[CredentialKind, dict[str, str]] = {
    CredentialKind.MERCADO_LIBRE_OAUTH: {"access_token": "at"},
    CredentialKind.PARIS_API: {"public_api_key": "pk"},
}


@pytest.mark.parametrize(("kind", "field"), _OPTIONAL_SECRET_ROWS)
def test_optional_secret_absent_maps_none_but_explicit_null_rejected(
    tmp_path, kind: CredentialKind, field: str
) -> None:
    """可选字段：字段**不存在**才映射 None；存在但显式 null 属类型漂移拒绝。"""
    store = _store(tmp_path)
    required = _REQUIRED_BY_KIND[kind]
    # 1) 字段缺省：解码成功，DTO 对应字段为 None
    absent = _shell(kind.value, dict(required))
    _write_raw(store, "absent", _raw(absent))
    document = store.read("absent")
    assert document is not None
    assert kind_of(document) is kind
    assert getattr(document, field) is None
    # 2) 字段存在但值为 null：stable invalid_type，不得当作 omitted
    with_null = _shell(kind.value, {**required, field: None})
    _write_raw(store, "null", _raw(with_null))
    with pytest.raises(ConfigurationError) as exc:
        store.read("null")
    assert _reason(exc.value) == "invalid_type"
    # 失败读取不修改损坏文件，目录无新增物
    assert _entries(store) == {"absent.json", "null.json"}


_MALICIOUS_UNKNOWN_KEYS = [
    FAKE_AI,                      # 未知键名恰好等于假 secret 原文
    FAKE_ML_ACCESS,
    FAKE_PARIS_PUBLIC,
    "sk-'x'; DROP TABLE--\"\\n",
]


@pytest.mark.parametrize("key", _MALICIOUS_UNKNOWN_KEYS)
def test_unknown_field_never_echoes_key_name(tmp_path, key: str) -> None:
    """unknown_field 公开 details 只留稳定 reason；正文未知键原文不得出现在错误输出。"""
    store = _store(tmp_path)
    for scope in ("top", "secret"):
        doc = _shell("ai_api_key", {"api_key": "k", key: "v"}) if scope == "secret" else {
            "schema_version": 1, "kind": "ai_api_key", "secret": {"api_key": "k"}, key: "v"
        }
        raw = _raw(doc)
        _write_raw(store, f"x_{scope}", raw)
        with pytest.raises(ConfigurationError) as exc:
            store.read(f"x_{scope}")
        assert _reason(exc.value) == "unknown_field"
        assert key not in _public(exc.value)
        assert exc.value.details.get("field") is None  # 不带正文来源的字段名
    # parse_document 同一规则且同样不泄密
    for scope in ("top", "secret"):
        doc = _shell("mercado_libre_oauth", {"access_token": "at", key: "v"}) if scope == "secret" else {
            "schema_version": 1, "kind": "mercado_libre_oauth", "secret": {"access_token": "at"}, key: "v"
        }
        with pytest.raises(InvalidArgumentError) as exc:
            parse_document(_raw(doc))
        assert exc.value.public_code == "invalid_argument"
        assert exc.value.details.get("reason") == "unknown_field"
        assert key not in _public(exc.value)
        assert exc.value.details.get("field") is None


def test_parse_document_round_trips_and_reuses_strict_decode() -> None:
    """parse_document：复用唯一严格解码规则，encode→parse 全 kind 往返一致。"""
    from commerce_ops.infrastructure.credentials.model import encode_document

    cases = [
        AICredential(api_key=FAKE_AI),
        _mercado(refresh_token=FAKE_ML_REFRESH, expires_at=_FUTURE, client_id=FAKE_ML_CLIENT_ID, client_secret=FAKE_ML_CLIENT_SECRET),
        _paris(pim_bff_api_key=FAKE_PARIS_PIM),
        _paris(),
    ]
    for dto in cases:
        assert parse_document(encode_document(dto)) == dto


def test_parse_document_rejects_oversize_nonbytes_and_corrupt_without_echo() -> None:
    # 超限（与读取同一 64 KiB 上限）
    with pytest.raises(InvalidArgumentError) as exc:
        parse_document(b"x" * (64 * 1024 + 1))
    assert exc.value.details.get("reason") == "too_large"
    # 非 bytes → invalid_type；错误不含输入内容
    for bad in ("{\"schema_version\":1}", None, 42, [1]):
        with pytest.raises(InvalidArgumentError) as exc:
            parse_document(bad)  # type: ignore[arg-type]
        assert exc.value.public_code == "invalid_argument"
        assert exc.value.details.get("reason") == "invalid_type"
        assert "schema_version" not in _public(exc.value)
    # 损坏文档（重复键）：稳定 reason，正文片段绝不回显
    poisoned = (
        b'{"schema_version":1,"kind":"ai_api_key",'
        b'"secret":{"api_key":"SECRET-POISON","api_key":"dup"}}'
    )
    with pytest.raises(InvalidArgumentError) as exc:
        parse_document(poisoned)
    assert exc.value.details.get("reason") == "duplicate_key"
    assert "SECRET-POISON" not in _public(exc.value)


def test_read_accepts_semantic_equivalents_and_leaves_tampering_untouched(tmp_path) -> None:
    store = _store(tmp_path)
    pretty = (
        '{\n  "secret": {"api_key": "k-value"},\n  "kind": "ai_api_key",\n'
        '  "schema_version": 1\n}'
    ).encode("utf-8")
    _write_raw(store, "ok", pretty)
    assert store.read("ok") == AICredential(api_key="k-value")
    tampered = _raw(_shell("ai_api_key", {"api_key": "k", "extra": 1}))
    target = _write_raw(store, "tam", tampered)
    with pytest.raises(ConfigurationError):
        store.read("tam")
    assert target.read_bytes() == tampered
    assert _entries(store) == {"ok.json", "tam.json"}


# ---------------------------------------------------------------------------
# 4) FileCredentialResolver：三类窄接口与稳定错误脱敏
# ---------------------------------------------------------------------------


def test_resolver_round_trips_and_narrow_interfaces(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ai_1", _ai())
    store.put(
        "ml_1",
        _mercado(
            refresh_token=FAKE_ML_REFRESH,
            expires_at=_FUTURE,
            client_id=FAKE_ML_CLIENT_ID,
            client_secret=FAKE_ML_CLIENT_SECRET,
        ),
    )
    store.put("pa_1", _paris(pim_bff_api_key=FAKE_PARIS_PIM))
    resolver = FileCredentialResolver(store)
    assert resolver.resolve("ai_1") == FAKE_AI
    token = resolver.token_for("ml_1")
    assert (token.access_token, token.refresh_token, token.client_id, token.client_secret) == (
        FAKE_ML_ACCESS,
        FAKE_ML_REFRESH,
        FAKE_ML_CLIENT_ID,
        FAKE_ML_CLIENT_SECRET,
    )
    assert token.expires_at == _FUTURE.astimezone(_dt.timezone.utc)
    # Paris DTO 分字段表达 public 与可选 pim_bff 两套 key
    assert resolver.paris_credentials_for("pa_1") == _paris(pim_bff_api_key=FAKE_PARIS_PIM)
    minimal = ParisCredential(public_api_key="pk-only")
    assert minimal.pim_bff_api_key is None
    assert isinstance(resolver, AICredentialResolver)
    assert isinstance(resolver, MercadoTokenProvider)
    assert isinstance(resolver, ParisCredentialResolver)
    assert isinstance(resolver, AiCredentialResolverPort)


def test_resolver_kind_mismatch_matrix(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ai_1", _ai())
    store.put("ml_1", _mercado())
    store.put("pa_1", _paris())
    resolver = FileCredentialResolver(store)
    for call, ref in (
        ("resolve", "ml_1"), ("resolve", "pa_1"),
        ("token_for", "ai_1"), ("token_for", "pa_1"),
        ("paris_credentials_for", "ai_1"), ("paris_credentials_for", "ml_1"),
    ):
        with pytest.raises(ConfigurationError) as exc:
            getattr(resolver, call)(ref)
        assert _reason(exc.value) == "kind_mismatch"
        assert ref not in _public(exc.value)


def test_resolver_expired_missing_corrupt(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_past", _mercado(expires_at=_PAST))
    store.put("ml_future", _mercado(expires_at=_FUTURE))
    store.put("ml_plain", _mercado())
    resolver = FileCredentialResolver(store)
    with pytest.raises(ConfigurationError) as exc:
        resolver.token_for("ml_past")
    assert _reason(exc.value) == "expired"
    assert resolver.token_for("ml_future").access_token == FAKE_ML_ACCESS
    assert resolver.token_for("ml_plain").access_token == FAKE_ML_ACCESS
    with pytest.raises(ConfigurationError) as exc:
        resolver.resolve("never_stored")
    assert _reason(exc.value) == "missing"
    _write_raw(store, "corrupt", b'{"schema_version": ')
    with pytest.raises(ConfigurationError) as exc:
        resolver.resolve("corrupt")
    assert _reason(exc.value) == "invalid_json"


def test_resolver_and_store_errors_never_leak_ref_secret_path(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_expired", _mercado(expires_at=_PAST))
    store.put("ai_1", _ai())
    resolver = FileCredentialResolver(store)
    errors: list[BaseException] = []
    for trigger in (
        lambda: resolver.token_for("ml_expired"),
        lambda: resolver.token_for("secret_ref_zz"),
        lambda: resolver.resolve("ml_expired"),
        lambda: resolver.paris_credentials_for("secret_ref_zz"),
    ):
        with pytest.raises(ConfigurationError) as exc:
            trigger()
        errors.append(exc.value)
    os.chmod(os.path.join(_creds(store), "ml_expired.json"), 0o644)
    with pytest.raises(ConfigurationError) as exc:
        resolver.token_for("ml_expired")
    errors.append(exc.value)
    for error in errors:
        text = _public(error)
        for forbidden in ("secret_ref_zz", "ml_expired", FAKE_ML_ACCESS, FAKE_AI, store._secrets_root):
            assert forbidden not in text


# ---------------------------------------------------------------------------
# 5) put/rotate：0600、原子提交与失败恢复（合同 §2.3）
# ---------------------------------------------------------------------------


def test_put_creates_0600_canonical_file(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_1", _mercado(refresh_token=FAKE_ML_REFRESH, expires_at=_FUTURE))
    assert _entries(store) == {"ml_1.json"}
    assert _file_mode(store, "ml_1") == 0o600
    data = json.loads(Path(os.path.join(_creds(store), "ml_1.json")).read_text(encoding="utf-8"))
    assert set(data) == {"schema_version", "kind", "secret"}
    assert set(data["secret"]) == {"access_token", "refresh_token", "expires_at"}
    assert data["secret"]["expires_at"].endswith("+00:00")


def test_put_idempotent_and_conflict_keeps_old(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    store.put("cred_1", _ai())  # 同内容幂等
    with pytest.raises(ConflictError) as exc:
        store.put("cred_1", AICredential(api_key="sk-other"))
    assert exc.value.public_code == "conflict" and exc.value.details.get("reason") == "already_exists"
    assert store.read("cred_1") == _ai()
    assert _entries(store) == {"cred_1.json"}


def test_rotate_replaces_in_place_and_missing_is_not_found(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    before = Path(os.path.join(_creds(store), "cred_1.json")).stat().st_mtime_ns
    store.rotate("cred_1", AICredential(api_key="sk-rotated"))
    assert store.read("cred_1") == AICredential(api_key="sk-rotated")
    assert _entries(store) == {"cred_1.json"} and _file_mode(store, "cred_1") == 0o600
    assert Path(os.path.join(_creds(store), "cred_1.json")).stat().st_mtime_ns >= before
    with pytest.raises(NotFoundError) as exc:
        store.rotate("never_stored", _ai())
    assert exc.value.public_code == "not_found"


def test_rotate_success_never_writes_old_secret_copy(tmp_path, monkeypatch) -> None:
    """成功 rotate 不落旧 secret 副本：目标 replace 落位时目录无任何 .cred- 文件。"""
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    snapshots: list[set[str]] = []
    real_replace = os.replace

    def spy(src: str, dst: str) -> None:
        real_replace(src, dst)
        snapshots.append(_entries(store))  # 每个 replace 完成后的目录快照

    monkeypatch.setattr(os, "replace", spy)
    store.rotate("cred_1", AICredential(api_key="sk-rotated"))
    assert snapshots
    for snapshot in snapshots:
        assert not any(entry.startswith(".cred-") for entry in snapshot)
    assert _entries(store) == {"cred_1.json"}
    assert store.read("cred_1") == AICredential(api_key="sk-rotated")


def test_atomic_replace_failure_keeps_old_and_no_temp(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    raw_old = Path(os.path.join(_creds(store), "cred_1.json")).read_bytes()
    real_replace = os.replace

    def failing_replace(src: str, dst: str) -> None:
        if src.endswith(".tmp"):
            raise OSError("injected replace failure")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(CommerceOpsError) as exc:
        store.rotate("cred_1", AICredential(api_key="sk-other"))
    assert exc.value.public_code == "internal_error"
    assert Path(os.path.join(_creds(store), "cred_1.json")).read_bytes() == raw_old
    assert _entries(store) == {"cred_1.json"}


def test_pre_replace_write_failure_creates_nothing(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)

    def failing_fsync(fd: int) -> None:
        raise OSError("injected fsync failure")

    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(CommerceOpsError):
        store.put("cred_1", _ai())
    assert _entries(store) == set()
    assert store.read("cred_1") is None


def _patch_dir_fsync(monkeypatch, *, always_fail: bool):
    """注入目录 fd 的 fsync 失败（常规文件 fd 不受影响）。

    ``always_fail=False``：只让首次目录 fsync 失败（恢复重试可成功）；
    ``always_fail=True``：目录 fsync 持续失败（恢复本身也失败 → outcome_unknown）。
    """
    real_fsync = os.fsync
    state = {"failed": False}

    def flaky(fd: int) -> None:
        is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
        if is_dir and (always_fail or not state["failed"]):
            state["failed"] = True
            raise OSError("injected directory fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", flaky)


def _no_hidden_temps(store: CredentialStore) -> set[str]:
    return {entry for entry in _entries(store) if not entry.startswith(".cred-")}


def test_put_recovers_when_post_replace_dir_fsync_fails_once(tmp_path, monkeypatch) -> None:
    """put：后替换目录 fsync 单次失败 → 移除新目标，无临时/备份残留。"""
    store = _store(tmp_path)
    _patch_dir_fsync(monkeypatch, always_fail=False)
    with pytest.raises(CommerceOpsError) as exc:
        store.put("cred_1", _ai())
    assert exc.value.public_code == "internal_error"
    assert _entries(store) == set()  # 新目标已移除
    assert store.read("cred_1") is None


def test_rotate_recovers_when_post_replace_dir_fsync_fails_once(tmp_path, monkeypatch) -> None:
    """rotate：后替换目录 fsync 单次失败 → 用同目录备份原子恢复旧内容。"""
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    raw_old = Path(os.path.join(_creds(store), "cred_1.json")).read_bytes()
    _patch_dir_fsync(monkeypatch, always_fail=False)
    with pytest.raises(CommerceOpsError) as exc:
        store.rotate("cred_1", AICredential(api_key="sk-other"))
    assert exc.value.public_code == "internal_error"
    assert Path(os.path.join(_creds(store), "cred_1.json")).read_bytes() == raw_old
    assert _no_hidden_temps(store) == {"cred_1.json"} and _entries(store) == {"cred_1.json"}
    assert store.read("cred_1") == _ai()


@pytest.mark.parametrize("operation", ["put", "rotate"])
def test_recovery_failure_reports_outcome_unknown(
    tmp_path, monkeypatch, operation: str
) -> None:
    """恢复本身失败（目录 fsync 持续失败）→ stable outcome_unknown，不声称保留旧值。"""
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    raw_old = Path(os.path.join(_creds(store), "cred_1.json")).read_bytes()
    _patch_dir_fsync(monkeypatch, always_fail=True)
    with pytest.raises(CommerceOpsError) as exc:
        if operation == "put":
            store.put("cred_2", _ai())
        else:
            store.rotate("cred_1", AICredential(api_key="sk-other"))
    assert exc.value.public_code == "internal_error"
    assert exc.value.details.get("reason") == "outcome_unknown"
    assert "outcome" in str(exc.value) and "outcome_unknown" not in str(exc.value)
    # 清理尽力而为：无隐藏临时/备份残留
    if operation == "put":
        assert _entries(store) == {"cred_1.json"}
    else:
        # 确定性实现已把备份原子换回：内容为旧值且目录无残留
        assert _no_hidden_temps(store) == {"cred_1.json"}
        assert Path(os.path.join(_creds(store), "cred_1.json")).read_bytes() == raw_old


def test_symlink_and_overwide_file_targets_fail_closed(tmp_path) -> None:
    store = _store(tmp_path)
    victim = tmp_path / "victim.json"
    victim.write_text("precious")
    os.symlink(str(victim), os.path.join(_creds(store), "cred_1.json"))
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    assert _reason(exc.value) == "unsafe_symlink"
    with pytest.raises(ConfigurationError) as exc:
        store.put("cred_1", _ai())
    assert _reason(exc.value) == "unsafe_symlink"
    assert victim.read_text() == "precious"  # 链接目标未被写入
    os.unlink(os.path.join(_creds(store), "cred_1.json"))
    store.put("cred_1", _ai())
    os.chmod(os.path.join(_creds(store), "cred_1.json"), 0o644)
    with pytest.raises(ConfigurationError) as exc:
        store.read("cred_1")
    assert _reason(exc.value) == "unsafe_permissions"


def test_three_kinds_round_trip_and_siblings_untouched(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ai_1", _ai())
    store.put("ml_1", _mercado())
    store.put("pa_1", _paris())
    raw_ai = Path(os.path.join(_creds(store), "ai_1.json")).read_bytes()
    store.rotate("pa_1", _paris(pim_bff_api_key=FAKE_PARIS_PIM))
    assert store.read("ai_1") == _ai() and Path(os.path.join(_creds(store), "ai_1.json")).read_bytes() == raw_ai
    assert store.read("pa_1") == _paris(pim_bff_api_key=FAKE_PARIS_PIM)
    assert store.read("ml_1") == _mercado()


# ---------------------------------------------------------------------------
# 6) inspect：合同 metadata（指纹/存在性/kind/schema/权限状态/更新时间）
# ---------------------------------------------------------------------------


def _fingerprint(ref: str) -> str:
    return hashlib.sha256(ref.encode("utf-8")).hexdigest()[:16]


def test_inspect_returns_contract_metadata(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_1", _mercado(refresh_token=FAKE_ML_REFRESH))
    meta = store.inspect("ml_1")
    assert isinstance(meta, CredentialMetadata)
    assert meta.exists is True
    assert meta.ref_fingerprint == _fingerprint("ml_1") == store.inspect("ml_1").ref_fingerprint
    assert len(meta.ref_fingerprint) == 16
    assert meta.kind is CredentialKind.MERCADO_LIBRE_OAUTH
    assert meta.schema_version == 1 and meta.schema == 1
    assert meta.permission_status is CredentialPermissionStatus.OK
    assert meta.updated_at is not None and meta.updated_at.tzinfo is not None
    # 指纹确定性 & 可区分
    assert store.inspect("other").ref_fingerprint != meta.ref_fingerprint
    # 不返回原 ref/路径/secret
    text = repr(meta)
    for forbidden in ("ml_1", FAKE_ML_ACCESS, FAKE_ML_REFRESH, store._secrets_root):
        assert forbidden not in text


def test_inspect_missing_uninitialized_and_dir_unsafe(tmp_path) -> None:
    store = _store(tmp_path)
    meta = store.inspect("never_stored")
    assert meta.exists is False and meta.ref_fingerprint == _fingerprint("never_stored")
    assert meta.kind is None and meta.schema_version is None and meta.updated_at is None
    assert meta.permission_status is CredentialPermissionStatus.OK
    fresh = CredentialStore(_secrets_root(tmp_path, name="fresh"))
    meta = fresh.inspect("x")
    assert meta.exists is False and meta.permission_status is CredentialPermissionStatus.NOT_INITIALIZED
    os.chmod(_creds(store), 0o755)
    meta = store.inspect("never_stored")
    assert meta.exists is False and meta.permission_status is CredentialPermissionStatus.UNSAFE_PERMISSIONS


def test_inspect_reports_file_permission_corruption_symlink(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ok_1", _ai())
    # 文件权限过宽：仍解析出 kind/schema，但权限状态暴露问题
    os.chmod(os.path.join(_creds(store), "ok_1.json"), 0o644)
    meta = store.inspect("ok_1")
    assert meta.exists is True and meta.permission_status is CredentialPermissionStatus.UNSAFE_PERMISSIONS
    assert meta.kind is CredentialKind.AI_API_KEY and meta.schema_version == 1
    os.chmod(os.path.join(_creds(store), "ok_1.json"), 0o600)
    # 损坏内容：exists/updated 保留，kind/schema 为 None
    _write_raw(store, "bad_1", b"{oops")
    meta = store.inspect("bad_1")
    assert meta.exists is True and meta.kind is None and meta.schema_version is None
    assert meta.permission_status is CredentialPermissionStatus.OK
    assert meta.updated_at is not None
    # 过大：kind 未知但存在性与权限状态明确
    _write_raw(store, "big_1", b"x" * (64 * 1024 + 1))
    meta = store.inspect("big_1")
    assert meta.exists is True and meta.kind is None and meta.permission_status is CredentialPermissionStatus.OK
    # 文件是符号链接
    os.unlink(os.path.join(_creds(store), "big_1.json"))
    victim = tmp_path / "v.json"
    victim.write_text("x")
    os.symlink(str(victim), os.path.join(_creds(store), "ln_1.json"))
    meta = store.inspect("ln_1")
    assert meta.exists is True and meta.permission_status is CredentialPermissionStatus.UNSAFE_SYMLINK


def test_inspect_tracks_rotation_time(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("cred_1", _ai())
    first = store.inspect("cred_1").updated_at
    store.rotate("cred_1", AICredential(api_key="sk-rotated"))
    assert store.inspect("cred_1").updated_at >= first


# ---------------------------------------------------------------------------
# 7) repr / DTO 构造校验 / 越界收尾
# ---------------------------------------------------------------------------


def test_reprs_and_metadata_never_leak_secret_or_path(tmp_path) -> None:
    ai = AICredential(api_key=FAKE_AI)
    ml = _mercado(refresh_token=FAKE_ML_REFRESH, client_id=FAKE_ML_CLIENT_ID, client_secret=FAKE_ML_CLIENT_SECRET)
    pa = _paris(pim_bff_api_key=FAKE_PARIS_PIM)
    assert repr(ai) == "AICredential()"
    assert FAKE_AI not in repr(ai)
    for secret in (FAKE_ML_ACCESS, FAKE_ML_REFRESH, FAKE_ML_CLIENT_ID, FAKE_ML_CLIENT_SECRET):
        assert secret not in repr(ml)
    assert FAKE_PARIS_PUBLIC not in repr(pa) and FAKE_PARIS_PIM not in repr(pa)
    root = _secrets_root(tmp_path)
    store = CredentialStore(root)
    assert root not in repr(store) and repr(store) == "CredentialStore()"
    resolver = FileCredentialResolver(_store_root(_secrets_root(tmp_path, name="sr2")))
    assert root not in repr(resolver) and repr(resolver) == "FileCredentialResolver()"


def test_constructor_rejects_malformed_values_and_foreign_objects(tmp_path) -> None:
    with pytest.raises(InvalidArgumentError):
        AICredential(api_key="")
    with pytest.raises(InvalidArgumentError):
        AICredential(api_key="has space")
    with pytest.raises(InvalidArgumentError):
        MercadoToken(access_token="")
    with pytest.raises(InvalidArgumentError):
        MercadoToken(access_token="at", refresh_token=7)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        MercadoToken(access_token="at", expires_at=_dt.datetime(2026, 1, 1))  # naive
    with pytest.raises(InvalidArgumentError):
        ParisCredential(public_api_key="")
    store = _store(tmp_path)
    with pytest.raises(TypeError):
        store.put("x", object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        FileCredentialResolver(object())  # type: ignore[arg-type]
