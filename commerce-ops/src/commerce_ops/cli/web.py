"""``commerce_ops.cli.web`` —— S7-01 A3 ``web serve`` 进程叶（仅本地回环）。

定位与边界（本文件即 A3 契约面；S7-01v 生产 Web 启动设置）：

- 提供统一 ``commerce-ops`` 的 ``web serve`` 命令叶（``--host`` 只允许
  ``127.0.0.1`` / ``::1``；``--port`` 1–65535；默认 127.0.0.1:8000）。默认
  生产注册组合（``cli.main.register_default_commands``，S7-01v 起）把本命令
  接入统一 CLI；本模块自身**不**在导入时自注册，注册经 ``register`` /
  ``make_command`` / ``Command(name=NAME, ..., handler=dispatch,
  configure=configure)`` 完成（worker 与 ``system enable-writes`` 均不在本
  模块，也不由本任务注册）。
- **命令面**：``configure`` 只追加 ``serve`` 叶与 ``--host``/``--port``；不暴露
  ``--workers`` / ``--reload`` / 公网绑定参数。host 由 argparse ``choices`` 拒绝
  非回环值（用法错误退出 2）；port 由 argparse 自定义类型拒绝非法值（同 2）。
  ``--host``/``--port`` 只在**显式给出**时出现在 Namespace（默认不发值）；实际
  绑定由分派时从同一 environ 解析（见下）。核心校验（``_validate_bind``）在任
  何引导之前再执行一次（程序化路径稳定受控错误、reason 冻结 token）。
- **分派才解析环境（S7-01v / S7-01ac）**：只有 ``serve`` 叶的 ``dispatch`` 才
  ``resolve_config`` 并从**同一 environ** 解析 ``WEB_BIND``（只允许回环地址与
  合法端口；缺省/空白取默认 127.0.0.1:8000）、``WEB_ALLOWED_HOSTS``（Host
  allowlist；缺失/空白/非法 → 稳定 ``configuration_error``）与三项 Intake env
  （``INTAKE_AI_BASE_URL`` / ``INTAKE_AI_MODEL`` / ``INTAKE_AI_CREDENTIAL_REF``；
  仅当未显式注入 ``intake_services`` 也未提供已解析 ``intake_settings`` 时才解析，
  见下“生产组合纪律”）。显式 CLI
  ``--host``/``--port`` 逐字段覆盖对应环境值；显式注入的 ``allowed_hosts`` /
  ``intake_services`` / ``intake_settings`` seams 覆盖环境解析（注入优先）。其余
  副作用（显式引导 ``bootstrap.initialize_runtime`` → ``bootstrap.open_runtime``、
  执行**一次**启动恢复 ``runtime.recovery_service.recover_pending()``、随后执行
  **一次启动授权复验**（S7-05B2：open/recover 之后、任何业务服务装配/uvicorn
  之前经 ``bootstrap.revalidate_writable_startup`` 调用 B1
  ``StartupWriteAuthorizationService``，只做依赖组合与 release 根推导/注入，
  复验/降级规则只在该 Application 服务内；复验异常阻止启动，不沿用历史
  WRITE_ENABLED）、经
  ``Runtime.web_dependencies`` 构建完整真实 Web 依赖并 ``create_app``）只发
  生在 ``serve`` 实际运行时；uvicorn 惰性导入、单进程。
- **引导纪律**：初始化只允许新空数据根（幂等）；既有数据库 schema 落后（BEHIND）
  / 未初始化 / 不可读一律 fail-closed（``configuration_error``，退出 3），**绝不
  自动迁移既有落后 DB、绝不静默 enable-writes**（运行模式只读自持久 system state，
  本模块无任何模式写入）。
- **生产组合纪律（不静默关闭）**：Web 依赖只经 ``Runtime.web_dependencies``（
  ``require_all_groups=True`` 固定）构造。**intake 组（S7-01ac）与 channel 组
  （S7-01ae）**在未显式注入完整 bundle 时，由本模块生产缺省装配：``dispatch``
  只在 Intake 与 Channel 默认装配**至少一者需要**时从**同一 environ** 解析一次
  ``INTAKE_AI_BASE_URL`` / ``INTAKE_AI_MODEL`` / ``INTAKE_AI_CREDENTIAL_REF``
  （``cli.intake_settings`` 纯解析面；三项必填、base URL 必须远端 HTTPS、缺配置
  /HTTP remote/坏 model/ref/空内置目录稳定 ``configuration_error`` 并在任何
  app/runtime 业务写之前失败），``serve`` 在 ``open_runtime``/启动恢复后用
  **同一 Runtime + 已解析设置**经真实 ``cli.intake_composition``
  ``build_default_intake_api_services`` 构造真实 ``IntakeApiServices``（构造零
  secret/网络 IO；API key 只在实际推理时按 ``credential_ref`` 经统一
  ``FileCredentialResolver`` 解析）；channel 缺省装配在启动恢复后用同一 Runtime +
  ``derive_channel_ai_profile`` 从同一设置确定性派生的**独立冻结渠道 AI
  Profile**（复用已校验远端连接的 provider/base_url/model/credential_ref/
  capabilities/parameters，替换为独立受控 profile_key 与 task_type
  ``channel_category_assistance``，不把渠道调用记为 ``intake_proposal``；构造零
  secret/网络 IO）经真实 ``cli.channel_composition``
  ``build_channel_api_services`` 构造真实 ``ChannelApiServices``。显式注入的
  ``intake_services`` / ``channel_services`` 优先且**不要求/不解析**三项 Intake
  env（两组同时显式注入时不解析环境变量）；media/inventory 组由生产代码自动
  装配真实 bundle。
- **CSRF 默认来源（S7-01v）**：``csrf_secret`` 与 ``csrf_secret_provider`` 都未
  显式注入时，生产默认 provider 只读取 ``<COMMERCE_OPS_SECRETS_ROOT>/web/
  csrf.secret``（``os.open(..., O_NOFOLLOW)`` 打开后在同一 fd 上复核：非符号
  链接普通文件、内容长度在安全上下限内、权限不允许组写/其它读写；任何失败错误
  安全且不回显路径或内容，缺文件 → ``csrf_secret_required``，形态/权限/长度不
  安全 → ``csrf_secret_invalid``）。该受控文件由 ``deploy install/apply`` 幂等
  原子 ensure（S7-01v）；**显式注入 ``csrf_secret``/``csrf_secret_provider`` 时
  注入优先且绝不读取文件**。禁止 fake、固定 secret、弱默认或静默关闭服务组。
- **注入缝（app/runtime/server）**：``serve``/``dispatch`` 提供窄注入关键字——
  ``csrf_secret`` / ``csrf_secret_provider`` / ``allowed_hosts`` /
  ``trusted_proxy_hosts`` / ``clock`` / 四组服务 bundle（intake/media/inventory/
  channel），以及 S7-01ac 新增的 ``intake_settings``（已解析的 Intake 生产设置，
  缺省由 ``dispatch`` 从同一 environ 解析）与 ``build_intake_services``（缺省为
  真实 ``cli.intake_composition`` 生产装配）、S7-01ae 新增的
  ``build_channel_services``（窄 seam：``Callable[[runtime, ai_profile], bundle]``，
  缺省为真实 ``cli.channel_composition`` 生产装配；坏 builder/派生失败/坏
  bundle 一律稳定 fail-closed）seam；另有测试专用的 ``initialize`` /
  ``open_runtime`` / ``recover`` / ``app_factory`` / ``runner`` 工厂。缺省值全部
  指向生产实现；测试注入合成依赖/替身 runner，**不启动真实外网、不触碰真实数据
  或凭证**。
- **服务运行与信号**：uvicorn **仅惰性导入**并以 **ASGI app 实例**运行（app 实例
  形态天然单进程：uvicorn 拒绝 ``workers>1`` 的实例用法；本模块不传 workers/
  reload）。退出码对齐冻结 CLI 面：正常退出（含 uvicorn 优雅停机）→ 0；引导阶段
  ``KeyboardInterrupt`` → 130；进程被信号直接终止由 OS 语义给出 143。受控失败
  （配置/依赖/存储）→ 3 或 1；**任何异常输出不含路径、secret、token、payload 或
  traceback**（只输出安全公开 message 或固定文案）。

本模块只使用 Python 标准库 + 既有冻结合同/CLI 骨架/bootstrap/`_errors`/
``deploy_assets``（Host allowlist 语法与 CSRF 文件策略的唯一静态实现）与
``intake_settings``（Intake 三项非敏感环境配置解析面，S7-01ac；渠道 AI Profile
的确定性派生面，S7-01ae）；
``commerce_ops.web``、FastAPI、uvicorn、intake/channel 生产组合均在需要时才惰性导入。
"""

