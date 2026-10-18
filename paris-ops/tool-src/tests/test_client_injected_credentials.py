"""Paris client 显式凭证注入与旧 store 模式兼容测试（S7-01c3）。

覆盖：
- PublicApiClient / PimBffClient 的显式 base_url/api_key 注入构造路径不触发
  runtime.env；旧 store 模式仍从 store credentials env 读取（含新的必填
  ``PARIS_PIM_BFF_API_KEY``）；混用/缺字段被拒绝。
- 源码不再包含固定 PIM BFF 凭证值。
- 显式注入 base_url/api_key 必须严格 str、去除首尾空白后非空（拒绝 bool/int/
  object 与首尾空白）；set_token 与 authenticate 拒绝空 token。
- fake HttpClient/transport 证明认证 header 构造正确；client repr、异常、
  ApiResult 与 raw capture 不输出 API key / Authorization 值。PimBffClient 的
  transport 不自动落盘，raw 由 client 在凭据清理后自行 save_raw（真实管线测试
  断言落盘文件存在且不含 PIM key/token/apikey/authorization）。
- 全程不调用网络、不读取真实 .env/secrets/workspace；旧 store 模式只读取测试
  自建的临时假凭据 env fixture（monkeypatch 到临时路径）。
"""

from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path

import pytest

from paris_ops.clients import pim_bff as pim_bff_mod
from paris_ops.clients import public_api as public_api_mod
from paris_ops.clients.http import ApiResult
from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.clients.public_api import PublicApiClient
from paris_ops.runtime import env as env_mod

# ── 合成假值（非真实凭据；仅测试使用） ──────────────────────────────────────
FAKE_STORE = "fake-store"
FAKE_PUBLIC_BASE_URL = "https://api.paris.invalid"
FAKE_BFF_BASE_URL = "https://bff.paris.invalid"
FAKE_API_KEY = "fake-paris-public-apikey-01c3"
FAKE_PIM_KEY = "fake-paris-pim-bff-apikey-01c3"
FAKE_SELLER = "fake-seller-01c3"
FAKE_TOKEN = "fake-access-token-01c3"

SRC_FILES = [
    Path(__file__).resolve().parents[1]
    / "src"
    / "paris_ops"
    / "clients"
    / "public_api.py",
    Path(__file__).resolve().parents[1] / "src" / "paris_ops" / "clients" / "pim_bff.py",
    Path(__file__).resolve().parents[1] / "src" / "paris_ops" / "runtime" / "env.py",
]


# ── helpers ────────────────────────────────────────────────────────────────


