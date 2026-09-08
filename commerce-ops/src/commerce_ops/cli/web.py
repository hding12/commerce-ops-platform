"""``commerce_ops.cli.web`` —— S7-01 A3 ``web serve`` 进程叶（仅本地回环）。

定位与边界（本文件即 A3 契约面）：

- 提供统一 ``commerce-ops`` 的 ``web serve`` 命令叶（``--host`` 只允许
  ``127.0.0.1`` / ``::1``；``--port`` 1–65535；默认 127.0.0.1:8000）。本模块
  **不注册到共享 CLI 注册器**（``cli.main.register_default_commands``），也不修改
  ``cli.main``；注册由后续独立接线任务经 ``register`` / ``make_command`` /
  ``Command(name=NAME, ..., handler=dispatch, configure=configure)`` 完成。
- **命令面**：``configure`` 只追加 ``serve`` 叶与 ``--host``/``--port``；不暴露
  ``--workers`` / ``--reload`` / 公网绑定参数。host 由 argparse ``choices`` 拒绝
  非回环值（用法错误退出 2）；port 由 argparse 自定义类型拒绝非法值（同 2）。
  核心校验（``_validate_bind``）在任何引导之前再执行一次（程序化路径稳定受控
  错误、reason 冻结 token），与 argparse 语义一致。
- **导入/帮助零副作用**：导入本模块（含 ``register``/``configure``/命令构建）零
  env/文件/网络副作用；web 工厂（``commerce_ops.web.create_app``）与 uvicorn 只在
  实际构建/运行时惰性导入。只有 ``serve`` 叶的 ``dispatch`` 才解析配置
  （``bootstrap.resolve_config``）、显式引导（``bootstrap.initialize_runtime`` →
  ``bootstrap.open_runtime``）、执行**一次**启动恢复
  （``runtime.recovery_service.recover_pending()``），随后经
  ``Runtime.web_dependencies`` 构建完整真实 Web 依赖并 ``create_app``，最后由
  单进程 uvicorn 运行。
- **引导纪律**：初始化只允许新空数据根（幂等）；既有数据库 schema 落后（BEHIND）
  / 未初始化 / 不可读一律 fail-closed（``configuration_error``，退出 3），**绝不
  自动迁移既有落后 DB、绝不静默 enable-writes**（运行模式只读自持久 system state，
  本模块无任何模式写入）。
- **生产组合纪律（不静默关闭）**：Web 依赖只经 ``Runtime.web_dependencies``（
  ``require_all_groups=True`` 固定）构造：intake/channel 两组缺省（未显式注入完整
  bundle）时按该组已核实缺失的生产 Port 实现抛稳定 ``configuration_error``
  （details 带 ``groups``/``blockers`` 精确符号）；media/inventory 组由生产代码
  自动装配真实 bundle。CSRF secret 只接受调用方显式注入的窄值/provider（本模块
  不发明、不读取任何 secrets 文件布局），缺省（两者均未注入）抛
  ``configuration_error``/``csrf_secret_required``——**禁止 fake、固定 secret、
  弱默认或静默关闭服务组**。allowed hosts 缺省空集（fail-closed，须显式放行真实
  Host）；可信代理缺省只信回环（``127.0.0.1``/``::1``）。
- **注入缝（app/runtime/server）**：``serve``/``dispatch`` 提供窄注入关键字——
  ``csrf_secret`` / ``csrf_secret_provider`` / ``allowed_hosts`` /
  ``trusted_proxy_hosts`` / ``clock`` / 四组服务 bundle（intake/media/inventory/
  channel），以及测试专用的 ``initialize`` / ``open_runtime`` / ``recover`` /
  ``app_factory`` / ``runner`` 工厂。缺省值全部指向生产实现；测试注入合成依赖/
  替身 runner，**不启动真实外网、不触碰真实数据或凭证**。
- **服务运行与信号**：uvicorn **仅惰性导入**并以 **ASGI app 实例**运行（app 实例
  形态天然单进程：uvicorn 拒绝 ``workers>1`` 的实例用法；本模块不传 workers/
  reload）。退出码对齐冻结 CLI 面：正常退出（含 uvicorn 优雅停机）→ 0；引导阶段
  ``KeyboardInterrupt`` → 130；进程被信号直接终止由 OS 语义给出 143。受控失败
  （配置/依赖/存储）→ 3 或 1；**任何异常输出不含路径、secret、token、payload 或
  traceback**（只输出安全公开 message 或固定文案）。

本模块只使用 Python 标准库 + 既有冻结合同/CLI 骨架/bootstrap/`_errors`；
``commerce_ops.web``、FastAPI 与 uvicorn 均在需要时才惰性导入。
"""