from __future__ import annotations

import argparse
import errno
import functools
import os
import stat
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from commerce_ops.application.contracts import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
)
from commerce_ops.cli import bootstrap
from commerce_ops.cli import channel_attribute_settings as _channel_attribute_settings
from commerce_ops.cli import deploy_assets
from commerce_ops.cli import intake_settings as _intake_settings
from commerce_ops.cli._errors import ExitCode
from commerce_ops.cli.main import Command, Registrar
from commerce_ops.config import RuntimeConfig

__all__ = [
    "NAME",
    "HELP",
    "SERVE_LEAF",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "MIN_PORT",
    "MAX_PORT",
    "LOOPBACK_HOSTS",
    "CHANNEL_AI_PROFILE_KEY",
    "CHANNEL_AI_TASK_TYPE",
    "STARTUP_REVALIDATION_ACTOR",
    "derive_channel_ai_profile",
    "derive_channel_attribute_ai_profile",
    "configure",
    "dispatch",
    "serve",
    "register",
    "make_command",
    "read_production_csrf_secret",
    "resolve_env_bind",
    "resolve_env_allowed_hosts",
]

#: 顶层子命令名（registrar 注册的 ``Command.name``）。
NAME = "web"
#: 帮助里展示的一行中文说明。
HELP = "Web 服务进程（serve；仅本地回环监听）"

#: ``web`` 下的叶命令名。
SERVE_LEAF = "serve"

#: 冻结默认监听值（只允许回环；默认 IPv4 回环 127.0.0.1:8000）。
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MIN_PORT = 1
MAX_PORT = 65535

#: 分派时从同一 environ 解析的运行环境变量（S7-01v）。
ENV_WEB_BIND = "WEB_BIND"
ENV_ALLOWED_HOSTS = "WEB_ALLOWED_HOSTS"

#: 允许的 ``--host`` 值：只含 IPv4/IPv6 回环（拒绝 0.0.0.0 / 主机名）。
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})

# argparse ``choices`` 展示顺序（确定性；值集合 == LOOPBACK_HOSTS）。
_HOST_CHOICES: tuple[str, ...] = tuple(sorted(LOOPBACK_HOSTS))

# 受控失败 details 的稳定 reason token（冻结；新增须 Codex 审核）。
_REASON_CSRF_REQUIRED = "csrf_secret_required"
_REASON_CSRF_FILE_UNSAFE = "csrf_secret_invalid"
_REASON_NON_LOOPBACK_HOST = "non_loopback_host"
_REASON_INVALID_PORT = "invalid_port"
_REASON_INVALID_WEB_BIND = "invalid_web_bind"
_REASON_ALLOWED_HOSTS_REQUIRED = "allowed_hosts_required"
_REASON_ALLOWED_HOSTS_INVALID = "invalid_allowed_hosts"
#: Intake 默认装配不可行：既未注入完整 bundle 也未提供已解析生产设置（S7-01ac）。
_REASON_INTAKE_SETTINGS_REQUIRED = "intake_settings_required"
#: Channel 默认装配不可行：未注入完整 bundle、也未提供已解析生产设置用于派生
#: 渠道 AI Profile（S7-01ae）。
_REASON_CHANNEL_SETTINGS_REQUIRED = "channel_settings_required"

# ---------------------------------------------------------------------------
# 渠道类目辅助 AI Profile 的独立受控身份（S7-01ae；变更须 Codex 审核）
# ---------------------------------------------------------------------------

#: 渠道类目辅助 Profile 的独立受控 profile_key（machine token；与 intake 的
#: ``intake_production_v1`` 隔离，不把渠道调用记为 ``intake_proposal``）。
CHANNEL_AI_PROFILE_KEY: str = "channel_category_assistance_v1"
#: 渠道类目辅助任务的固定 task_type（machine token；Profile 摘要白名单身份）。
CHANNEL_AI_TASK_TYPE: str = "channel_category_assistance"

#: Web 进程启动授权复验的稳定系统身份（machine token；降级审计 actor /
#: state.updated_by；不接受调用方自由文本——``bootstrap.revalidate_writable_``
#: ``startup`` 内经 ExecutionContext 逐项校验）。
STARTUP_REVALIDATION_ACTOR: str = "system:web-serve"

# 安全固定文案（不携带任何内部细节）。
_UNEXPECTED_ERROR_TEXT = "发生未预期的内部错误。"
_BIND_FAILED_TEXT = "无法在回环地址上启动服务：地址已被占用或无权绑定。"
_LEAF_USAGE_TEXT = "用法错误：web 需要 serve 子命令。\n"


# ---------------------------------------------------------------------------
# 词法校验（零 IO；argparse 拒绝 + 核心二次校验共用同一 reason）
# ---------------------------------------------------------------------------


def _argparse_port(raw: str) -> int:
    """argparse 端口类型：1–65535 整数；非法即用法错误（退出 2）。"""
    try:
        port = int(raw)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("端口必须是 1–65535 之间的整数。") from None
    if not MIN_PORT <= port <= MAX_PORT:
        raise argparse.ArgumentTypeError("端口必须是 1–65535 之间的整数。")
    return port