def _write_credentials_file(
    tmp_path: Path,
    *,
    public_key: bool = True,
    pim_key: bool = True,
    bff_base_url: bool = False,
) -> Path:
    """Write a synthetic store credentials env file under tmp_path."""
    path = tmp_path / "credentials.production.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if public_key:
        lines.append(f"{env_mod.PARIS_API_KEY_ENV}={FAKE_API_KEY}")
        lines.append(f"{env_mod.PARIS_BASE_URL_ENV}={FAKE_PUBLIC_BASE_URL}")
    if pim_key:
        lines.append(f"{env_mod.PARIS_PIM_BFF_API_KEY_ENV}={FAKE_PIM_KEY}")
    if bff_base_url:
        lines.append(f"{env_mod.PARIS_PIM_BFF_BASE_URL_ENV}={FAKE_BFF_BASE_URL}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def fake_store_env(tmp_path, monkeypatch):
    """Point runtime.env at a synthetic store credentials env file."""
    path = _write_credentials_file(tmp_path)
    monkeypatch.setattr(env_mod, "credentials_path", lambda store: path)
    return path


class RecordingTransport:
    """fake HttpClient/transport：记录每次调用的 method/path/headers/body。"""

    def __init__(self, data=None):
        self.calls: list[dict] = []
        self.data = data if data is not None else {}

    def _run(self, method, path, headers=None, body=None):
        self.calls.append({
            "method": method,
            "path": path,
            "headers": dict(headers or {}),
            "body": body,
        })
        return ApiResult(
            success=True,
            status_code=200,
            data=self.data,
            raw_body=json.dumps(self.data),
        )

    def get(self, path, **kwargs):
        return self._run("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self._run("POST", path, **kwargs)

    def patch(self, path, **kwargs):
        return self._run("PATCH", path, **kwargs)


class SnapshotTransport(RecordingTransport):
    """模拟 http.py 的快照语义：request_info.headers 只剔除 authorization，

    其余 header（含 BFF 的 ``apikey`` 凭据）原样进入返回结果的请求快照。
    """

    def _run(self, method, path, headers=None, body=None):
        result = super()._run(method, path, headers=headers, body=body)
        result.request_info = {
            "method": method,
            "path": path,
            "headers": {
                key: value
                for key, value in dict(headers or {}).items()
                if key.lower() != "authorization"
            },
            "body_preview": "",
        }
        return result


# ── 源码不含固定 PIM BFF 凭证值 ───────────────────────────────────────────


def test_no_hardcoded_pim_bff_credential_in_source():
    """PIM BFF apikey 不再以固定值出现在 client/env 源码中。"""
    text = "\n".join(p.read_text(encoding="utf-8") for p in SRC_FILES)
    # 旧固定 key 形如 prd-<hex>；源码中不得再出现这类凭证常量。
    assert re.search(r"\bprd-[A-Za-z0-9]{16,}\b", text) is None
    # env.py 不得再有 "return \"<固定值>\"" 形式的凭据返回。
    env_src = SRC_FILES[2].read_text(encoding="utf-8")
    assert re.search(r'= *["\']prd-', env_src) is None
    assert re.search(r'return ["\']prd-', env_src) is None


# ── runtime.env：PARIS_PIM_BFF_API_KEY 读取与必填校验 ──────────────────────


def test_env_pim_bff_apikey_reads_required_env_key(tmp_path, monkeypatch):
    path = _write_credentials_file(tmp_path, pim_key=True)
    monkeypatch.setattr(env_mod, "credentials_path", lambda store: path)
    assert env_mod.get_pim_bff_apikey(FAKE_STORE) == FAKE_PIM_KEY


def test_env_pim_bff_apikey_missing_key_raises(tmp_path, monkeypatch):
    path = _write_credentials_file(tmp_path, pim_key=False)
    monkeypatch.setattr(env_mod, "credentials_path", lambda store: path)
    with pytest.raises(ValueError) as exc:
        env_mod.get_pim_bff_apikey(FAKE_STORE)
    message = str(exc.value)
    assert env_mod.PARIS_PIM_BFF_API_KEY_ENV in message
    assert str(path) in message


def test_env_pim_bff_base_url_default_and_override(tmp_path, monkeypatch):
    # 未配置 PARIS_PIM_BFF_BASE_URL → 使用默认端点。
    plain = _write_credentials_file(tmp_path / "plain", pim_key=True)
    monkeypatch.setattr(env_mod, "credentials_path", lambda store: plain)
    assert env_mod.get_pim_bff_base_url(FAKE_STORE) == env_mod.PIM_BFF_BASE_URL_DEFAULT

    # 配置了 PARIS_PIM_BFF_BASE_URL → 优先 env 值。
    overridden = _write_credentials_file(
        tmp_path / "overridden", pim_key=True, bff_base_url=True
    )
    monkeypatch.setattr(env_mod, "credentials_path", lambda store: overridden)
    assert env_mod.get_pim_bff_base_url(FAKE_STORE) == FAKE_BFF_BASE_URL


def test_env_missing_credentials_file_raises(tmp_path, monkeypatch):
    missing = tmp_path / "does-not-exist" / "credentials.production.env"
    monkeypatch.setattr(env_mod, "credentials_path", lambda store: missing)
    with pytest.raises(FileNotFoundError):
        env_mod.get_paris_api_key(FAKE_STORE)
    with pytest.raises(FileNotFoundError):
        env_mod.get_pim_bff_apikey(FAKE_STORE)


# ── PublicApiClient：显式注入 / 旧 store 模式 / 互斥校验 ───────────────────


def test_public_injection_does_not_touch_runtime_env(monkeypatch):
    """V2 注入路径完全不触发 runtime.env 的取值函数。"""
    monkeypatch.setattr(
        public_api_mod,
        "get_paris_base_url",
        lambda store: pytest.fail("runtime.env touched on injection path"),
    )
    monkeypatch.setattr(
        public_api_mod,
        "get_paris_api_key",
        lambda store: pytest.fail("runtime.env touched on injection path"),
    )
    client = PublicApiClient(base_url=FAKE_PUBLIC_BASE_URL, api_key=FAKE_API_KEY)
    assert client.store is None
    assert client.base_url == FAKE_PUBLIC_BASE_URL
    assert client.api_key == FAKE_API_KEY


def test_public_store_mode_resolves_env(fake_store_env):
    """旧 store 模式从 store credentials env 解析 base_url/api_key。"""
    client = PublicApiClient(FAKE_STORE)
    assert client.store == FAKE_STORE
    assert client.base_url == FAKE_PUBLIC_BASE_URL
    assert client.api_key == FAKE_API_KEY


def test_public_store_mode_missing_file_raises(tmp_path, monkeypatch):
    missing = tmp_path / "nope" / "credentials.production.env"
    monkeypatch.setattr(env_mod, "credentials_path", lambda store: missing)
    with pytest.raises(FileNotFoundError):
        PublicApiClient(FAKE_STORE)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"store": FAKE_STORE, "base_url": FAKE_PUBLIC_BASE_URL},
        {"store": FAKE_STORE, "api_key": FAKE_API_KEY},
        {"store": FAKE_STORE, "base_url": FAKE_PUBLIC_BASE_URL, "api_key": FAKE_API_KEY},
    ],
)
def test_public_rejects_mixing_store_and_injection(kwargs):
    """store 模式与显式注入混用被拒绝（校验先于任何 env 解析）。"""
    with pytest.raises(ValueError):
        PublicApiClient(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # 未提供 store 也未提供任何注入字段
        {"base_url": FAKE_PUBLIC_BASE_URL},
        {"api_key": FAKE_API_KEY},
        {"base_url": "", "api_key": FAKE_API_KEY},
    ],
)
def test_public_rejects_missing_injection_fields(kwargs):
    """注入模式缺 base_url/api_key 任一字段即报错。"""
    with pytest.raises(ValueError) as exc:
        PublicApiClient(**kwargs)
    assert "base_url" in str(exc.value) or "api_key" in str(exc.value)


