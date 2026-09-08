"""credential put/rotate/inspect CLI 子树定向测试（test_cli_credential，S7-01c2）。

覆盖（真实 tmp_path 假凭证目录 + fake 授权/stdin/Store 包装；**不读取真实
secrets/环境变量/正式运行态**、不修改 main.py/credential store）：

- 参数合同：三个叶子都只接受位置参数 REF；put/rotate 不接受任何
  secret/body/file 命令行参数（多给即用法错误 2）；未知 ACTION/缺参 → 用法
  错误 2；无 ACTION 输出子树帮助并成功（0）。
- 授权先于一切：每个叶子最先调用注入的 ``require_system_operator``；未授权
  退出 3 且**不读取 stdin、不初始化目录、不访问 Store**。
- ref 语法预检：put/rotate 在授权后先经 ``CredentialStore.inspect(ref)`` 做只读
  语法预检（不复制 regex）；非法 ref 立即失败（退出 1），**不读 stdin、不
  initialize、不创建 credentials 目录**。
- 正文纪律：put/rotate 只经注入的有界 stdin reader 读取；空输入、超限
  （>64 KiB）、非 bytes、损坏/未知/重复字段、schema/kind 漂移全部复用
  ``parse_document`` 严格校验 → 退出 1，正文/未知键/secret 不回显，不产生
  Store 副作用。
- 成功输出白名单：put/rotate/inspect 成功 stdout 都只有单行 canonical JSON
  metadata，字段恰为 ref_fingerprint/exists/kind/schema_version/
  permission_status/updated_at；原 ref/路径/secret 绝不输出。
- 写语义委托：put 显式 initialize + ``CredentialStore.put``（同内容幂等、异
  内容 conflict 保留旧值）；rotate 只调用 ``CredentialStore.rotate``（不
  initialize；缺失 not_found；未初始化 not_initialized → 配置错误 3）；
  inspect 只读（不 initialize、不读 stdin）。
- build_default_context：构造 ``DataPaths`` 做根边界校验后**传词法
  secrets_root**（保留配置路径 symlink，使 Store 链 fail-closed 可见可执行），
  绝不传 realpath 解析结果。
- 错误映射：配置类 3 / 运行态 1 / 用法 2；未知异常只输出固定安全文案。
- registrar 接线：``credential_command`` 返回冻结 ``Command`` 可直接注册进
  main Registrar 并经 ``main`` 正常分派；导入零 env/文件/网络副作用。

本文件只用 tmp_path 与标准库；测试例外仅限 tmp_path 下测试自建假凭证。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.cli.credential import (
    CredentialCommandContext,
    build_default_context,
    build_parser,
    credential_command,
    metadata_to_public,
    read_stdin_bounded,
    run,
)
from commerce_ops.cli.main import main as cli_main
from commerce_ops.infrastructure.credentials import (
    CREDENTIAL_SCHEMA_VERSION,
    MAX_CREDENTIAL_FILE_BYTES,
    AICredential,
    CredentialKind,
    CredentialMetadata,
    CredentialPermissionStatus,
    CredentialSecurityProfile,
    CredentialStore,
    MercadoToken,
    ServiceCredentialReader,
    private_owner_profile,
    service_group_profile,
)

# 测试自建假凭证值（合成，非真实 secret）
FAKE_AI_A = "sk-test-cli-credential-aaaa"
FAKE_AI_B = "sk-test-cli-credential-bbbb"
FAKE_ML_ACCESS = "APP_USR-test-cli-access-token"
REF_A = "ai-main"
REF_B = "ml-marketplace"
SECRET_FIELD = "hack"
SECRET_VALUE = "zzz-top-secret-value"


def _metadata_output_fields() -> set[str]:
    return {
        "ref_fingerprint",
        "exists",
        "kind",
        "schema_version",
        "permission_status",
        "updated_at",
    }


# ---------------------------------------------------------------------------
# helpers / fakes
# ---------------------------------------------------------------------------


def _ai_doc(secret: str = FAKE_AI_A) -> bytes:
    return json.dumps(
        {
            "schema_version": CREDENTIAL_SCHEMA_VERSION,
            "kind": CredentialKind.AI_API_KEY.value,
            "secret": {"api_key": secret},
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _ml_doc(secret: str = FAKE_ML_ACCESS) -> bytes:
    return json.dumps(
        {
            "schema_version": CREDENTIAL_SCHEMA_VERSION,
            "kind": CredentialKind.MERCADO_LIBRE_OAUTH.value,
            "secret": {"access_token": secret},
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


class FakeAuthorization:
    """注入的 OS 用户/root 门禁 fake：默认放行；可注入拒绝。"""

    def __init__(self, *, denied: bool = False) -> None:
        self.denied = denied
        self.checks = 0

    def require_system_operator(self) -> None:
        self.checks += 1
        if self.denied:
            raise ConfigurationError(
                "this operation must be run by an authorized OS user",
                details={"reason": "os_user_not_authorized"},
            )


class FakeStdinReader:
    """注入的有界 stdin reader fake：记录调用次数；可注入返回内容/异常。"""

    def __init__(self, payload: object = _ai_doc(), *, raise_error: BaseException | None = None) -> None:
        self.payload = payload
        self.raise_error = raise_error
        self.calls = 0

    def __call__(self) -> bytes:
        self.calls += 1
        if self.raise_error is not None:
            raise self.raise_error
        return self.payload  # type: ignore[return-value]


class RecordingStore:
    """包装真实 ``CredentialStore`` 并记录调用（供授权/副作用断言）。"""

    def __init__(
        self,
        secrets_root: str,
        *,
        fail_inspect: BaseException | None = None,
        profile: object = None,
    ) -> None:
        self.inner = (
            CredentialStore(secrets_root)
            if profile is None
            else CredentialStore(secrets_root, profile=profile)  # type: ignore[arg-type]
        )
        self.calls: list[str] = []
        self.fail_inspect = fail_inspect

    def initialize(self) -> None:
        self.calls.append("initialize")
        return self.inner.initialize()

    def put(self, ref: str, credential: object) -> None:
        self.calls.append("put")
        return self.inner.put(ref, credential)

    def rotate(self, ref: str, credential: object) -> None:
        self.calls.append("rotate")
        return self.inner.rotate(ref, credential)

    def inspect(self, ref: str) -> CredentialMetadata:
        self.calls.append("inspect")
        if self.fail_inspect is not None:
            raise self.fail_inspect
        return self.inner.inspect(ref)

    def read(self, ref: str) -> object:
        return self.inner.read(ref)

    @property
    def credentials_dir(self) -> str:
        return os.path.join(self.inner._secrets_root, "credentials")


def _env(tmp_path: Path) -> RecordingStore:
    root = tmp_path / "secrets"
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return RecordingStore(str(root))


def make_context(
    store: RecordingStore,
    *,
    authorization: FakeAuthorization | None = None,
    stdin_reader: FakeStdinReader | None = None,
) -> CredentialCommandContext:
    return CredentialCommandContext(
        store=store,
        authorization=authorization if authorization is not None else FakeAuthorization(),
        stdin_reader=stdin_reader if stdin_reader is not None else FakeStdinReader(),
    )


def _stdout_json(capsys) -> dict:  # type: ignore[no-untyped-def]
    return json.loads(capsys.readouterr().out.strip())


def _assert_metadata_whitelist(payload: dict) -> None:  # type: ignore[no-untyped-def]
    assert set(payload) == _metadata_output_fields()
    assert isinstance(payload["ref_fingerprint"], str) and payload["ref_fingerprint"]
    assert isinstance(payload["exists"], bool)
    assert payload["schema_version"] in (None, CREDENTIAL_SCHEMA_VERSION)
    assert payload["permission_status"] in {
        status.value for status in CredentialPermissionStatus
    }
    if payload["updated_at"] is not None:
        parsed = _dt.datetime.fromisoformat(payload["updated_at"])
        assert parsed.tzinfo is not None


def _captured(capsys) -> str:  # type: ignore[no-untyped-def]
    captured = capsys.readouterr()
    return captured.out + captured.err


# ---------------------------------------------------------------------------
# 解析 / 用法（退出 2 或 0）
# ---------------------------------------------------------------------------


def test_no_action_prints_help_and_exits_zero(tmp_path, capsys) -> None:
    assert run([], context=make_context(_env(tmp_path))) == 0
    out = capsys.readouterr().out
    assert "credential" in out
    assert "put" in out and "rotate" in out and "inspect" in out


def test_leaf_help_and_usage_errors_exit_2(tmp_path, capsys) -> None:
    ctx = make_context(_env(tmp_path))
    assert run(["bogus", REF_A], context=ctx) == 2  # 未知 ACTION
    assert run(["put"], context=ctx) == 2  # 缺 REF
    assert run(["rotate"], context=ctx) == 2
    assert run(["inspect"], context=ctx) == 2
    assert run(["put", REF_A, "--secret", "x"], context=ctx) == 2  # 不接受 secret 参数
    assert run(["put", REF_A, "--file", "/tmp/x"], context=ctx) == 2  # 不接受 file 参数
    assert run(["rotate", REF_A, "--body", "{}"], context=ctx) == 2
    capsys.readouterr()
    # 每个叶子的 -h 输出到 stdout 并成功
    for action in ("put", "rotate", "inspect"):
        assert run([action, "-h"], context=ctx) == 0
        assert "REF" in capsys.readouterr().out


def test_build_parser_root_help(tmp_path) -> None:
    parser = build_parser()
    assert parser.prog == "commerce-ops credential"


# ---------------------------------------------------------------------------
# 授权先于 stdin / 初始化 / Store
# ---------------------------------------------------------------------------


def test_denied_put_never_reads_stdin_initializes_or_touches_store(
    tmp_path, capsys
) -> None:
    env = _env(tmp_path)
    authorization = FakeAuthorization(denied=True)
    reader = FakeStdinReader()
    ctx = make_context(env, authorization=authorization, stdin_reader=reader)
    code = run(["put", REF_A], context=ctx)
    assert code == 3
    assert authorization.checks == 1
    assert reader.calls == 0  # 未授权不读取 stdin
    assert env.calls == []  # 未访问 Store（不 initialize/不 put/inspect）
    assert not os.path.exists(env.credentials_dir)  # 未初始化目录
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "authorized" in captured.err


def test_denied_rotate_and_inspect_never_touch_store(
    tmp_path, capsys
) -> None:
    env = _env(tmp_path)
    authorization = FakeAuthorization(denied=True)
    ctx = make_context(env, authorization=authorization)
    assert run(["rotate", REF_A], context=ctx) == 3
    assert run(["inspect", REF_A], context=ctx) == 3
    assert authorization.checks == 2
    assert env.calls == []
    assert not os.path.exists(env.credentials_dir)
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err


def test_authorization_checked_first_on_all_leaves(tmp_path) -> None:
    env = _env(tmp_path)
    authorization = FakeAuthorization()
    ctx = make_context(env, authorization=authorization, stdin_reader=FakeStdinReader(_ai_doc()))
    assert run(["put", REF_A], context=ctx) == 0
    assert run(["rotate", REF_A], context=ctx) == 0
    assert run(["inspect", REF_A], context=ctx) == 0
    assert authorization.checks == 3


# ---------------------------------------------------------------------------
# put
# ---------------------------------------------------------------------------


def test_put_success_outputs_only_metadata(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    ctx = make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_A)))
    code = run(["put", REF_A], context=ctx)
    assert code == 0
    payload = _stdout_json(capsys)
    _assert_metadata_whitelist(payload)
    assert payload["exists"] is True
    assert payload["kind"] == CredentialKind.AI_API_KEY.value
    assert payload["schema_version"] == CREDENTIAL_SCHEMA_VERSION
    assert payload["permission_status"] == CredentialPermissionStatus.OK.value
    assert payload["ref_fingerprint"] == hashlib.sha256(REF_A.encode()).hexdigest()[:16]
    # 落盘的是可读回的真实凭证；目录被 put 显式初始化
    stored = env.read(REF_A)
    assert isinstance(stored, AICredential)
    assert stored.api_key == FAKE_AI_A
    assert os.path.isdir(env.credentials_dir)
    # 原 ref / secret 绝不进入 stdout/stderr
    captured = _captured(capsys)
    assert REF_A not in captured
    assert FAKE_AI_A not in captured


def test_put_is_idempotent_for_same_content(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    ctx = make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_A)))
    assert run(["put", REF_A], context=ctx) == 0
    capsys.readouterr()
    assert run(["put", REF_A], context=ctx) == 0  # 同内容幂等成功
    second = _stdout_json(capsys)
    _assert_metadata_whitelist(second)
    assert second["exists"] is True
    entries = os.listdir(env.credentials_dir)
    assert entries == [f"{REF_A}.json"]
    stored = env.read(REF_A)
    assert isinstance(stored, AICredential) and stored.api_key == FAKE_AI_A


def test_put_conflict_keeps_old_value(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    ctx = make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_A)))
    assert run(["put", REF_A], context=ctx) == 0
    capsys.readouterr()
    assert run(["put", REF_A], context=make_context(
        env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_B))) ) == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert FAKE_AI_B not in captured.err  # 新 secret 不回显
    stored = env.read(REF_A)
    assert isinstance(stored, AICredential) and stored.api_key == FAKE_AI_A  # 旧值保留
    assert len(os.listdir(env.credentials_dir)) == 1


def test_put_supports_each_kind_via_document(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    assert run(
        ["put", REF_B],
        context=make_context(env, stdin_reader=FakeStdinReader(_ml_doc())),
    ) == 0
    payload = _stdout_json(capsys)
    assert payload["kind"] == CredentialKind.MERCADO_LIBRE_OAUTH.value
    stored = env.read(REF_B)
    assert isinstance(stored, MercadoToken)
    assert stored.access_token == FAKE_ML_ACCESS


def test_put_invalid_ref_fails_before_stdin_initialize_or_directory(
    tmp_path, capsys
) -> None:
    """非法 ref：授权后只做只读语法预检即失败——不读 stdin、不 initialize、
    不创建 credentials 目录；错误不回显 ref。"""
    env = _env(tmp_path)
    reader = FakeStdinReader(_ai_doc())
    ctx = make_context(env, stdin_reader=reader)
    assert run(["put", "bad ref/../x"], context=ctx) == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "bad ref/../x" not in captured.err
    assert reader.calls == 0  # 不读 stdin
    assert env.calls == ["inspect"]  # 只做只读 ref 语法预检（Store 公共面）
    assert not os.path.exists(env.credentials_dir)  # 未 initialize / 未创建目录


def test_rotate_invalid_ref_fails_before_stdin(tmp_path, capsys) -> None:
    """rotate 非法 ref：同样授权后立即失败，不读 stdin、不 initialize。"""
    env = _env(tmp_path)
    reader = FakeStdinReader(_ai_doc())
    ctx = make_context(env, stdin_reader=reader)
    assert run(["rotate", "bad ref/../x"], context=ctx) == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert reader.calls == 0
    assert env.calls == ["inspect"]
    assert not os.path.exists(env.credentials_dir)


# ---------------------------------------------------------------------------
# 正文校验（复用 parse_document；无 Store 副作用；不回显正文）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label,payload",
    [
        ("empty", b""),
        ("corrupt_json", b"{not json"),
        ("oversize", b"x" * (MAX_CREDENTIAL_FILE_BYTES + 1)),
        ("duplicate_keys", b'{"schema_version":1,"kind":"ai_api_key",'
         b'"kind":"ai_api_key","secret":{"api_key":"sk-dup"}}'),
        ("unknown_nested", json.dumps(
            {"schema_version": CREDENTIAL_SCHEMA_VERSION,
             "kind": "ai_api_key",
             "secret": {"api_key": "sk-good", SECRET_FIELD: SECRET_VALUE}},
            separators=(",", ":")).encode()),
        ("kind_drift", json.dumps(
            {"schema_version": CREDENTIAL_SCHEMA_VERSION,
             "kind": "telepathy",
             "secret": {"api_key": "sk-good"}},
            separators=(",", ":")).encode()),
        ("schema_drift", json.dumps(
            {"schema_version": 99, "kind": "ai_api_key",
             "secret": {"api_key": "sk-good"}},
            separators=(",", ":")).encode()),
    ],
)
def test_put_rejects_invalid_documents_without_echo_or_side_effects(
    tmp_path, capsys, label: str, payload: bytes
) -> None:
    env = _env(tmp_path)
    code = run(
        ["put", REF_A],
        context=make_context(env, stdin_reader=FakeStdinReader(payload)),
    )
    assert code == 1, label
    assert env.calls == ["inspect"], label  # 只做只读 ref 预检；正文校验失败在 initialize/put 之前
    assert not os.path.exists(env.credentials_dir), label
    captured = capsys.readouterr()
    assert captured.out == "", label
    assert "Traceback" not in captured.err, label
    assert SECRET_VALUE not in captured.err, label  # 未知键值不回显
    assert SECRET_FIELD not in captured.err, label  # 未知键名不回显
    assert label not in captured.err, label


def test_put_rejects_non_bytes_stdin(tmp_path, capsys) -> None:
    for index, bad in enumerate((None, "text-not-bytes", 123)):
        env = _env(tmp_path / f"case-{index}")
        code = run(
            ["put", REF_A],
            context=make_context(env, stdin_reader=FakeStdinReader(bad)),
        )
        assert code == 1
        assert env.calls == ["inspect"]  # 只做只读 ref 预检；正文非 bytes 在 initialize 前失败
        captured = capsys.readouterr()
        assert "Traceback" not in captured.err
        assert "text-not-bytes" not in captured.err


# ---------------------------------------------------------------------------
# rotate
# ---------------------------------------------------------------------------


def test_rotate_success_replaces_secret_and_outputs_metadata(
    tmp_path, capsys
) -> None:
    env = _env(tmp_path)
    assert run(
        ["put", REF_A],
        context=make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_A))),
    ) == 0
    capsys.readouterr()
    env.calls.clear()
    code = run(
        ["rotate", REF_A],
        context=make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_B))),
    )
    assert code == 0
    payload = _stdout_json(capsys)
    _assert_metadata_whitelist(payload)
    assert payload["exists"] is True
    assert payload["kind"] == CredentialKind.AI_API_KEY.value
    stored = env.read(REF_A)
    assert isinstance(stored, AICredential) and stored.api_key == FAKE_AI_B
    # rotate 不自行 initialize：调用序列 = 只读 ref 预检 → rotate → 成功后 inspect
    assert env.calls == ["inspect", "rotate", "inspect"]
    captured = _captured(capsys)
    assert REF_A not in captured
    assert FAKE_AI_B not in captured


def test_rotate_missing_is_not_found(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    # 先 put 使目录就绪，再 rotate 一个不存在的 ref
    assert run(
        ["put", REF_A],
        context=make_context(env, stdin_reader=FakeStdinReader(_ai_doc())),
    ) == 0
    capsys.readouterr()
    code = run(
        ["rotate", "no-such-ref"],
        context=make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_B))),
    )
    assert code == 1
    captured = capsys.readouterr()
    assert "no credential exists" in captured.err
    assert "Traceback" not in captured.err
    assert FAKE_AI_B not in captured.err
    stored = env.read(REF_A)
    assert isinstance(stored, AICredential) and stored.api_key == FAKE_AI_A


def test_rotate_on_uninitialized_store_is_configuration_error(
    tmp_path, capsys
) -> None:
    env = _env(tmp_path)  # 未 initialize
    code = run(
        ["rotate", REF_A],
        context=make_context(env, stdin_reader=FakeStdinReader(_ai_doc())),
    )
    assert code == 3  # 配置错误（store 未初始化，rotate 不自行 initialize）
    assert env.calls == ["inspect", "rotate"]  # 只读 ref 预检通过后才到 rotate 报错
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err


def test_rotate_with_invalid_document_leaves_file_untouched(
    tmp_path, capsys
) -> None:
    env = _env(tmp_path)
    assert run(
        ["put", REF_A],
        context=make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_A))),
    ) == 0
    capsys.readouterr()
    code = run(
        ["rotate", REF_A],
        context=make_context(env, stdin_reader=FakeStdinReader(b"corrupt{")),
    )
    assert code == 1
    stored = env.read(REF_A)
    assert isinstance(stored, AICredential) and stored.api_key == FAKE_AI_A
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# inspect（只读：不 initialize / 不读 stdin）
# ---------------------------------------------------------------------------


def test_inspect_readonly_never_reads_stdin_or_initializes(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    env.initialize()  # 先就绪目录（只读检查本身不 initialize；见下一条用例）
    env.calls.clear()
    reader = FakeStdinReader()
    code = run(
        ["inspect", "ghost-ref"],
        context=make_context(env, stdin_reader=reader),
    )
    assert code == 0
    assert reader.calls == 0  # inspect 不读 stdin
    assert env.calls == ["inspect"]  # 只调用 inspect；不 initialize
    payload = _stdout_json(capsys)
    _assert_metadata_whitelist(payload)
    assert payload["exists"] is False
    assert payload["kind"] is None
    assert payload["schema_version"] is None
    assert payload["updated_at"] is None
    assert payload["permission_status"] == CredentialPermissionStatus.OK.value
    assert payload["ref_fingerprint"] == hashlib.sha256(b"ghost-ref").hexdigest()[:16]


def test_inspect_uninitialized_store_is_readonly_fact(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    code = run(["inspect", "x"], context=make_context(env))
    assert code == 0
    payload = _stdout_json(capsys)
    assert payload["exists"] is False
    assert payload["permission_status"] == CredentialPermissionStatus.NOT_INITIALIZED.value
    assert env.calls == ["inspect"]
    assert not os.path.exists(env.credentials_dir)


def test_inspect_reflects_put_state_and_kind(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    assert run(
        ["put", REF_B],
        context=make_context(env, stdin_reader=FakeStdinReader(_ml_doc())),
    ) == 0
    capsys.readouterr()
    code = run(["inspect", REF_B], context=make_context(env))
    assert code == 0
    payload = _stdout_json(capsys)
    assert payload["exists"] is True
    assert payload["kind"] == CredentialKind.MERCADO_LIBRE_OAUTH.value
    assert payload["schema_version"] == CREDENTIAL_SCHEMA_VERSION
    assert payload["permission_status"] == CredentialPermissionStatus.OK.value
    assert payload["updated_at"] is not None
    captured = _captured(capsys)
    assert REF_B not in captured
    assert FAKE_ML_ACCESS not in captured


# ---------------------------------------------------------------------------
# 安全错误面（未知异常固定文案 / 受控脱敏）
# ---------------------------------------------------------------------------


def test_unknown_exception_prints_only_fixed_safe_text(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    env.fail_inspect = RuntimeError("boom-internal-secret-path")
    code = run(["inspect", REF_A], context=make_context(env))
    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == "发生未预期的内部错误。"
    assert "boom-internal-secret-path" not in captured.err
    assert "Traceback" not in captured.err


def test_stdin_reader_failure_is_safe(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    reader = FakeStdinReader(raise_error=OSError("broken pipe"))
    code = run(
        ["put", REF_A],
        context=make_context(env, stdin_reader=reader),
    )
    assert code == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == "发生未预期的内部错误。"
    assert "broken pipe" not in captured.err


# ---------------------------------------------------------------------------
# metadata_to_public / 默认 stdin reader 边界
# ---------------------------------------------------------------------------


def test_metadata_to_public_field_whitelist_and_iso_datetime() -> None:
    when = _dt.datetime(2026, 9, 8, 12, 30, 0, tzinfo=_dt.timezone.utc)
    meta = CredentialMetadata(
        ref_fingerprint="abc123",
        exists=True,
        kind=CredentialKind.PARIS_API,
        schema_version=CREDENTIAL_SCHEMA_VERSION,
        permission_status=CredentialPermissionStatus.OK,
        updated_at=when,
    )
    public = metadata_to_public(meta)
    assert set(public) == _metadata_output_fields()
    assert public["kind"] == "paris_api"
    assert public["permission_status"] == "ok"
    assert _dt.datetime.fromisoformat(public["updated_at"]).tzinfo is not None  # type: ignore[arg-type]
    meta_none = CredentialMetadata(
        ref_fingerprint="abc123",
        exists=False,
        kind=None,
        schema_version=None,
        permission_status=CredentialPermissionStatus.NOT_INITIALIZED,
        updated_at=None,
    )
    assert metadata_to_public(meta_none)["kind"] is None
    assert metadata_to_public(meta_none)["updated_at"] is None


def test_default_stdin_reader_is_bounded_to_max_plus_one(monkeypatch) -> None:
    class FakeBuffer:
        def __init__(self, data: bytes) -> None:
            self.data = data
            self.requested: int | None = None

        def read(self, limit: int) -> bytes:
            self.requested = limit
            return self.data

    buffer = FakeBuffer(b"payload")
    monkeypatch.setattr(sys, "stdin", type("FakeStdin", (), {"buffer": buffer})())
    assert read_stdin_bounded() == b"payload"
    assert buffer.requested == MAX_CREDENTIAL_FILE_BYTES + 1


# ---------------------------------------------------------------------------
# registrar 接线（不修改 main.py；Command 可直接注册并分派）
# ---------------------------------------------------------------------------


def test_credential_command_wires_into_registrar(tmp_path, capsys) -> None:
    from commerce_ops.cli import Registrar

    env = _env(tmp_path)
    context = make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_A)))
    command = credential_command(context)
    assert command.name == "credential"
    registrar = Registrar()
    registrar.register(command)
    # 无 ACTION：子树帮助输出到 stdout 并成功
    assert cli_main(["credential"], registrar=registrar) == 0
    help_out = capsys.readouterr().out
    assert "put" in help_out and "rotate" in help_out and "inspect" in help_out
    # 经 main 正常分派 put / rotate / inspect
    assert cli_main(["credential", "put", REF_A], registrar=registrar) == 0
    put_payload = _stdout_json(capsys)
    _assert_metadata_whitelist(put_payload)
    assert put_payload["exists"] is True
    assert cli_main(
        ["credential", "rotate", REF_A],
        registrar=registrar,
    ) == 0
    assert _stdout_json(capsys)["exists"] is True
    assert cli_main(["credential", "inspect", REF_A], registrar=registrar) == 0
    assert _stdout_json(capsys)["kind"] == CredentialKind.AI_API_KEY.value
    stored = env.read(REF_A)
    assert isinstance(stored, AICredential) and stored.api_key == FAKE_AI_A


# ---------------------------------------------------------------------------
# 导入零副作用 / build_default_context 显式解析
# ---------------------------------------------------------------------------


def test_import_has_no_env_file_or_network_side_effect() -> None:
    """子进程内导入 commerce_ops.cli.credential：不改环境变量、不新增第三方/
    非标准库模块、不依赖数据根、不拉入 fastapi/web。"""
    code = (
        "import os, sys\n"
        "env_before = dict(os.environ)\n"
        "def third():\n"
        "    return {name for name in sys.modules\n"
        "            if not name.startswith('commerce_ops')\n"
        "            and name.split('.')[0] not in sys.stdlib_module_names\n"
        "            and not name.startswith('_')}\n"
        "third_before = third()\n"
        "import importlib\n"
        "module = importlib.import_module('commerce_ops.cli.credential')\n"
        "assert env_before == dict(os.environ), 'env changed on import'\n"
        "assert third() == third_before, 'unexpected third-party import'\n"
        "assert 'fastapi' not in sys.modules\n"
        "print('OK')\n"
    )
    env = dict(os.environ)
    env["COMMERCE_OPS_DATA_ROOT"] = "/tmp/sentinel-data"
    env["COMMERCE_OPS_SECRETS_ROOT"] = "/tmp/sentinel-secrets"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_build_default_context_preserves_lexical_symlink_secrets_root(
    tmp_path, capsys
) -> None:
    """返修回归：build_default_context 传**词法** secrets_root（symlink 组件保留），
    绝不传 realpath 解析结果——Store 的路径链 symlink fail-closed 必须可见可执行
    （inspect 报 unsafe_symlink、put 拒绝、目录不被创建）。"""
    from commerce_ops.config import RuntimeConfig

    data_root = str(tmp_path / "data")
    target = tmp_path / "real-secrets"
    target.mkdir()
    os.chmod(target, 0o700)
    link = tmp_path / "secrets-link"
    link.symlink_to(target.name, target_is_directory=True)
    lexical_secrets = str(link)
    config = RuntimeConfig(data_root=data_root, secrets_root=lexical_secrets)
    context = build_default_context(config=config)
    # 词法路径被保留（symlink 组件仍可见；realpath 会把 "secrets-link" 消除）
    assert context.store._secrets_root == os.path.normpath(lexical_secrets)
    # inspect：只读，symlink 可见 → unsafe_symlink 表达（不抛）
    meta = context.store.inspect("ref-a")
    assert meta.exists is False
    assert meta.permission_status is CredentialPermissionStatus.UNSAFE_SYMLINK
    assert not os.path.exists(context.store._credentials_root)
    # initialize fail-closed
    with pytest.raises(ConfigurationError) as err:
        context.store.initialize()
    assert err.value.details["reason"] == "unsafe_symlink"
    # CLI 面：inspect 输出 unsafe_symlink；put 在预检后 initialize fail-closed → 3
    cli_ctx = CredentialCommandContext(
        store=context.store,
        authorization=FakeAuthorization(),
        stdin_reader=FakeStdinReader(_ai_doc()),
    )
    assert run(["inspect", "ref-a"], context=cli_ctx) == 0
    payload = _stdout_json(capsys)
    assert payload["permission_status"] == CredentialPermissionStatus.UNSAFE_SYMLINK.value
    assert payload["exists"] is False
    assert run(["put", "ref-a"], context=cli_ctx) == 3
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert not os.path.exists(context.store._credentials_root)


def test_build_default_context_resolves_only_when_called(
    tmp_path, monkeypatch, capsys
) -> None:
    # 显式 config：不读环境变量，也不触碰文件系统（只做词法/realpath 解析）。
    from commerce_ops.config import RuntimeConfig

    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    data = str(tmp_path / "data")
    secrets = str(tmp_path / "secrets")
    config = RuntimeConfig(data_root=data, secrets_root=secrets)
    context = build_default_context(config=config)
    assert isinstance(context, CredentialCommandContext)
    assert isinstance(context.store, CredentialStore)
    assert callable(context.authorization.require_system_operator)
    assert callable(context.stdin_reader)
    # 纯解析过程不产生任何文件/输出
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert not os.path.exists(data) and not os.path.exists(secrets)
    # 缺环境变量且未给 config → 显式调用时报配置错误（缺两个变量）
    with pytest.raises(ConfigurationError):
        build_default_context()


# ---------------------------------------------------------------------------
# S7-01l：服务组模式（root:commerce-ops 矩阵）与管理/服务写读分离
# ---------------------------------------------------------------------------


def _service_group_secrets_root(tmp_path: Path) -> str:
    """0750 且组=当前进程主组的 secrets 根（测试以当前用户模拟部署管理员）。"""
    root = tmp_path / "secrets"
    root.mkdir(exist_ok=True)
    os.chmod(root, 0o750)
    if os.stat(root).st_gid != os.getgid():
        os.chown(root, -1, os.getgid())
    return str(root)


def _service_profile_for_tests() -> CredentialSecurityProfile:
    """等价矩阵注入：owner==当前 euid、组==当前 gid（模拟 root:commerce-ops）。"""
    return service_group_profile(owner_uid=os.geteuid(), group_gid=os.getgid())


def test_cli_put_under_service_group_mode_writes_matrix_files(
    tmp_path, capsys
) -> None:
    """CLI（管理员上下文）以服务组模式写：目录 0750、文件 0640、组==服务组 gid；
    rotate 保持矩阵；成功后服务只读 Reader 可解析、且无写入口。"""
    import stat as stat_module

    root = _service_group_secrets_root(tmp_path)
    env = RecordingStore(root, profile=_service_profile_for_tests())
    ctx = make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_A)))
    assert run(["put", REF_A], context=ctx) == 0
    payload = _stdout_json(capsys)
    assert payload["exists"] is True and payload["permission_status"] == "ok"
    creds = os.path.join(root, "credentials")
    info = os.stat(creds)
    assert stat_module.S_IMODE(info.st_mode) == 0o750
    assert info.st_uid == os.geteuid() and info.st_gid == os.getgid()
    file_info = os.stat(os.path.join(creds, f"{REF_A}.json"))
    assert stat_module.S_IMODE(file_info.st_mode) == 0o640
    assert file_info.st_gid == os.getgid()
    # rotate 后矩阵保持
    capsys.readouterr()
    assert run(
        ["rotate", REF_A],
        context=make_context(env, stdin_reader=FakeStdinReader(_ai_doc(FAKE_AI_B))),
    ) == 0
    file_info = os.stat(os.path.join(creds, f"{REF_A}.json"))
    assert stat_module.S_IMODE(file_info.st_mode) == 0o640
    assert file_info.st_gid == os.getgid()
    # 服务只读面（同一矩阵）可解析；写入口全部被拒
    reader = ServiceCredentialReader(root, profile=_service_profile_for_tests())
    assert reader.read(REF_A) == AICredential(api_key=FAKE_AI_B)
    for call in (lambda: reader.initialize(), lambda: reader.put(REF_A, _ai_doc())):
        with pytest.raises(TypeError):
            call()
    with pytest.raises(TypeError):
        reader.rotate(REF_A, object())  # type: ignore[arg-type]


def test_build_default_context_profile_selection(tmp_path, monkeypatch) -> None:
    """缺省安全模式选择（S7-01l）：非 root 或非冻结部署根 → 私有 0700/0600；
    root + 冻结部署凭证根 → 服务组 root:commerce-ops 矩阵；显式 store_profile 优先。"""
    from types import SimpleNamespace

    from commerce_ops.config import RuntimeConfig

    data = str(tmp_path / "data")
    tmp_secrets = str(tmp_path / "secrets")
    config = RuntimeConfig(data_root=data, secrets_root=tmp_secrets)
    # 非 root：严格私有（本测试环境 euid != 0）
    ctx = build_default_context(config=config)
    assert ctx.store._profile == private_owner_profile()
    # 显式注入优先（无论 euid）
    explicit = service_group_profile(owner_uid=1234, group_gid=4321)
    ctx = build_default_context(config=config, store_profile=explicit)
    assert ctx.store._profile == explicit
    # root + 非冻结部署根：仍私有（开发机 root 不静默切到服务组矩阵）
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    ctx = build_default_context(config=config)
    assert ctx.store._profile == private_owner_profile()
    # root + 冻结部署凭证根：服务组矩阵（组 gid 来自系统组数据库）
    import grp

    default_config = RuntimeConfig(data_root=data, secrets_root="/etc/commerce-ops-platform/secrets")
    monkeypatch.setattr(grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=4242))
    ctx = build_default_context(config=default_config)
    assert ctx.store._profile.group_gid == 4242
    assert ctx.store._profile.owner_uid == 0
    assert (ctx.store._profile.dir_mode, ctx.store._profile.file_mode) == (0o750, 0o640)
    # 服务组缺失：fail-closed（configuration_error / service_group_missing）
    def missing(_name: str) -> object:
        raise KeyError("no such group")

    monkeypatch.setattr(grp, "getgrnam", missing)
    with pytest.raises(ConfigurationError) as exc:
        build_default_context(config=default_config)
    assert exc.value.details.get("reason") == "service_group_missing"
    assert exc.value.public_code == "configuration_error"
    assert "/etc/commerce-ops-platform" not in str(exc.value)