def _validate_bind(host: str, port: int) -> None:
    """核心绑定参数校验（零 IO）：非回环 host / 非法 port → ``ConfigurationError``。

    公开信息不含任何路径/环境值；reason 为冻结 token。argparse 路径已先行拒绝
    非法值；本函数为程序化调用（不经 argparse 的 dispatch/serve）提供同一稳定
    受控错误面。
    """
    if not isinstance(host, str) or host not in LOOPBACK_HOSTS:
        raise ConfigurationError(
            "web serve 只允许监听回环地址（127.0.0.1 或 ::1）",
            details={"field": "host", "reason": _REASON_NON_LOOPBACK_HOST},
        )
    if isinstance(port, bool) or not isinstance(port, int) or not (
        MIN_PORT <= port <= MAX_PORT
    ):
        raise ConfigurationError(
            "端口必须是 1–65535 之间的整数",
            details={"field": "port", "reason": _REASON_INVALID_PORT},
        )


def _effective_environ(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    """environ 归一：``None`` 时取进程环境（与 ``resolve_config`` 同一来源）。"""
    return os.environ if environ is None else environ


def resolve_env_bind(
    environ: Mapping[str, str] | None = None,
) -> tuple[str, int] | None:
    """从 environ 解析 ``WEB_BIND`` → ``(host, port)``（零 IO；只允许回环）。

    - 环境变量缺失或空白 → 返回 ``None``（调用方取冻结默认值）；
    - 值存在但非「回环地址 + 合法端口」→ 稳定 ``configuration_error`` /
      ``invalid_web_bind``（公开信息不回显环境值；语法策略复用
      ``deploy_assets.parse_upstream``——只允许字面回环 127.0.0.1 / ::1）。
    """
    env = _effective_environ(environ)
    raw = env.get(ENV_WEB_BIND)
    if raw is None or not raw.strip():
        return None
    try:
        spec = deploy_assets.parse_upstream(raw)
    except ConfigurationError:
        raise ConfigurationError(
            "WEB_BIND 必须是回环地址:端口（仅 127.0.0.1 或 ::1）",
            details={"field": ENV_WEB_BIND, "reason": _REASON_INVALID_WEB_BIND},
        ) from None
    assert spec.host is not None
    return spec.host, spec.port


def resolve_env_allowed_hosts(
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """从 environ 解析 ``WEB_ALLOWED_HOSTS`` → 规范化 Host 条目元组（零 IO）。

    - 缺失/空白 → 稳定 ``configuration_error``/``allowed_hosts_required``
      （fail-closed：生产 web 必须显式放行真实 Host）；
    - 值非法（语法/形态/重复歧义；策略在 ``deploy_assets.parse_allowed_hosts_``
      ``text``）→ ``configuration_error``/``invalid_allowed_hosts``，公开信息
      不回显条目内容。
    """
    env = _effective_environ(environ)
    raw = env.get(ENV_ALLOWED_HOSTS)
    if raw is None or not raw.strip():
        raise ConfigurationError(
            "缺少 Host allowlist：必须显式设置 WEB_ALLOWED_HOSTS"
            "（公网域名/IP，可含 :端口）",
            details={"field": ENV_ALLOWED_HOSTS, "reason": _REASON_ALLOWED_HOSTS_REQUIRED},
        )
    try:
        entries = deploy_assets.parse_allowed_hosts_text(raw)
    except ConfigurationError:
        raise ConfigurationError(
            "WEB_ALLOWED_HOSTS 含非法 Host（拒绝 scheme/path/query/fragment/"
            "通配符/控制字符/未括 IPv6/重复歧义条目）",
            details={"field": ENV_ALLOWED_HOSTS, "reason": _REASON_ALLOWED_HOSTS_INVALID},
        ) from None
    if not entries:
        raise ConfigurationError(
            "缺少 Host allowlist：WEB_ALLOWED_HOSTS 必须含至少一个合法 Host",
            details={"field": ENV_ALLOWED_HOSTS, "reason": _REASON_ALLOWED_HOSTS_REQUIRED},
        )
    return entries


def read_production_csrf_secret(config: RuntimeConfig) -> bytes:
    """生产默认 CSRF 值：只读 ``<COMMERCE_OPS_SECRETS_ROOT>/web/csrf.secret``。

    防替换（TOCTOU）语义（S7-01v 返修）：以 ``os.open(path, O_RDONLY|O_NOFOLLOW)``
    （O_NOFOLLOW 平台可用时必定使用）打开目标后，在**同一 fd** 上 ``os.fstat``
    复核——普通文件、权限不允许组写或其它读写、长度落在
    ``[CSRF_SECRET_MIN_BYTES, CSRF_SECRET_MAX_BYTES]``，随后从该 fd 限长读取；
    fd 一律在 ``finally`` 中关闭。任何替换/不安全形态（符号链接 ELOOP、目录、
    弱权限、过短、过长、读取失败）稳定 ``configuration_error``/``csrf_secret_``
    ``invalid``；文件缺失 → ``csrf_secret_required``；公开信息**不回显路径或内容**。
    本函数只被 ``serve`` 在 ``csrf_secret`` 与 ``csrf_secret_provider`` 都未显式
    注入时调用；显式注入优先且绝不读文件。
    """
    path = deploy_assets.csrf_secret_path(config.secrets_root)
    flags = os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0))
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise ConfigurationError(
            "web serve 需要可用的 CSRF secret（secrets 根下受管 CSRF 文件"
            "当前缺失；请先执行 commerce-ops deploy install/apply 生成）",
            details={"reason": _REASON_CSRF_REQUIRED},
        ) from None
    except OSError:
        # ELOOP（最终节点为符号链接）/ EACCES 等一律不安全形态
        raise ConfigurationError(
            "CSRF secret 文件形态/权限/长度不安全，拒绝启动",
            details={"reason": _REASON_CSRF_FILE_UNSAFE},
        ) from None
    try:
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        if (
            not stat.S_ISREG(info.st_mode)
            or bool(mode & (stat.S_IWGRP | stat.S_IROTH | stat.S_IWOTH))
            or info.st_size < deploy_assets.CSRF_SECRET_MIN_BYTES
            or info.st_size > deploy_assets.CSRF_SECRET_MAX_BYTES
        ):
            raise ConfigurationError(
                "CSRF secret 文件形态/权限/长度不安全，拒绝启动",
                details={"reason": _REASON_CSRF_FILE_UNSAFE},
            )
        remaining = int(info.st_size)
        chunks: list[bytes] = []
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break  # 防御：EOF 早于预期 → 下方长度复核兜底
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) < deploy_assets.CSRF_SECRET_MIN_BYTES:
        raise ConfigurationError(
            "CSRF secret 内容过短（未达到安全最小长度）",
            details={"reason": _REASON_CSRF_FILE_UNSAFE},
        )
    return data


# ---------------------------------------------------------------------------
# 渠道 AI Profile 确定性派生（S7-01ae；零 secret/环境/网络 IO）
# ---------------------------------------------------------------------------