from __future__ import annotations

import argparse
import errno
import functools
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from commerce_ops.application.contracts import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
)
from commerce_ops.cli import bootstrap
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
    "configure",
    "dispatch",
    "serve",
    "register",
    "make_command",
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

#: 允许的 ``--host`` 值：只含 IPv4/IPv6 回环（拒绝 0.0.0.0 / 主机名）。
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})

# argparse ``choices`` 展示顺序（确定性；值集合 == LOOPBACK_HOSTS）。
_HOST_CHOICES: tuple[str, ...] = tuple(sorted(LOOPBACK_HOSTS))

# 受控失败 details 的稳定 reason token（冻结；新增须 Codex 审核）。
_REASON_CSRF_REQUIRED = "csrf_secret_required"
_REASON_NON_LOOPBACK_HOST = "non_loopback_host"
_REASON_INVALID_PORT = "invalid_port"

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

    uvicorn.run(app, host=host, port=port)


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
    port: int = DEFAULT_PORT,
    csrf_secret: str | bytes | None = None,
    csrf_secret_provider: Callable[[], str | bytes] | None = None,
    allowed_hosts: Iterable[str] = (),
    trusted_proxy_hosts: Iterable[str] | None = None,
    clock: Callable[[], float] | None = None,
    intake_services: Any | None = None,
    media_services: Any | None = None,
    inventory_services: Any | None = None,
    channel_services: Any | None = None,
    initialize: Callable[[RuntimeConfig], Any] = _default_initialize,
    open_runtime: Callable[[RuntimeConfig], Any] = _default_open_runtime,
    recover: Callable[[Any], Any] = _default_recover,
    app_factory: Callable[..., Any] = _default_app_factory,
    runner: Callable[..., None] = _default_runner,
) -> None:
    """执行 ``web serve``：绑定校验 → 显式引导 → 一次启动恢复 → 完整依赖 → app。

    顺序（冻结；恢复必须发生在任何 app 构造之前）：

    1. ``_validate_bind(host, port)``：只允许回环；非回环/非法端口 → 稳定受控错误。
    2. CSRF 显式注入检查：``csrf_secret`` 与 ``csrf_secret_provider`` 都缺省 →
       ``configuration_error``/``csrf_secret_required``（无固定/弱默认 secret）。
    3. ``initialize(config)``：显式引导（幂等；既有落后 DB fail-closed，不自动迁移、
       不 enable-writes）。
    4. ``open_runtime(config)``：打开真实运行时（schema 必须 CURRENT）。
    5. ``recover(runtime)``：执行**恰好一次**既有启动恢复（``recover_pending``），
       输出安全计数；恢复结果不阻止服务启动（待复核项交由人工复核）。
    6. ``runtime.web_dependencies(...)``（``require_all_groups=True`` 固定）：未注入
       intake/channel 完整 bundle 时按阻塞符号 fail-closed；media/inventory 缺省
       自动装配真实 bundle；CSRF/可信代理/允许 Host/时钟全部来自显式窄参数。
    7. ``app_factory(**deps.to_create_app_kwargs())``：构建完整 ASGI app（缺省
       ``commerce_ops.web.create_app``）。
    8. ``runner(app, host=host, port=port)``：缺省为单进程 uvicorn（惰性导入）；
       正常停机后返回。

    本函数不捕获异常：受控 ``CommerceOpsError`` / ``KeyboardInterrupt`` / 未知
    异常由调用方（``dispatch``）映射为冻结退出码与安全文本。
    """
    _validate_bind(host, port)
    if csrf_secret is None and csrf_secret_provider is None:
        raise ConfigurationError(
            "web serve 需要显式注入 CSRF secret（csrf_secret 值或"
            " csrf_secret_provider 工厂）；缺少时 Web 写面无法安全开启，拒绝启动",
            details={"reason": _REASON_CSRF_REQUIRED},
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
    app = app_factory(**deps.to_create_app_kwargs())
    sys.stdout.write(
        f"commerce-ops web serve：Web 应用已就绪，仅监听回环 {host}:{port}"
        "（写面可用性由运行模式与维护门禁控制）。\n"
    )
    sys.stdout.flush()
    runner(app, host=host, port=port)


# ---------------------------------------------------------------------------
# CLI 面（configure / dispatch）
# ---------------------------------------------------------------------------


def configure(subparser: argparse.ArgumentParser) -> None:
    """为 ``web`` 命令追加 ``serve`` 叶与 ``--host``/``--port``（argparse 嵌套）。

    ``--host`` 以 ``choices`` 拒绝 0.0.0.0/主机名/其它地址（用法错误退出 2）；
    ``--port`` 以自定义类型拒绝非 1–65535 整数（同 2）。**不暴露** workers/reload/
    公网绑定/CSRF 等参数（注入面在 ``dispatch``/``serve`` 关键字）。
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
            "引导数据根并执行启动恢复后，以单进程 uvicorn 在回环地址上运行完整"
            " Web 应用；生产组合未齐备（intake/channel/CSRF 未注入）时 fail-closed。"
        ),
    )
    serve_parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        choices=_HOST_CHOICES,
        metavar="HOST",
        help=f"监听地址（只允许回环；默认 {DEFAULT_HOST}）",
    )
    serve_parser.add_argument(
        "--port",
        default=DEFAULT_PORT,
        type=_argparse_port,
        metavar="PORT",
        help=f"监听端口（1–65535；默认 {DEFAULT_PORT}）",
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
    allowed_hosts: Iterable[str] = (),
    trusted_proxy_hosts: Iterable[str] | None = None,
    clock: Callable[[], float] | None = None,
    intake_services: Any | None = None,
    media_services: Any | None = None,
    inventory_services: Any | None = None,
    channel_services: Any | None = None,
    initialize: Callable[[RuntimeConfig], Any] = _default_initialize,
    open_runtime: Callable[[RuntimeConfig], Any] = _default_open_runtime,
    recover: Callable[[Any], Any] = _default_recover,
    app_factory: Callable[..., Any] = _default_app_factory,
    runner: Callable[..., None] = _default_runner,
) -> int:
    """``web`` 命令分派：``serve`` 叶实际执行（其余/缺省叶为用法错误）。

    只在 serve 叶才 ``resolve_config`` 并引导/恢复/构建/运行；任何解析与运行
    失败都输出**安全公开**文本到 stderr 并返回冻结退出码，不外抛、不泄漏路径/
    secret/token/payload/traceback：

    - ``configuration_error``（坏 env / 未初始化 / schema 落后 / 依赖缺失 / CSRF
      缺失 / 非回环绑定）→ 3；其余受控 ``CommerceOpsError`` → 1。
    - 绑定失败（EADDRINUSE/EACCES）→ 固定安全文案 + 1。
    - ``KeyboardInterrupt`` → 130；未知异常 → 固定安全文案 + 1（无 traceback）。
    - 正常（含 uvicorn 优雅停机）→ 0；argparse 用法错误在解析层 → 2。

    全部注入关键字（CSRF/服务组/工厂/runner）与 ``serve`` 一一对应；后续接线可用
    ``functools.partial(dispatch, ...)`` 或 ``make_command`` 绑定生产窄 provider。
    """
    if getattr(ns, "web_leaf", None) != SERVE_LEAF:
        sys.stderr.write(_LEAF_USAGE_TEXT)
        return int(ExitCode.USAGE)
    try:
        config = bootstrap.resolve_config(environ)
        serve(
            config,
            host=getattr(ns, "host", DEFAULT_HOST),
            port=getattr(ns, "port", DEFAULT_PORT),
            csrf_secret=csrf_secret,
            csrf_secret_provider=csrf_secret_provider,
            allowed_hosts=allowed_hosts,
            trusted_proxy_hosts=trusted_proxy_hosts,
            clock=clock,
            intake_services=intake_services,
            media_services=media_services,
            inventory_services=inventory_services,
            channel_services=channel_services,
            initialize=initialize,
            open_runtime=open_runtime,
            recover=recover,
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
            "Web 服务进程。serve：显式引导数据根 + 一次启动恢复 + 完整 Web 依赖"
            " + 单进程 uvicorn（仅本地回环监听）；生产组合未齐备时 fail-closed。"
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
