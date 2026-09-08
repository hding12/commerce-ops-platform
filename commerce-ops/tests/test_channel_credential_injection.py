"""Stage 7 组合根窄凭证注入适配测试（S7-01c4b）。

只使用 ``tmp_path`` 与测试自建假凭证；不读取真实 secrets / 环境变量 / 正式运行态，
不调用真实网络（渠道 HTTP 全部由 fake transport / 构造期零网络承担）。

覆盖（对应任务验收标准）：

- ``MercadoStringTokenProvider``：FileCredentialResolver → Mercado V2 string
  TokenProvider；每次 ``token_for`` 恰一次 resolver 调用、只返回
  ``MercadoToken.access_token`` 字符串；repr 固定安全。
- Mercado fail-closed：缺失 / kind 错配 / 损坏 / 明确过期均为稳定
  ``ConfigurationError``（不回显 ref/secret/路径）；经 ``MeliClient`` 集成证明失败
  在 **HTTP 之前**由既有 ``CredentialFailure`` 边界分类（零 transport 调用），
  成功路径 key 只在请求时进入 ``Authorization`` header。
- ``build_paris_session``：明确区分 ``public_api_key`` 与可选 ``pim_bff_api_key``，
  值只进入既有显式注入 client 构造（``PublicApiClient(base_url=..., api_key=...)``
  / ``PimBffClient(base_url=..., api_key=...)``），从不调用 legacy store/env 解析
  （monkeypatch 证实）；可选 PIM BFF 语义确定性、显式端点校验 fail-closed。
- 同一 ``FileCredentialResolver`` 可直接注入 ``OpenAICompatibleProvider`` 的
  CredentialResolver Port；fake transport 证明 key 只在请求时进入 Authorization
  header、公开错误/repr 无 secret/ref/path。
- 模块导入零 env / 文件 / 网络副作用（subprocess + 清空 env + 空 cwd 验证），
  顶层不导入任何渠道包。

Mercado/Paris 集成用例在渠道包不可导入时自动跳过（``importorskip``），不访问网络。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from commerce_ops.adapters.channel import MercadoStringTokenProvider, build_paris_session
from commerce_ops.application.ai import (
    AiCapability,
    AiRunRequest,
    ProfileSnapshot,
    ProviderCredentialError,
    ProviderKind,
)
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.ai import OpenAICompatibleProvider
from commerce_ops.infrastructure.credentials import (
    AICredential,
    CredentialStore,
    FileCredentialResolver,
    MercadoToken,
    ParisCredential,
)

# 测试自建假凭证值（合成，非真实 secret）
FAKE_AI = "sk-test-credential-injection-0001"
FAKE_ML_ACCESS = "APP_USR-test-credential-injection-token"
FAKE_ML_REFRESH = "TG-test-refresh-token"
FAKE_ML_CLIENT_ID = "test-client-id"
FAKE_ML_CLIENT_SECRET = "test-client-secret"
FAKE_PARIS_PUBLIC = "pk-test-paris-public-inj-0001"
FAKE_PARIS_PIM = "pk-test-paris-pim-inj-0001"

_FUTURE = _dt.datetime(2099, 1, 1, tzinfo=_dt.timezone.utc)
_PAST = _dt.datetime(2020, 1, 1, tzinfo=_dt.timezone.utc)

PUBLIC_BASE = "https://api.example.com/paris/v2"
BFF_BASE = "https://bff.example.com/api"


# ---------------------------------------------------------------------------
# helpers：临时 CredentialStore + 错误公开文本
# ---------------------------------------------------------------------------


def _secrets_root(tmp_path: Path) -> str:
    root = tmp_path / "secrets"
    root.mkdir()
    os.chmod(root, 0o700)
    return str(root)


def _store(tmp_path: Path) -> CredentialStore:
    store = CredentialStore(_secrets_root(tmp_path))
    store.initialize()
    return store


def _creds_dir(store: CredentialStore) -> str:
    return os.path.join(store._secrets_root, "credentials")


def _write_raw(store: CredentialStore, ref: str, content: bytes) -> Path:
    """直接写原始文档字节（测试损坏文档用；0600 且不初始化文档校验）。"""
    path = Path(_creds_dir(store)) / f"{ref}.json"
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
    return MercadoToken(**values)  # type: ignore[arg-type]


def _paris(**overrides: object) -> ParisCredential:
    values: dict[str, object] = {"public_api_key": FAKE_PARIS_PUBLIC}
    values.update(overrides)
    return ParisCredential(**values)  # type: ignore[arg-type]


def _resolver(store: CredentialStore) -> FileCredentialResolver:
    return FileCredentialResolver(store)


def _public(error: BaseException) -> str:
    parts = [str(error), repr(error)]
    public = error.to_public() if hasattr(error, "to_public") else {}
    parts.append(json.dumps(public, sort_keys=True))
    parts.append(json.dumps(dict(getattr(error, "details", {})), sort_keys=True))
    return "\n".join(parts)


def _reason(error: ConfigurationError) -> str:
    assert error.public_code == "configuration_error"
    return str(error.details.get("reason"))


class CountingTokenResolver:
    """包装真实 FileCredentialResolver，只统计 ``token_for`` 调用次数/ref。"""

    def __init__(self, resolver: FileCredentialResolver) -> None:
        self._resolver = resolver
        self.calls: list[str] = []

    def token_for(self, credential_ref: str) -> MercadoToken:
        self.calls.append(credential_ref)
        return self._resolver.token_for(credential_ref)


class CountingFileResolver(FileCredentialResolver):
    """FileCredentialResolver 子类：只统计 ``resolve`` 调用（仍可直注 Provider）。"""

    def __init__(self, store: CredentialStore) -> None:
        super().__init__(store)
        self.resolve_calls: list[str] = []

    def resolve(self, credential_ref: str) -> str:
        self.resolve_calls.append(credential_ref)
        return super().resolve(credential_ref)


# ---------------------------------------------------------------------------
# 1) Mercado string TokenProvider 包装器
# ---------------------------------------------------------------------------


def test_mercado_wrapper_returns_only_the_access_token_string(tmp_path) -> None:
    store = _store(tmp_path)
    store.put(
        "ml_main",
        _mercado(
            refresh_token=FAKE_ML_REFRESH,
            expires_at=_FUTURE,
            client_id=FAKE_ML_CLIENT_ID,
            client_secret=FAKE_ML_CLIENT_SECRET,
        ),
    )
    provider = MercadoStringTokenProvider(_resolver(store))
    token = provider.token_for("ml_main")
    assert isinstance(token, str)
    assert token == FAKE_ML_ACCESS
    # 只返回 access_token 字符串：refresh/client_id/client_secret 不返回
    assert token not in (FAKE_ML_REFRESH, FAKE_ML_CLIENT_ID, FAKE_ML_CLIENT_SECRET)


def test_mercado_wrapper_calls_resolver_exactly_once_even_on_failure(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_future", _mercado(expires_at=_FUTURE))
    store.put("ml_expired", _mercado(expires_at=_PAST))
    counting = CountingTokenResolver(_resolver(store))
    provider = MercadoStringTokenProvider(counting)
    assert provider.token_for("ml_future") == FAKE_ML_ACCESS
    assert counting.calls == ["ml_future"]
    # 失败路径也只调用一次（随后原样传播 resolver 的稳定 ConfigurationError）
    with pytest.raises(ConfigurationError) as exc:
        provider.token_for("ml_expired")
    assert _reason(exc.value) == "expired"
    assert counting.calls == ["ml_future", "ml_expired"]


def test_mercado_wrapper_fail_closed_matrix(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_future", _mercado(expires_at=_FUTURE))
    store.put("ml_expired", _mercado(expires_at=_PAST))
    store.put("ai_only", _ai())
    _write_raw(store, "corrupt", b'{"schema_version": 1, "kind": "mercado_libre_oauth", ')

    provider = MercadoStringTokenProvider(_resolver(store))
    cases = [
        ("never_stored", "missing"),
        ("ai_only", "kind_mismatch"),
        ("ml_expired", "expired"),
        ("corrupt", "invalid_json"),
    ]
    for ref, expected_reason in cases:
        with pytest.raises(ConfigurationError) as exc:
            provider.token_for(ref)
        assert _reason(exc.value) == expected_reason
        assert ref not in _public(exc.value)


def test_mercado_wrapper_rejects_unusable_provider_results(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_main", _mercado())

    class StringReturningResolver:
        """错误注入：误把 string TokenProvider 当 DTO resolver（双重包装）。"""

        def token_for(self, credential_ref: str) -> str:
            return "APP_USR-raw-string-shape"

    class NoneReturningResolver:
        def token_for(self, credential_ref: str) -> None:
            return None

    for resolver in (StringReturningResolver(), NoneReturningResolver()):
        provider = MercadoStringTokenProvider(resolver)
        with pytest.raises(ConfigurationError) as exc:
            provider.token_for("ml_main")
        # 固定安全错误：不回显解析器返回的任何值
        text = _public(exc.value)
        assert "APP_USR-raw-string-shape" not in text
        assert "ml_main" not in text

    class NoTokenForResolver:
        pass

    with pytest.raises(TypeError):
        MercadoStringTokenProvider(NoTokenForResolver())


def test_mercado_wrapper_repr_and_errors_never_leak_ref_secret_path(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_expired", _mercado(expires_at=_PAST))
    provider = MercadoStringTokenProvider(_resolver(store))
    assert repr(provider) == "MercadoStringTokenProvider()"
    errors: list[BaseException] = []
    for ref in ("ml_expired", "secret_ref_zz"):
        with pytest.raises(ConfigurationError) as exc:
            provider.token_for(ref)
        errors.append(exc.value)
    for error in errors:
        text = _public(error)
        for forbidden in ("secret_ref_zz", "ml_expired", FAKE_ML_ACCESS, store._secrets_root):
            assert forbidden not in text


def test_mercado_wrapper_composes_with_real_client_before_http(tmp_path) -> None:
    mercado_v2 = pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.client import MeliClient
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    store = _store(tmp_path)
    store.put("ml_future", _mercado(expires_at=_FUTURE))
    counting = CountingTokenResolver(_resolver(store))
    provider = MercadoStringTokenProvider(counting)
    transport = FakeHttpTransport(
        responses=[(200, {"content-type": "application/json"}, {"id": 1234, "nickname": "tienda"})]
    )
    client = MeliClient(transport=transport, token_provider=provider)  # type: ignore[arg-type]
    doc = client.get_current_user(credential_ref="ml_future")
    assert doc == {"id": 1234, "nickname": "tienda"}
    assert counting.calls == ["ml_future"]  # 恰好一次 resolver 调用
    assert len(transport.calls) == 1  # 恰好一次 HTTP
    headers = transport.calls[0]["headers"]
    assert headers["authorization"] == f"Bearer {FAKE_ML_ACCESS}"
    assert FAKE_ML_ACCESS not in repr(provider)


def test_mercado_wrapper_expired_is_classified_before_any_http(tmp_path) -> None:
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2 import CredentialFailure, CredentialFailureReason
    from mercado_ops.adapters.v2.client import MeliClient
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    store = _store(tmp_path)
    store.put("ml_expired", _mercado(expires_at=_PAST))
    provider = MercadoStringTokenProvider(_resolver(store))
    transport = FakeHttpTransport()
    client = MeliClient(transport=transport, token_provider=provider)  # type: ignore[arg-type]
    with pytest.raises(CredentialFailure) as exc:
        client.get_current_user(credential_ref="ml_expired")
    assert exc.value.reason is CredentialFailureReason.PROVIDER_ERROR
    text = _public(exc.value)
    assert "ml_expired" not in text and FAKE_ML_ACCESS not in text
    assert transport.calls == []  # 任何 HTTP 之前失败


# ---------------------------------------------------------------------------
# 2) Paris 显式 key client/session 构造
# ---------------------------------------------------------------------------


def test_paris_builder_constructs_explicit_clients_with_separated_keys(tmp_path) -> None:
    pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
    store = _store(tmp_path)
    store.put("pa_main", _paris(pim_bff_api_key=FAKE_PARIS_PIM))
    session = build_paris_session(
        resolver=_resolver(store),
        credential_ref="pa_main",
        public_base_url=PUBLIC_BASE,
        bff_base_url=BFF_BASE,
    )
    # 两套 key 分属两个显式注入 client：public → PublicApiClient.api_key
    public = session.public
    assert public.api_key == FAKE_PARIS_PUBLIC
    assert public.base_url == PUBLIC_BASE
    assert public.store is None  # 显式注入模式（非旧 store 模式）
    # pim_bff → PimBffClient.pim_apikey（仅发往 apikey header 的 client）
    bff = session.bff
    assert bff is not None
    assert bff.pim_apikey == FAKE_PARIS_PIM
    assert bff.base_url == BFF_BASE
    assert bff.store is None  # 显式注入模式
    # key 不进入 session / repr / 公开输出
    for subject in (session, public, bff):
        assert FAKE_PARIS_PUBLIC not in repr(subject)
        assert FAKE_PARIS_PIM not in repr(subject)
        assert "pa_main" not in repr(subject)


def test_paris_builder_never_calls_legacy_store_env_resolution(tmp_path, monkeypatch) -> None:
    pytest.importorskip("paris_ops.clients.public_api", reason="paris-ops not installed")
    public_api_mod = pytest.importorskip("paris_ops.clients.public_api")
    bff_mod = pytest.importorskip("paris_ops.clients.pim_bff")

    def boom(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("legacy store/env credential resolution must not be called")

    # 旧 store 模式的 env 读取函数一律不许被调用
    for module, names in (
        (public_api_mod, ("get_paris_api_key", "get_paris_base_url")),
        (bff_mod, ("get_pim_bff_apikey", "get_pim_bff_base_url")),
    ):
        for name in names:
            monkeypatch.setattr(module, name, boom)

    store = _store(tmp_path)
    store.put("pa_main", _paris(pim_bff_api_key=FAKE_PARIS_PIM))
    session = build_paris_session(
        resolver=_resolver(store),
        credential_ref="pa_main",
        public_base_url=PUBLIC_BASE,
        bff_base_url=BFF_BASE,
    )
    assert session.public.api_key == FAKE_PARIS_PUBLIC
    assert session.bff is not None
    assert session.bff.pim_apikey == FAKE_PARIS_PIM


def test_paris_builder_resolver_reads_fail_closed(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("pa_only", _paris())
    store.put("ai_only", _ai())
    _write_raw(store, "corrupt", b'{"schema_version": 1, "kind": "paris_api", ')
    for ref, expected_reason in (
        ("never_stored", "missing"),
        ("ai_only", "kind_mismatch"),
        ("corrupt", "invalid_json"),
    ):
        with pytest.raises(ConfigurationError) as exc:
            build_paris_session(
                resolver=_resolver(store),
                credential_ref=ref,
                public_base_url=PUBLIC_BASE,
            )
        assert _reason(exc.value) == expected_reason
        assert ref not in _public(exc.value)

    class UnusableReader:
        def paris_credentials_for(self, credential_ref: str) -> str:
            return "pk-raw-string-shape"

    with pytest.raises(ConfigurationError) as exc:
        build_paris_session(
            resolver=UnusableReader(),
            credential_ref="pa_only",
            public_base_url=PUBLIC_BASE,
        )
    assert "pk-raw-string-shape" not in _public(exc.value)

    class NoReader:
        pass

    with pytest.raises(TypeError):
        build_paris_session(resolver=NoReader(), credential_ref="x", public_base_url=PUBLIC_BASE)


def test_paris_builder_pim_bff_optional_matrix(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("pa_public_only", _paris())
    store.put("pa_with_pim", _paris(pim_bff_api_key=FAKE_PARIS_PIM))

    # 未存 pim key + 无 bff 端点 → bff 能力缺失（None）
    session = build_paris_session(
        resolver=_resolver(store), credential_ref="pa_public_only", public_base_url=PUBLIC_BASE
    )
    assert session.bff is None
    # 未存 pim key + 调用方带 bff 端点 → 仍明确按能力缺失处理（不猜测、不构造）
    session = build_paris_session(
        resolver=_resolver(store),
        credential_ref="pa_public_only",
        public_base_url=PUBLIC_BASE,
        bff_base_url=BFF_BASE,
    )
    assert session.bff is None
    # 已存 pim key + 缺 bff 端点 → fail-closed（已存 key 不可静默弃用）
    with pytest.raises(ConfigurationError) as exc:
        build_paris_session(
            resolver=_resolver(store), credential_ref="pa_with_pim", public_base_url=PUBLIC_BASE
        )
    assert "missing" == _reason(exc.value)
    assert FAKE_PARIS_PIM not in _public(exc.value)


@pytest.mark.parametrize(
    ("public_base_url", "bff_base_url"),
    [
        ("", None),
        ("   ", None),
        (" https://api.example.com/v1 ", None),
        (None, None),
        (12345, None),
        (PUBLIC_BASE, ""),
        (PUBLIC_BASE, "\t"),
        (PUBLIC_BASE, 9876),
    ],
)
def test_paris_builder_rejects_invalid_explicit_urls(
    tmp_path, public_base_url: object, bff_base_url: object
) -> None:
    store = _store(tmp_path)
    store.put("pa_with_pim", _paris(pim_bff_api_key=FAKE_PARIS_PIM))
    with pytest.raises(ConfigurationError) as exc:
        build_paris_session(
            resolver=_resolver(store),
            credential_ref="pa_with_pim",
            public_base_url=public_base_url,  # type: ignore[arg-type]
            bff_base_url=bff_base_url,  # type: ignore[arg-type]
        )
    text = _public(exc.value)
    # 只断言 ref / secret 不回显（base_url 非 secret，但错误文案本身也静态不含值）
    for forbidden in ("pa_with_pim", FAKE_PARIS_PIM):
        assert forbidden not in text


def test_paris_objects_and_errors_never_leak_keys_or_path(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("pa_main", _paris(pim_bff_api_key=FAKE_PARIS_PIM))
    session = build_paris_session(
        resolver=_resolver(store),
        credential_ref="pa_main",
        public_base_url=PUBLIC_BASE,
        bff_base_url=BFF_BASE,
    )
    for subject in (session, session.public, session.bff):
        assert FAKE_PARIS_PUBLIC not in repr(subject)
        assert FAKE_PARIS_PIM not in repr(subject)
        assert store._secrets_root not in repr(subject)
    # 错误路径同样不回显
    with pytest.raises(ConfigurationError) as exc:
        build_paris_session(
            resolver=_resolver(store), credential_ref="pa_missing", public_base_url=PUBLIC_BASE
        )
    text = _public(exc.value)
    assert "pa_missing" not in text and FAKE_PARIS_PUBLIC not in text
    assert store._secrets_root not in text


# ---------------------------------------------------------------------------
# 3) FileCredentialResolver 直注 OpenAICompatibleProvider（fake transport）
# ---------------------------------------------------------------------------

_SCHEMA = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
_RAW_JSON = '{"title": "Zapatillas"}'
_HTTP_BODY = json.dumps(
    {"choices": [{"message": {"role": "assistant", "content": _RAW_JSON}}]}
).encode("utf-8")


class FakeTransport:
    """记录请求的注入 Transport（可配置应答；不访问网络）。"""

    def __init__(self, *, status: int = 200, body: bytes = _HTTP_BODY) -> None:
        self.status = status
        self.body = body
        self.calls: list[tuple[str, dict[str, str], bytes, float]] = []

    def post_json(
        self, url: str, *, headers: dict[str, str], payload_bytes: bytes, timeout_seconds: float
    ) -> object:
        self.calls.append((url, headers, payload_bytes, timeout_seconds))
        return _TransportResponse(self.status, self.body)

    @property
    def last_headers(self) -> dict[str, str]:
        assert self.calls, "transport was not called"
        return self.calls[-1][1]


class _TransportResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body


def _profile(*, credential_ref: str | None = "remote.key") -> ProfileSnapshot:
    return ProfileSnapshot(
        profile_key="intake_text",
        task_type="intake",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://api.example.com/v1",
        model="gpt-4o",
        prompt_version="2026-09-05",
        schema_version="2026-09-05",
        capabilities=(AiCapability.TEXT, AiCapability.VISION),
        parameters={"temperature": 0.2},
        credential_ref=credential_ref,
    )


def _ai_request(*, profile: ProfileSnapshot | None = None) -> AiRunRequest:
    return AiRunRequest(
        run_id="run-0001",
        profile=profile if profile is not None else _profile(),
        prompt="Describe el calzado.",
        context={"category": "zapatillas"},
        schema=_SCHEMA,
        media=(),
    )


def test_file_resolver_injects_directly_into_ai_provider_and_key_only_at_request(
    tmp_path,
) -> None:
    store = _store(tmp_path)
    store.put("ai_key", _ai())
    transport = FakeTransport()
    provider = OpenAICompatibleProvider(
        transport=transport,  # type: ignore[arg-type]
        credential_resolver=CountingFileResolver(store),  # type: ignore[arg-type]
    )
    response = provider.complete(
        _ai_request(profile=_profile(credential_ref="ai_key")), timeout_seconds=30.0
    )
    assert response.raw_text == _RAW_JSON
    assert transport.last_headers["Authorization"] == f"Bearer {FAKE_AI}"
    assert len(transport.calls) == 1
    # 再次运行：key 只在每次请求时解析一次（两次 run → 两次 resolve）
    provider.complete(_ai_request(profile=_profile(credential_ref="ai_key")), timeout_seconds=30.0)
    assert len(transport.calls) == 2
    counting = provider._credential_resolver
    assert isinstance(counting, CountingFileResolver)
    assert counting.resolve_calls == ["ai_key", "ai_key"]


def test_ai_provider_file_resolver_fail_closed_before_http(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ml_only", _mercado())
    _write_raw(store, "corrupt", b'{"schema_version": 1, "kind": "ai_api_key", ')
    provider = OpenAICompatibleProvider(
        transport=FakeTransport(),  # type: ignore[arg-type]
        credential_resolver=_resolver(store),  # type: ignore[arg-type]
    )
    for ref in ("never_stored", "ml_only", "corrupt"):
        profile = _profile(credential_ref=ref)
        with pytest.raises(ProviderCredentialError) as exc:
            provider.complete(_ai_request(profile=profile), timeout_seconds=30.0)
        assert "remote.key" not in _public(exc.value)
        assert FAKE_AI not in _public(exc.value)
        assert ref not in _public(exc.value)
        # 凭证解析失败：任何 HTTP 之前失败，且不发送 Authorization
        assert provider._transport.calls == []  # type: ignore[attr-defined]


def test_ai_provider_without_credential_ref_sends_no_authorization(tmp_path) -> None:
    store = _store(tmp_path)
    store.put("ai_key", _ai())
    transport = FakeTransport()
    counting = CountingFileResolver(store)
    provider = OpenAICompatibleProvider(transport=transport, credential_resolver=counting)  # type: ignore[arg-type]
    profile = _profile(credential_ref=None)
    provider.complete(_ai_request(profile=profile), timeout_seconds=30.0)
    assert "Authorization" not in transport.last_headers
    assert counting.resolve_calls == []  # 无 credential_ref 绝不调用 resolver


# ---------------------------------------------------------------------------
# 4) 模块导入零副作用
# ---------------------------------------------------------------------------


def test_seam_import_has_no_env_file_network_side_effects(tmp_path) -> None:
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "import commerce_ops.adapters.channel as ch\n"
        "import commerce_ops.adapters.channel.credential_injection as seam\n"
        "assert callable(ch.MercadoStringTokenProvider) and callable(ch.build_paris_session)\n"
        "assert callable(seam.MercadoStringTokenProvider) and callable(seam.build_paris_session)\n"
        "# 顶层导入不拉入任何渠道包（paris client 仅在 builder 内延迟导入）\n"
        "assert 'mercado_ops' not in sys.modules\n"
        "assert 'paris_ops' not in sys.modules\n"
        "assert list(Path('.').iterdir()) == []\n"
        "print('SEAM_IMPORT_OK')\n"
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": os.pathsep.join(sys.path),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": str(tmp_path),
    }
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "SEAM_IMPORT_OK" in result.stdout
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# 5) 公开面导出 sanity（adapter 包 __init__ 无条件再导出）
# ---------------------------------------------------------------------------


def test_channel_package_exports_credential_seam() -> None:
    import commerce_ops.adapters.channel as channel

    assert "MercadoStringTokenProvider" in channel.__all__
    assert "build_paris_session" in channel.__all__