def derive_channel_ai_profile(settings: Any) -> Any:
    """从已解析 ``IntakeProductionSettings`` 确定性派生渠道类目辅助冻结 Profile。

    渠道默认装配复用**同一份已校验远端模型连接配置**：把
    ``settings.generation_settings.profile`` 的 provider/base_url/model/
    credential_ref/capabilities/parameters（及 prompt/schema 版本标签）原样
    派生为新的冻结 ``ProfileSnapshot``，只替换为独立受控 ``profile_key``（
    ``channel_category_assistance_v1``）与 ``task_type``（
    ``channel_category_assistance``）——渠道 AI 调用**绝不**记为
    ``intake_proposal``。

    - 不新增环境变量、不读取任何 secret/环境/文件（credential_ref 只是引用，
      API key 只在真正渠道 AI 调用时由统一 resolver 解析）；
    - 构造经 ``ProfileSnapshot`` 重新校验（同一远端 HTTPS 规则；确定性、零 IO）。
    - ``settings`` 必须是 ``cli.intake_settings.IntakeProductionSettings`` 且其
      ``generation_settings.profile`` 是冻结 ``ProfileSnapshot``；违约 → 稳定
      ``configuration_error``（field ``intake_settings``/``channel_ai_profile``，
      reason ``dependency_invalid``），fail-closed。
    """
    from commerce_ops.application.ai import ProfileSnapshot

    if type(settings) is not _intake_settings.IntakeProductionSettings:
        raise ConfigurationError(
            "channel default assembly requires parsed IntakeProductionSettings"
            " to derive the ai profile",
            details={
                "field": "intake_settings",
                "reason": "dependency_invalid",
            },
        )
    profile = getattr(settings.generation_settings, "profile", None)
    if not isinstance(profile, ProfileSnapshot):
        raise ConfigurationError(
            "channel default assembly requires a frozen ProfileSnapshot in the"
            " resolved intake generation settings",
            details={
                "field": "channel_ai_profile",
                "reason": "dependency_invalid",
            },
        )
    return ProfileSnapshot(
        profile_key=CHANNEL_AI_PROFILE_KEY,
        task_type=CHANNEL_AI_TASK_TYPE,
        provider_kind=profile.provider_kind,
        base_url=profile.base_url,
        model=profile.model,
        prompt_version=profile.prompt_version,
        schema_version=profile.schema_version,
        capabilities=profile.capabilities,
        parameters=profile.parameters,
        credential_ref=profile.credential_ref,
    )


def derive_channel_attribute_ai_profile(channel_profile: Any, settings: Any) -> Any:
    """按显式属性配置派生独立 Profile；缺省时原样返回以保持旧流程。"""
    return _channel_attribute_settings.derive_channel_attribute_ai_profile(
        channel_profile, settings
    )


# ---------------------------------------------------------------------------
# 生产默认实现（惰性导入 web/uvicorn；导入本模块零副作用）
# ---------------------------------------------------------------------------


def _default_initialize(config: RuntimeConfig) -> Any:
    """生产引导：显式初始化数据根（幂等；只允许新空数据根，绝不自动迁移落后 DB）。"""
    return bootstrap.initialize_runtime(config)


def _default_open_runtime(config: RuntimeConfig) -> Any:
    """生产打开：要求 schema 与注册表尾部一致（否则 fail-closed）。"""
    return bootstrap.open_runtime(config)


def _default_recover(runtime: Any) -> Any:
    """生产启动恢复：委托既有 ``Runtime.recovery_service.recover_pending`` 恰好一次。"""
    return runtime.recovery_service.recover_pending()


def _default_app_factory(**kwargs: Any) -> Any:
    """生产 app 工厂：``create_app(**deps.to_create_app_kwargs())``（惰性导入）。"""
    from commerce_ops.web import create_app

    return create_app(**kwargs)


def _default_runner(app: Any, *, host: str, port: int) -> None:
    """生产 server runner：以 **ASGI app 实例**单进程运行 uvicorn（惰性导入）。

    - app 实例形态由 uvicorn 限定为单进程（``workers>1`` 只接受 import string），
      本模块不传 workers/reload，不暴露任何公网绑定/多进程参数。
    - uvicorn 自带 SIGINT/SIGTERM 优雅停机处理：正常停机 ``run`` 返回、退出码 0；
      未进入 uvicorn 信号处理前的 ``KeyboardInterrupt`` 由上层映射为 130。
    """
    import uvicorn

    # Uvicorn must not rewrite ``scope["client"]`` from X-Forwarded-For.
    # The application security gate intentionally trusts only the actual
    # loopback Caddy peer; trusting forwarded headers here would turn the
    # public client address into the peer and reject every authenticated
    # request as ``untrusted_source``.
    uvicorn.run(app, host=host, port=port, proxy_headers=False)


def _default_revalidate(runtime: Any, release_root: str | None = None) -> Any:
    """生产启动授权复验：open/recover 之后经 ``bootstrap.revalidate_writable_``
    ``startup`` 调用 B1 ``StartupWriteAuthorizationService``（只做依赖组合与
    release 根推导/注入；报告/健康/降级规则只在该 Application 服务内）。"""
    return bootstrap.revalidate_writable_startup(
        runtime,
        actor=STARTUP_REVALIDATION_ACTOR,
        release_root=release_root,
    )


# ---------------------------------------------------------------------------
# 启动恢复结果的安全输出（只含计数；绝不携带路径/正文/详情）
# ---------------------------------------------------------------------------


def _report_recovery(summary: Any, out: Any = sys.stdout) -> None:
    """把启动恢复汇总输出为安全中文一行（只含派生计数；scanned==0 时不输出）。"""
    try:
        scanned = int(getattr(summary, "scanned", 0))
        completed = int(getattr(summary, "completed", 0))
        needs_review = int(getattr(summary, "needs_review", 0))
        skipped = int(getattr(summary, "skipped", 0))
        failed = int(getattr(summary, "failed", 0))
        requires_attention = bool(getattr(summary, "requires_attention", False))
    except Exception:  # noqa: BLE001 —— 汇总不可读时静默跳过输出（不泄漏细节）
        return
    if scanned <= 0:
        return
    parts = [
        f"扫描 {scanned}",
        f"完成 {completed}",
        f"待复核 {needs_review}",
        f"跳过 {skipped}",
        f"失败 {failed}",
    ]
    line = "启动恢复完成：" + "，".join(parts) + "。"
    if requires_attention:
        line += "存在需人工复核的恢复项；服务照常启动（运行模式与写门禁不受影响）。"
    out.write(line + "\n")
    out.flush()


# ---------------------------------------------------------------------------
# 核心：web serve（显式 config；全部副作用只在调用本函数时发生）
# ---------------------------------------------------------------------------