def test_public_repr_hides_credentials():
    client = PublicApiClient(base_url=FAKE_PUBLIC_BASE_URL, api_key=FAKE_API_KEY)
    text = repr(client)
    assert FAKE_API_KEY not in text
    assert "Authorization" not in text
    assert client.base_url in text


# ── PimBffClient：显式注入 / 旧 store 模式 / 互斥校验 ──────────────────────


def test_pim_injection_does_not_touch_runtime_env(monkeypatch):
    monkeypatch.setattr(
        pim_bff_mod,
        "get_pim_bff_base_url",
        lambda store: pytest.fail("runtime.env touched on injection path"),
    )
    monkeypatch.setattr(
        pim_bff_mod,
        "get_pim_bff_apikey",
        lambda store: pytest.fail("runtime.env touched on injection path"),
    )
    client = PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=FAKE_PIM_KEY, seller_id=FAKE_SELLER)
    assert client.store is None
    assert client.base_url == FAKE_BFF_BASE_URL
    assert client.pim_apikey == FAKE_PIM_KEY
    assert client._seller_id == FAKE_SELLER


def test_pim_store_mode_resolves_env(fake_store_env):
    """旧 store 模式：BFF base_url/api key 从 env 解析（api key 必填）。"""
    client = PimBffClient(FAKE_STORE, seller_id=FAKE_SELLER)
    assert client.store == FAKE_STORE
    assert client.base_url == env_mod.PIM_BFF_BASE_URL_DEFAULT
    assert client.pim_apikey == FAKE_PIM_KEY


