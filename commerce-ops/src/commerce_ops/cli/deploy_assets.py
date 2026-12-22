"""Commerce Ops Platform 部署资产静态内核（S7-01；``cli/deploy_assets``）。

角色与边界：

- 本模块是部署资产（``deploy/commerce-ops/``）的**唯一纯静态内核**：确定性路径/env
  校验、模板渲染、内容哈希、静态 preflight 计划与安全文件写辅助。`commerce-ops deploy`
  生命周期命令族（后续会话实现）与 ``install.sh`` 交棒路径都消费本模块，**不重复实现**。
- 冻结合同：``plans/2026-09-08-v2-s7-01-deployment-runtime-contract.md`` §4/§5。
- 硬性边界（本模块保证）：
  * **不读取环境隐式默认**：所有输入（模板文本、env 映射、目录根）都由调用方显式传入；
    本模块任何位置都不读取 ``os.environ``。
  * **不调用 systemctl / caddy / useradd 等任何子进程**：预检只做读文件与词法/结构校验；
    真实 ``caddy validate`` 属生命周期命令在部署机执行。
  * **不创建真实系统用户、不 chown**：§4.2 目录/用户/权限只以声明表
    ``OWNERSHIP_RULES`` 形式冻结，由生命周期命令以 root 落位。
  * **不触碰 secrets / 数据根业务数据**：本模块只处理部署配置资产文本与模板。
- 错误面：复用平台稳定错误模型（``ConfigurationError`` 等）；公开 message 不含路径值、
  输入值或秘密内容（details 携带稳定 reason token）。
- 确定性：所有渲染/校验为纯函数，重复调用字节一致（渲染快照据此测试）。
- 本模块使用 Python 标准库、平台错误模型与渠道属性配置 resolver；profile 校验复用
  ``commerce_ops.cli.channel_attribute_settings`` 的正式入口。

公共 API（冻结面；新增须 Codex 审核）：
- 常量：``SERVICE_USER``/``SERVICE_GROUP``、``FORBIDDEN_PORTS``、冻结默认路径
  ``DEFAULT_*``、``ENV_TEMPLATE_KEYS``、标记常量 ``CADDY_*_MARKER``、``REQUIRED_ASSETS``、
  声明表 ``OWNERSHIP_RULES``。
- 值对象：``ListenSpec``、``EnvConfig``、``DeployRoots``（含 ``production()`` /
  ``from_prefix()`` / ``validate()``）。
- 解析与校验：``parse_env_text``、``parse_listen``、``parse_upstream``、
  ``EnvConfig.parse``、``DeployRoots.validate``。
- 渲染：``render_caddyfile``、``render_unit_template``、``render_env_template``、
  ``render_markers``、``unit_render_values``。
- 结构/字面量检查：``check_caddyfile_structure``、``check_caddy_literals``（伪造
  Header 覆盖结构与安全字面量断言）。
- 哈希与资产 IO：``sha256_hex``、``file_sha256``、``load_asset_bytes``、
  ``load_asset_text``、``remap_default_path``。
- Preflight：``PreflightItem``/``PreflightReport``/``run_static_preflight``。
- 安全写辅助：``ensure_directory``、``write_atomic_bytes``、``read_regular_bytes``。
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import stat as stat_module
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
)
from commerce_ops.cli.channel_attribute_settings import (
    CHANNEL_ATTRIBUTE_AI_MODE,
    CHANNEL_ATTRIBUTE_AI_MODEL,
    resolve_channel_attribute_settings,
)

# ---------------------------------------------------------------------------
# 冻结常量（§4.2/§4.3/§5）
# ---------------------------------------------------------------------------

SERVICE_USER = "commerce-ops"
SERVICE_GROUP = "commerce-ops"

# Caddy 监听/上游禁止端口（s-ui 等既有服务占用；S7-01 §4.1/§5.1 边界）
FORBIDDEN_PORTS = frozenset((80, 443))

# 部署默认（只作为声明/诊断默认；代码内路径一律经调用方 env/roots 注入）
DEFAULT_CONFIG_ROOT = "/etc/commerce-ops-platform"
DEFAULT_DATA_ROOT = "/var/lib/commerce-ops-platform"
DEFAULT_RELEASE_ROOT = "/opt/commerce-ops"
DEFAULT_SECRETS_ROOT = os.path.join(DEFAULT_CONFIG_ROOT, "secrets")
DEFAULT_CADDY_USERS_FILE = os.path.join(DEFAULT_CONFIG_ROOT, "caddy", "users.caddy")
DEFAULT_CADDY_CONFIG = os.path.join(DEFAULT_CONFIG_ROOT, "caddy", "Caddyfile")
DEFAULT_CADDY_BIN = "/usr/bin/caddy"
DEFAULT_WEB_BIND = "127.0.0.1:8000"
DEFAULT_CADDY_PUBLIC_ADDR = ":8080"
DEFAULT_CADDY_UPSTREAM = "127.0.0.1:8000"
DEFAULT_ENV_FILE = os.path.join(DEFAULT_CONFIG_ROOT, "commerce-ops.env")

#: CSRF secret 受控文件（S7-01v）：位于 secrets 根下的固定相对路径。
#: 该文件由 ``deploy install/apply`` 幂等原子 ensure（生成/校验，绝不读取内容），
#: 由 ``web serve`` 的生产默认 CSRF provider 只读消费；文件与父目录按
#: ``OWNERSHIP_RULES`` 落为 root:commerce-ops（组只读）。
CSRF_SECRET_REL: tuple[str, str] = ("web", "csrf.secret")

#: CSRF secret 内容最小安全长度（字节；读取侧与部署 ensure 共用同一策略）。
#: 文件内容低于该长度即视为不可信（fail-closed）。
CSRF_SECRET_MIN_BYTES = 32

#: CSRF secret 内容最大安全长度（字节；S7-01v 返修）。防止异常膨胀/替换为大文件：
#: 读取侧在同一 fd 上按该上限复核并限长读取；部署 ensure 对已存在文件同样拒绝
#: 超限（fail-closed，绝不轮换）。
CSRF_SECRET_MAX_BYTES = 4096

#: 部署 ensure 首次生成时写入的高熵字节数（Python ``secrets.token_bytes``；
#: 超出最小长度留足余量）。
CSRF_SECRET_GENERATED_BYTES = 48

# 默认受管 CSRF 文件（remap_default_path 可整体平移到前缀根）
DEFAULT_CSRF_SECRET_FILE = os.path.join(DEFAULT_SECRETS_ROOT, *CSRF_SECRET_REL)

# env 冻结键集与顺序（§4.2；与 env/commerce-ops.env.template 行序一致）
ENV_TEMPLATE_KEYS: tuple[str, ...] = (
    "COMMERCE_OPS_DATA_ROOT",
    "COMMERCE_OPS_SECRETS_ROOT",
    "COMMERCE_OPS_CADDY_USERS_FILE",
    "WEB_BIND",
    "WEB_ALLOWED_HOSTS",
    # S7-01ac：商品入库远端模型三项**非敏感**配置（web serve 分派时从同一
    # environ 解析；三项均必填、base URL 必须远端 HTTPS；API key 不落 env，
    # 只经 credential CLI 写入 secrets 根并按 INTAKE_AI_CREDENTIAL_REF 引用）。
    "INTAKE_AI_BASE_URL",
    "INTAKE_AI_MODEL",
    "INTAKE_AI_CREDENTIAL_REF",
    "CADDY_PUBLIC_ADDR",
    "CADDY_UPSTREAM",
    "CADDY_BIN",
    "RELEASE_ID",
    "APP_VERSION",
)

# 可被显式 env 文件启用的成对覆盖，不加入默认模板键集；legacy env 与新模板默认
# 缺失时都保留既有 profile。序列化键序由 ENV_CONFIG_KEYS 统一维护。
OPTIONAL_ENV_TEMPLATE_KEYS: tuple[str, ...] = (
    CHANNEL_ATTRIBUTE_AI_MODE,
    CHANNEL_ATTRIBUTE_AI_MODEL,
)
ENV_CONFIG_KEYS: tuple[str, ...] = ENV_TEMPLATE_KEYS + OPTIONAL_ENV_TEMPLATE_KEYS

#: 商品入库 AI 三项 env 键的**非敏感**占位默认（S7-01ac；模板默认值；example.invalid
#: 为保留反例域名——正式部署必须替换；模型/引用为明显占位形态，不落真实模型账号）。
DEFAULT_INTAKE_AI_BASE_URL = "https://intake-models.example.invalid/v1"
DEFAULT_INTAKE_AI_MODEL = "example-intake-model"
DEFAULT_INTAKE_AI_CREDENTIAL_REF = "ai-intake-example-ref"

# 每发布占位符形态（env 模板中仅 RELEASE_ID/APP_VERSION 允许带占位符，见
# env/commerce-ops.env.template 与 ``render_env_template``）。
_PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")

CADDY_PUBLIC_ADDR_MARKER = "__CADDY_PUBLIC_ADDR__"
CADDY_UPSTREAM_MARKER = "__CADDY_UPSTREAM__"
CADDY_USERS_FILE_MARKER = "__CADDY_USERS_FILE__"
CADDY_TEMPLATE_MARKERS: tuple[str, str, str] = (
    CADDY_PUBLIC_ADDR_MARKER,
    CADDY_UPSTREAM_MARKER,
    CADDY_USERS_FILE_MARKER,
)

UNIT_MARKER_ENV_FILE = "__ENV_FILE__"
UNIT_MARKER_CLI_BIN = "__CLI_BIN__"
UNIT_MARKER_DATA_ROOT = "__DATA_ROOT__"
UNIT_MARKER_CADDY_BIN = "__CADDY_BIN__"
UNIT_MARKER_CADDY_CONFIG = "__CADDY_CONFIG__"

# 部署资产布局（canonical 名 → asset_root 相对路径；§4.5）
ASSET_INSTALL_SH = "install.sh"
ASSET_README = "readme"
ASSET_ENV_TEMPLATE = "env_template"
ASSET_WEB_UNIT = "web_unit"
ASSET_WORKER_UNIT = "worker_unit"
ASSET_CADDY_UNIT = "caddy_unit"
ASSET_CADDY_TEMPLATE = "caddy_template"
ASSET_LAYOUT: Mapping[str, tuple[str, ...]] = {
    ASSET_INSTALL_SH: ("install.sh",),
    ASSET_README: ("README.md",),
    ASSET_ENV_TEMPLATE: ("env", "commerce-ops.env.template"),
    ASSET_WEB_UNIT: ("units", "commerce-ops-web.service"),
    ASSET_WORKER_UNIT: ("units", "commerce-ops-worker.service"),
    ASSET_CADDY_UNIT: ("units", "commerce-ops-caddy.service"),
    ASSET_CADDY_TEMPLATE: ("caddy", "Caddyfile.template"),
}
REQUIRED_ASSETS: tuple[str, ...] = tuple(ASSET_LAYOUT)

# 稳定 reason token（冻结；新增须 Codex 审核）
REASON_IDENTICAL = "identical"
REASON_NESTED = "nested"
REASON_NOT_ABSOLUTE = "not_absolute"
REASON_INVALID_VALUE = "invalid_value"
REASON_INVALID_FORMAT = "invalid_format"
REASON_MISSING_KEY = "missing_key"
REASON_UNKNOWN_KEY = "unknown_key"
REASON_LEFT_PLACEHOLDER = "left_placeholder"
REASON_MARKER_MISSING = "marker_missing"
REASON_UNEXPECTED_MARKER = "unexpected_marker"
REASON_PORT_FORBIDDEN = "port_forbidden"
REASON_PORT_INVALID = "port_invalid"
REASON_ALLOWED_HOST_INVALID = "invalid_allowed_host"
REASON_ALLOWED_HOST_DUPLICATE = "duplicate_allowed_host"
REASON_CSRF_SECRET_MISSING = "csrf_secret_missing"
REASON_CSRF_SECRET_UNSAFE = "csrf_secret_unsafe"
REASON_NOT_LOOPBACK = "not_loopback"
REASON_PATH_OVERLAP = "path_overlap"
REASON_ASSET_MISSING = "asset_missing"
REASON_BAD_ENCODING = "bad_encoding"
REASON_UNSAFE_TARGET = "unsafe_target"
REASON_UNSAFE_PARENT = "unsafe_parent"
REASON_STORAGE_FAILURE = "storage_failure"

# Caddy 配置中禁止出现的字面量（小写匹配；模板不含这些配置面）
_BANNED_LITERALS: tuple[str, ...] = ("https://", "http://", "tls", "s-ui", "oauth", "vpn")

_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "::1"))


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------

def _config(message: str, *, reason: str) -> ConfigurationError:
    """构造带稳定 reason 的配置错误（公开 message 不含路径/输入值）。"""
    return ConfigurationError(message, details={"reason": reason})


def _normalize_absolute(value: str, *, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _config("配置值缺失或为空", reason=REASON_INVALID_VALUE)
    if not os.path.isabs(value):
        raise _config("配置值必须是绝对路径", reason=REASON_NOT_ABSOLUTE)
    if any(ord(ch) < 32 for ch in value):
        raise _config("配置值含非法控制字符", reason=REASON_INVALID_VALUE)
    return os.path.normpath(value)


def _is_within_or_equal(base: str, candidate: str) -> bool:
    """``candidate`` 词法上等于 ``base`` 或位于其下（两侧均为 normpath 绝对路径）。"""
    return candidate == base or candidate.startswith(base + os.sep)


def _check_no_placeholder(value: str, *, key: str) -> None:
    """拒绝未替换的占位符值（``__UPPER__`` 形态）。"""
    if _PLACEHOLDER_RE.search(value):
        raise _config("配置值包含未替换的占位符", reason=REASON_LEFT_PLACEHOLDER)


def _clean_env_text_value(value: object, *, key: str) -> str:
    """env 普通文本值清洗（S7-01ac 非敏感三项通用）：必填、去首尾空白、无控制
    字符、无残留占位符；完整语义（HTTPS 远端/模型与引用形态）由 web serve 在
    分派时以 ``cli.intake_settings`` 权威校验，本处只保证文件面基本形状。"""
    if not isinstance(value, str):
        raise _config("配置值必须为字符串", reason=REASON_INVALID_VALUE)
    cleaned = value.strip()
    if not cleaned:
        raise _config("配置值缺失或为空", reason=REASON_INVALID_VALUE)
    _check_no_placeholder(cleaned, key=key)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise _config("配置值含非法控制字符", reason=REASON_INVALID_VALUE)
    return cleaned


# ---------------------------------------------------------------------------
# 值对象
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class ListenSpec:
    """解析后的监听/上游地址。``host=None`` 表示通配（``:8080``）；host 存规范值。"""

    host: str | None
    port: int
    text: str  # 规范文本（IPv6 带方括号；通配 ``:port``）

    @property
    def is_loopback(self) -> bool:
        return self.host in _LOOPBACK_HOSTS


@dataclass(frozen=True, slots=True)
class EnvConfig:
    """已校验的部署 env（§4.2 冻结键集；字段为规范值，不含占位符/secret）。

    ``web_bind`` / ``caddy_public_addr`` / ``caddy_upstream`` 为 ``ListenSpec``；
    ``web_allowed_hosts`` 为 ``WEB_ALLOWED_HOSTS`` 的规范化逗号分隔文本
    （S7-01v；允许留空表示未配置，运行时 web serve 对空 allowlist 另行
    fail-closed）；``intake_ai_base_url`` / ``intake_ai_model`` /
    ``intake_ai_credential_ref`` 为商品入库远端模型三项**非敏感**引用文本
    （S7-01ac；**可选**——旧 env 文件缺失时按冻结 example.invalid 占位默认值补齐，
    避免升级被阻塞；键一旦给出必须非空/无占位符/无控制字符。web serve 运行期仍
    权威要求三项必填与 HTTPS 远端语义）；
    ``as_env_mapping()`` 返回冻结键序的规范字符串映射。
    """

    data_root: str
    secrets_root: str
    caddy_users_file: str
    web_bind: ListenSpec
    web_allowed_hosts: str
    intake_ai_base_url: str
    intake_ai_model: str
    intake_ai_credential_ref: str
    channel_attribute_ai_mode: str | None
    channel_attribute_ai_model: str | None
    caddy_public_addr: ListenSpec
    caddy_upstream: ListenSpec
    caddy_bin: str
    release_id: str
    app_version: str

    @classmethod
    def parse(cls, mapping: Mapping[str, str]) -> "EnvConfig":
        if not isinstance(mapping, Mapping):
            raise TypeError("env mapping must be a Mapping")
        # S7-01ac：商品入库三项为非敏感可选键（升级兼容：旧 env 文件缺失时按冻结
        # 占位默认值补齐，避免升级被阻塞）；键一旦给出就必须非空/无占位符/无控制
        # 字符。web serve 运行期仍以 ``cli.intake_settings`` 权威要求三项**必填**
        # 与 HTTPS 远端语义（本文件只负责面/形状）。
        normalized = dict(mapping)
        normalized.setdefault("INTAKE_AI_BASE_URL", DEFAULT_INTAKE_AI_BASE_URL)
        normalized.setdefault("INTAKE_AI_MODEL", DEFAULT_INTAKE_AI_MODEL)
        normalized.setdefault(
            "INTAKE_AI_CREDENTIAL_REF", DEFAULT_INTAKE_AI_CREDENTIAL_REF
        )
        mapping = normalized
        missing = [key for key in ENV_TEMPLATE_KEYS if key not in mapping]
        if missing:
            raise _config("部署 env 键不完整", reason=REASON_MISSING_KEY)
        unknown = sorted(set(mapping) - set(ENV_CONFIG_KEYS))
        if unknown:
            raise _config("部署 env 包含未冻结的键", reason=REASON_UNKNOWN_KEY)

        data_root = _normalize_absolute(mapping["COMMERCE_OPS_DATA_ROOT"], key="COMMERCE_OPS_DATA_ROOT")
        secrets_root = _normalize_absolute(mapping["COMMERCE_OPS_SECRETS_ROOT"], key="COMMERCE_OPS_SECRETS_ROOT")
        _check_no_placeholder(data_root, key="COMMERCE_OPS_DATA_ROOT")
        _check_no_placeholder(secrets_root, key="COMMERCE_OPS_SECRETS_ROOT")
        if data_root == secrets_root:
            raise _config("数据根与凭证根不能相同", reason=REASON_IDENTICAL)
        if _is_within_or_equal(data_root, secrets_root) or _is_within_or_equal(
            secrets_root, data_root
        ):
            raise _config("数据根与凭证根不能相互嵌套", reason=REASON_NESTED)

        users_file = _normalize_absolute(
            mapping["COMMERCE_OPS_CADDY_USERS_FILE"], key="COMMERCE_OPS_CADDY_USERS_FILE"
        )
        _check_no_placeholder(users_file, key="COMMERCE_OPS_CADDY_USERS_FILE")
        if _is_within_or_equal(data_root, users_file):
            raise _config("用户文件不得位于数据根之内", reason=REASON_PATH_OVERLAP)

        web_bind = _parse_loopback(mapping["WEB_BIND"], key="WEB_BIND")
        web_allowed_hosts = ",".join(parse_allowed_hosts_text(mapping["WEB_ALLOWED_HOSTS"]))
        intake_ai_base_url = _clean_env_text_value(
            mapping["INTAKE_AI_BASE_URL"], key="INTAKE_AI_BASE_URL"
        )
        intake_ai_model = _clean_env_text_value(
            mapping["INTAKE_AI_MODEL"], key="INTAKE_AI_MODEL"
        )
        intake_ai_credential_ref = _clean_env_text_value(
            mapping["INTAKE_AI_CREDENTIAL_REF"], key="INTAKE_AI_CREDENTIAL_REF"
        )
        if CHANNEL_ATTRIBUTE_AI_MODEL in mapping:
            normalized_mapping = dict(mapping)
            normalized_mapping[CHANNEL_ATTRIBUTE_AI_MODEL] = _clean_env_text_value(
                mapping[CHANNEL_ATTRIBUTE_AI_MODEL], key=CHANNEL_ATTRIBUTE_AI_MODEL
            )
            mapping = normalized_mapping
        channel_attribute_settings = resolve_channel_attribute_settings(mapping)
        public_addr = _parse_listen(
            mapping["CADDY_PUBLIC_ADDR"], key="CADDY_PUBLIC_ADDR", forbid=True
        )
        upstream = _parse_loopback(mapping["CADDY_UPSTREAM"], key="CADDY_UPSTREAM")
        if 8081 in (public_addr.port, upstream.port, web_bind.port):
            raise _config("8081 为机器回环入口保留端口", reason=REASON_PORT_FORBIDDEN)

        caddy_bin = _normalize_absolute(mapping["CADDY_BIN"], key="CADDY_BIN")
        _check_no_placeholder(caddy_bin, key="CADDY_BIN")
        release_id = _validate_release_token(mapping["RELEASE_ID"], key="RELEASE_ID")
        app_version = _validate_release_token(mapping["APP_VERSION"], key="APP_VERSION")
        return cls(
            data_root=data_root,
            secrets_root=secrets_root,
            caddy_users_file=users_file,
            web_bind=web_bind,
            web_allowed_hosts=web_allowed_hosts,
            intake_ai_base_url=intake_ai_base_url,
            intake_ai_model=intake_ai_model,
            intake_ai_credential_ref=intake_ai_credential_ref,
            channel_attribute_ai_mode=(
                channel_attribute_settings.mode
                if channel_attribute_settings is not None
                else None
            ),
            channel_attribute_ai_model=(
                channel_attribute_settings.model
                if channel_attribute_settings is not None
                else None
            ),
            caddy_public_addr=public_addr,
            caddy_upstream=upstream,
            caddy_bin=caddy_bin,
            release_id=release_id,
            app_version=app_version,
        )

    def as_env_mapping(self) -> dict[str, str]:
        """冻结键序的规范字符串映射（供 env 落盘/渲染与测试断言）。"""
        values = {
            "COMMERCE_OPS_DATA_ROOT": self.data_root,
            "COMMERCE_OPS_SECRETS_ROOT": self.secrets_root,
            "COMMERCE_OPS_CADDY_USERS_FILE": self.caddy_users_file,
            "WEB_BIND": self.web_bind.text,
            "WEB_ALLOWED_HOSTS": self.web_allowed_hosts,
            "INTAKE_AI_BASE_URL": self.intake_ai_base_url,
            "INTAKE_AI_MODEL": self.intake_ai_model,
            "INTAKE_AI_CREDENTIAL_REF": self.intake_ai_credential_ref,
            "CADDY_PUBLIC_ADDR": self.caddy_public_addr.text,
            "CADDY_UPSTREAM": self.caddy_upstream.text,
            "CADDY_BIN": self.caddy_bin,
            "RELEASE_ID": self.release_id,
            "APP_VERSION": self.app_version,
        }
        if self.channel_attribute_ai_mode is not None:
            values[CHANNEL_ATTRIBUTE_AI_MODE] = self.channel_attribute_ai_mode
            values[CHANNEL_ATTRIBUTE_AI_MODEL] = self.channel_attribute_ai_model or ""
        return {key: values[key] for key in ENV_CONFIG_KEYS if key in values}


@dataclass(frozen=True, slots=True)
class DeployRoots:
    """部署根目录（config/data/secrets/release；§4.2 四个根）。

    ``production()`` 返回冻结生产默认；``from_prefix()`` 按
    ``COMMERCE_OPS_DEPLOY_PREFIX`` 语义整体平移（测试注入面 §4.7）。
    """

    config_root: str
    data_root: str
    secrets_root: str
    release_root: str

    @classmethod
    def production(cls) -> "DeployRoots":
        return cls(
            config_root=DEFAULT_CONFIG_ROOT,
            data_root=DEFAULT_DATA_ROOT,
            secrets_root=DEFAULT_SECRETS_ROOT,
            release_root=DEFAULT_RELEASE_ROOT,
        )

    @classmethod
    def from_prefix(cls, prefix: str) -> "DeployRoots":
        if not isinstance(prefix, str) or not os.path.isabs(prefix):
            raise _config("部署前缀必须是绝对路径", reason=REASON_NOT_ABSOLUTE)
        base = os.path.normpath(prefix)
        roots = cls(
            config_root=os.path.join(base, DEFAULT_CONFIG_ROOT.lstrip(os.sep)),
            data_root=os.path.join(base, DEFAULT_DATA_ROOT.lstrip(os.sep)),
            secrets_root=os.path.join(base, DEFAULT_SECRETS_ROOT.lstrip(os.sep)),
            release_root=os.path.join(base, DEFAULT_RELEASE_ROOT.lstrip(os.sep)),
        )
        roots.validate()
        return roots

    def validate(self) -> None:
        """四个根的确定性校验：绝对/无控制字符；解析真实路径后两两等值或违规嵌套拒绝。

        允许的唯一嵌套：secrets_root 位于 config_root 之下（冻结部署布局 §4.2）；
        data/release/secrets 之间、以及它们与 config_root 之间不得相互嵌套或等值。
        """
        paths: dict[str, str] = {
            "config": _normalize_absolute(self.config_root, key="config_root"),
            "data": _normalize_absolute(self.data_root, key="data_root"),
            "secrets": _normalize_absolute(self.secrets_root, key="secrets_root"),
            "release": _normalize_absolute(self.release_root, key="release_root"),
        }
        real = {name: os.path.realpath(value) for name, value in paths.items()}
        self._reject_unsafe_pairs(paths, label="lexical")
        self._reject_unsafe_pairs(real, label="realpath")

    @staticmethod
    def _reject_unsafe_pairs(paths: Mapping[str, str], *, label: str) -> None:
        names = ("config", "data", "secrets", "release")
        for i, left in enumerate(names):
            for right in names[i + 1 :]:
                a, b = paths[left], paths[right]
                if a == b:
                    raise _config(
                        "部署根目录解析后相同", reason=REASON_IDENTICAL
                    )
                # 允许的唯一嵌套：secrets 位于 config 之下
                allowed_nested = {("config", "secrets"), ("secrets", "config")}
                pair = (left, right)
                if (_is_within_or_equal(a, b) or _is_within_or_equal(b, a)) and pair not in allowed_nested:
                    raise _config(
                        "部署根目录相互嵌套或重叠", reason=REASON_NESTED
                    )


# ---------------------------------------------------------------------------
# 解析与校验
# ---------------------------------------------------------------------------

def _validate_release_token(value: str, *, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _config("发布标识缺失或为空", reason=REASON_INVALID_VALUE)
    _check_no_placeholder(value, key=key)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value):
        raise _config("发布标识格式非法", reason=REASON_INVALID_VALUE)
    return value


def _parse_listen(value: object, *, key: str, forbid: bool = False) -> ListenSpec:
    """解析 ``:port`` / ``host:port`` / ``[ipv6]:port`` 监听地址。"""
    if not isinstance(value, str) or not value.strip():
        raise _config("监听地址缺失或为空", reason=REASON_INVALID_VALUE)
    text = value.strip()
    host: str | None
    port_text: str
    if text.startswith("["):
        match = re.fullmatch(r"\[([0-9a-fA-F:.]+)\]:([0-9]+)", text)
        if not match:
            raise _config("监听地址格式非法", reason=REASON_INVALID_FORMAT)
        host, port_text = match.group(1), match.group(2)
    elif text.startswith(":"):
        match = re.fullmatch(r":([0-9]+)", text)
        if not match:
            raise _config("监听地址格式非法", reason=REASON_INVALID_FORMAT)
        host, port_text = None, match.group(1)
    else:
        if text.count(":") != 1:
            raise _config("监听地址格式非法", reason=REASON_INVALID_FORMAT)
        host, port_text = text.rsplit(":", 1)
        if not host:
            raise _config("监听地址格式非法", reason=REASON_INVALID_FORMAT)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]*", host):
            raise _config("监听地址主机段非法", reason=REASON_INVALID_FORMAT)
    if not port_text.isdigit():
        raise _config("监听端口非法", reason=REASON_PORT_INVALID)
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise _config("监听端口越界", reason=REASON_PORT_INVALID)
    if forbid and port in FORBIDDEN_PORTS:
        raise _config("监听端口被禁止（80/443 由既有服务占用）", reason=REASON_PORT_FORBIDDEN)
    if host is None:
        canonical = f":{port}"
    elif ":" in host:
        canonical = f"[{host}]:{port}"
    else:
        canonical = f"{host}:{port}"
    return ListenSpec(host=host, port=port, text=canonical)


def _parse_loopback(value: object, *, key: str) -> ListenSpec:
    """FastAPI/上游地址：只允许字面回环 127.0.0.1 / ::1（§5.1/§3.1 双保险）。"""
    spec = _parse_listen(value, key=key)
    if not spec.is_loopback:
        raise _config("上游必须固定为回环地址", reason=REASON_NOT_LOOPBACK)
    return spec


def parse_listen(value: object, *, forbid: bool = False) -> ListenSpec:
    """公开的监听地址解析入口（见 :func:`_parse_listen`）。"""
    return _parse_listen(value, key="listen", forbid=forbid)


def parse_upstream(value: object) -> ListenSpec:
    """公开的上游解析入口：要求字面回环（127.0.0.1 / ::1）。"""
    return _parse_loopback(value, key="upstream")


def parse_env_text(text: str) -> dict[str, str]:
    """解析 systemd EnvironmentFile 形态文本为映射（确定性；只读）。

    - 空行与 ``#`` 注释行忽略；行必须为 ``KEY=VALUE``（KEY 词法同环境变量名）。
    - 重复键 / 含控制字符的值 / 非 ``KEY=VALUE`` 行一律拒绝（``ConfigurationError``，
      公开错误不回显行内容）。
    """
    if not isinstance(text, str):
        raise TypeError("env text must be str")
    result: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", line)
        if not match:
            raise _config("环境文件存在无法解析的行", reason=REASON_INVALID_FORMAT)
        key, value = match.group(1), match.group(2).strip()
        if key in result:
            raise _config("环境文件存在重复键", reason=REASON_INVALID_FORMAT)
        if any(ord(ch) < 32 for ch in value):
            raise _config("环境文件值含控制字符", reason=REASON_INVALID_VALUE)
        result[key] = value
    return result


# ---------------------------------------------------------------------------
# WEB_ALLOWED_HOSTS（S7-01v）：Host allowlist 语法与规范化（纯函数、确定性）
# ---------------------------------------------------------------------------
#
# 每个条目接受三种 Host 形态（可带可选 ``:port``，端口 1–65535）：
#
# - 域名：ASCII 字母/数字/连字符标签（点分；单标签也允许），大小写不敏感；
# - IPv4：点分十进制四段（每段 0–255）；
# - 方括号 IPv6：``[::1]`` / ``[2001:db8::1]`` 形态（禁止未括 IPv6 裸写）；内容经
#   标准库 ``ipaddress.IPv6Address`` 做**语义校验**，规范化统一为压缩小写形式
#   （如展开/压缩等价写法折叠为同一 canonical，命中重复歧义拒绝）。
#
# 一律拒绝：控制字符、空白（条目内）、scheme（``://``）、path（``/``）、
# query（``?``）、fragment（``#``）、通配符（``*``）、空条目、非法 IPv6
# （如 ``[::::]``），以及规范化后重复/歧义的条目（大小写折叠/IPv6 语义等价后
# 相同视为重复）。规范化 = 去首尾空白 + 域名/IPv4 小写 + IPv6 语义压缩 + 端口
# 归一为十进制。空/全空白输入返回空元组（部署 env 允许留空，运行时 web serve
# 对空 allowlist 另行 fail-closed）。

# 域名标签：字母/数字开头结尾，中间可含连字符，单标签 1–63 字符（整体点分）
_HOSTNAME_RE = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)
_IPV4_RE = re.compile(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}")
_PORT_RE = re.compile(r"[0-9]{1,5}")

# Host 条目内允许的全部字符（用于快速拒绝控制字符与其它不可见形态）
_HOST_ENTRY_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.:[]-"
)


def _parse_host_port(raw: str) -> tuple[str, str | None]:
    """解析一个无括号 host 条目（域名/IPv4）与可选端口；非法即抛。

    返回 (host 原样, 端口十进制串或 None)。host 只做词法/结构校验，大小写
    规范化由调用方负责；任何含 scheme/path/query/fragment/通配符/空白/
    控制字符或未括 IPv6 的形态都在此拒绝。
    """
    if not raw:
        raise _config("Host allowlist 含空条目", reason=REASON_ALLOWED_HOST_INVALID)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise _config("Host allowlist 含非法控制字符", reason=REASON_ALLOWED_HOST_INVALID)
    if any(ch not in _HOST_ENTRY_CHARS for ch in raw):
        raise _config("Host 含非法字符（拒绝 scheme/path/query/fragment/通配符/空白）", reason=REASON_ALLOWED_HOST_INVALID)
    if raw.count(":") > 1:
        raise _config("IPv6 必须使用方括号形态 [addr]:port", reason=REASON_ALLOWED_HOST_INVALID)
    host_part = raw
    port_part: str | None = None
    if ":" in raw:
        host_part, port_text = raw.rsplit(":", 1)
        if not host_part or not _PORT_RE.fullmatch(port_text):
            raise _config("Host 端口必须为 1–65535 整数", reason=REASON_ALLOWED_HOST_INVALID)
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise _config("Host 端口必须为 1–65535 整数", reason=REASON_ALLOWED_HOST_INVALID)
        port_part = str(port)
    if not host_part:
        raise _config("Host 条目缺失主机部分", reason=REASON_ALLOWED_HOST_INVALID)
    return host_part, port_part


def _canonical_host_entry(raw: str) -> str:
    """把单个 Host 条目规范化为小写标准形态（确定性；供去重与运行时比较）。"""
    if not isinstance(raw, str):
        raise _config("Host allowlist 值非法", reason=REASON_ALLOWED_HOST_INVALID)
    entry = raw.strip()
    if not entry:
        raise _config("Host allowlist 含空条目", reason=REASON_ALLOWED_HOST_INVALID)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in entry):
        raise _config("Host allowlist 含非法控制字符", reason=REASON_ALLOWED_HOST_INVALID)
    if any(ch not in _HOST_ENTRY_CHARS for ch in entry):
        raise _config("Host 含非法字符（拒绝 scheme/path/query/fragment/通配符/空白）", reason=REASON_ALLOWED_HOST_INVALID)
    port: str | None = None
    host_part: str = entry
    if entry.startswith("["):
        match = re.fullmatch(r"\[([^\[\]]+)\](?::([0-9]{1,5}))?", entry)
        if not match:
            raise _config("Host IPv6 方括号形态非法", reason=REASON_ALLOWED_HOST_INVALID)
        inner = match.group(1)
        port_text = match.group(2)
        try:
            address = ipaddress.IPv6Address(inner)
        except ValueError:
            raise _config(
                "Host IPv6 地址非法", reason=REASON_ALLOWED_HOST_INVALID
            ) from None
        if port_text is not None:
            port_value = int(port_text)
            if not 1 <= port_value <= 65535:
                raise _config("Host 端口必须为 1–65535 整数", reason=REASON_ALLOWED_HOST_INVALID)
            port = str(port_value)
        host_canonical = f"[{address.compressed}]"
        return host_canonical if port is None else f"{host_canonical}:{port}"
    host_part, port = _parse_host_port(entry)
    if _IPV4_RE.fullmatch(host_part):
        octets = host_part.split(".")
        if any(int(part) > 255 for part in octets):
            raise _config("Host IPv4 段越界（0–255）", reason=REASON_ALLOWED_HOST_INVALID)
    elif _HOSTNAME_RE.fullmatch(host_part):
        pass
    else:
        raise _config("Host 必须为域名、IPv4 或方括号 IPv6", reason=REASON_ALLOWED_HOST_INVALID)
    host_canonical = host_part.lower()
    return host_canonical if port is None else f"{host_canonical}:{port}"


def parse_allowed_hosts_text(value: object) -> tuple[str, ...]:
    """解析 ``WEB_ALLOWED_HOSTS`` 逗号分隔值 → 规范化条目元组（确定性）。

    - 空/全空白值返回空元组（部署 env 允许留空；运行时消费侧自行 fail-closed）；
    - 条目以逗号切分；空条目（首尾逗号/连续逗号）拒绝；
    - 每条目经 ``_canonical_host_entry`` 语法与形态校验（域名 / IPv4 /
      方括号 IPv6 / 可选端口，拒绝控制字符、scheme、path、query、fragment、
      通配符、未括 IPv6）；规范化后重复条目（含大小写折叠后相同）视为歧义拒绝。
    - 公开错误不回显输入值。
    """
    if not isinstance(value, str):
        raise _config("Host allowlist 值非法", reason=REASON_ALLOWED_HOST_INVALID)
    if not value.strip():
        return ()
    if any(ord(ch) < 32 for ch in value):
        raise _config("Host allowlist 含非法控制字符", reason=REASON_ALLOWED_HOST_INVALID)
    entries: list[str] = []
    for piece in value.split(","):
        entries.append(_canonical_host_entry(piece))
    seen: set[str] = set()
    for entry in entries:
        if entry in seen:
            raise _config("Host allowlist 存在重复/歧义条目", reason=REASON_ALLOWED_HOST_DUPLICATE)
        seen.add(entry)
    return tuple(entries)


# ---------------------------------------------------------------------------
# 渲染（全部纯函数；确定性字节输出）
# ---------------------------------------------------------------------------

def render_markers(text: str, values: Mapping[str, str]) -> str:
    """通用标记渲染：把 ``values`` 中的 ``__X__`` 标记全部替换为对应文本。

    模板中不允许出现 ``values`` 未覆盖的未知标记；替换后不得残留任何标记。
    同一标记可合法出现多次（如单元模板中同一路径用于多处指令）；每个模板对"各
    标记恰一次"的严格要求（如 Caddyfile 冻结骨架）由对应渲染函数自行前置校验。
    标记形态 ``__UPPER_SNAKE__``（``_PLACEHOLDER_RE``）。错误不回显模板内容与值。
    """
    if not isinstance(text, str) or not isinstance(values, Mapping):
        raise TypeError("text and values must be str / Mapping")
    found = set(_PLACEHOLDER_RE.findall(text))
    unknown = [marker for marker in found if marker not in values]
    if unknown:
        raise _config("模板含未提供的标记", reason=REASON_UNEXPECTED_MARKER)
    rendered = text
    for marker, replacement in values.items():
        if marker in found:
            rendered = rendered.replace(marker, replacement)
    leftover = _PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise _config("渲染后仍残留占位标记", reason=REASON_LEFT_PLACEHOLDER)
    return rendered


def render_caddyfile(
    template_text: str,
    *,
    public_addr: str,
    upstream: str,
    users_file: str,
) -> str:
    """渲染 Caddy 主配置模板（§5.2/§5.3 冻结骨架）。

    - 模板必须恰好包含三个冻结标记（``CADDY_TEMPLATE_MARKERS``）且无其它标记。
    - ``public_addr`` 不得落在 80/443（``ConfigurationError``/``port_forbidden``）；
    - ``upstream`` 必须为字面回环；``users_file`` 必须为绝对路径（basic_auth import 目标）。
    - 输出确定性字节文本（重复调用一致）；不执行 caddy、无网络/进程副作用。
    """
    derived_present = "/public/" in template_text or "@derived" in template_text
    machine_proxy_present = "http://127.0.0.1:8081 {" in template_text
    for marker in CADDY_TEMPLATE_MARKERS:
        expected_count = 1
        if marker == CADDY_UPSTREAM_MARKER:
            expected_count += int(derived_present) + int(machine_proxy_present)
        if template_text.count(marker) != expected_count:
            raise _config("Caddy 模板标记缺失或重复", reason=REASON_MARKER_MISSING)
    if derived_present:
        _, route_error = _remove_frozen_derived_route(template_text)
        if route_error:
            raise _config("公开派生媒体路由不符合冻结结构", reason=REASON_UNEXPECTED_MARKER)
    found = set(_PLACEHOLDER_RE.findall(template_text))
    if found != set(CADDY_TEMPLATE_MARKERS):
        raise _config("Caddy 模板含未知标记", reason=REASON_UNEXPECTED_MARKER)
    public_spec = _parse_listen(public_addr, key="CADDY_PUBLIC_ADDR", forbid=True)
    upstream_spec = _parse_loopback(upstream, key="CADDY_UPSTREAM")
    if 8081 in (public_spec.port, upstream_spec.port):
        raise _config("8081 为机器回环入口保留端口", reason=REASON_PORT_FORBIDDEN)
    if not isinstance(users_file, str) or not os.path.isabs(users_file):
        raise _config("用户文件导入路径必须是绝对路径", reason=REASON_NOT_ABSOLUTE)
    _check_no_placeholder(users_file, key="COMMERCE_OPS_CADDY_USERS_FILE")
    return render_markers(
        template_text,
        {
            CADDY_PUBLIC_ADDR_MARKER: public_spec.text,
            CADDY_UPSTREAM_MARKER: upstream_spec.text,
            CADDY_USERS_FILE_MARKER: users_file,
        },
    )


def render_env_template(
    template_text: str,
    *,
    release_id: str,
    app_version: str,
) -> str:
    """渲染 env 模板：填充每发布占位符（``__RELEASE_ID__``/``__APP_VERSION__``）。

    模板中只允许这两个占位符各出现一次；渲染后不得残留任何占位符。
    其余键的默认值原样保留（§4.2 冻结键集）；结果可由 ``EnvConfig.parse`` 复验。
    """
    release_token = _validate_release_token(release_id, key="RELEASE_ID")
    version_token = _validate_release_token(app_version, key="APP_VERSION")
    if template_text.count("__RELEASE_ID__") != 1 or template_text.count("__APP_VERSION__") != 1:
        raise _config("env 模板占位符缺失或重复", reason=REASON_MARKER_MISSING)
    found = set(_PLACEHOLDER_RE.findall(template_text))
    if found != {"__RELEASE_ID__", "__APP_VERSION__"}:
        raise _config("env 模板含未知占位符", reason=REASON_UNEXPECTED_MARKER)
    rendered = template_text.replace("__RELEASE_ID__", release_token).replace(
        "__APP_VERSION__", version_token
    )
    if _PLACEHOLDER_RE.search(rendered):
        raise _config("env 渲染后仍残留占位符", reason=REASON_LEFT_PLACEHOLDER)
    return rendered


def unit_render_values(
    *,
    roots: DeployRoots,
    caddy_bin: str = DEFAULT_CADDY_BIN,
) -> Mapping[str, str]:
    """按部署根推导三个 systemd 单元模板的标记值（§4.3；测试注入前缀即经 roots 生效）。"""
    return {
        UNIT_MARKER_ENV_FILE: os.path.join(roots.config_root, "commerce-ops.env"),
        UNIT_MARKER_CLI_BIN: os.path.join(
            roots.release_root, "venv", "bin", "commerce-ops"
        ),
        UNIT_MARKER_DATA_ROOT: roots.data_root,
        UNIT_MARKER_CADDY_BIN: caddy_bin,
        UNIT_MARKER_CADDY_CONFIG: os.path.join(roots.config_root, "caddy", "Caddyfile"),
    }


def render_unit_template(template_text: str, values: Mapping[str, str]) -> str:
    """渲染 systemd 单元模板（标记全部来自 ``values``；无标记则原样返回）。"""
    return render_markers(template_text, values)


# ---------------------------------------------------------------------------
# 结构与字面量检查（伪造 Header 覆盖结构 / 安全字面量；纯文本静态断言）
# ---------------------------------------------------------------------------

def _remove_frozen_derived_route(text: str) -> tuple[str, bool]:
    """Remove exactly one frozen public handle, rejecting partial/expanded variants."""
    if "/public/" not in text and "@derived" not in text:
        return text, False
    routes = (
        r"^/public/channel-media/dmr-[0-9a-f]{24}/[0-9a-f]{64}\.png$",
        r"^/public/channel-media/dmr-[0-9a-f]{24}/[0-9a-f]{64}\.jpg$",
        r"^/public/channel-media/(dmr-[0-9a-f]{24}/[0-9a-f]{64}\.png|publish/[A-Za-z0-9][A-Za-z0-9._-]{0,199}/[0-9a-f]{64}\.(png|jpg|webp))$",
    )
    route_pattern = "(?:" + "|".join(re.escape(route) for route in routes) + ")"
    pattern = re.compile(
        r"^\t@derived \{\n"
        r"\t\tmethod GET HEAD\n"
        r"\t\tpath_regexp derived " + route_pattern + r"\n"
        r"\t\}\n"
        r"\thandle @derived \{\n"
        r"\t\treverse_proxy (?:__CADDY_UPSTREAM__|(?:127\.0\.0\.1|\[::1\]):[0-9]+) \{\n"
        r"\t\t\theader_up -X-Authenticated-User\n"
        r"\t\t\theader_up -X-Commerce-Machine-Transport\n"
        r"\t\t\}\n"
        r"\t\}\n",
        re.MULTILINE,
    )
    matches = list(pattern.finditer(text))
    if (len(matches) != 1 or text.count("/public/") != 1
            or text.count("@derived") != 2):
        return text, True
    match = matches[0]
    return text[:match.start()] + text[match.end():], False


def check_caddyfile_structure(text: str) -> tuple[str, ...]:
    """Check optional frozen public route, then apply legacy protection checks unchanged."""
    stripped, invalid_derived = _remove_frozen_derived_route(text)
    if invalid_derived:
        return ("公开派生媒体路由必须是唯一冻结的 GET/HEAD 路由",)
    return _check_caddyfile_structure_without_derived(stripped)


def _check_caddyfile_structure_without_derived(text: str) -> tuple[str, ...]:
    """静态断言 §5.2 冻结骨架（位置与顺序；不执行 caddy）：

    - ``basic_auth``（新版本）或 ``basicauth``（Caddy 2.6.x）必须先于
      ``reverse_proxy`` 出现，二者都位于 ``handle`` 之内；
    - ``import <users>`` 行必须位于认证块内；
    - 所有 ``header_up`` 行必须位于 ``reverse_proxy`` 块内，且其中一条必须把
      ``X-Authenticated-User`` 重设为 ``{http.auth.user.id}``（覆盖入站伪造值）；
    - 除该 header_up 行外，任何非注释行不得再引用 ``X-Authenticated-User``；
    - 花括号必须成对平衡（块式风格：``{`` 结尾行开块，单独 ``}`` 行收块）。

    返回中文问题列表（空元组=通过）；不含路径/输入值/秘密。
    """
    problems: list[str] = []
    stack: list[str] = []
    saw_basic_auth_index: int | None = None
    saw_reverse_proxy_index: int | None = None
    saw_handle_index: int | None = None
    saw_site_index: int | None = None
    header_up_override = False
    banned_header_ref = False

    for index, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line == "}":
            if not stack:
                problems.append("配置块括号不平衡（多余的闭合括号）")
                break
            stack.pop()
            continue
        if line.endswith("{"):
            tokens = line[:-1].strip().split()
            if not tokens:
                # Caddy 全局 options block（当前固定 admin 端口）没有块名，
                # 但必须位于首个站点块之前。
                if line == "{" and not stack and saw_site_index is None:
                    stack.append("global_options")
                    continue
                problems.append("配置块缺少块名")
                continue
            kind = tokens[0]
            if kind == "transport" and (line != "transport http {" or not stack or stack[-1] != "reverse_proxy"):
                problems.append("HTTP transport 仅允许在反代块内")
            if kind == "reverse_proxy":
                if len(tokens) < 2:
                    problems.append("reverse_proxy 缺少上游目标")
                if saw_reverse_proxy_index is None:
                    saw_reverse_proxy_index = index
                if not stack or stack[-1] != "handle":
                    problems.append("reverse_proxy 必须位于 handle 块内")
            elif kind in {"basic_auth", "basicauth"}:
                if saw_basic_auth_index is None:
                    saw_basic_auth_index = index
                if not stack or stack[-1] != "handle":
                    problems.append("basic_auth/basicauth 必须位于 handle 块内")
            elif kind == "handle":
                saw_handle_index = index
                if not stack:
                    problems.append("handle 必须位于站点块内")
            else:
                if saw_site_index is None and not stack:
                    saw_site_index = index
            stack.append(kind)
            continue
        # 叶子指令行
        if line.startswith("import "):
            if not stack or stack[-1] not in {"basic_auth", "basicauth"}:
                problems.append("import 用户行必须位于认证块内")
            continue
        if line.startswith("header_up "):
            if not stack or stack[-1] != "reverse_proxy":
                problems.append("header_up 只允许出现在 reverse_proxy 块内")
            parts = line.split()
            if (
                len(parts) >= 3
                and parts[1] == "X-Authenticated-User"
                and parts[2] == "{http.auth.user.id}"
            ):
                header_up_override = True
            continue
        if "X-Authenticated-User" in line:
            banned_header_ref = True

    if stack:
        problems.append("配置块括号不平衡（存在未闭合的块）")
    if saw_basic_auth_index is None:
        problems.append("配置缺少 basic_auth/basicauth 认证块")
    if saw_reverse_proxy_index is None:
        problems.append("配置缺少 reverse_proxy 反代块")
    if saw_basic_auth_index is not None and saw_reverse_proxy_index is not None:
        if saw_reverse_proxy_index < saw_basic_auth_index:
            problems.append("认证必须位于反代之前（basic_auth 先于 reverse_proxy）")
    if not header_up_override:
        problems.append(
            "reverse_proxy 内缺少对 X-Authenticated-User 的 header_up 覆盖（必须重设为 {http.auth.user.id}）"
        )
    if banned_header_ref:
        problems.append("X-Authenticated-User 不得在 reverse_proxy 块外被引用")
    return tuple(problems)


def check_caddy_literals(text: str) -> tuple[str, ...]:
    """安全字面量静态断言（对模板与渲染产物）：禁止配置面字面量与低端口监听。

    - 被禁止字面量：``https://``、``http://``、``tls``、``s-ui``、``oauth``、``vpn``
      （大小写不敏感；模板不含这些配置面）；
    - 站点监听地址（非关键字块首行）必须显式含端口、可解析且不得落在 80/443；
    - ``reverse_proxy`` 块的上游目标必须为字面回环（渲染产物断言；模板标记跳过）。
    """
    problems: list[str] = []
    # 唯一批准的明文 URL 字面量只用于回环机器 listener；其它地址仍拒绝。
    lower = text.replace("http://127.0.0.1:8081 {", "127.0.0.1:8081 {").lower()
    lower = lower.replace("/.well-known/oauth-protected-resource/machine/v1/mcp", "/mcp-resource-metadata")
    for banned in _BANNED_LITERALS:
        if banned in lower:
            problems.append(f"配置含被禁止的配置面字面量：{banned}")
    block_keywords = {"handle", "basic_auth", "basicauth", "reverse_proxy", "@derived"}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("{"):
            tokens = line[:-1].strip().split()
            if line == "transport http {" or not tokens or tokens[0] in block_keywords:
                continue
            candidate = tokens[0]
            if candidate == "http://127.0.0.1:8081":
                candidate = "127.0.0.1:8081"
            if _PLACEHOLDER_RE.fullmatch(candidate):
                continue  # 模板标记（渲染前）；渲染产物不会含标记
            try:
                spec = _parse_listen(candidate, key="listen", forbid=True)
            except ConfigurationError:
                # 非关键字块首行既不是可解析监听地址，也不是模板标记
                problems.append("站点块监听地址必须显式含合法高位端口")
                continue
            if spec.port in FORBIDDEN_PORTS:
                problems.append("站点监听端口被禁止（80/443 由既有服务占用）")
        elif line.startswith("reverse_proxy "):
            tokens = line.split()
            if len(tokens) >= 2 and not _PLACEHOLDER_RE.fullmatch(tokens[1]):
                try:
                    _parse_loopback(tokens[1], key="upstream")
                except ConfigurationError:
                    problems.append("上游必须固定为字面回环地址")
    return tuple(problems)


# ---------------------------------------------------------------------------
# 哈希与资产 IO
# ---------------------------------------------------------------------------

def sha256_hex(data: bytes) -> str:
    """内容 SHA-256（小写 64 位十六进制；确定性）。"""
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: str | os.PathLike[str]) -> str:
    """读取普通文件并返回内容 SHA-256（拒绝符号链接/目录；只读）。"""
    data = read_regular_bytes(path)
    return sha256_hex(data)


def _asset_abs_path(asset_root: str | os.PathLike[str], name: str) -> str:
    rel = ASSET_LAYOUT.get(name)
    if rel is None:
        raise _config("未知部署资产名", reason=REASON_ASSET_MISSING)
    root = os.path.abspath(os.fspath(asset_root))
    return os.path.join(root, *rel)


def load_asset_bytes(asset_root: str | os.PathLike[str], name: str) -> bytes:
    """读取部署资产原始字节（只读；缺失/符号链接/非普通文件拒绝）。"""
    return read_regular_bytes(_asset_abs_path(asset_root, name))


def load_asset_text(asset_root: str | os.PathLike[str], name: str) -> str:
    """读取部署资产文本（严格 UTF-8；模板必须可解码）。"""
    data = load_asset_bytes(asset_root, name)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _config("部署资产不是合法 UTF-8", reason=REASON_BAD_ENCODING) from None


def remap_default_path(path: str, roots: DeployRoots) -> str:
    """把冻结默认绝对路径映射到 ``roots`` 对应根（前缀注入/测试）。

    只识别已知默认根前缀；其它绝对路径原样返回。
    """
    for default_root, actual_root in (
        (DEFAULT_SECRETS_ROOT, roots.secrets_root),
        (DEFAULT_CONFIG_ROOT, roots.config_root),
        (DEFAULT_DATA_ROOT, roots.data_root),
        (DEFAULT_RELEASE_ROOT, roots.release_root),
    ):
        if path == default_root:
            return actual_root
        if path.startswith(default_root + os.sep):
            return os.path.join(
                actual_root, path[len(default_root) + len(os.sep):]
            )
    return path


def csrf_secret_path(secrets_root: str | os.PathLike[str]) -> str:
    """受管 CSRF 文件绝对路径：``<secrets_root>/web/csrf.secret``（纯词法拼接）。"""
    root = os.path.abspath(os.fspath(secrets_root))
    return os.path.join(root, *CSRF_SECRET_REL)


def check_csrf_secret_file(path: str | os.PathLike[str]) -> int:
    """只读 lstat 校验受管 CSRF 文件并返回其字节长度（**绝不读取内容**）。

    - 文件缺失 → ``ConfigurationError``/``csrf_secret_missing``（调用方决定创建）；
    - 符号链接 / 非普通文件 / 权限允许组写或其它读写 / 长度低于
      ``CSRF_SECRET_MIN_BYTES`` 或高于 ``CSRF_SECRET_MAX_BYTES`` / 其它不可读
      → ``ConfigurationError`` / ``csrf_secret_unsafe``（fail-closed，**绝不轮换
      或覆盖**）；
    - 公开错误不回显路径或内容。
    """
    target = os.path.abspath(os.fspath(path))
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        raise _config(
            "CSRF secret 文件缺失", reason=REASON_CSRF_SECRET_MISSING
        ) from None
    except OSError:
        raise _config(
            "CSRF secret 文件不可读（状态检查失败）", reason=REASON_CSRF_SECRET_UNSAFE
        ) from None
    if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(info.st_mode):
        raise _config(
            "CSRF secret 必须为非符号链接的普通文件",
            reason=REASON_CSRF_SECRET_UNSAFE,
        )
    mode = stat_module.S_IMODE(info.st_mode)
    if mode & (stat_module.S_IWGRP | stat_module.S_IROTH | stat_module.S_IWOTH):
        raise _config(
            "CSRF secret 权限不安全（不允许组写或其它读写）",
            reason=REASON_CSRF_SECRET_UNSAFE,
        )
    if info.st_size < CSRF_SECRET_MIN_BYTES:
        raise _config(
            "CSRF secret 内容过短（未达到安全最小长度）",
            reason=REASON_CSRF_SECRET_UNSAFE,
        )
    if info.st_size > CSRF_SECRET_MAX_BYTES:
        raise _config(
            "CSRF secret 内容过长（超过安全最大长度）",
            reason=REASON_CSRF_SECRET_UNSAFE,
        )
    return int(info.st_size)


# ---------------------------------------------------------------------------
# 权限声明表（§4.2 冻结；只声明，本模块不 chown/不建用户）
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class OwnershipRule:
    """目录/文件所有权声明（生产默认路径；deploy.py/install 以 root 按此落位）。

    ``path`` 为冻结默认绝对路径（可用 ``remap_default_path`` 映射到测试前缀）；
    ``path_kind`` 说明锚点根（config/data/release/system）。``note`` 中文说明。
    """

    path: str
    path_kind: str
    owner: str
    group: str
    mode: int
    note: str


OWNERSHIP_RULES: tuple[OwnershipRule, ...] = (
    OwnershipRule(
        DEFAULT_DATA_ROOT, "data", SERVICE_USER, SERVICE_GROUP, 0o750, "数据根"
    ),
    OwnershipRule(
        DEFAULT_CONFIG_ROOT, "config", "root", SERVICE_GROUP, 0o750, "配置根"
    ),
    OwnershipRule(
        DEFAULT_ENV_FILE, "config", "root", SERVICE_GROUP, 0o640, "环境文件（非敏感键集）"
    ),
    OwnershipRule(
        DEFAULT_SECRETS_ROOT, "config", "root", SERVICE_GROUP, 0o750, "凭证根（root 管理写；组只读遍历；服务仅经只读 Reader 解析）"
    ),
    OwnershipRule(
        os.path.join(DEFAULT_SECRETS_ROOT, "credentials"),
        "config",
        "root",
        SERVICE_GROUP,
        0o750,
        "凭证目录（credential CLI 以 root 创建；凭证文件 0640 仅 owner 写、组只读）",
    ),
    OwnershipRule(
        os.path.join(DEFAULT_SECRETS_ROOT, *CSRF_SECRET_REL[:1]),
        "config",
        "root",
        SERVICE_GROUP,
        0o750,
        "CSRF secret 目录（S7-01v；root 管理写、组只读遍历）",
    ),
    OwnershipRule(
        DEFAULT_CSRF_SECRET_FILE,
        "config",
        "root",
        SERVICE_GROUP,
        0o640,
        "CSRF secret 文件（S7-01v；install/apply 幂等原子 ensure；组只读）",
    ),
    OwnershipRule(
        DEFAULT_CADDY_USERS_FILE, "config", "root", SERVICE_GROUP, 0o640, "Basic Auth 用户行 snippet"
    ),
    OwnershipRule(
        DEFAULT_CADDY_CONFIG, "config", "root", SERVICE_GROUP, 0o440, "渲染后的 Caddy 配置"
    ),
    OwnershipRule(
        os.path.join(DEFAULT_CONFIG_ROOT, "units"), "config", "root", "root", 0o644, "渲染后的 systemd 单元目录"
    ),
    OwnershipRule(
        os.path.join(DEFAULT_CONFIG_ROOT, "deployed-version.json"),
        "config",
        "root",
        "root",
        0o644,
        "版本/资产哈希/回滚指针",
    ),
    OwnershipRule(
        os.path.join(DEFAULT_CONFIG_ROOT, "backups"), "config", "root", "root", 0o750, "生命周期自动备份目录"
    ),
    OwnershipRule(
        os.path.join(DEFAULT_RELEASE_ROOT, "venv"), "release", "root", "root", 0o755, "release 虚拟环境"
    ),
    OwnershipRule(
        os.path.join(DEFAULT_RELEASE_ROOT, "share", "deploy"), "release", "root", "root", 0o755, "随包安装的部署资产副本"
    ),
)


# ---------------------------------------------------------------------------
# Preflight（静态；只读；不调用任何子进程）
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class PreflightItem:
    """单项静态检查结果（``id`` 冻结见 ``run_static_preflight``）。"""

    id: str
    ok: bool
    message: str


@dataclass(frozen=True, slots=True)
class PreflightReport:
    """静态 preflight 报告（全部通过时 ``ok=True``；不抛异常，逐项收集问题）。"""

    items: tuple[PreflightItem, ...]

    @property
    def ok(self) -> bool:
        return all(item.ok for item in self.items)

    @property
    def failed(self) -> tuple[PreflightItem, ...]:
        return tuple(item for item in self.items if not item.ok)


def _item(id: str, ok: bool, message: str) -> PreflightItem:
    return PreflightItem(id=id, ok=ok, message=message)


def run_static_preflight(
    asset_root: str | os.PathLike[str],
    env_mapping: Mapping[str, str],
    roots: DeployRoots,
) -> PreflightReport:
    """静态 preflight 计划（§4.4 apply/doctor preflight 的静态部分）。

    逐项收集（不抛异常；单项失败不影响其余项继续评估）：

    1. ``assets_present``  ：必需部署资产文件齐全；
    2. ``assets_utf8``     ：资产可严格 UTF-8 解码；
    3. ``env_keys``        ：env 键与冻结键集一致（无缺键/无未知键）；
    4. ``env_values``      ：env 值合法（绝对路径/回环上游/无占位符/端口边界）；
    5. ``roots_safe``      ：四个部署根无等值/违规嵌套/符号链接别名；
    6. ``caddy_render``    ：Caddy 模板渲染成功（标记齐全、替换后无残留）；
    7. ``caddy_structure`` ：渲染产物通过冻结骨架结构断言（认证先于反代、头覆盖位置）；
    8. ``caddy_literals``  ：渲染产物不含被禁止端口/字面量；
    9. ``units_render``    ：三个 systemd 单元模板按 roots/env 渲染无残留标记；
    10. ``caddy_bin``      ：CADDY_BIN 指向的二进制存在且为普通可执行文件（只读 stat）。

    本函数只读资产与 stat，不读取环境隐式默认、不调用子进程、不写任何文件。
    """
    items: list[PreflightItem] = []
    root_dir = os.path.abspath(os.fspath(asset_root))

    # 1/2. 资产齐全与编码
    missing = [
        name
        for name in REQUIRED_ASSETS
        if not _regular_file_exists(_asset_abs_path(root_dir, name))
    ]
    items.append(
        _item(
            "assets_present",
            not missing,
            "必需部署资产齐全" if not missing else "部署资产缺失（详见详情）",
        )
    )
    decode_failed: list[str] = []
    for name in REQUIRED_ASSETS:
        try:
            load_asset_text(root_dir, name)
        except CommerceOpsError:
            decode_failed.append(name)
    items.append(
        _item(
            "assets_utf8",
            not decode_failed,
            "部署资产为合法 UTF-8" if not decode_failed else "存在非 UTF-8 的部署资产",
        )
    )

    # 3/4. env 键与值
    parsed: EnvConfig | None = None
    env_key_error = ""
    try:
        parsed = EnvConfig.parse(env_mapping)
    except CommerceOpsError as exc:
        env_key_error = str(exc)  # 安全公开 message（不含路径/值）
    if parsed is not None:
        items.append(_item("env_keys", True, "env 键与冻结键集一致"))
    else:
        items.append(_item("env_keys", False, env_key_error or "env 键或值非法"))
    if parsed is not None:
        items.append(_item("env_values", True, "env 值校验通过"))
    else:
        items.append(_item("env_values", False, "env 值非法（缺键/未知键/占位符/端口或回环违规）"))

    # 5. roots
    try:
        roots.validate()
        items.append(_item("roots_safe", True, "部署根目录校验通过"))
    except CommerceOpsError:
        items.append(_item("roots_safe", False, "部署根目录等值/嵌套/别名违规"))

    # 6/7/8. caddy 渲染与结构（使用 env 原始值渲染；缺键时单独报渲染失败）
    caddy_template = None
    if not missing:
        try:
            caddy_template = load_asset_text(root_dir, ASSET_CADDY_TEMPLATE)
        except CommerceOpsError:
            caddy_template = None
    rendered_caddy: str | None = None
    if caddy_template is not None and parsed is not None:
        try:
            rendered_caddy = render_caddyfile(
                caddy_template,
                public_addr=parsed.caddy_public_addr.text,
                upstream=parsed.caddy_upstream.text,
                users_file=parsed.caddy_users_file,
            )
            items.append(_item("caddy_render", True, "Caddy 模板渲染成功"))
        except CommerceOpsError:
            items.append(_item("caddy_render", False, "Caddy 模板渲染失败（标记或值非法）"))
    elif missing:
        items.append(_item("caddy_render", False, "Caddy 模板缺失，无法渲染"))
    else:
        items.append(_item("caddy_render", False, "env 值非法，无法渲染 Caddy 模板"))

    if rendered_caddy is not None:
        structure = check_caddyfile_structure(rendered_caddy)
        literals = check_caddy_literals(rendered_caddy)
        items.append(
            _item("caddy_structure", not structure, structure[0] if structure else "Caddy 骨架结构校验通过")
        )
        items.append(
            _item("caddy_literals", not literals, literals[0] if literals else "Caddy 安全字面量校验通过")
        )
    else:
        items.append(_item("caddy_structure", False, "缺少渲染产物，无法做结构校验"))
        items.append(_item("caddy_literals", False, "缺少渲染产物，无法做字面量校验"))

    # 9. units 渲染
    unit_names = (ASSET_WEB_UNIT, ASSET_WORKER_UNIT, ASSET_CADDY_UNIT)
    if parsed is not None:
        values = unit_render_values(roots=roots, caddy_bin=parsed.caddy_bin)
        unit_failed: list[str] = []
        for unit_name in unit_names:
            try:
                unit_text = load_asset_text(root_dir, unit_name)
                render_unit_template(unit_text, values)
            except CommerceOpsError:
                unit_failed.append(unit_name)
        items.append(
            _item(
                "units_render",
                not unit_failed,
                "三个 systemd 单元模板渲染通过" if not unit_failed else "存在渲染失败的单元模板",
            )
        )
    else:
        items.append(_item("units_render", False, "env 值非法，无法渲染单元模板"))

    # 10. caddy 二进制存在性（只读 stat）
    caddy_bin = DEFAULT_CADDY_BIN
    if parsed is not None:
        caddy_bin = parsed.caddy_bin
    bin_ok = _regular_file_exists(caddy_bin) and os.access(caddy_bin, os.X_OK)
    items.append(
        _item(
            "caddy_bin",
            bin_ok,
            "Caddy 二进制存在且可执行" if bin_ok else "Caddy 二进制不存在或不可执行",
        )
    )
    return PreflightReport(items=tuple(items))


def _regular_file_exists(path: str) -> bool:
    try:
        info = os.stat(path)
    except OSError:
        return False
    return stat_module.S_ISREG(info.st_mode)


# ---------------------------------------------------------------------------
# 安全文件写辅助（确定性；不 chown、不建用户）
# ---------------------------------------------------------------------------

def _reject_symlink_components(path: str | os.PathLike[str]) -> None:
    """拒绝目标路径中**任一已存在组件**（含最终节点与全部已有祖先）为符号链接。

    从根到叶逐级词法累积前缀并用 ``os.path.islink``（lstat 语义、不跟随）检查：
    任何已存在组件是符号链接即 fail-closed（``ConfigurationError``/``unsafe_target``）；
    尚不存在的组件跳过（后续由本模块以真实目录/普通文件创建）。
    这样目标即使不在部署配置根下，也不得经符号链接别名落到其它目录（防越界写/读）。
    """
    target = os.path.abspath(os.path.normpath(os.fspath(path)))
    nodes: list[str] = []
    node = target
    while True:
        nodes.append(node)
        parent = os.path.dirname(node)
        if parent == node:
            break
        node = parent
    for candidate in nodes:
        if os.path.islink(candidate):
            raise _config(
                "目标路径含符号链接组件（含任一已存在祖先）",
                reason=REASON_UNSAFE_TARGET,
            )


def ensure_directory(path: str | os.PathLike[str], *, mode: int = 0o750) -> None:
    """幂等创建目录（逐级）；目标路径任一已存在祖先/组件为符号链接或文件占位拒绝。

    新建目录按 ``mode`` 落位（创建后 chmod 以对抗 umask）并 fsync 父目录；
    不为既有目录改权限（目录/用户矩阵由生命周期命令以 root 按 ``OWNERSHIP_RULES`` 落位）。
    """
    target = os.path.abspath(os.path.normpath(os.fspath(path)))
    _reject_symlink_components(target)
    if not os.path.isabs(target):
        raise _config("目录路径必须是绝对路径", reason=REASON_NOT_ABSOLUTE)
    parts = []
    current = target
    while True:
        if os.path.isdir(current) and not os.path.islink(current):
            break
        parent = os.path.dirname(current)
        if parent == current:
            raise _config("目标目录不可创建", reason=REASON_UNSAFE_TARGET)
        parts.append(os.path.basename(current))
        current = parent
    for component in reversed(parts):
        current = os.path.join(current, component)
        if os.path.islink(current):
            raise _config("目标路径包含符号链接组件", reason=REASON_UNSAFE_TARGET)
        if os.path.exists(current):
            if not os.path.isdir(current):
                raise _config("目标路径被文件占位", reason=REASON_UNSAFE_TARGET)
            continue
        os.mkdir(current, mode=mode)
        os.chmod(current, mode)
        _fsync_directory(os.path.dirname(current))


def _fsync_directory(directory: str) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic_bytes(
    path: str | os.PathLike[str], data: bytes, *, mode: int = 0o644
) -> None:
    """同目录原子写（临时文件 + fsync + ``os.replace``）；绝不产生半成品。

    - 目标路径**任一已存在祖先或最终节点**为符号链接一律拒绝（防经别名越界写）；
    - 目标存在时必须是普通文件；父目录必须为已存在的真实目录；
    - 失败清理临时文件，不覆盖旧目标；成功后旧目标只剩“旧完整”或“新完整”。
    - 只写文件模式，不做 chown（归属由生命周期命令按 ``OWNERSHIP_RULES`` 落位）。
    """
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    destination = os.path.abspath(os.fspath(path))
    _reject_symlink_components(destination)
    parent = os.path.dirname(destination)
    if os.path.exists(destination):
        info = os.stat(destination)
        if not stat_module.S_ISREG(info.st_mode):
            raise _config("写入目标必须为普通文件", reason=REASON_UNSAFE_TARGET)
    if not os.path.isdir(parent):
        raise _config("写入目标父目录不合法", reason=REASON_UNSAFE_PARENT)
    fd: int | None = None
    temp_path = ""
    try:
        fd, temp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(destination)}.", suffix=".tmp", dir=parent
        )
        os.fchmod(fd, mode)
        _write_all(fd, data)
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(temp_path, destination)
        _fsync_directory(parent)
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        raise _config("部署文件写入失败", reason=REASON_STORAGE_FAILURE) from exc


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def read_regular_bytes(path: str | os.PathLike[str]) -> bytes:
    """读取普通文件内容（只读）。

    目标路径任一已存在祖先或最终节点为符号链接、目录或非普通文件一律拒绝
    （``ConfigurationError``）；缺失/不可访问返回 ``asset_missing``。
    """
    target = os.path.abspath(os.path.normpath(os.fspath(path)))
    _reject_symlink_components(target)
    try:
        info = os.stat(target)
    except OSError as exc:
        raise _config("读取目标不存在或不可访问", reason=REASON_ASSET_MISSING) from exc
    if not stat_module.S_ISREG(info.st_mode):
        raise _config("读取目标必须为普通文件", reason=REASON_UNSAFE_TARGET)
    with open(target, "rb") as handle:
        return handle.read()