def serve(
    config: RuntimeConfig,
    *,
    host: str = DEFAULT_HOST,
    native_oauth_config: str | None = None,
    port: int = DEFAULT_PORT,
    csrf_secret: str | bytes | None = None,
    csrf_secret_provider: Callable[[], str | bytes] | None = None,
    allowed_hosts: Iterable[str] = (),
    trusted_proxy_hosts: Iterable[str] | None = None,
    clock: Callable[[], float] | None = None,
    intake_services: Any | None = None,
    intake_settings: Any | None = None,
    channel_attribute_settings: Any | None = None,
    build_intake_services: Callable[[Any, Any], Any] | None = None,
    media_services: Any | None = None,
    inventory_services: Any | None = None,
    channel_services: Any | None = None,
    build_channel_services: Callable[[Any, Any], Any] | None = None,
    initialize: Callable[[RuntimeConfig], Any] = _default_initialize,
    open_runtime: Callable[[RuntimeConfig], Any] = _default_open_runtime,
    recover: Callable[[Any], Any] = _default_recover,
    revalidate: Callable[[Any, str | None], Any] | None = None,
    release_root: str | None = None,
    app_factory: Callable[..., Any] = _default_app_factory,
    runner: Callable[..., None] = _default_runner,
) -> None:
    """执行 ``web serve``：绑定校验 → CSRF → Intake 可行性 → 引导/恢复/复验 → 依赖。

    ``host``/``port``/``allowed_hosts``/``intake_settings`` 由调用方（``dispatch``）
    解析好再传入：生产路径在分派时从同一 environ 解析 ``WEB_BIND``、
    ``WEB_ALLOWED_HOSTS`` 与三项 Intake env（``cli.intake_settings``；显式 CLI
    ``--host``/``--port`` 逐字段覆盖环境值；Intake/Channel 默认装配都不需要时
    不解析 Intake env——两组同时显式注入即不解析）；本函数不读取环境。顺序（冻结；
    恢复必须发生在任何 app 构造之前）：

    1. ``_validate_bind(host, port)``：只允许回环；非回环/非法端口 → 稳定受控错误。
    2. CSRF 可用性：``csrf_secret`` 与 ``csrf_secret_provider`` 都缺省 → 生产默认
       provider 读取 ``<COMMERCE_OPS_SECRETS_ROOT>/web/csrf.secret``（缺失 →
       ``configuration_error``/``csrf_secret_required``；符号链接/目录/弱权限/过短
       /不可读 → ``csrf_secret_invalid``；公开信息不回显路径/内容）——先于任何
       引导 fail-closed；**显式注入时注入优先且绝不读文件**（无固定/弱默认 secret）。
    3. **Intake 默认装配可行性（S7-01ac）**：``intake_services`` 与
       ``intake_settings`` 都缺省（未注入完整 bundle、也未提供已解析生产设置）→
       稳定 ``configuration_error``（reason ``intake_settings_required``），先于
       任何引导 IO/业务写（生产 CLI 路径由 ``dispatch`` 提前从 environ 解析设置，
       不会到达本步）。
    4. **Channel 默认装配可行性（S7-01ae）**：``channel_services`` 缺省且未提供
       已解析 ``intake_settings``（渠道 AI Profile 只能由它确定性派生）→ 稳定
       ``configuration_error``（reason ``channel_settings_required``），同样先于
       任何引导 IO/业务写。
    5. ``initialize(config)``：显式引导（幂等；既有落后 DB fail-closed，不自动迁移、
       不 enable-writes）。
    6. ``open_runtime(config)``：打开真实运行时（schema 必须 CURRENT）。
    7. ``recover(runtime)``：执行**恰好一次**既有启动恢复（``recover_pending``），
       输出安全计数；恢复结果不阻止服务启动（待复核项交由人工复核）。
    7b. **启动授权复验（S7-05B2 接线）**：``revalidate(runtime, release_root)``
        ——open/recover 之后、任何业务服务装配/uvicorn 之前执行一次。生产缺省
        （``revalidate=None``）经 ``bootstrap.revalidate_writable_startup`` 调用
        B1 ``StartupWriteAuthorizationService``（只做依赖组合与 release 根推导；
        复验规则只在该 Application 服务内）。只读状态零证据 IO/零写/零审计；
        WRITE_ENABLED 复验失败（漂移/证据/健康）原子降级只读并写审计，进程照常
        以只读启动；降级持久化失败/其它异常直接向上传播**阻止启动**，绝不沿用
        历史 WRITE_ENABLED。``release_root`` 可注入当前 release 根（绝对路径；
        测试/受控形态用），缺省在需要证据时从复制后的 release 内模块路径推导。
    8. **Intake 默认装配（S7-01ac）**：未显式注入 ``intake_services`` 时，用**同一
       Runtime + 已解析设置**（``intake_settings``）经真实
       ``cli.intake_composition.build_default_intake_api_services`` 构造字段完整的
       真实 ``IntakeApiServices``（构造零 secret/网络 IO；API key 只在真正模型
       调用时按 ``credential_ref`` 经统一 ``FileCredentialResolver`` 解析）；
       ``build_intake_services`` seam（``Callable[[runtime, settings], bundle]``）
       缺省指向该生产实现，显式注入 seam 优先。
    9. **Channel 默认装配（S7-01ae）**：未显式注入 ``channel_services`` 时，先用
       ``derive_channel_ai_profile`` 从同一 ``intake_settings`` 的
       ``generation_settings.profile`` 确定性派生**独立冻结渠道 AI Profile**（复用
       provider/base_url/model/credential_ref/capabilities/parameters，替换为独立
       受控 profile_key 与 task_type ``channel_category_assistance``；不读取
       secret、不新增环境变量），再用**同一 Runtime + 派生 Profile** 经真实
       ``cli.channel_composition.build_channel_api_services`` 构造字段完整的真实
       ``ChannelApiServices``（构造零 secret/网络 IO）；``build_channel_services``
       seam（窄接口 ``Callable[[runtime, ai_profile], bundle]``）缺省指向该生产
       实现，显式注入 seam 优先。坏 builder / 派生失败（坏 settings/profile）/ 坏
       bundle 全部稳定 fail-closed。
    10. ``runtime.web_dependencies(...)``（``require_all_groups=True`` 固定）：
       intake 与 channel 组此刻恒为真实 bundle（本步装配或显式注入）；
       media/inventory 由生产代码默认装配真实 bundle；CSRF/可信代理/允许
       Host/时钟全部来自显式窄参数。
    11. ``app_factory(**deps.to_create_app_kwargs())``：构建完整 ASGI app（缺省
       ``commerce_ops.web.create_app``）。
    12. ``runner(app, host=host, port=port)``：缺省为单进程 uvicorn（惰性导入）；
       正常停机后返回。

    本函数不捕获异常：受控 ``CommerceOpsError`` / ``KeyboardInterrupt`` / 未知
    异常由调用方（``dispatch``）映射为冻结退出码与安全文本。
    """
    _validate_bind(host, port)
    if csrf_secret is None and csrf_secret_provider is None:
        csrf_secret = read_production_csrf_secret(config)
    if intake_services is None and intake_settings is None:
        # 缺省装配不可行：未注入完整 bundle、也未提供已解析生产设置（S7-01ac）。
        # 生产 CLI 路径由 dispatch 提前从同一 environ 解析设置，不会到达本步；
        # 程序化调用缺省时在任何引导 IO/业务写之前 fail-closed。
        raise ConfigurationError(
            "web serve 需要商品入库（intake）服务：未显式注入 intake_services，"
            "也未提供已解析的 INTAKE_AI_* 生产设置（缺失/非法配置在启动前"
            " fail-closed）",
            details={
                "field": "intake_services",
                "reason": _REASON_INTAKE_SETTINGS_REQUIRED,
            },
        )
    if channel_services is None and intake_settings is None:
        # 渠道默认装配需要已解析设置以派生独立渠道 AI Profile（S7-01ae）；缺省
        # 时在任何引导 IO/业务写之前 fail-closed（不静默关闭渠道组）。
        raise ConfigurationError(
            "web serve 需要渠道（channel）服务：未显式注入 channel_services，"
            "也未提供已解析的 INTAKE_AI_* 生产设置用于派生渠道 AI Profile"
            "（缺失/非法配置在启动前 fail-closed）",
            details={
                "field": "channel_services",
                "reason": _REASON_CHANNEL_SETTINGS_REQUIRED,
            },
        )
    if not callable(app_factory) or not callable(runner):
        raise ConfigurationError(
            "app_factory 与 runner 必须可调用",
            details={"reason": "dependency_invalid"},
        )
    initialize(config)
    runtime = open_runtime(config)
    summary = recover(runtime)
    _report_recovery(summary)
    # —— 启动授权复验（S7-05B2）：open/recover 之后、任何业务服务装配（intake /
    #    channel bundle / web_dependencies / app）/uvicorn 之前执行一次。规则只在
    #    B1 Application 服务内；异常阻止启动，不沿用历史 WRITE_ENABLED。 ——
    revalidate_fn = revalidate if revalidate is not None else _default_revalidate
    revalidate_fn(runtime, release_root)
    if intake_services is None:
        # 启动恢复后、任何 app/依赖装配前，用同一 Runtime + 已解析设置装配真实
        # Intake bundle（构造零 secret/网络 IO；API key 只在真正模型调用时解析）。
        builder = (
            build_intake_services
            if build_intake_services is not None
            else _default_build_intake_services
        )
        if not callable(builder):
            raise ConfigurationError(
                "build_intake_services 必须可调用",
                details={"reason": "dependency_invalid"},
            )
        intake_services = builder(runtime, intake_settings)
    if channel_services is None:
        # 启动恢复后、任何 app/依赖装配前：先由同一设置确定性派生独立渠道 AI
        # Profile（零 secret/环境/网络 IO），再用同一 Runtime + 派生 Profile 装配
        # 真实 Channel bundle（窄 seam；坏 builder/派生失败稳定 fail-closed）。
        builder = (
            build_channel_services
            if build_channel_services is not None
            else _default_build_channel_services
        )
        if not callable(builder):
            raise ConfigurationError(
                "build_channel_services 必须可调用",
                details={"reason": "dependency_invalid"},
            )
        ai_profile = derive_channel_ai_profile(intake_settings)
        attribute_profile = derive_channel_attribute_ai_profile(
            ai_profile, channel_attribute_settings
        )
        if build_channel_services is None:
            channel_services = _default_build_channel_services(
                runtime, ai_profile, optional_attribute_profile=attribute_profile
            )
        else:
            channel_services = builder(runtime, ai_profile)
    deps = runtime.web_dependencies(
        require_all_groups=True,
        csrf_secret=csrf_secret,
        csrf_secret_provider=csrf_secret_provider,
        allowed_hosts=allowed_hosts,
        trusted_proxy_hosts=trusted_proxy_hosts,
        clock=clock,
        intake_services=intake_services,
        media_services=media_services,
        inventory_services=inventory_services,
        channel_services=channel_services,
    )
    app_kwargs = deps.to_create_app_kwargs()
    from fastapi import FastAPI
    from commerce_ops.cli.bootstrap import Runtime
    is_production_runtime = isinstance(runtime, Runtime)
    if is_production_runtime:
        # Published-content endpoints are composed from the same Runtime and remain
        # available to the ordinary browser and machine route registry.
        from commerce_ops.cli.closed_listing_release_composition import build_closed_listing_release_service
        app_kwargs["closed_listing_release_service"] = build_closed_listing_release_service(runtime)
        from commerce_ops.cli.published_content_composition import build_published_content_services

        app_kwargs["published_content_service"], app_kwargs["published_content_catalog"] = (
            build_published_content_services(runtime)
        )
        from commerce_ops.cli.family_append_composition import build_family_append_service
        app_kwargs['family_append_service'] = build_family_append_service(runtime)
        from commerce_ops.cli.hero_shop_composition import build_hero_shop_service
        hero_shop = build_hero_shop_service(runtime)
        app_kwargs['hero_shop_service'] = hero_shop
        app_kwargs['public_publish_media_service'].hero_updates = hero_shop
        from commerce_ops.cli.paris_content_composition import build_paris_content_service
        app_kwargs["paris_content_service"] = build_paris_content_service(runtime)
    if is_production_runtime and intake_settings is not None:
        # create_app 在注册机器 alias 时必须已经看到结构源路由；将真实 Runtime 的
        # structure service 放入同一次组合参数，确保 `/machine/v1/capabilities`
        # 与后续原 Web route 来自同一 handler 注册表。
        from commerce_ops.cli.structure_composition import build_product_structure_service

        app_kwargs["product_structure"] = build_product_structure_service(
            runtime, intake_settings.product_types
        )
        from commerce_ops.cli.text_fields_composition import build_product_text_field_service

        app_kwargs["product_text_fields"] = build_product_text_field_service(
            runtime, intake_settings.product_types
        )
        from commerce_ops.cli.product_fact_mutations_composition import build_product_fact_mutation_services
        (app_kwargs["product_facts_write"], app_kwargs["product_variant_dimensions"]) = (
            build_product_fact_mutation_services(runtime, intake_settings.product_types)
        )
    if native_oauth_config is not None:
        from commerce_ops.mcp.oauth import load_native_oauth
        app_kwargs["native_oauth"] = load_native_oauth(native_oauth_config)
    app = app_factory(**app_kwargs)
    # 真实生产 Runtime 上装配图片命名建议；注入的非 Web 测试 runner 保持窄 seam。
    if is_production_runtime and isinstance(app, FastAPI) and intake_settings is not None:
        from commerce_ops.cli.name_suggestion_composition import configure_name_suggestions

        configure_name_suggestions(app, runtime, intake_settings)
    sys.stdout.write(
        f"commerce-ops web serve：Web 应用已就绪，仅监听回环 {host}:{port}"
        "（写面可用性由运行模式与维护门禁控制）。\n"
    )
    sys.stdout.flush()
    runner(app, host=host, port=port)