def test_pim_store_mode_requires_pim_key_in_env(tmp_path, monkeypatch):
    """env 文件缺少 PARIS_PIM_BFF_API_KEY → 构造失败（必填校验）。"""
    path = _write_credentials_file(tmp_path, pim_key=False)
    monkeypatch.setattr(env_mod, "credentials_path", lambda store: path)
    # public client 不需要 PIM key，仍可构造。
    public = PublicApiClient(FAKE_STORE)
    assert public.api_key == FAKE_API_KEY
    # PIM BFF client 需要 PARIS_PIM_BFF_API_KEY。
    with pytest.raises(ValueError) as exc:
        PimBffClient(FAKE_STORE)
    assert env_mod.PARIS_PIM_BFF_API_KEY_ENV in str(exc.value)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"store": FAKE_STORE, "base_url": FAKE_BFF_BASE_URL},
        {"store": FAKE_STORE, "api_key": FAKE_PIM_KEY},
        {"store": FAKE_STORE, "base_url": FAKE_BFF_BASE_URL, "api_key": FAKE_PIM_KEY},
    ],
)
def test_pim_rejects_mixing_store_and_injection(kwargs):
    with pytest.raises(ValueError):
        PimBffClient(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"base_url": FAKE_BFF_BASE_URL}, {"api_key": FAKE_PIM_KEY}],
)
def test_pim_rejects_missing_injection_fields(kwargs):
    with pytest.raises(ValueError) as exc:
        PimBffClient(**kwargs)
    assert "base_url" in str(exc.value) or "api_key" in str(exc.value)


def test_pim_repr_hides_credentials():
    client = PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=FAKE_PIM_KEY)
    text = repr(client)
    assert FAKE_PIM_KEY not in text
    assert "Authorization" not in text
    assert client.base_url in text


# ── 严格注入校验：必须 str、无首尾空白、去除空白后非空 ──────────────────────


@pytest.mark.parametrize(
    "bad",
    [True, False, 1, 3.14, object(), ["u"], {"u": 1}, b"key"],
)
def test_public_rejects_non_str_injection_fields(bad):
    """base_url/api_key 拒绝 bool/int/object 等非 str（不得 str() 兜底）。"""
    with pytest.raises(ValueError) as exc:
        PublicApiClient(base_url=bad, api_key=FAKE_API_KEY)
    assert "base_url" in str(exc.value)
    assert "str" in str(exc.value)
    with pytest.raises(ValueError) as exc2:
        PublicApiClient(base_url=FAKE_PUBLIC_BASE_URL, api_key=bad)
    assert "api_key" in str(exc2.value)
    assert "str" in str(exc2.value)


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "\t", "\n", "  https://api.paris.invalid", "https://api.paris.invalid  "],
)
def test_public_rejects_blank_or_whitespace_padded_injection(bad):
    """拒绝空串、纯空白与带首尾空白的注入值（fail-closed，不悄悄 trim）。"""
    with pytest.raises(ValueError):
        PublicApiClient(base_url=bad, api_key=FAKE_API_KEY)
    with pytest.raises(ValueError):
        PublicApiClient(base_url=FAKE_PUBLIC_BASE_URL, api_key=bad)


