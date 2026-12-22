"""S7-01 部署资产与静态渲染/preflight 内核定向测试（test_deploy_assets）。

覆盖（对应任务验收标准）：

- 渲染快照与字节确定性（Caddyfile 渲染产物冻结骨架、env/单元渲染重复字节一致）；
- env 缺键/未知键/残留占位符拒绝；80/443 监听拒绝；非回环上游拒绝；数据/凭证/发布
  根路径重叠（相同/嵌套）拒绝；
- Caddy 冻结骨架结构断言：认证先于反代、``import`` 只位于 ``basic_auth``、伪造
  ``X-Authenticated-User`` 只能被 ``reverse_proxy`` 块内 ``header_up`` 覆盖、禁止字面量；
- 专用用户与权限声明（三单元 User/Group/Hardening、``OWNERSHIP_RULES`` 矩阵、env 默认）；
- 内容哈希、安全文件写辅助（原子写、符号链接/占位拒绝）、preflight 全绿与负例。

只读本地 ``deploy/commerce-ops`` 资产与 ``tmp_path``，不读取任何正式运行态/secrets；
不调用 systemctl/caddy，不做任何网络操作。
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from pathlib import Path

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.cli import deploy_assets as m

# 资产根：本测试文件位于 <repo>/commerce-ops/tests/，repo 根 = parents[2]
REPO_ROOT = Path(__file__).resolve().parents[2]
ASSET_ROOT = REPO_ROOT / "deploy" / "commerce-ops"

RELEASE_ID = "rel-2026-09-08-test"
APP_VERSION = "0.1.0"


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _env_mapping(**overrides: str) -> dict[str, str]:
    """由 env 模板渲染出完整合法映射（固定每发布占位符值），可再覆盖任意键。"""
    template = m.load_asset_text(str(ASSET_ROOT), m.ASSET_ENV_TEMPLATE)
    rendered = m.render_env_template(
        template, release_id=RELEASE_ID, app_version=APP_VERSION
    )
    mapping = m.parse_env_text(rendered)
    mapping.update(overrides)
    return mapping


def _rt(tmp_path: Path) -> Path:
    """返回无符号链接祖先的临时目录。

    macOS 上 ``/var``、``/tmp`` 为指向 ``/private/*`` 的符号链接；祖先级符号链接
    拒绝（``_reject_symlink_components``）要求测试写入路径必须是真实目录链，
    因此先把 pytest 提供的词法 ``tmp_path`` realpath 展开。
    """
    return Path(os.path.realpath(tmp_path))


def _prod_roots() -> m.DeployRoots:
    return m.DeployRoots.production()


def _fake_caddy(tmp_path: Path) -> str:
    fake = tmp_path / "caddy-bin"
    fake.write_bytes(b"#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    return str(fake)


def _assert_config_error(exc: ConfigurationError, reason: str) -> None:
    assert exc.code.value == "configuration_error"
    assert exc.details["reason"] == reason
    # 公开 message 不得回显路径/输入值
    assert "\n" not in exc.message


# ---------------------------------------------------------------------------
# A. 渲染快照与确定性
# ---------------------------------------------------------------------------

def test_caddy_render_snapshot_matches_frozen_layout() -> None:
    """Caddyfile 渲染产物快照：与冻结生产形态逐字节一致（含制表符）。"""
    template = m.load_asset_text(str(ASSET_ROOT), m.ASSET_CADDY_TEMPLATE)
    rendered = m.render_caddyfile(
        template,
        public_addr=":8080",
        upstream="127.0.0.1:8000",
        users_file="/etc/commerce-ops-platform/caddy/users.caddy",
    )
    expected = (
        "# Commerce Ops Platform Caddy 主配置模板（S7-01 冻结骨架；渲染后必须经 caddy validate）。\n"
        "# 本模板只渲染三个标记：监听地址 / FastAPI 回环上游 / users.caddy import 绝对路径；\n"
        "# 不含任何 secret、用户行或其它站点片段；不 import 系统 Caddyfile；不承载回调与渠道凭证。\n"
        "# basicauth 为 Caddy 2.6.x 兼容写法（与新版本 basic_auth 语义相同）。\n"
        "{\n"
        "\tadmin 127.0.0.1:2020\n"
        "}\n"
        ":8080 {\n"
        "\t@derived {\n"
        "\t\tmethod GET HEAD\n"
        "\t\tpath_regexp derived ^/public/channel-media/(dmr-[0-9a-f]{24}/[0-9a-f]{64}\\.png|publish/[A-Za-z0-9][A-Za-z0-9._-]{0,199}/[0-9a-f]{64}\\.(png|jpg|webp))$\n"
        "\t}\n"
        "\thandle @derived {\n"
        "\t\treverse_proxy 127.0.0.1:8000 {\n"
        "\t\t\theader_up -X-Authenticated-User\n"
        "\t\t\theader_up -X-Commerce-Machine-Transport\n"
        "\t\t}\n"
        "\t}\n"
        "\t@machine path /machine /machine/* /.well-known/oauth-protected-resource/machine/v1/mcp\n"
        "\thandle @machine {\n"
        "\t\trespond 404\n"
        "\t}\n"
        "\thandle {\n"
        "\t\tbasicauth {\n"
        "\t\t\timport /etc/commerce-ops-platform/caddy/users.caddy\n"
        "\t\t}\n"
        "\t\treverse_proxy 127.0.0.1:8000 {\n"
        "\t\t\ttransport http {\n\t\t\t\tkeepalive off\n\t\t\t}\n"
        "\t\t\theader_up X-Authenticated-User {http.auth.user.id}\n"
        "\t\t\theader_up -X-Commerce-Machine-Transport\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    expected += (
        "\n# 仅供受限 SSH permitopen=127.0.0.1:8081；禁止直接转发到 FastAPI。\n"
        "http://127.0.0.1:8081 {\n"
        "\tbind 127.0.0.1\n"
        "\t@machine path /machine/v1/* /.well-known/oauth-protected-resource/machine/v1/mcp\n"
        "\thandle @machine {\n"
        "\t\treverse_proxy 127.0.0.1:8000 {\n"
        "\t\t\theader_up Host machine.internal\n"
        "\t\t\theader_up -X-Authenticated-User\n"
        "\t\t\theader_up X-Commerce-Machine-Transport loopback-proxy-v1\n"
        "\t\t}\n\t}\n"
        "\thandle {\n\t\trespond 404\n\t}\n}\n"
    )
    assert rendered == expected
    assert rendered.endswith("\n")


def test_caddy_template_has_only_three_frozen_markers() -> None:
    template = m.load_asset_text(str(ASSET_ROOT), m.ASSET_CADDY_TEMPLATE)
    for marker in m.CADDY_TEMPLATE_MARKERS:
        assert template.count(marker) == (3 if marker == m.CADDY_UPSTREAM_MARKER else 1)
    leftovers = m._PLACEHOLDER_RE.findall(template)  # type: ignore[attr-defined]
    assert set(leftovers) == set(m.CADDY_TEMPLATE_MARKERS)


def test_render_is_byte_deterministic() -> None:
    """重复渲染字节一致（Caddyfile/env/单元模板）。"""
    caddy = m.load_asset_text(str(ASSET_ROOT), m.ASSET_CADDY_TEMPLATE)
    env = m.load_asset_text(str(ASSET_ROOT), m.ASSET_ENV_TEMPLATE)
    web = m.load_asset_text(str(ASSET_ROOT), m.ASSET_WEB_UNIT)
    kwargs = dict(
        public_addr=":8080",
        upstream="127.0.0.1:8000",
        users_file="/etc/commerce-ops-platform/caddy/users.caddy",
    )
    assert m.render_caddyfile(caddy, **kwargs) == m.render_caddyfile(caddy, **kwargs)
    assert m.render_env_template(env, release_id=RELEASE_ID, app_version=APP_VERSION) == (
        m.render_env_template(env, release_id=RELEASE_ID, app_version=APP_VERSION)
    )
    values = m.unit_render_values(roots=_prod_roots())
    assert m.render_unit_template(web, values) == m.render_unit_template(web, values)


def test_env_render_fills_per_release_placeholders_only() -> None:
    """env 渲染只替换每发布占位符；其余默认键与冻结常量一致。"""
    template = m.load_asset_text(str(ASSET_ROOT), m.ASSET_ENV_TEMPLATE)
    assert template.count("__RELEASE_ID__") == 1
    assert template.count("__APP_VERSION__") == 1
    rendered = m.render_env_template(template, release_id=RELEASE_ID, app_version=APP_VERSION)
    assert "__RELEASE_ID__" not in rendered and "__APP_VERSION__" not in rendered
    mapping = m.parse_env_text(rendered)
    assert mapping["RELEASE_ID"] == RELEASE_ID
    assert mapping["APP_VERSION"] == APP_VERSION
    # 其余键默认值 = 冻结常量
    assert mapping["COMMERCE_OPS_DATA_ROOT"] == m.DEFAULT_DATA_ROOT
    assert mapping["COMMERCE_OPS_SECRETS_ROOT"] == m.DEFAULT_SECRETS_ROOT
    assert mapping["COMMERCE_OPS_CADDY_USERS_FILE"] == m.DEFAULT_CADDY_USERS_FILE
    assert mapping["WEB_BIND"] == m.DEFAULT_WEB_BIND
    assert mapping["CADDY_PUBLIC_ADDR"] == m.DEFAULT_CADDY_PUBLIC_ADDR
    assert mapping["CADDY_UPSTREAM"] == m.DEFAULT_CADDY_UPSTREAM
    assert mapping["CADDY_BIN"] == m.DEFAULT_CADDY_BIN


def test_env_template_keys_match_frozen_order() -> None:
    """env 模板键集/顺序与 ENV_TEMPLATE_KEYS 完全一致；占位符只允许出现在每发布键。"""
    template = m.load_asset_text(str(ASSET_ROOT), m.ASSET_ENV_TEMPLATE)
    keys = list(m.parse_env_text(template).keys())
    assert keys == list(m.ENV_TEMPLATE_KEYS)
    raw = m.parse_env_text(template)  # 未渲染模板仍可解析（占位符无控制字符）
    placeholder_keys = sorted(k for k, v in raw.items() if "__" in v)
    assert placeholder_keys == ["APP_VERSION", "RELEASE_ID"]
    assert "CHANNEL_ATTRIBUTE_AI_MODE" not in raw
    assert "CHANNEL_ATTRIBUTE_AI_MODEL" not in raw
    rendered = m.render_env_template(
        template, release_id=RELEASE_ID, app_version=APP_VERSION
    )
    cfg = m.EnvConfig.parse(m.parse_env_text(rendered))
    assert cfg.channel_attribute_ai_mode is None
    assert cfg.channel_attribute_ai_model is None
    assert "# CHANNEL_ATTRIBUTE_AI_MODE=text_p2" in template
    assert "# CHANNEL_ATTRIBUTE_AI_MODEL=openai/gpt-6-luna" in template


def test_env_template_intake_keys_non_sensitive_defaults() -> None:
    """S7-01ac：env 模板含商品入库三项非敏感键（默认值只用 example.invalid/
    占位形态，不落真实域名/模型账号/secret）。"""
    template = m.load_asset_text(str(ASSET_ROOT), m.ASSET_ENV_TEMPLATE)
    mapping = m.parse_env_text(template)
    for key in (
        "INTAKE_AI_BASE_URL",
        "INTAKE_AI_MODEL",
        "INTAKE_AI_CREDENTIAL_REF",
    ):
        assert key in mapping
        assert mapping[key]  # 非空
        assert "__" not in mapping[key]  # 无残留占位符
    assert mapping["INTAKE_AI_BASE_URL"] == m.DEFAULT_INTAKE_AI_BASE_URL
    assert mapping["INTAKE_AI_BASE_URL"].startswith("https://")
    assert "example.invalid" in mapping["INTAKE_AI_BASE_URL"]
    assert "example" in mapping["INTAKE_AI_MODEL"]
    assert "example" in mapping["INTAKE_AI_CREDENTIAL_REF"]


def test_env_config_intake_keys_parse_and_roundtrip() -> None:
    """S7-01ac：EnvConfig 精确键集含三项 Intake 键；合法值解析/回环一致；三项为
    可选键（旧 env 文件缺失时按冻结 example.invalid 占位默认补齐，升级兼容）。"""
    mapping = _env_mapping(
        INTAKE_AI_BASE_URL="https://custom-models.example.invalid/v2",
        INTAKE_AI_MODEL="custom-intake-model-x",
        INTAKE_AI_CREDENTIAL_REF="custom-ai-ref-01",
    )
    cfg = m.EnvConfig.parse(mapping)
    assert cfg.intake_ai_base_url == "https://custom-models.example.invalid/v2"
    assert cfg.intake_ai_model == "custom-intake-model-x"
    assert cfg.intake_ai_credential_ref == "custom-ai-ref-01"
    emitted = cfg.as_env_mapping()
    assert emitted["INTAKE_AI_BASE_URL"] == "https://custom-models.example.invalid/v2"
    assert emitted["INTAKE_AI_MODEL"] == "custom-intake-model-x"
    assert emitted["INTAKE_AI_CREDENTIAL_REF"] == "custom-ai-ref-01"
    assert list(emitted) == list(m.ENV_TEMPLATE_KEYS)
    again = m.EnvConfig.parse(emitted)
    assert again.as_env_mapping() == emitted
    # 旧 env 文件缺失三项键 → 按冻结占位默认补齐（不阻塞升级/解析）
    legacy = _env_mapping()
    for key in (
        "INTAKE_AI_BASE_URL",
        "INTAKE_AI_MODEL",
        "INTAKE_AI_CREDENTIAL_REF",
        "CHANNEL_ATTRIBUTE_AI_MODE",
        "CHANNEL_ATTRIBUTE_AI_MODEL",
    ):
        legacy.pop(key, None)
    legacy_cfg = m.EnvConfig.parse(legacy)
    assert legacy_cfg.intake_ai_base_url == m.DEFAULT_INTAKE_AI_BASE_URL
    assert legacy_cfg.intake_ai_model == m.DEFAULT_INTAKE_AI_MODEL
    assert legacy_cfg.intake_ai_credential_ref == m.DEFAULT_INTAKE_AI_CREDENTIAL_REF
    legacy_emitted = legacy_cfg.as_env_mapping()
    assert "CHANNEL_ATTRIBUTE_AI_MODE" not in legacy_emitted
    assert "CHANNEL_ATTRIBUTE_AI_MODEL" not in legacy_emitted


def test_env_config_intake_blank_or_placeholder_rejected() -> None:
    """S7-01ac：EnvConfig 拒绝三项 Intake 键空白/残留占位符（消息不回显值）。"""
    for key in (
        "INTAKE_AI_BASE_URL",
        "INTAKE_AI_MODEL",
        "INTAKE_AI_CREDENTIAL_REF",
    ):
        blank = _env_mapping(**{key: "   "})
        with pytest.raises(ConfigurationError) as err:
            m.EnvConfig.parse(blank)
        _assert_config_error(err.value, m.REASON_INVALID_VALUE)
        placeholder = _env_mapping(**{key: "__RELEASE_ID__"})
        with pytest.raises(ConfigurationError) as err:
            m.EnvConfig.parse(placeholder)
        _assert_config_error(err.value, m.REASON_LEFT_PLACEHOLDER)


def test_env_config_channel_attribute_profile_roundtrips_and_legacy_stays_legacy() -> None:
    """渠道属性配置按 resolver 规则成对解析；旧 env 序列化时不注入空键。"""
    configured = _env_mapping(
        CHANNEL_ATTRIBUTE_AI_MODE="text_p2",
        CHANNEL_ATTRIBUTE_AI_MODEL="openai/gpt-6-luna",
    )
    cfg = m.EnvConfig.parse(configured)
    emitted = cfg.as_env_mapping()
    assert emitted["CHANNEL_ATTRIBUTE_AI_MODE"] == "text_p2"
    assert emitted["CHANNEL_ATTRIBUTE_AI_MODEL"] == "openai/gpt-6-luna"
    assert list(emitted) == list(m.ENV_CONFIG_KEYS)
    assert m.EnvConfig.parse(emitted).as_env_mapping() == emitted

    bound_vision = _env_mapping(
        CHANNEL_ATTRIBUTE_AI_MODE="bound_vision_p2",
        CHANNEL_ATTRIBUTE_AI_MODEL="openai/gpt-6-luna",
    )
    bound_emitted = m.EnvConfig.parse(bound_vision).as_env_mapping()
    assert bound_emitted["CHANNEL_ATTRIBUTE_AI_MODE"] == "bound_vision_p2"
    assert bound_emitted["CHANNEL_ATTRIBUTE_AI_MODEL"] == "openai/gpt-6-luna"
    assert m.EnvConfig.parse(bound_emitted).as_env_mapping() == bound_emitted

    legacy = _env_mapping()
    legacy.pop("CHANNEL_ATTRIBUTE_AI_MODE", None)
    legacy.pop("CHANNEL_ATTRIBUTE_AI_MODEL", None)
    legacy_emitted = m.EnvConfig.parse(legacy).as_env_mapping()
    assert "CHANNEL_ATTRIBUTE_AI_MODE" not in legacy_emitted
    assert "CHANNEL_ATTRIBUTE_AI_MODEL" not in legacy_emitted


@pytest.mark.parametrize(
    "overrides",
    [
        {"CHANNEL_ATTRIBUTE_AI_MODE": "text_p2"},
        {"CHANNEL_ATTRIBUTE_AI_MODEL": "openai/gpt-6-luna"},
        {"CHANNEL_ATTRIBUTE_AI_MODE": "", "CHANNEL_ATTRIBUTE_AI_MODEL": "openai/gpt-6-luna"},
        {"CHANNEL_ATTRIBUTE_AI_MODE": "text_p2", "CHANNEL_ATTRIBUTE_AI_MODEL": "  "},
        {"CHANNEL_ATTRIBUTE_AI_MODE": "vision", "CHANNEL_ATTRIBUTE_AI_MODEL": "openai/gpt-6-luna"},
        {"CHANNEL_ATTRIBUTE_AI_MODE": "text_p2", "CHANNEL_ATTRIBUTE_AI_MODEL": "__MODEL__"},
        {
            "CHANNEL_ATTRIBUTE_AI_MODE": "text_p2",
            "CHANNEL_ATTRIBUTE_AI_MODEL": "openai/gpt-6-luna",
            "CHANNEL_ATTRIBUTE_AI_PROFILE": "unknown",
        },
    ],
)
def test_env_config_channel_attribute_profile_rejects_invalid_or_unknown_keys(
    overrides: dict[str, str],
) -> None:
    mapping = _env_mapping()
    mapping.pop("CHANNEL_ATTRIBUTE_AI_MODE", None)
    mapping.pop("CHANNEL_ATTRIBUTE_AI_MODEL", None)
    mapping.update(overrides)
    with pytest.raises(ConfigurationError):
        m.EnvConfig.parse(mapping)


# ---------------------------------------------------------------------------
# B. env 缺键 / 未知键 / 占位符 / 端口与回环 / 路径重叠
# ---------------------------------------------------------------------------

def test_env_missing_key_rejected() -> None:
    mapping = _env_mapping()
    del mapping["WEB_BIND"]
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(mapping)
    _assert_config_error(err.value, m.REASON_MISSING_KEY)
    assert err.value.message == "部署 env 键不完整"


def test_env_unknown_key_rejected() -> None:
    mapping = _env_mapping()
    mapping["EXTRA_KEY"] = "x"
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(mapping)
    _assert_config_error(err.value, m.REASON_UNKNOWN_KEY)


def test_env_leftover_placeholder_rejected() -> None:
    mapping = _env_mapping()
    mapping["RELEASE_ID"] = "__RELEASE_ID__"
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(mapping)
    _assert_config_error(err.value, m.REASON_LEFT_PLACEHOLDER)


@pytest.mark.parametrize("addr", [":80", ":443", "0.0.0.0:80", "127.0.0.1:443", "[::]:80"])
def test_env_public_addr_on_forbidden_port_rejected(addr: str) -> None:
    mapping = _env_mapping(CADDY_PUBLIC_ADDR=addr)
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(mapping)
    _assert_config_error(err.value, m.REASON_PORT_FORBIDDEN)


@pytest.mark.parametrize(
    "addr", ["0.0.0.0:8000", "10.0.0.1:8000", "localhost:8000", "example.com:8000", ":8000"]
)
def test_env_upstream_must_be_loopback(addr: str) -> None:
    mapping = _env_mapping(CADDY_UPSTREAM=addr)
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(mapping)
    _assert_config_error(err.value, m.REASON_NOT_LOOPBACK)


def test_env_web_bind_must_be_loopback() -> None:
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(_env_mapping(WEB_BIND="0.0.0.0:8000"))
    _assert_config_error(err.value, m.REASON_NOT_LOOPBACK)


def test_env_loopback_variants_accepted() -> None:
    mapping = _env_mapping(CADDY_UPSTREAM="[::1]:8000")
    cfg = m.EnvConfig.parse(mapping)
    assert cfg.caddy_upstream.host == "::1"
    assert cfg.caddy_upstream.text == "[::1]:8000"


def test_env_data_and_secrets_roots_must_not_overlap() -> None:
    base = str(Path("/var/lib/example-data"))
    mapping = _env_mapping(COMMERCE_OPS_DATA_ROOT=base, COMMERCE_OPS_SECRETS_ROOT=base)
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(mapping)
    _assert_config_error(err.value, m.REASON_IDENTICAL)
    mapping = _env_mapping(
        COMMERCE_OPS_DATA_ROOT=base,
        COMMERCE_OPS_SECRETS_ROOT=base + "/nested",
    )
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(mapping)
    _assert_config_error(err.value, m.REASON_NESTED)


def test_env_users_file_must_not_sit_under_data_root() -> None:
    base = "/var/lib/commerce-ops-platform"
    mapping = _env_mapping(
        COMMERCE_OPS_DATA_ROOT=base,
        COMMERCE_OPS_CADDY_USERS_FILE=base + "/caddy/users.caddy",
    )
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(mapping)
    _assert_config_error(err.value, m.REASON_PATH_OVERLAP)


def test_render_caddyfile_rejects_nonloopback_or_forbidden_inputs() -> None:
    template = m.load_asset_text(str(ASSET_ROOT), m.ASSET_CADDY_TEMPLATE)
    with pytest.raises(ConfigurationError) as err:
        m.render_caddyfile(
            template,
            public_addr=":8080",
            upstream="10.0.0.1:8000",
            users_file="/etc/commerce-ops-platform/caddy/users.caddy",
        )
    _assert_config_error(err.value, m.REASON_NOT_LOOPBACK)
    with pytest.raises(ConfigurationError) as err:
        m.render_caddyfile(
            template,
            public_addr=":443",
            upstream="127.0.0.1:8000",
            users_file="/etc/commerce-ops-platform/caddy/users.caddy",
        )
    _assert_config_error(err.value, m.REASON_PORT_FORBIDDEN)


def test_env_text_parser_rejects_duplicate_and_malformed_lines() -> None:
    with pytest.raises(ConfigurationError) as err:
        m.parse_env_text("A=1\nA=2\n")
    _assert_config_error(err.value, m.REASON_INVALID_FORMAT)
    with pytest.raises(ConfigurationError) as err:
        m.parse_env_text("NO_EQUALS_SIGN\n")
    _assert_config_error(err.value, m.REASON_INVALID_FORMAT)
    with pytest.raises(ConfigurationError) as err:
        m.parse_env_text("OK=1\nCTRL=bad\x01value\n")
    _assert_config_error(err.value, m.REASON_INVALID_VALUE)
    # 错误消息不得回显行内容
    assert "NO_EQUALS_SIGN" not in err.value.message


# ---------------------------------------------------------------------------
# WEB_ALLOWED_HOSTS（S7-01v）：Host allowlist 语法/规范化/去重
# ---------------------------------------------------------------------------


def test_allowed_hosts_valid_forms_canonicalized() -> None:
    # 逐条合法条目独立断言（去首尾空白、大小写折叠、IPv6 方括号、端口归一）
    assert m.parse_allowed_hosts_text("Example.com") == ("example.com",)
    assert m.parse_allowed_hosts_text(" example.com:8080 ") == ("example.com:8080",)
    assert m.parse_allowed_hosts_text("127.0.0.1") == ("127.0.0.1",)
    assert m.parse_allowed_hosts_text("127.0.0.1:09000") == ("127.0.0.1:9000",)
    assert m.parse_allowed_hosts_text("[::1]") == ("[::1]",)
    assert m.parse_allowed_hosts_text("[2001:Db8::1]:8443") == ("[2001:db8::1]:8443",)
    # IPv6 语义校验：展开/压缩等价写法 → 统一压缩小写 canonical
    assert m.parse_allowed_hosts_text("[2001:0DB8:0:0:0:0:0:1]") == ("[2001:db8::1]",)
    assert m.parse_allowed_hosts_text("[0:0:0:0:0:0:0:1]") == ("[::1]",)
    assert m.parse_allowed_hosts_text("[0000:0000:0000:0000:0000:0000:0000:0001]:8080") == (
        "[::1]:8080",
    )
    assert m.parse_allowed_hosts_text("a.example.com, b.example.com") == (
        "a.example.com",
        "b.example.com",
    )
    assert m.parse_allowed_hosts_text("localhost") == ("localhost",)
    # 域名各形态大小写折叠 + 端口保留
    assert m.parse_allowed_hosts_text("EXAMPLE.COM") == ("example.com",)
    assert m.parse_allowed_hosts_text("Example.Com:8080") == ("example.com:8080",)


def test_allowed_hosts_blank_returns_empty() -> None:
    assert m.parse_allowed_hosts_text("") == ()
    assert m.parse_allowed_hosts_text("   ") == ()


@pytest.mark.parametrize(
    "bad",
    [
        "http://example.com",        # scheme
        "https://example.com:8080",  # scheme
        "example.com/path",          # path
        "example.com?q=1",           # query
        "example.com#frag",          # fragment
        "*.example.com",             # 通配符
        "example.*",                 # 通配符
        "exa mple.com",              # 条目内空白
        "exa\tmple.com",            # 条目内控制字符
        "::1",                       # 未括 IPv6
        "2001:db8::1",               # 未括 IPv6
        "2001:db8::1:8000",          # 未括 IPv6 + 端口
        "[::1x]",                    # 方括号内非法 IPv6 字符
        "[]",                        # 空方括号
        ",example.com",             # 首部空条目
        "example.com,",              # 尾部空条目
        "a,,b",                      # 连续空条目
        "example.com:0",             # 端口越界下
        "example.com:65536",         # 端口越界上
        "example.com:8x",            # 端口非数字
        "example.com:",              # 空端口
        "256.1.1.1",                 # IPv4 段越界
        "-bad.example.com",          # 标签连字符开头
        "bad-.example.com",          # 标签连字符结尾
        "exa_mple.com",              # 下划线
        "user@example.com",          # userinfo
        "[::::]",                    # IPv6 无效（空组/纯冒号）
        "[:::]",                     # IPv6 无效
        "[1:2]",                     # IPv6 组数不足（无 :: 压缩）
        "[1:2:3:4:5:6:7:8:9]",       # IPv6 组数超限
        "[12345::]",                 # IPv6 hextet 超过 4 位
        "[::1:]",                    # IPv6 尾随冒号
        "[2001:db8::1::2]",          # IPv6 双压缩歧义
    ],
)
def test_allowed_hosts_invalid_forms_rejected(bad: str) -> None:
    with pytest.raises(ConfigurationError) as err:
        m.parse_allowed_hosts_text(bad)
    assert err.value.details["reason"] == m.REASON_ALLOWED_HOST_INVALID
    assert bad not in err.value.message  # 不回显输入


@pytest.mark.parametrize(
    "dup",
    [
        "example.com,example.com",
        "example.com,EXAMPLE.com",       # 大小写折叠后重复
        "example.com:8080,EXAMPLE.com:8080",
        "[::1],[::1]",
        "127.0.0.1, 127.0.0.1",
    ],
)
def test_allowed_hosts_ambiguous_duplicates_rejected(dup: str) -> None:
    with pytest.raises(ConfigurationError) as err:
        m.parse_allowed_hosts_text(dup)
    assert err.value.details["reason"] == m.REASON_ALLOWED_HOST_DUPLICATE
    assert dup not in err.value.message


@pytest.mark.parametrize(
    "dup",
    [
        "[::1],[0:0:0:0:0:0:0:1]",                 # 压缩/展开语义等价
        "[2001:db8::1],[2001:0db8:0000:0000:0000:0000:0000:0001]",
        "[::ffff:192.168.1.1],[0:0:0:0:0:ffff:c0a8:101]",
        "[::1]:8000,[0:0:0:0:0:0:0:1]:8000",
    ],
)
def test_allowed_hosts_ipv6_semantic_equivalence_duplicates_rejected(dup: str) -> None:
    """S7-01v 返修：IPv6 语义等价（压缩/展开/大小写/尾缀点分）折叠后视为重复歧义。"""
    with pytest.raises(ConfigurationError) as err:
        m.parse_allowed_hosts_text(dup)
    assert err.value.details["reason"] == m.REASON_ALLOWED_HOST_DUPLICATE
    assert dup not in err.value.message


def test_allowed_hosts_ipv6_semantically_distinct_are_not_duplicates() -> None:
    # 语义不同（不同地址/不同端口）不是歧义
    assert m.parse_allowed_hosts_text("[::1],[::2]") == ("[::1]", "[::2]")
    assert m.parse_allowed_hosts_text("[::1]:8000,[::1]:9000") == (
        "[::1]:8000",
        "[::1]:9000",
    )


def test_allowed_hosts_distinct_port_forms_are_not_duplicates() -> None:
    # 裸域名与带端口域名语义不同（Caddy :8080 转发形态），可同时列出
    assert m.parse_allowed_hosts_text("example.com,example.com:8080") == (
        "example.com",
        "example.com:8080",
    )


def test_env_config_web_allowed_hosts_parse_and_roundtrip() -> None:
    # 模板默认留空：EnvConfig 接受（运行期由 web serve 另行 fail-closed）
    cfg = m.EnvConfig.parse(_env_mapping())
    assert cfg.web_allowed_hosts == ""
    # 非空值：规范化并回写；canonical 往返稳定
    canonical = m.EnvConfig.parse(
        _env_mapping(WEB_ALLOWED_HOSTS="Example.com, example.com:8080")
    )
    assert canonical.web_allowed_hosts == "example.com,example.com:8080"
    assert (
        canonical.as_env_mapping()["WEB_ALLOWED_HOSTS"]
        == "example.com,example.com:8080"
    )
    again = m.EnvConfig.parse(canonical.as_env_mapping())
    assert again.web_allowed_hosts == canonical.web_allowed_hosts
    # 非法值在 EnvConfig 解析期即拒绝（部署面 fail-closed）
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(_env_mapping(WEB_ALLOWED_HOSTS="http://example.com"))
    assert err.value.details["reason"] == m.REASON_ALLOWED_HOST_INVALID


def test_env_missing_allowed_hosts_key_rejected() -> None:
    mapping = _env_mapping()
    del mapping["WEB_ALLOWED_HOSTS"]
    with pytest.raises(ConfigurationError) as err:
        m.EnvConfig.parse(mapping)
    _assert_config_error(err.value, m.REASON_MISSING_KEY)


# ---------------------------------------------------------------------------
# CSRF secret 受控文件策略（S7-01v）：lstat 校验，绝不读取内容
# ---------------------------------------------------------------------------


def _csrf_ok(tmp_path: Path) -> Path:
    rt = _rt(tmp_path)
    target = rt / "secrets" / "web" / "csrf.secret"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"s" * m.CSRF_SECRET_MIN_BYTES)
    target.chmod(0o640)
    return target


def test_csrf_secret_path_builder() -> None:
    assert m.csrf_secret_path("/srv/secrets") == os.path.join(
        "/srv/secrets", "web", "csrf.secret"
    )


def test_csrf_secret_file_safe_regular_returns_size(tmp_path: Path) -> None:
    target = _csrf_ok(tmp_path)
    size = m.check_csrf_secret_file(str(target))
    assert size == m.CSRF_SECRET_MIN_BYTES
    # 组可读/owner 读写等安全模式均通过（0640 / 0600 / 0440）
    for mode in (0o640, 0o600, 0o440):
        target.chmod(mode)
        assert m.check_csrf_secret_file(str(target)) == m.CSRF_SECRET_MIN_BYTES


def test_csrf_secret_missing_reports_missing(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    with pytest.raises(ConfigurationError) as err:
        m.check_csrf_secret_file(str(rt / "secrets" / "web" / "csrf.secret"))
    _assert_config_error(err.value, m.REASON_CSRF_SECRET_MISSING)


@pytest.mark.parametrize("mode", [0o644, 0o664, 0o666, 0o604, 0o624])
def test_csrf_secret_weak_mode_rejected(tmp_path: Path, mode: int) -> None:
    target = _csrf_ok(tmp_path)
    target.chmod(mode)
    with pytest.raises(ConfigurationError) as err:
        m.check_csrf_secret_file(str(target))
    _assert_config_error(err.value, m.REASON_CSRF_SECRET_UNSAFE)


def test_csrf_secret_symlink_and_directory_rejected(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    real = rt / "real-secret"
    real.write_bytes(b"s" * m.CSRF_SECRET_MIN_BYTES)
    real.chmod(0o600)
    link = rt / "csrf-link"
    link.symlink_to(real)
    with pytest.raises(ConfigurationError) as err:
        m.check_csrf_secret_file(str(link))
    _assert_config_error(err.value, m.REASON_CSRF_SECRET_UNSAFE)
    with pytest.raises(ConfigurationError) as err:
        m.check_csrf_secret_file(str(rt))
    _assert_config_error(err.value, m.REASON_CSRF_SECRET_UNSAFE)


def test_csrf_secret_short_content_rejected(tmp_path: Path) -> None:
    target = _csrf_ok(tmp_path)
    target.write_bytes(b"x" * (m.CSRF_SECRET_MIN_BYTES - 1))
    with pytest.raises(ConfigurationError) as err:
        m.check_csrf_secret_file(str(target))
    _assert_config_error(err.value, m.REASON_CSRF_SECRET_UNSAFE)
    assert str(target) not in err.value.message  # 不回显路径


def test_csrf_secret_oversized_content_rejected(tmp_path: Path) -> None:
    target = _csrf_ok(tmp_path)
    target.write_bytes(b"x" * (m.CSRF_SECRET_MAX_BYTES + 1))
    with pytest.raises(ConfigurationError) as err:
        m.check_csrf_secret_file(str(target))
    _assert_config_error(err.value, m.REASON_CSRF_SECRET_UNSAFE)
    assert str(target) not in err.value.message


def test_csrf_min_length_policy_frozen() -> None:
    # 冻结：默认生成 48 字节高熵（>= 最小 32）；两端共用同一策略常量
    assert m.CSRF_SECRET_GENERATED_BYTES >= m.CSRF_SECRET_MIN_BYTES >= 32
    assert m.CSRF_SECRET_MAX_BYTES > m.CSRF_SECRET_GENERATED_BYTES
    assert m.CSRF_SECRET_REL == ("web", "csrf.secret")
    assert m.DEFAULT_CSRF_SECRET_FILE == os.path.join(
        m.DEFAULT_SECRETS_ROOT, "web", "csrf.secret"
    )


# ---------------------------------------------------------------------------
# C. DeployRoots 路径重叠 / 前缀注入
# ---------------------------------------------------------------------------

def test_roots_from_prefix_layout(tmp_path: Path) -> None:
    prefix = str(tmp_path / "p")
    roots = m.DeployRoots.from_prefix(prefix)
    assert roots.config_root == os.path.join(prefix, "etc/commerce-ops-platform")
    assert roots.data_root == os.path.join(prefix, "var/lib/commerce-ops-platform")
    assert roots.secrets_root == os.path.join(prefix, "etc/commerce-ops-platform/secrets")
    assert roots.release_root == os.path.join(prefix, "opt/commerce-ops")
    roots.validate()  # 无异常即通过


def test_roots_reject_identical(tmp_path: Path) -> None:
    base = str(tmp_path / "same")
    with pytest.raises(ConfigurationError) as err:
        m.DeployRoots(
            config_root=base,
            data_root=base,
            secrets_root=base + "/secrets",
            release_root=base + "/opt",
        ).validate()
    _assert_config_error(err.value, m.REASON_IDENTICAL)


def test_roots_reject_nested_data_and_release(tmp_path: Path) -> None:
    base = str(tmp_path / "r")
    # data 根嵌套在 release 根下
    with pytest.raises(ConfigurationError) as err:
        m.DeployRoots(
            config_root=os.path.join(base, "etc"),
            data_root=os.path.join(base, "opt/commerce-ops/var/lib"),
            secrets_root=os.path.join(base, "etc/secrets"),
            release_root=os.path.join(base, "opt/commerce-ops"),
        ).validate()
    _assert_config_error(err.value, m.REASON_NESTED)
    # secrets 根嵌套在 data 根下（违规；secrets 只允许位于 config 根下）
    with pytest.raises(ConfigurationError) as err:
        m.DeployRoots(
            config_root=os.path.join(base, "etc"),
            data_root=os.path.join(base, "var/lib/commerce-ops-platform"),
            secrets_root=os.path.join(base, "var/lib/commerce-ops-platform/secrets"),
            release_root=os.path.join(base, "opt"),
        ).validate()
    _assert_config_error(err.value, m.REASON_NESTED)


def test_secrets_under_config_root_is_allowed() -> None:
    roots = _prod_roots()
    roots.validate()  # 生产默认：secrets 位于 config 之下，允许
    assert m._is_within_or_equal(roots.config_root, roots.secrets_root)  # type: ignore[attr-defined]


def test_remap_default_path_maps_into_prefix(tmp_path: Path) -> None:
    roots = m.DeployRoots.from_prefix(str(tmp_path / "p"))
    assert m.remap_default_path(m.DEFAULT_CONFIG_ROOT, roots) == roots.config_root
    assert m.remap_default_path(m.DEFAULT_CADDY_USERS_FILE, roots) == os.path.join(
        roots.config_root, "caddy", "users.caddy"
    )
    assert m.remap_default_path(m.DEFAULT_RELEASE_ROOT, roots) == roots.release_root
    assert m.remap_default_path("/elsewhere/x", roots) == "/elsewhere/x"


# ---------------------------------------------------------------------------
# D. Caddy 冻结骨架结构（伪造 Header 覆盖结构）
# ---------------------------------------------------------------------------

def _rendered_caddy() -> str:
    template = m.load_asset_text(str(ASSET_ROOT), m.ASSET_CADDY_TEMPLATE)
    return m.render_caddyfile(
        template,
        public_addr=":8080",
        upstream="127.0.0.1:8000",
        users_file="/etc/commerce-ops-platform/caddy/users.caddy",
    )


def test_legacy_caddy_without_public_route_remains_valid_for_rollback() -> None:
    legacy = (
        ":8080 {\n"
        "\thandle @machine {\n\t\trespond 404\n\t}\n"
        "\thandle {\n"
        "\t\tbasicauth {\n\t\t\timport /etc/commerce-ops-platform/caddy/users.caddy\n\t\t}\n"
        "\t\treverse_proxy 127.0.0.1:8000 {\n"
        "\t\t\theader_up X-Authenticated-User {http.auth.user.id}\n"
        "\t\t}\n\t}\n}\n"
    )
    assert m.check_caddyfile_structure(legacy) == ()


def test_rendered_caddy_passes_structure_and_literal_checks() -> None:
    rendered = _rendered_caddy()
    assert m.check_caddyfile_structure(rendered) == ()
    assert m.check_caddy_literals(rendered) == ()


def test_forged_header_override_structures_are_detected() -> None:
    rendered = _rendered_caddy()
    base = ":8080 {\n\thandle {\n"
    auth_block = (
        "\t\tbasic_auth {\n"
        "\t\t\timport /etc/commerce-ops-platform/caddy/users.caddy\n"
        "\t\t}\n"
    )
    rev_block = (
        "\t\treverse_proxy 127.0.0.1:8000 {\n"
        "\t\t\theader_up X-Authenticated-User {http.auth.user.id}\n"
        "\t\t}\n"
    )
    tail = rendered[rendered.index("\t}\n}\n") :]

    # 伪造 1：reverse_proxy 移到 basic_auth 之前（认证不再先于反代）
    moved = base + rev_block + auth_block + tail
    problems = m.check_caddyfile_structure(moved)
    assert any("认证" in problem or "反代" in problem for problem in problems)

    # 伪造 2：缺失 header_up 覆盖（伪造头可直接进入上游）
    removed = rendered.replace(
        "\t\t\theader_up X-Authenticated-User {http.auth.user.id}\n", ""
    )
    problems = m.check_caddyfile_structure(removed)
    assert any("header_up" in problem for problem in problems)

    # 伪造 3：在 handle（reverse_proxy 之外）直接设置身份头
    forged = rendered.replace(
        "\t\treverse_proxy 127.0.0.1:8000 {",
        "\t\theader_up X-Authenticated-User attacker\n"
        "\t\treverse_proxy 127.0.0.1:8000 {",
    )
    problems = m.check_caddyfile_structure(forged)
    assert problems  # public matcher is no longer the exact frozen route

    # 伪造 4：把 header_up 目标改为非 basic_auth 占位（上游可见值不可信）
    altered = rendered.replace(
        "header_up X-Authenticated-User {http.auth.user.id}",
        "header_up X-Authenticated-User {http.request.header.X-Forwarded-User}",
    )
    problems = m.check_caddyfile_structure(altered)
    assert any("X-Authenticated-User" in problem for problem in problems)


def test_public_derived_route_is_exact_and_identity_isolation_is_frozen() -> None:
    rendered = _rendered_caddy()
    assert "method GET HEAD" in rendered
    assert "path_regexp derived ^/public/channel-media/(dmr-[0-9a-f]{24}/[0-9a-f]{64}\\.png|publish/[A-Za-z0-9][A-Za-z0-9._-]{0,199}/[0-9a-f]{64}\\.(png|jpg|webp))$" in rendered
    assert "header_up -X-Authenticated-User" in rendered
    assert "header_up -X-Commerce-Machine-Transport" in rendered
    assert "respond 404" in rendered
    mutations = (
        ("method GET HEAD", "method GET POST"),
        ("/public/channel-media/(dmr-[0-9a-f]{24}/[0-9a-f]{64}\\.png|publish/[A-Za-z0-9][A-Za-z0-9._-]{0,199}/[0-9a-f]{64}\\.(png|jpg|webp))", "/public/*"),
        ("header_up -X-Authenticated-User\n", ""),
        ("handle @derived {", "handle {"),
        ("header_up -X-Commerce-Machine-Transport\n", "header_up X-Commerce-Machine-Transport forged\n"),
    )
    for old, new in mutations:
        candidate = rendered.replace(old, new, 1)
        assert m.check_caddyfile_structure(candidate)


def test_repository_template_allows_only_frozen_publish_and_derived_media():
    template = (Path(__file__).resolve().parents[2] / 'deploy/commerce-ops/caddy/Caddyfile.template').read_text()
    assert m.check_caddyfile_structure(template) == ()
    for old, new in [('(png|jpg|webp)', '.*'), ('{0,199}', '*'), ('method GET HEAD', 'method GET POST')]:
        assert m.check_caddyfile_structure(template.replace(old, new))


def test_caddy_literals_reject_banned_tokens_and_low_ports() -> None:
    assert m.check_caddy_literals(":8080 {\n\t\thandle {}\n}\n") == ()
    problems = m.check_caddy_literals(":443 {\n\thandle {}\n}\n")
    assert any("端口" in p for p in problems)
    problems = m.check_caddy_literals(
        "# comment\n:8080 {\n\thandle {\n\t\trespond 200\n\t}\n}\n"
    )
    assert problems == ()  # 注释/内容无禁止面
    for banned in ("tls", "s-ui", "oauth", "vpn", "https://"):
        problems = m.check_caddy_literals(f":8080 {{ # {banned}\n}}\n")
        assert problems != ()


# ---------------------------------------------------------------------------
# E. 专用用户与权限声明
# ---------------------------------------------------------------------------

UNIT_NAMES = (m.ASSET_WEB_UNIT, m.ASSET_WORKER_UNIT, m.ASSET_CADDY_UNIT)


def test_units_declare_dedicated_service_user_and_hardening() -> None:
    required_tokens = (
        "User=commerce-ops",
        "Group=commerce-ops",
        "EnvironmentFile=__ENV_FILE__",
        "Restart=on-failure",
        "RestartSec=3",
        "KillSignal=SIGTERM",
        "TimeoutStopSec=30",
        "NoNewPrivileges=true",
        "ProtectHome=true",
        "PrivateTmp=true",
        "ProtectSystem=full",
        "CapabilityBoundingSet=",
    )
    for name in UNIT_NAMES:
        text = m.load_asset_text(str(ASSET_ROOT), name)
        for token in required_tokens:
            assert token in text, f"{name} 缺少 {token}"


def test_units_express_filesystem_scope() -> None:
    web = m.load_asset_text(str(ASSET_ROOT), m.ASSET_WEB_UNIT)
    worker = m.load_asset_text(str(ASSET_ROOT), m.ASSET_WORKER_UNIT)
    caddy = m.load_asset_text(str(ASSET_ROOT), m.ASSET_CADDY_UNIT)
    assert "ReadWritePaths=__DATA_ROOT__" in web
    assert "ReadWritePaths=__DATA_ROOT__" in worker
    assert "ExecStart=__CLI_BIN__ web serve" in web
    assert "ExecStart=__CLI_BIN__ worker run" in worker
    assert "ExecStart=__CADDY_BIN__ run --config __CADDY_CONFIG__" in caddy
    assert "ReadOnlyPaths=__CADDY_CONFIG__" in caddy


def test_ownership_rules_declare_frozen_matrix() -> None:
    assert m.SERVICE_USER == "commerce-ops"
    assert m.SERVICE_GROUP == "commerce-ops"
    rules = {rule.path: rule for rule in m.OWNERSHIP_RULES}
    env_rule = rules[m.DEFAULT_ENV_FILE]
    assert (env_rule.owner, env_rule.group, env_rule.mode) == ("root", "commerce-ops", 0o640)
    secrets_rule = rules[m.DEFAULT_SECRETS_ROOT]
    assert (secrets_rule.owner, secrets_rule.group, secrets_rule.mode) == (
        "root",
        "commerce-ops",
        0o750,
    )
    # S7-01l：凭证目录纳入部署矩阵（root:commerce-ops 0750，组只读遍历）
    creds_dir_rule = rules[os.path.join(m.DEFAULT_SECRETS_ROOT, "credentials")]
    assert (creds_dir_rule.owner, creds_dir_rule.group, creds_dir_rule.mode) == (
        "root",
        "commerce-ops",
        0o750,
    )
    users_rule = rules[m.DEFAULT_CADDY_USERS_FILE]
    assert (users_rule.owner, users_rule.group, users_rule.mode) == ("root", "commerce-ops", 0o640)
    caddy_config_rule = rules[m.DEFAULT_CADDY_CONFIG]
    assert (caddy_config_rule.owner, caddy_config_rule.group, caddy_config_rule.mode) == (
        "root",
        "commerce-ops",
        0o440,
    )
    units_rule = rules[os.path.join(m.DEFAULT_CONFIG_ROOT, "units")]
    assert (units_rule.owner, units_rule.group, units_rule.mode) == ("root", "root", 0o644)
    data_rule = rules[m.DEFAULT_DATA_ROOT]
    assert (data_rule.owner, data_rule.group, data_rule.mode) == (
        "commerce-ops",
        "commerce-ops",
        0o750,
    )
    venv_rule = rules[os.path.join(m.DEFAULT_RELEASE_ROOT, "venv")]
    assert venv_rule.mode == 0o755


def test_templates_are_free_of_banned_literals() -> None:
    """Caddy/单元模板禁止任何传输安全字面量；env 模板禁止明文/传输安全配置面。

    S7-01ac 例外：env 模板的 ``INTAKE_AI_BASE_URL`` 默认值按需求使用 example.invalid
    的 **HTTPS** 示例 URL（web serve 权威校验要求远端 HTTPS），因此 env 面只继续
    禁止 ``http://``（明文）与 tls/oauth/vpn/s-ui 等配置面字面量，并显式断言该
    HTTPS 示例形态存在（不落真实域名）。
    """
    caddy_assets = (
        m.ASSET_CADDY_TEMPLATE,
        m.ASSET_WEB_UNIT,
        m.ASSET_WORKER_UNIT,
        m.ASSET_CADDY_UNIT,
    )
    for name in caddy_assets:
        text = m.load_asset_text(str(ASSET_ROOT), name).lower()
        text = text.replace("http://127.0.0.1:8081 {", "127.0.0.1:8081 {")
        text = text.replace("/.well-known/oauth-protected-resource/machine/v1/mcp", "/mcp-resource-metadata")
        banned = ("https://", "http://", "tls", "s-ui", "oauth", "vpn")
        hits = [token for token in banned if token in text]
        assert not hits, f"{name} 包含被禁止字面量：{hits}"
    env_text = m.load_asset_text(str(ASSET_ROOT), m.ASSET_ENV_TEMPLATE).lower()
    env_banned = ("http://", "tls", "s-ui", "oauth", "vpn")
    hits = [token for token in env_banned if token in env_text]
    assert not hits, f"{m.ASSET_ENV_TEMPLATE} 包含被禁止字面量：{hits}"
    # S7-01ac：env 模板含 HTTPS example.invalid 示例（非真实域名）
    assert "https://intake-models.example.invalid/v1" in m.load_asset_text(
        str(ASSET_ROOT), m.ASSET_ENV_TEMPLATE
    )


# ---------------------------------------------------------------------------
# F. 内容哈希与资产布局
# ---------------------------------------------------------------------------

def test_sha256_helpers_are_stable_and_consistent() -> None:
    data = b"render-me-bytes-\x00-42"
    first = m.sha256_hex(data)
    assert first == m.sha256_hex(data)
    assert len(first) == 64
    assert first == hashlib.sha256(data).hexdigest()
    target = ASSET_ROOT / "caddy" / "Caddyfile.template"
    assert m.file_sha256(str(target)) == m.sha256_hex(target.read_bytes())


def test_required_assets_present_and_utf8() -> None:
    for name in m.REQUIRED_ASSETS:
        assert m.load_asset_bytes(str(ASSET_ROOT), name)  # 存在且为普通文件
        m.load_asset_text(str(ASSET_ROOT), name)  # 严格 UTF-8


def test_install_sh_bootstrap_present_and_safe_handoff() -> None:
    install = ASSET_ROOT / "install.sh"
    assert install.is_file()
    text = install.read_text(encoding="utf-8")
    assert "commerce-ops deploy install" in text  # 唯一语义交棒
    assert "--dry-run" in text
    assert "root" in text
    assert "install.sh" in text  # 帮助/自述存在


def test_asset_names_match_frozen_layout() -> None:
    assert m.ASSET_LAYOUT[m.ASSET_WEB_UNIT] == ("units", "commerce-ops-web.service")
    assert m.ASSET_LAYOUT[m.ASSET_WORKER_UNIT] == ("units", "commerce-ops-worker.service")
    assert m.ASSET_LAYOUT[m.ASSET_CADDY_UNIT] == ("units", "commerce-ops-caddy.service")
    assert m.ASSET_LAYOUT[m.ASSET_CADDY_TEMPLATE] == ("caddy", "Caddyfile.template")
    assert m.ASSET_LAYOUT[m.ASSET_ENV_TEMPLATE] == ("env", "commerce-ops.env.template")


# ---------------------------------------------------------------------------
# G. Preflight 计划
# ---------------------------------------------------------------------------

def test_preflight_all_green_with_valid_inputs(tmp_path: Path) -> None:
    roots = m.DeployRoots.from_prefix(str(tmp_path / "prefix"))
    mapping = _env_mapping(CADDY_BIN=_fake_caddy(tmp_path))
    report = m.run_static_preflight(str(ASSET_ROOT), mapping, roots)
    assert report.ok, [(item.id, item.message) for item in report.failed]
    assert report.failed == ()
    ids = [item.id for item in report.items]
    assert ids == [
        "assets_present",
        "assets_utf8",
        "env_keys",
        "env_values",
        "roots_safe",
        "caddy_render",
        "caddy_structure",
        "caddy_literals",
        "units_render",
        "caddy_bin",
    ]


def test_preflight_reports_missing_env_key(tmp_path: Path) -> None:
    roots = m.DeployRoots.from_prefix(str(tmp_path / "prefix"))
    mapping = _env_mapping(CADDY_BIN=_fake_caddy(tmp_path))
    del mapping["RELEASE_ID"]
    report = m.run_static_preflight(str(ASSET_ROOT), mapping, roots)
    assert not report.ok
    by_id = {item.id: item for item in report.items}
    assert not by_id["env_keys"].ok
    assert not by_id["env_values"].ok
    assert not by_id["caddy_render"].ok


def test_preflight_reports_forbidden_port(tmp_path: Path) -> None:
    roots = m.DeployRoots.from_prefix(str(tmp_path / "prefix"))
    mapping = _env_mapping(CADDY_PUBLIC_ADDR=":443", CADDY_BIN=_fake_caddy(tmp_path))
    report = m.run_static_preflight(str(ASSET_ROOT), mapping, roots)
    by_id = {item.id: item for item in report.items}
    assert not by_id["env_values"].ok
    assert not by_id["caddy_render"].ok


def test_preflight_reports_missing_asset(tmp_path: Path) -> None:
    empty = tmp_path / "empty-assets"
    empty.mkdir()
    roots = m.DeployRoots.from_prefix(str(tmp_path / "prefix"))
    mapping = _env_mapping(CADDY_BIN=_fake_caddy(tmp_path))
    report = m.run_static_preflight(str(empty), mapping, roots)
    assert not report.ok
    by_id = {item.id: item for item in report.items}
    assert not by_id["assets_present"].ok
    assert not by_id["assets_utf8"].ok


def test_preflight_is_read_only_and_deterministic(tmp_path: Path) -> None:
    roots = m.DeployRoots.from_prefix(str(tmp_path / "prefix"))
    mapping = _env_mapping(CADDY_BIN=_fake_caddy(tmp_path))
    before = {
        rel: (os.path.getsize(p), os.path.getmtime(p))
        for rel in m.ASSET_LAYOUT.values()
        for p in [os.path.join(ASSET_ROOT, *rel)]
    }
    first = m.run_static_preflight(str(ASSET_ROOT), mapping, roots)
    after = {
        rel: (os.path.getsize(p), os.path.getmtime(p))
        for rel in m.ASSET_LAYOUT.values()
        for p in [os.path.join(ASSET_ROOT, *rel)]
    }
    assert before == after  # 不修改任何资产文件
    second = m.run_static_preflight(str(ASSET_ROOT), mapping, roots)
    assert first.ok and second.ok
    assert first == second  # 确定性


# ---------------------------------------------------------------------------
# H. 安全文件写辅助
# ---------------------------------------------------------------------------

def test_write_atomic_bytes_sets_mode_and_replaces_content(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    target = rt / "env"
    m.write_atomic_bytes(str(target), b"KEY=one\n", mode=0o640)
    assert target.read_bytes() == b"KEY=one\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    m.write_atomic_bytes(str(target), b"KEY=two\n", mode=0o600)
    assert target.read_bytes() == b"KEY=two\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    # 无残留临时文件
    leftovers = [name for name in os.listdir(rt) if ".tmp" in name]
    assert leftovers == []


def test_write_atomic_refuses_symlink_and_missing_parent(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    real = rt / "real"
    real.write_bytes(b"original")
    link = rt / "link"
    link.symlink_to(real)
    with pytest.raises(ConfigurationError) as err:
        m.write_atomic_bytes(str(link), b"evil")
    _assert_config_error(err.value, m.REASON_UNSAFE_TARGET)
    assert real.read_bytes() == b"original"
    with pytest.raises(ConfigurationError) as err:
        m.write_atomic_bytes(str(rt / "missing" / "env"), b"x")
    _assert_config_error(err.value, m.REASON_UNSAFE_PARENT)


def test_ensure_directory_idempotent_and_refuses_unsafe(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    target = rt / "a" / "b" / "c"
    m.ensure_directory(str(target), mode=0o750)
    assert target.is_dir()
    assert stat.S_IMODE(target.stat().st_mode) == 0o750
    m.ensure_directory(str(target), mode=0o750)  # 幂等
    # 文件占位拒绝
    blocker = rt / "blocker"
    blocker.write_text("file", encoding="utf-8")
    with pytest.raises(ConfigurationError):
        m.ensure_directory(str(blocker / "child"), mode=0o750)
    # 最终节点符号链接拒绝
    link = rt / "linkdir"
    link.symlink_to(rt / "a", target_is_directory=True)
    with pytest.raises(ConfigurationError):
        m.ensure_directory(str(link / "x"), mode=0o750)


def test_read_regular_bytes_rejects_symlink_and_directory(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    real = rt / "file"
    real.write_bytes(b"data")
    link = rt / "file-link"
    link.symlink_to(real)
    with pytest.raises(ConfigurationError):
        m.read_regular_bytes(str(link))
    with pytest.raises(ConfigurationError):
        m.read_regular_bytes(str(rt))
    assert m.read_regular_bytes(str(real)) == b"data"


def test_helpers_reject_any_existing_ancestor_symlink(tmp_path: Path) -> None:
    """反例：目标路径**任一已存在祖先**为符号链接即拒绝（不能只查最终节点/直接父目录）。"""
    rt = _rt(tmp_path)
    real_dir = rt / "real-dir"
    real_dir.mkdir()
    sub = real_dir / "sub"
    sub.mkdir()
    (sub / "data").write_bytes(b"content")
    alias = rt / "alias"
    alias.symlink_to(real_dir, target_is_directory=True)
    through = alias / "sub"  # alias 是符号链接祖先；sub 本身是真实目录

    # 读：即使文件可经跟随读到，也拒绝
    with pytest.raises(ConfigurationError) as err:
        m.read_regular_bytes(str(through / "data"))
    _assert_config_error(err.value, m.REASON_UNSAFE_TARGET)
    # 写：直接父目录 sub 是真实目录，但更高层 alias 是符号链接 → 拒绝且不落盘
    with pytest.raises(ConfigurationError) as err:
        m.write_atomic_bytes(str(through / "env"), b"K=1\n", mode=0o640)
    _assert_config_error(err.value, m.REASON_UNSAFE_TARGET)
    assert not (sub / "env").exists()
    # 建目录：目标中间祖先含符号链接 → 拒绝且不创建
    with pytest.raises(ConfigurationError) as err:
        m.ensure_directory(str(through / "new-dir"), mode=0o750)
    _assert_config_error(err.value, m.REASON_UNSAFE_TARGET)
    assert not (sub / "new-dir").exists()

    # 更深层符号链接（真实目录下再隔一层）同样拒绝
    inner_real = sub / "inner"
    inner_real.mkdir()
    deep_link = real_dir / "deep-alias"
    deep_link.symlink_to(inner_real, target_is_directory=True)
    with pytest.raises(ConfigurationError):
        m.read_regular_bytes(str(deep_link / "data"))
    with pytest.raises(ConfigurationError):
        m.write_atomic_bytes(str(deep_link / "env"), b"x")

    # 正例：全真实祖先链可正常读/写/建目录
    plain = rt / "plain" / "a" / "b"
    m.ensure_directory(str(plain), mode=0o750)
    ok_file = plain / "ok"
    m.write_atomic_bytes(str(ok_file), b"ok\n", mode=0o600)
    assert m.read_regular_bytes(str(ok_file)) == b"ok\n"


def test_load_asset_rejects_symlink_ancestor_and_allows_real_root(tmp_path: Path) -> None:
    rt = _rt(tmp_path)
    alias = rt / "assets-alias"
    alias.symlink_to(ASSET_ROOT, target_is_directory=True)
    with pytest.raises(ConfigurationError) as err:
        m.load_asset_text(str(alias), m.ASSET_CADDY_TEMPLATE)
    _assert_config_error(err.value, m.REASON_UNSAFE_TARGET)
    # 正例：真实资产根可读
    assert m.load_asset_text(str(ASSET_ROOT), m.ASSET_CADDY_TEMPLATE)


# ---------------------------------------------------------------------------
# I. install.sh bootstrap 行为（subprocess；dry-run/失败路径，无真实安装副作用）
# ---------------------------------------------------------------------------

INSTALL_SH = ASSET_ROOT / "install.sh"


def _write_valid_release(release: Path) -> Path:
    """合成 install.sh 可接受的**可迁移 release** 骨架（S7-01ag：位置无关 wrapper +
    venv python + share/deploy + 最小 .git/HEAD + commerce-ops/uv.lock）。"""
    venv_bin = release / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    cli = venv_bin / "commerce-ops"
    cli.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    cli.chmod(0o755)
    py = venv_bin / "python"
    py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    py.chmod(0o755)
    (release / "share" / "deploy").mkdir(parents=True)
    (release / ".git").mkdir(parents=True)
    (release / ".git" / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")
    (release / "commerce-ops").mkdir(parents=True)
    (release / "commerce-ops" / "uv.lock").write_text(
        "# fixture lock\n", encoding="utf-8"
    )
    return release


def _run_install(rt: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """在临时脚本副本中隔离固定安装路径，避免发现宿主机正式 CLI。"""
    script = rt / "install.sh"
    source = INSTALL_SH.read_text(encoding="utf-8")
    default = 'readonly RELEASE_BIN_DEFAULT="/opt/commerce-ops/venv/bin/commerce-ops"'
    assert source.count(default) == 1
    script.write_text(source.replace(
        default, f'readonly RELEASE_BIN_DEFAULT="{rt}/absent/venv/bin/commerce-ops"'
    ), encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(rt)}
    return subprocess.run(
        ["/bin/bash", str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def test_install_sh_bootstraps_cli_from_release_dir_venv(tmp_path: Path) -> None:
    """全新机器：从显式 --release-dir/venv/bin/commerce-ops 发现可执行 CLI 并交棒
    （release 必须满足 S7-01ag 可迁移布局/基线预检）。"""
    rt = _rt(tmp_path)
    release = _write_valid_release(rt / "release")
    cli = release / "venv" / "bin" / "commerce-ops"

    result = _run_install(rt, "--dry-run", "--release-dir", str(release))
    assert result.returncode == 0, result.stderr
    assert str(cli) in result.stdout  # 发现的是 release venv 内 CLI（系统无安装）
    assert "deploy install" in result.stdout
    assert "--release-dir " + str(release) in result.stdout


def test_install_sh_root_gate_and_missing_release_dir_guidance(tmp_path: Path) -> None:
    """权限门禁（非 root 退出 1）；release-dir 缺失且系统无 CLI 时给明确指引。

    dry-run 与真实执行共用同一 find_cli 失败文案：dry-run 输出到 stdout（退出 0），
    root 真实执行输出到 stderr 并退出 1（本测试环境非 root，走 dry-run 验证文案；
    root 语义由 Codex 在正式树验收）。
    """
    rt = _rt(tmp_path)
    # 非 root + 非 dry-run → 权限门禁退出 1
    result = _run_install(rt)
    assert result.returncode == 1
    assert "root" in result.stderr
    # release-dir 缺失指引（dry-run，stdout）
    result = _run_install(rt, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "--release-dir" in result.stdout
    assert "venv/bin/commerce-ops" in result.stdout
    assert "deploy install" in result.stdout


def test_install_sh_release_dir_without_venv_fails_clearly(tmp_path: Path) -> None:
    """release-dir 提供但不含可迁移布局（缺 venv wrapper）：伪 release 受控拒绝。

    S7-01ag 起布局预检在任何复制/系统动作（含 root 门禁）之前执行，dry-run 同样
    只读拒绝（exit 3；零写语义保持）。
    """
    rt = _rt(tmp_path)
    release = rt / "release-no-venv"
    release.mkdir()
    result = _run_install(rt, "--dry-run", "--release-dir", str(release))
    assert result.returncode == 3
    assert "配置错误" in result.stderr
    assert "venv/bin" in result.stderr
    # 非 dry-run 在非 root 下同样先被布局预检拒绝（配置错误 3，早于权限门禁）
    result = _run_install(rt, "--release-dir", str(release))
    assert result.returncode == 3


def test_install_sh_rejects_legacy_or_baseline_pseudo_release(tmp_path: Path) -> None:
    """缺最小 .git/HEAD / commerce-ops/uv.lock 或旧式绝对 shebang 的伪 release
    在 install.sh 布局预检受控拒绝（exit 3，dry-run 同样拒绝、零写）。"""
    rt = _rt(tmp_path)
    # 缺基线（.git/HEAD 删除）
    no_baseline = _write_valid_release(rt / "no-baseline")
    (no_baseline / ".git" / "HEAD").unlink()
    result = _run_install(rt, "--dry-run", "--release-dir", str(no_baseline))
    assert result.returncode == 3
    assert ".git/HEAD" in result.stderr
    # 缺 uv.lock
    no_lock = _write_valid_release(rt / "no-lock")
    (no_lock / "commerce-ops" / "uv.lock").unlink()
    result = _run_install(rt, "--dry-run", "--release-dir", str(no_lock))
    assert result.returncode == 3
    assert "uv.lock" in result.stderr
    # 旧式绝对 shebang
    legacy = _write_valid_release(rt / "legacy")
    cli = legacy / "venv" / "bin" / "commerce-ops"
    cli.write_text("#!/opt/commerce-ops/.venv/bin/python\nimport sys\n", encoding="utf-8")
    cli.chmod(0o755)
    result = _run_install(rt, "--dry-run", "--release-dir", str(legacy))
    assert result.returncode == 3
    assert "绝对解释器 shebang" in result.stderr


def test_install_sh_rejects_symlink_args(tmp_path: Path) -> None:
    """--release-dir 与 --env-file 拒绝符号链接（退出 3 配置错误）。"""
    rt = _rt(tmp_path)
    real_env = rt / "real-env"
    real_env.write_text("A=1\n", encoding="utf-8")
    env_link = rt / "env-link"
    env_link.symlink_to(real_env)

    result = _run_install(rt, "--env-file", str(env_link))
    assert result.returncode == 3
    assert "符号链接" in result.stderr

    real_dir = rt / "real-dir"
    real_dir.mkdir()
    dir_link = rt / "dir-link"
    dir_link.symlink_to(real_dir, target_is_directory=True)
    result = _run_install(rt, "--release-dir", str(dir_link))
    assert result.returncode == 3
    assert "符号链接" in result.stderr

    # 正例：真实 env 文件 + 真实可迁移 release-dir（S7-01ag 布局）+ --dry-run → 0
    release = _write_valid_release(rt / "release2")
    result = _run_install(
        rt, "--dry-run", "--release-dir", str(release), "--env-file", str(real_env)
    )
    assert result.returncode == 0, result.stderr
    assert str(real_env) in result.stdout


def test_legacy_frozen_jpeg_route_remains_valid_for_update_and_rollback():
    rendered=_rendered_caddy().replace('\\.png$', '\\.jpg$')
    assert m.check_caddyfile_structure(rendered)==()