def _default_build_intake_services(runtime: Any, settings: Any) -> Any:
    """生产 Intake 默认装配：同一 Runtime + 已解析设置 → 真实 ``IntakeApiServices``。

    惰性导入 ``cli.intake_composition``；构造零 IO/secret/网络（见该模块
    docstring）；真正模型调用才按 ``credential_ref`` 经统一
    ``FileCredentialResolver`` 解析 API key。
    """
    from commerce_ops.cli.intake_composition import (
        build_default_intake_api_services,
    )

    return build_default_intake_api_services(runtime, settings=settings)


def _default_build_channel_services(
    runtime: Any,
    ai_profile: Any,
    *,
    optional_attribute_profile: Any | None = None,
) -> Any:
    """生产 Channel 默认装配：同一 Runtime + 派生渠道 AI Profile → 真实
    ``ChannelApiServices``。

    惰性导入 ``cli.channel_composition``；构造零 IO/secret/网络（见该模块
    docstring）；AI key 只在真正渠道建议调用时按 ``credential_ref`` 解析。
    """
    from commerce_ops.cli.channel_composition import (
        build_channel_api_services,
    )

    return build_channel_api_services(
        runtime,
        ai_profile=ai_profile,
        optional_attribute_profile=optional_attribute_profile,
    )