@pytest.mark.parametrize(
    "bad",
    [True, False, 1, 3.14, object(), ["u"], {"u": 1}, b"key"],
)
def test_pim_rejects_non_str_injection_fields(bad):
    with pytest.raises(ValueError) as exc:
        PimBffClient(base_url=bad, api_key=FAKE_PIM_KEY)
    assert "base_url" in str(exc.value)
    assert "str" in str(exc.value)
    with pytest.raises(ValueError) as exc2:
        PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=bad)
    assert "api_key" in str(exc2.value)
    assert "str" in str(exc2.value)


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "\t", "\n", "  https://bff.paris.invalid", "https://bff.paris.invalid  "],
)
def test_pim_rejects_blank_or_whitespace_padded_injection(bad):
    with pytest.raises(ValueError):
        PimBffClient(base_url=bad, api_key=FAKE_PIM_KEY)
    with pytest.raises(ValueError):
        PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=bad)


@pytest.mark.parametrize("bad", [None, "", "   ", "\t\n", 123, True, ["t"]])
def test_pim_set_token_rejects_blank_or_non_str(bad):
    """set_token 拒绝空串/纯空白/非 str；失败后仍视为未认证。"""
    client = PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=FAKE_PIM_KEY)
    with pytest.raises(ValueError):
        client.set_token(bad)
    assert client._token is None
    with pytest.raises(RuntimeError):
        client._headers()


def test_pim_set_token_rejects_whitespace_padded_token():
    client = PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=FAKE_PIM_KEY)
    with pytest.raises(ValueError):
        client.set_token(f"  {FAKE_TOKEN}")
    with pytest.raises(ValueError):
        client.set_token(f"{FAKE_TOKEN}  ")


def test_public_authenticate_ignores_empty_access_token():
    """accessToken 为空/缺失时不视为已认证，避免发送空 Bearer。"""
    transport = RecordingTransport(data={"accessToken": ""})
    client = PublicApiClient(base_url=FAKE_PUBLIC_BASE_URL, api_key=FAKE_API_KEY)
    client._http = transport  # fake transport 注入点
    result = client.authenticate()
    assert result.ok
    assert client._token is None

    transport2 = RecordingTransport(data={"accessToken": None})
    client2 = PublicApiClient(base_url=FAKE_PUBLIC_BASE_URL, api_key=FAKE_API_KEY)
    client2._http = transport2  # fake transport 注入点
    client2.authenticate()
    assert client2._token is None


# ── fake transport：认证 header 构造正确且不向其他表面泄漏 ──────────────────


def test_public_auth_header_constructed_with_injected_key():
    """authenticate 把注入 api key 放进 Authorization header（Bearer）。"""
    transport = RecordingTransport(data={"accessToken": FAKE_TOKEN})
    client = PublicApiClient(base_url=FAKE_PUBLIC_BASE_URL, api_key=FAKE_API_KEY)
    client._http = transport  # fake transport 注入点
    result = client.authenticate()
    assert result.ok
    call = transport.calls[0]
    assert call["method"] == "POST"
    assert call["path"] == "/v1/auth/apiKey"
    assert call["headers"]["Authorization"] == f"Bearer {FAKE_API_KEY}"


def test_public_token_flows_through_headers_only():
    """authenticate 换发的 token 只出现在后续请求的 Authorization header。"""
    transport = RecordingTransport(data={"accessToken": FAKE_TOKEN})
    client = PublicApiClient(base_url=FAKE_PUBLIC_BASE_URL, api_key=FAKE_API_KEY)
    client._http = transport  # fake transport 注入点
    client.authenticate()
    client.get_product("1000123")
    assert len(transport.calls) == 2
    first, second = transport.calls
    # api key 只出现在第一次 auth 请求的 Authorization（wire 契约）。
    assert first["headers"]["Authorization"] == f"Bearer {FAKE_API_KEY}"
    # 后续请求 Authorization 携带的是换发 token，而不是 api key。
    assert second["headers"]["Authorization"] == f"Bearer {FAKE_TOKEN}"
    assert FAKE_API_KEY not in json.dumps(second["headers"])


def test_public_authentication_failure_error_has_no_key(tmp_path):
    """认证失败异常不输出 api key 值。"""

    class FailingTransport(RecordingTransport):
        def _run(self, method, path, headers=None, body=None):
            self.calls.append({
                "method": method,
                "path": path,
                "headers": dict(headers or {}),
                "body": body,
            })
            return ApiResult(success=False, status_code=401, error="HTTP 401")

    transport = FailingTransport()
    client = PublicApiClient(base_url=FAKE_PUBLIC_BASE_URL, api_key=FAKE_API_KEY)
    client._http = transport  # fake transport 注入点
    with pytest.raises(RuntimeError) as exc:
        client._headers()  # 触发 _ensure_auth → authenticate 失败
    assert FAKE_API_KEY not in str(exc.value)
    assert "Bearer" not in str(exc.value)
    assert "HTTP 401" in str(exc.value)


def test_pim_headers_constructed_with_injected_apikey():
    """BFF 请求把注入 apikey 放进 apikey header，bearer token 放 Authorization。"""
    transport = RecordingTransport(data={"results": []})
    client = PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=FAKE_PIM_KEY, seller_id=FAKE_SELLER)
    client.set_token(FAKE_TOKEN)
    client._http = transport  # fake transport 注入点
    result = client.search_products({"search": "SKU-1"})
    assert result.ok
    headers = transport.calls[0]["headers"]
    assert headers["apikey"] == FAKE_PIM_KEY
    assert headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
    assert headers["sellerid"] == FAKE_SELLER


def test_pim_category_sale_channel_and_channel_directory_reads_use_named_safe_gets():
    transport = RecordingTransport(data={"results": []})
    client = PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=FAKE_PIM_KEY, seller_id=FAKE_SELLER)
    client.set_token(FAKE_TOKEN)
    client._http = transport

    category = client.get_category_sale_channels("cat-123")
    channels = client.get_channels()

    assert category.ok and channels.ok
    assert [(call["method"], call["path"]) for call in transport.calls] == [
        ("GET", "/api/categories/category-sale-channel/cat-123"),
        ("GET", "/api/channels/"),
    ]
    for call in transport.calls:
        assert call["headers"]["apikey"] == FAKE_PIM_KEY
        assert call["headers"]["Authorization"] == f"Bearer {FAKE_TOKEN}"
    assert "apikey" not in {key.lower() for key in category.request_info.get("headers", {})}
    assert "authorization" not in {key.lower() for key in channels.request_info.get("headers", {})}


def test_pim_category_sale_channel_rejects_path_injection_before_request():
    transport = RecordingTransport()
    client = PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=FAKE_PIM_KEY, seller_id=FAKE_SELLER)
    client.set_token(FAKE_TOKEN)
    client._http = transport

    with pytest.raises(ValueError):
        client.get_category_sale_channels("cat-123/../../channels")
    assert transport.calls == []


def test_pim_unauthenticated_error_has_no_key():
    """未 set_token 时 _headers 抛出的错误不包含 apikey 值。"""
    client = PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=FAKE_PIM_KEY)
    with pytest.raises(RuntimeError) as exc:
        client._headers()
    message = str(exc.value)
    assert FAKE_PIM_KEY not in message
    assert "Bearer" not in message
    assert "set_token" in message


def test_pim_result_scrub_keeps_apikey_off_returned_surfaces(tmp_path):
    """返回的 ApiResult/repr/save_raw 不输出 apikey 或 Authorization 值。

    fake transport（SnapshotTransport）模拟 http.py 的快照语义（剔除
    authorization，保留其余 header，其中 apikey 是 BFF 凭据）——client 必须在
    结果返回前把 apikey 一并清除。
    """
    transport = SnapshotTransport(data={"results": []})
    client = PimBffClient(base_url=FAKE_BFF_BASE_URL, api_key=FAKE_PIM_KEY, seller_id=FAKE_SELLER)
    client.set_token(FAKE_TOKEN)
    client._http = transport  # fake transport 注入点

    result = client.search_products({"search": "SKU-1"})

    # wire header 仍携带 apikey（API 契约需要）；返回给调用方的快照必须已剔除。
    assert transport.calls[0]["headers"]["apikey"] == FAKE_PIM_KEY
    snapshot_headers = result.request_info["headers"]
    assert "apikey" not in {key.lower() for key in snapshot_headers}
    assert "authorization" not in {key.lower() for key in snapshot_headers}
    assert "x-api-key" not in {key.lower() for key in snapshot_headers}

    # ApiResult repr 不输出凭据。
    text = repr(result)
    assert FAKE_PIM_KEY not in text
    assert FAKE_TOKEN not in text

    # save_raw 落盘文件不输出凭据。
    saved = result.save_raw(tmp_path)
    raw = saved.read_text(encoding="utf-8")
    assert FAKE_PIM_KEY not in raw
    assert FAKE_TOKEN not in raw
    assert "Authorization" not in raw