# ---------------------------------------------------------------------------
# CLI 面（configure / dispatch）
# ---------------------------------------------------------------------------


def configure(subparser: argparse.ArgumentParser) -> None:
    """为 ``web`` 命令追加 ``serve`` 叶与 ``--host``/``--port``（argparse 嵌套）。

    ``--host`` 以 ``choices`` 拒绝 0.0.0.0/主机名/其它地址（用法错误退出 2）；
    ``--port`` 以自定义类型拒绝非 1–65535 整数（同 2）。

    - 两个参数默认都不发值到 Namespace（``argparse.SUPPRESS``）：只有**显式给出**
      才出现在 namespace，从而分派时可逐字段覆盖 ``WEB_BIND`` 环境值；未给出时
      由分派从同一 environ 解析（环境缺失/空白取冻结默认 127.0.0.1:8000）。
    - **不暴露** workers/reload/公网绑定/CSRF 等参数（注入面在
      ``dispatch``/``serve`` 关键字；Host allowlist 经环境 ``WEB_ALLOWED_HOSTS``）。
    """
    leaves = subparser.add_subparsers(
        dest="web_leaf",
        metavar="LEAF",
        title="web 子命令",
        description="Web 服务进程。",
        required=True,
    )
    serve_parser = leaves.add_parser(
        SERVE_LEAF,
        help="启动 Web 服务进程（仅本地回环监听；单进程 uvicorn）",
        description=(
            "分派时从同一 environ 解析 WEB_BIND / WEB_ALLOWED_HOSTS 与商品入库"
            "远端模型三项非敏感配置（INTAKE_AI_BASE_URL / INTAKE_AI_MODEL /"
            " INTAKE_AI_CREDENTIAL_REF；缺一不可、base URL 必须远端 HTTPS，API"
            " key 只经 credential CLI 写入 secrets 根）后，引导数据根并执行启动"
            "恢复与启动授权复验，以单进程 uvicorn 在回环地址上运行完整 Web 应用；"
            " CSRF 默认读"
            " secrets 根受管文件；Intake 与 Channel 均缺省装配真实服务组（渠道"
            " AI Profile 由同一设置确定性派生），配置缺失/不安全时 fail-closed。"
        ),
    )
    serve_parser.add_argument(
        "--host",
        choices=_HOST_CHOICES,
        default=argparse.SUPPRESS,
        metavar="HOST",
        help=(
            f"监听地址（只允许回环 127.0.0.1/::1；显式给出时覆盖 WEB_BIND 的"
            f"主机部分；缺省取 WEB_BIND，无环境时默认 {DEFAULT_HOST}）"
        ),
    )
    serve_parser.add_argument(
        "--port",
        type=_argparse_port,
        default=argparse.SUPPRESS,
        metavar="PORT",
        help=(
            f"监听端口（1–65535；显式给出时覆盖 WEB_BIND 的端口部分；缺省取"
            f"WEB_BIND，无环境时默认 {DEFAULT_PORT}）"
        ),
    )


def _exit_for_error(error: CommerceOpsError) -> int:
    """受控 ``CommerceOpsError`` → 冻结退出码（configuration_error → 3，其余 → 1）。"""
    if error.code is ErrorCode.CONFIGURATION:
        return int(ExitCode.CONFIGURATION)
    return int(ExitCode.ERROR)