# ── 真实 HttpClient（无网络，urlopen 替换） ────────────────────────────────


class _FakeResponse:
    """最小 urllib HTTPResponse 替身。"""

    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _install_fake_urlopen(monkeypatch, status: int, body: bytes) -> list:
    """替换 urllib.request.urlopen，记录收到的 Request 对象（无网络）。"""
    requests: list = []

    def fake_urlopen(req, timeout=None):
        requests.append(req)
        return _FakeResponse(status, body)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return requests


def _request_headers(req) -> dict[str, str]:
    """Extract headers from a urllib Request object."""
    return {key.lower(): value for key, value in req.header_items()}


def test_real_http_pipeline_public_raw_capture_clean(monkeypatch, tmp_path):
    """真实 HttpClient + save_raw_dir：落盘 raw 文件不含 API key / Authorization。

    API key 只出现在 Authorization header；HttpClient 的快照剔除 authorization，
    因此自动落盘与返回结果都干净。
    """
    body = json.dumps({"accessToken": FAKE_TOKEN, "jwtPayload": {"seller_id": FAKE_SELLER}}).encode()
    requests = _install_fake_urlopen(monkeypatch, 200, body)

    client = PublicApiClient(
        base_url=FAKE_PUBLIC_BASE_URL,
        api_key=FAKE_API_KEY,
        save_raw_dir=str(tmp_path),
    )
    client.authenticate()

    # wire 上 Authorization 正确携带注入 key。
    wire_headers = _request_headers(requests[0])
    assert wire_headers["authorization"] == f"Bearer {FAKE_API_KEY}"

    # 返回结果与自动落盘的 raw 文件都不含 API key / Authorization 值。
    saved_files = list(tmp_path.glob("api_*.json"))
    assert saved_files, "save_raw_dir 应触发自动落盘"
    for file in saved_files:
        raw = file.read_text(encoding="utf-8")
        assert FAKE_API_KEY not in raw
        assert "Bearer" not in raw
        assert "authorization" not in raw.lower()


def test_real_http_pipeline_pim_wire_and_result_clean(monkeypatch, tmp_path):
    """真实 HttpClient BFF 请求：wire header 正确；返回结果的快照被 client 剔除。"""
    body = json.dumps({"results": []}).encode()
    requests = _install_fake_urlopen(monkeypatch, 200, body)

    client = PimBffClient(
        base_url=FAKE_BFF_BASE_URL,
        api_key=FAKE_PIM_KEY,
        seller_id=FAKE_SELLER,
    )
    client.set_token(FAKE_TOKEN)
    result = client.search_products({"search": "SKU-1"})

    wire_headers = _request_headers(requests[0])
    assert wire_headers["apikey"] == FAKE_PIM_KEY
    assert wire_headers["authorization"] == f"Bearer {FAKE_TOKEN}"

    snapshot_headers = result.request_info["headers"]
    assert "apikey" not in {key.lower() for key in snapshot_headers}
    assert "authorization" not in {key.lower() for key in snapshot_headers}
    assert FAKE_PIM_KEY not in repr(result)


def test_pim_transport_never_autosaves_before_scrub(tmp_path):
    """PimBffClient 的底层 HttpClient 不接收 save_raw_dir（不得提前落盘）。

    落盘只能发生在 _scrub_result 清理凭据 header 之后（client 自行 save_raw）。
    """
    client = PimBffClient(
        base_url=FAKE_BFF_BASE_URL,
        api_key=FAKE_PIM_KEY,
        save_raw_dir=str(tmp_path),
    )
    assert client._save_raw_dir == str(tmp_path)
    assert client.http.save_raw_dir is None, "transport 不得自动落盘"


def test_real_http_pipeline_pim_save_raw_dir_clean(monkeypatch, tmp_path):
    """真实 HttpClient + save_raw_dir：落盘文件存在且不含 PIM key/token。

    wire 上 apikey/Authorization 仍按契约携带；落盘在 client 清理后执行，
    文件内容不得出现 PIM key、bearer token、authorization 或 apikey。
    """
    body = json.dumps({"results": []}).encode()
    requests = _install_fake_urlopen(monkeypatch, 200, body)

    client = PimBffClient(
        base_url=FAKE_BFF_BASE_URL,
        api_key=FAKE_PIM_KEY,
        seller_id=FAKE_SELLER,
        save_raw_dir=str(tmp_path),
    )
    client.set_token(FAKE_TOKEN)
    result = client.search_products({"search": "SKU-1"})
    assert result.ok

    # wire 契约：apikey 与 bearer token 仍出现在真实请求 header。
    wire_headers = _request_headers(requests[0])
    assert wire_headers["apikey"] == FAKE_PIM_KEY
    assert wire_headers["authorization"] == f"Bearer {FAKE_TOKEN}"

    saved_files = list(tmp_path.glob("api_*.json"))
    assert saved_files, "client 应在清理后自行落盘"
    for file in saved_files:
        raw = file.read_text(encoding="utf-8")
        assert FAKE_PIM_KEY not in raw
        assert FAKE_TOKEN not in raw
        assert "authorization" not in raw.lower()
        assert "apikey" not in raw.lower()


@pytest.mark.parametrize(
    "caller",
    [
        pytest.param(lambda c: c.search_products({"search": "SKU-1"}), id="search_products"),
        pytest.param(lambda c: c.upload_temp_media(b"fake-jpg", filename="a.jpg"), id="upload_temp_media"),
        pytest.param(lambda c: c.patch_product("1000123", {"product": {"name": "x"}}), id="patch_product"),
        pytest.param(lambda c: c.search_attribute_options("attr-1", query="x"), id="search_attribute_options"),
    ],
)
def test_pim_all_returning_methods_persist_scrubbed_raw(tmp_path, caller):
    """所有返回 ApiResult 的 PIM 方法都经过 scrub+自行落盘路径。"""
    out_dir = tmp_path / "capture"
    transport = SnapshotTransport(data={})
    client = PimBffClient(
        base_url=FAKE_BFF_BASE_URL,
        api_key=FAKE_PIM_KEY,
        seller_id=FAKE_SELLER,
        save_raw_dir=str(out_dir),
    )
    client.set_token(FAKE_TOKEN)
    client._http = transport  # fake transport 注入点

    result = caller(client)
    assert result.ok

    # wire 仍携带 apikey（API 契约）；返回快照与落盘内容不含凭据。
    assert transport.calls[0]["headers"]["apikey"] == FAKE_PIM_KEY
    snapshot_keys = {key.lower() for key in result.request_info["headers"]}
    assert "apikey" not in snapshot_keys
    assert "authorization" not in snapshot_keys

    saved_files = list(out_dir.glob("api_*.json"))
    assert len(saved_files) == 1, "每个请求应清理后落盘一个文件"
    raw = saved_files[0].read_text(encoding="utf-8")
    assert FAKE_PIM_KEY not in raw
    assert FAKE_TOKEN not in raw
    assert "authorization" not in raw.lower()
    assert "apikey" not in raw.lower()