def dispatch(
    ns: argparse.Namespace,
    *,
    environ: Mapping[str, str] | None = None,
    csrf_secret: str | bytes | None = None,
    csrf_secret_provider: Callable[[], str | bytes] | None = None,
    allowed_hosts: Iterable[str] | None = None,
    trusted_proxy_hosts: Iterable[str] | None = None,
    clock: Callable[[], float] | None = None,
    intake_services: Any | None = None,
    intake_settings: Any | None = None,
    channel_attribute_settings: Any | None = None,
    build_intake_services: Callable[[Any, Any], Any] | None = None,
    media_services: Any | None = None,
    inventory_services: Any | None = None,
    channel_services: Any | None = None,
    build_channel_services: Callable[[Any, Any], Any] | None = None,
    initialize: Callable[[RuntimeConfig], Any] = _default_initialize,
    open_runtime: Callable[[RuntimeConfig], Any] = _default_open_runtime,
    recover: Callable[[Any], Any] = _default_recover,
    revalidate: Callable[[Any, str | None], Any] | None = None,
    release_root: str | None = None,
    app_factory: Callable[..., Any] = _default_app_factory,
    runner: Callable[..., None] = _default_runner,
) -> int:
    """``web`` 命令分派：``serve`` 叶实际执行（其余/缺省叶为用法错误）。

    **只在 serve 叶**才 ``resolve_config``，并从**同一 environ**（``environ`` 为
    ``None`` 时取进程环境）解析 ``WEB_BIND``（缺省/空白取冻结默认；非回环/非法
    → ``invalid_web_bind``）、``WEB_ALLOWED_HOSTS``（缺失/空白 →
    ``allowed_hosts_required``；非法/重复歧义 → ``invalid_allowed_hosts``）与
    **Intake 生产设置（S7-01ac / S7-01ae）**：只在 Intake 与 Channel 默认装配
    **至少一者需要**（``intake_services`` / ``channel_services`` 任一未注入）且
    未提供已解析 ``intake_settings`` 时，经
    ``cli.intake_settings.resolve_intake_production_settings``
    从同一 environ 解析**一次** ``INTAKE_AI_BASE_URL`` / ``INTAKE_AI_MODEL`` /
    ``INTAKE_AI_CREDENTIAL_REF`` 并装配（真实内置 Product Type 目录 + 受控
    prompt/profile；缺配置/HTTP remote/坏 model/ref/空内置目录 → 稳定
    ``configuration_error``，在任何 app/runtime 业务写之前 fail-closed）；两组
    均显式注入（或已提供已解析 ``intake_settings``）时**不要求/不解析**
    三项 Intake env（注入优先）。显式 CLI ``--host``/``--port`` 逐字段覆盖
    ``WEB_BIND`` 对应部分；显式注入的 ``allowed_hosts`` seams 覆盖环境解析
    （注入优先）。随后才引导/恢复/构建/运行；任何解析与运行失败都输出**安全公开**
    文本到 stderr 并返回冻结退出码，不外抛、不泄漏路径/secret/token/payload/
    traceback：

    - ``configuration_error``（坏 env / ``WEB_BIND`` 非法 / Host allowlist 缺失或
      非法 / Intake env 缺失或非法 / 未初始化 / schema 落后 / 依赖缺失 / CSRF
      缺失或不安全 / 非回环绑定）→ 3；其余受控 ``CommerceOpsError`` → 1。
    - 绑定失败（EADDRINUSE/EACCES）→ 固定安全文案 + 1。
    - ``KeyboardInterrupt`` → 130；未知异常 → 固定安全文案 + 1（无 traceback）。
    - 正常（含 uvicorn 优雅停机）→ 0；argparse 用法错误在解析层 → 2。

    全部注入关键字（CSRF/服务组/Intake 设置与装配/Channel 装配/工厂/runner）与
    ``serve`` 一一对应；默认生产注册组合不加任何 seams（CSRF 由 ``serve`` 缺省读
    secrets 根受控文件，Host allowlist 与 Intake 三项设置由分派读同一 environ）；
    后续接线可用 ``functools.partial(dispatch, ...)`` 或 ``make_command`` 绑定窄注入。
    """
    if getattr(ns, "web_leaf", None) != SERVE_LEAF:
        sys.stderr.write(_LEAF_USAGE_TEXT)
        return int(ExitCode.USAGE)
    try:
        config = bootstrap.resolve_config(environ)
        env_bind = resolve_env_bind(environ)
        env_host, env_port = env_bind if env_bind is not None else (None, None)
        host = (
            getattr(ns, "host", None)
            if getattr(ns, "host", None) is not None
            else (DEFAULT_HOST if env_host is None else env_host)
        )
        port = (
            getattr(ns, "port", None)
            if getattr(ns, "port", None) is not None
            else (DEFAULT_PORT if env_port is None else env_port)
        )
        if allowed_hosts is None:
            hosts: Iterable[str] = resolve_env_allowed_hosts(environ)
        else:
            hosts = allowed_hosts
        if intake_settings is None and (
            intake_services is None or channel_services is None
        ):
            # Intake 与 Channel 默认装配至少一者需要且未提供已解析设置 → 从同一
            # environ 解析一次三项 Intake env（纯解析/受控配置；早于任何引导与
            # 业务写）。两组同时显式注入时不解析这些环境变量（注入优先）。
            intake_settings = _intake_settings.resolve_intake_production_settings(
                environ
            )
        if channel_services is None and channel_attribute_settings is None:
            channel_attribute_settings = (
                _channel_attribute_settings.resolve_channel_attribute_settings(
                    environ
                )
            )
        serve(
            config,
            **({"native_oauth_config": _effective_environ(environ)["COMMERCE_OPS_MCP_OAUTH_CONFIG"]}
               if "COMMERCE_OPS_MCP_OAUTH_CONFIG" in _effective_environ(environ) else {}),
            host=host,
            port=port,
            csrf_secret=csrf_secret,
            csrf_secret_provider=csrf_secret_provider,
            allowed_hosts=hosts,
            trusted_proxy_hosts=trusted_proxy_hosts,
            clock=clock,
            intake_services=intake_services,
            intake_settings=intake_settings,
            channel_attribute_settings=channel_attribute_settings,
            build_intake_services=build_intake_services,
            media_services=media_services,
            inventory_services=inventory_services,
            channel_services=channel_services,
            build_channel_services=build_channel_services,
            initialize=initialize,
            open_runtime=open_runtime,
            recover=recover,
            revalidate=revalidate,
            release_root=release_root,
            app_factory=app_factory,
            runner=runner,
        )
    except ConfigurationError as exc:
        sys.stderr.write(exc.message + "\n")
        return int(ExitCode.CONFIGURATION)
    except CommerceOpsError as exc:
        sys.stderr.write(exc.message + "\n")
        return _exit_for_error(exc)
    except KeyboardInterrupt:
        return int(ExitCode.SIGINT)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, errno.EACCES):
            sys.stderr.write(_BIND_FAILED_TEXT + "\n")
        else:
            sys.stderr.write(_UNEXPECTED_ERROR_TEXT + "\n")
        return int(ExitCode.ERROR)
    except SystemExit as exc:  # 防御：映射为与根 CLI 一致的退出码语义
        code = exc.code
        if isinstance(code, int):
            return code
        return int(ExitCode.USAGE) if code else int(ExitCode.OK)
    except Exception:  # noqa: BLE001 —— 安全面：禁止 traceback/路径/repr
        sys.stderr.write(_UNEXPECTED_ERROR_TEXT + "\n")
        return int(ExitCode.ERROR)
    return int(ExitCode.OK)


# ---------------------------------------------------------------------------
# 注册便捷面（供后续独立接线任务调用；本模块不自行注册）
# ---------------------------------------------------------------------------


def make_command(**seams: Any) -> Command:
    """把 ``web`` 命令（serve 叶）构造为冻结 ``Command``。

    ``seams`` 为 ``dispatch`` 的注入关键字（CSRF/服务组/工厂/runner 等），按
    关键字绑定后注册；不提供任何 env/文件/网络副作用。示例：

    .. code-block:: python

        registrar.register(web.make_command(csrf_secret_provider=provider))
    """
    handler = functools.partial(dispatch, **seams)
    return Command(
        name=NAME,
        help=HELP,
        description=(
            "Web 服务进程。serve：显式引导数据根 + 一次启动恢复 + 启动授权"
            "复验 + 完整 Web 依赖"
            " + 单进程 uvicorn（仅本地回环监听）；Intake/Channel 缺省装配都经同一"
            " environ 的 INTAKE_AI_* 非敏感设置（渠道 AI Profile 确定性派生），"
            "配置缺失/不安全时 fail-closed。"
        ),
        handler=handler,
        configure=configure,
    )


def register(registrar: Registrar, **seams: Any) -> None:
    """把 ``web`` 命令注册进给定 Registrar（供最终接线调用；零副作用）。

    幂等性由 Registrar 保证（重复注册同名命令抛 ``DuplicateCommandError``）。
    本函数不修改任何文件/环境/运行态。
    """
    if not isinstance(registrar, Registrar):
        raise TypeError("registrar must be a Registrar instance")
    registrar.register(make_command(**seams))
