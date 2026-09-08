"""commerce_ops.cli.credential —— Admin 凭证 ``put`` / ``rotate`` / ``inspect`` CLI 子树。

定位与边界（S7-01c2；在已合入 ``CredentialStore`` 与 ``parse_document`` 之上接线；
**不注册 main.py**）：

- 本模块提供**可供最终 registrar 接线**的 ``credential`` 命令子树（嵌套
  ``put`` / ``rotate`` / ``inspect`` 三个叶子）与确定性参数合同；接线入口为
  ``credential_command(context)``（返回冻结 ``Command``）或 ``run(argv,
  context)``（独立解析/分派入口，稳定退出码）。所有叶子只经注入的
  ``CredentialStore`` / ``parse_document`` 执行，**不复制**路径、schema、原子写
  、kind 规则或 JSON 校验；不直接读 secrets 目录之外的任何内容。
- **显式 OS 用户/root 授权检查**：每个叶子在读取 stdin / 初始化目录 / 访问
  Store 之前先调用注入的 ``authorization.require_system_operator()``（真实默认
  ``infrastructure.caddy.lifecycle.SystemOperatorAuthorization``），未授权
  fail-closed（``os_user_not_authorized`` → 退出 3），且**不读取 stdin、不初始化
  目录、不访问 Store**。
- **凭证正文纪律**：put/rotate 的文档正文**只从注入的有界二进制 stdin reader
  读取**（默认读至多 64 KiB+1 字节以探测超限），**绝不进入 argv/输出/错误/日志**；
  两个叶子**不接受任何 secret/body/file 命令行参数**，只接受一个 ``REF`` 位置参数。
  空输入、超限、非 bytes、损坏/未知/重复字段全部**复用 ``parse_document`` 严格
  校验**（UTF-8、任意层级重复键、字段白名单、schema/kind 漂移等，错误不回显
  正文/未知键原文），CLI 不复制任何 schema 规则。
- **ref 语法预检（只读，不复制 regex）**：put/rotate 在授权后、读取 stdin /
  initialize 之前先经 ``CredentialStore.inspect(ref)`` 做只读语法预检并丢弃结果
  ——非法 ref 立即以 ``invalid_argument`` 失败（**不读 stdin、不 initialize、不创建
  credentials 目录**）；合法 ref 的目录/存在性状态不影响后续写语义（put 仍显式
  initialize，rotate 仍由 Store 判定未初始化/缺失）。
- **写语义委托**：``put`` 在预检后**显式 initialize** 安全凭证目录，再调用
  ``CredentialStore.put``（已存在同内容幂等、异内容 ``conflict``）；``rotate``
  调用 ``CredentialStore.rotate``（缺失 ``not_found``），两者都不自行实现路径/
  schema/原子写/kind 逻辑。
- **inspect 只读**：不 initialize、不读取 stdin；成功时输出与 put/rotate 成功
  时一致的**单行 canonical JSON metadata**，字段白名单固定为
  ``ref_fingerprint``、``exists``、``kind``、``schema_version``、
  ``permission_status``、``updated_at``，**不输出原 ref/路径/secret 值**。
- **写/读安全分离（S7-01l）**：写面只经管理员 ``CredentialStore`` 执行且先过
  OS 授权；``build_default_context`` 按运行身份选择安全模式——root 且凭证根为
  冻结部署默认（``/etc/commerce-ops-platform/secrets``）时用**服务组模式**
  （root:commerce-ops，目录 0750/文件 0640），Store 保证每次写入后目录与文件
  group/模式符合矩阵（专用 systemd 用户由此可组只读解析）；其余（开发机/临时
  根/非 root）一律**严格私有模式**（0700/0600 owner==当前用户，不降低单用户
  本地开发检查）。
- 受控错误使用既有稳定退出码：配置错误 3、其它运行态错误 1、argparse 用法
  错误 2；错误只输出安全公开 ``message``；未知异常只输出固定安全文案（无
  traceback/ref/路径/正文/secret）。
- 本模块导入零 env/文件/网络副作用；数据根/凭证根解析只在显式调用
  ``build_default_context`` 时经 ``bootstrap.resolve_config`` + ``DataPaths``
  取得（不打开 Web/Worker、不联网）。服务进程不得使用本模块；Web/Worker 读取
  凭证走 ``infrastructure.credentials.ServiceCredentialReader``（无写入口）。
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
)
from commerce_ops.cli._errors import ExitCode
from commerce_ops.infrastructure.credentials import (
    MAX_CREDENTIAL_FILE_BYTES,
    CredentialDocument,
    CredentialMetadata,
    CredentialSecurityProfile,
    CredentialStore,
    parse_document,
    private_owner_profile,
    service_group_profile,
)

# ---------------------------------------------------------------------------
# 冻结常量（本模块冻结；新增须 Codex 审核）
# ---------------------------------------------------------------------------

PROG_CREDENTIAL = "commerce-ops credential"

#: 未知异常的安全固定文案（不携带任何内部细节；与 cli.main 一致）。
_UNEXPECTED_ERROR_TEXT = "发生未预期的内部错误。"

#: S7-01l：部署服务组缺失的稳定 reason（root + 冻结部署凭证根时要求组已创建）。
REASON_SERVICE_GROUP_MISSING = "service_group_missing"

#: inspect/put/rotate 成功输出的 metadata 字段白名单（合同 §2.3 非敏感输出；
#: **不得新增会携带原 ref/路径/secret 的字段**）。
_METADATA_OUTPUT_FIELDS = frozenset(
    {
        "ref_fingerprint",
        "exists",
        "kind",
        "schema_version",
        "permission_status",
        "updated_at",
    }
)


# ---------------------------------------------------------------------------
# 注入面（上下文）
# ---------------------------------------------------------------------------


@runtime_checkable
class CredentialAuthorization(Protocol):
    """显式 OS 用户/root 授权检查 Port（真实默认
    ``SystemOperatorAuthorization``；未授权抛 ``os_user_not_authorized``）。

    每个叶子**最先**调用 ``require_system_operator()``；未通过不得读取 stdin、
    初始化目录或访问 Store。
    """

    def require_system_operator(self) -> None: ...


#: 有界二进制 stdin reader：返回至多 64 KiB+1 字节的原始文档正文。
#: 默认实现读 ``sys.stdin.buffer``；测试注入 fake。
StdinReader = Callable[[], bytes]


@dataclass(frozen=True, slots=True)
class CredentialCommandContext:
    """credential 子树的依赖上下文（全部可注入；生产默认见 ``build_default_context``）。

    - ``store``：``CredentialStore``（叶子唯一凭证存储入口；叶子不自行拼接路径）。
    - ``authorization``：OS 用户/root 门禁（叶子执行前显式检查）。
    - ``stdin_reader``：有界二进制 stdin reader（默认读至多 64 KiB+1 字节）；
      put/rotate 的正文只经它取得，绝不进入 argv/输出/错误。
    """

    store: CredentialStore
    authorization: CredentialAuthorization
    stdin_reader: StdinReader


def read_stdin_bounded() -> bytes:
    """默认有界二进制 stdin reader：读取至多 64 KiB+1 字节原始正文。

    多读 1 字节作为超限哨兵：真实正文超过 64 KiB 时本函数返回 64 KiB+1 字节，
    由 ``parse_document`` 按 ``too_large`` 拒绝（不截断静默接受）。正文只在
    内存中传递，绝不进入 argv/输出/错误/日志。
    """
    return sys.stdin.buffer.read(MAX_CREDENTIAL_FILE_BYTES + 1)


def _read_document(context: CredentialCommandContext) -> CredentialDocument:
    """从注入 stdin reader 读取正文并**复用 parse_document 严格校验**。

    空输入 / 超限 / 非 bytes / 损坏 / 未知或重复字段 / schema-kind 漂移一律由
    ``parse_document`` 抛不泄密 ``InvalidArgumentError``（错误不含正文/未知键
    原文）；本函数不复制任何 JSON/schema 规则。
    """
    return parse_document(context.stdin_reader())


# ---------------------------------------------------------------------------
# 输出面（单行 canonical JSON metadata；不输出原 ref/路径/secret）
# ---------------------------------------------------------------------------


def metadata_to_public(meta: CredentialMetadata) -> dict[str, object]:
    """把合同 ``CredentialMetadata`` 映射为公开 JSON 安全结构（字段白名单）。

    只含：``ref_fingerprint``（脱敏指纹）、``exists``、``kind``、
    ``schema_version``、``permission_status``、``updated_at``（UTC ISO-8601
    字符串或 None）；**不含**原 ref、解析路径与任何 secret 值。
    """
    updated_at = meta.updated_at
    result: dict[str, object] = {
        "ref_fingerprint": meta.ref_fingerprint,
        "exists": meta.exists,
        "kind": None if meta.kind is None else meta.kind.value,
        "schema_version": meta.schema_version,
        "permission_status": meta.permission_status.value,
        "updated_at": (
            None
            if updated_at is None
            else updated_at.astimezone(_dt.timezone.utc).isoformat()
        ),
    }
    # 防输出漂移：成功输出只允许白名单字段（编程错误立即暴露，不静默增删）。
    if set(result) != _METADATA_OUTPUT_FIELDS:
        raise AssertionError("credential metadata output drifted from the frozen whitelist")
    return result


def _emit_metadata(meta: CredentialMetadata) -> None:
    """stdout 单行 canonical JSON metadata（sort_keys + 紧凑分隔符）。"""
    payload = json.dumps(
        metadata_to_public(meta),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    sys.stdout.write(payload + "\n")


# ---------------------------------------------------------------------------
# 叶子 handlers（只抛受控错误 / 返回 0；打印只写 stdout JSON）
# ---------------------------------------------------------------------------


def _handle_put(namespace: argparse.Namespace, context: CredentialCommandContext) -> int:
    """``credential put``：以 stdin 文档创建凭证（显式 initialize 后委托 Store）。"""
    context.authorization.require_system_operator()
    ref = namespace.ref
    # 只读语法预检（不复制 regex）：非法 ref 授权后立即失败，不读 stdin、不
    # initialize、不创建 credentials 目录；合法 ref 时 inspect 只读、无副作用。
    context.store.inspect(ref)
    document = _read_document(context)
    # put 是“创建”语义：显式 initialize 安全凭证目录后再委托 CredentialStore.put
    # （幂等；已存在同内容幂等成功、异内容 conflict——规则全部在 Store，不复制）。
    context.store.initialize()
    context.store.put(ref, document)
    _emit_metadata(context.store.inspect(ref))
    return 0


def _handle_rotate(namespace: argparse.Namespace, context: CredentialCommandContext) -> int:
    """``credential rotate``：以 stdin 文档轮换既有凭证（委托 ``Store.rotate``）。

    不自行 initialize（轮换对象必须已存在；未初始化/缺失由 Store 稳定报错），
    不复制路径、schema、原子写或 kind 规则；非法 ref 预检后不读 stdin。
    """
    context.authorization.require_system_operator()
    ref = namespace.ref
    # 只读语法预检（同 put）：非法 ref 授权后立即失败，不读 stdin。
    context.store.inspect(ref)
    document = _read_document(context)
    context.store.rotate(ref, document)
    _emit_metadata(context.store.inspect(ref))
    return 0


def _handle_inspect(namespace: argparse.Namespace, context: CredentialCommandContext) -> int:
    """``credential inspect``：只读输出合同 metadata（不 initialize、不读 stdin）。"""
    context.authorization.require_system_operator()
    _emit_metadata(context.store.inspect(namespace.ref))
    return 0


_HANDLERS: dict[str, Callable[[argparse.Namespace, CredentialCommandContext], int]] = {
    "put": _handle_put,
    "rotate": _handle_rotate,
    "inspect": _handle_inspect,
}


# ---------------------------------------------------------------------------
# argparse 组装（独立入口与最终 registrar 接线共用同一 configure）
# ---------------------------------------------------------------------------


def configure_credential_parser(parser: argparse.ArgumentParser) -> None:
    """给 ``credential`` 子命令 parser 追加嵌套 ``put``/``rotate``/``inspect``。

    与 S7-01c2 合同一致：三个叶子都只接受一个位置参数 ``REF``（不透明单路径
    组件 token）；put/rotate **不接受任何 secret/body/file 命令行参数**——文档
    正文只从有界 stdin 读取（帮助文案明确提示管道输入）。
    """
    actions = parser.add_subparsers(
        dest="credential_action",
        metavar="ACTION",
        title="凭证操作",
        description="put/rotate/inspect（Admin 凭证管理；正文经有界 stdin 读取）。",
    )

    put = actions.add_parser(
        "put",
        help="创建凭证（文档从有界 stdin 读取）",
        description=(
            "以 stdin 提供的严格 JSON 文档创建凭证：显式初始化安全凭证目录后调用"
            " CredentialStore.put（同内容幂等、异内容 conflict）。成功只输出"
            " canonical JSON metadata（含 ref 指纹，不含原 ref/secret）。"
        ),
    )
    put.add_argument(
        "ref",
        metavar="REF",
        help="目标 credential_ref（不透明单路径组件 token，非 secret）",
    )

    rotate = actions.add_parser(
        "rotate",
        help="轮换既有凭证（文档从有界 stdin 读取）",
        description=(
            "以 stdin 提供的严格 JSON 文档原子轮换既有凭证（缺失 not_found）。"
            " 不初始化目录；路径/schema/原子写/kind 规则全部在 CredentialStore。"
        ),
    )
    rotate.add_argument(
        "ref",
        metavar="REF",
        help="目标 credential_ref（不透明单路径组件 token，非 secret）",
    )

    inspect = actions.add_parser(
        "inspect",
        help="只读输出凭证 metadata（不读 stdin）",
        description=(
            "只读检查：输出 ref_fingerprint/exists/kind/schema_version/"
            " permission_status/updated_at；不初始化、不读取 stdin，不输出原"
            " ref/路径/secret。文件缺失/损坏/不安全以 exists + permission_status"
            " 表达（不抛配置错误）。"
        ),
    )
    inspect.add_argument(
        "ref",
        metavar="REF",
        help="目标 credential_ref（不透明单路径组件 token，非 secret）",
    )


def build_parser(*, prog: str = PROG_CREDENTIAL) -> argparse.ArgumentParser:
    """独立 ``commerce-ops credential`` 解析器（测试与直接调用入口）。"""
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Commerce Ops Platform Admin 凭证管理（put/rotate/inspect）。",
    )
    configure_credential_parser(parser)
    return parser


# ---------------------------------------------------------------------------
# 分派 / 独立入口 / registrar 接线
# ---------------------------------------------------------------------------


def _dispatch(
    namespace: argparse.Namespace,
    context: CredentialCommandContext | None = None,
) -> int:
    """按命名空间分派到叶子动作（put/rotate/inspect）。

    ``context=None``（main 默认 registrar 接线形态）时只在**确有动作执行**时才经
    ``build_default_context()`` 惰性构造真实默认上下文：无动作 / 帮助路径零 env /
    secrets 根副作用；显式传入 ``context`` 的行为与既有测试一致。
    """
    action = getattr(namespace, "credential_action", None)
    handler = _HANDLERS.get(action)
    if handler is None:
        build_parser().print_help(sys.stdout)
        return 0
    effective = context if context is not None else build_default_context()
    return handler(namespace, effective)


def _map_error(error: CommerceOpsError) -> int:
    if error.code is ErrorCode.CONFIGURATION:
        return int(ExitCode.CONFIGURATION)
    return int(ExitCode.ERROR)


def run(
    argv: Sequence[str] | None = None,
    *,
    context: CredentialCommandContext,
) -> int:
    """独立运行入口：解析 argv 并分派到叶子，映射稳定退出码。

    ``argv=None`` 取 ``sys.argv[1:]``。成功 0；无 ACTION 输出子树帮助并成功；
    ``CommerceOpsError`` → 配置类 3 / 运行态 1（错误只写安全公开 message）；
    argparse 用法错误 2；SIGINT 130；未知异常只输出固定安全文案（1）。叶子本身
    可被 main 的 Registrar 直接复用（经 ``credential_command`` 接线），此时由
    main 负责同款映射。
    """
    effective = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        namespace = parser.parse_args(effective)
    except SystemExit as exc:  # argparse -h/用法错误
        code = exc.code
        return code if isinstance(code, int) else (2 if code else 0)
    try:
        return _dispatch(namespace, context)
    except CommerceOpsError as exc:
        sys.stderr.write(exc.message + "\n")
        return _map_error(exc)
    except KeyboardInterrupt:
        return int(ExitCode.SIGINT)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (2 if code else 0)
    except Exception:  # noqa: BLE001 —— 未知异常：安全面，无 traceback/路径/repr
        sys.stderr.write(_UNEXPECTED_ERROR_TEXT + "\n")
        return int(ExitCode.ERROR)


def credential_command(context: CredentialCommandContext | None = None) -> Any:
    """返回可注册进 main ``Registrar`` 的冻结 ``Command``（延迟导入避免包级耦合）。

    - ``context`` 缺省 / ``None``：真实默认上下文（``build_default_context``）在
      **首次实际执行**叶子动作时才构造——注册、``--help``、根帮助与无动作帮助
      零 env / secrets 根 / 文件副作用（main 默认 registrar 即以此形态接线）。
    - 显式传入 ``context`` 的行为保持不变（测试注入 fake 上下文；与既有
      ``credential_command(context)`` 调用面完全兼容）。
    """
    from commerce_ops.cli.main import Command

    return Command(
        name="credential",
        help="Admin 凭证管理（put/rotate/inspect）",
        description="Admin 凭证管理：put/rotate/inspect（正文经有界 stdin，详见各 ACTION 帮助）。",
        handler=lambda namespace: _dispatch(namespace, context),
        configure=configure_credential_parser,
    )


# ---------------------------------------------------------------------------
# 真实默认组合（显式调用才读 env / 解析数据根；测试一律显式注入 fake）
# ---------------------------------------------------------------------------


def _default_credential_profile(*, secrets_root: str) -> CredentialSecurityProfile:
    """缺省安全模式选择（S7-01l）。

    规则（确定性，无环境变量介入）：

    - 进程 euid 为 0（root）**且** secrets_root 词法等于冻结部署默认凭证根
      （``deploy_assets.DEFAULT_SECRETS_ROOT``，install/env 模板的正式路径）→
      **服务组模式**（owner root、组 commerce-ops、目录 0750/文件 0640）——
      生产管理员写路径由此保证专用 systemd 用户（组只读）可读取；服务组缺失时
      fail-closed（``configuration_error``/``service_group_missing``，提示先跑
      deploy install）。
    - 其余（开发机、临时/测试根、非 root）一律**严格私有模式**（0700/0600、
      owner==当前 euid），单用户本地开发不被改变、生产检查不降级。

    生产组模式只为 root + 冻结部署根选择：组模式目录只允许 owner 写，非 root
    授权用户在正式目录下本就无法写入（fail-closed 由文件系统保证）。
    """
    if os.geteuid() != 0:
        return private_owner_profile()
    from commerce_ops.cli.deploy_assets import (  # 惰性：仅 root 路径需要
        DEFAULT_SECRETS_ROOT,
        SERVICE_GROUP,
    )

    if os.path.normpath(secrets_root) != os.path.normpath(DEFAULT_SECRETS_ROOT):
        return private_owner_profile()
    import grp

    try:
        gid = grp.getgrnam(SERVICE_GROUP).gr_gid
    except KeyError as exc:
        raise ConfigurationError(
            "credential administration on the deployment secrets root requires "
            "the service group; run deploy install to create it first",
            details={"reason": REASON_SERVICE_GROUP_MISSING},
        ) from exc
    return service_group_profile(owner_uid=0, group_gid=int(gid))


def build_default_context(
    *,
    config: Any | None = None,
    store_profile: CredentialSecurityProfile | None = None,
) -> CredentialCommandContext:
    """真实默认上下文（供最终 registrar 接线；显式调用才解析 env / secrets 根）。

    - 经 ``bootstrap.resolve_config``（显式 ``config`` 优先）解析环境，再构造
      ``DataPaths`` 做根边界校验（data_root / secrets_root 相同或相互嵌套即
      fail-closed），**取词法 ``secrets_root`` 传给 ``CredentialStore``**：保留配置
      路径中的 symlink 组件，使 Store 的路径链 symlink fail-closed（inspect 以
      ``unsafe_symlink`` 表达、put/rotate fail-closed）可见可执行；**绝不传
      realpath 解析结果**（那会消除 symlink，绕过 Store 的链校验）。不做任何
      创建/写入；**不打开 Web/Worker、不初始化数据根、不联网**。
    - 安全模式（S7-01l）：显式 ``store_profile`` 优先（测试/受控验收注入）；否则
      按 ``_default_credential_profile`` 选择（root + 冻结部署凭证根 →
      root:commerce-ops 服务组矩阵；其余 → 严格私有 0700/0600）。
    - 授权门禁：真实 OS 用户/root 检查（``SystemOperatorAuthorization``，root 或
      部署服务用户放行，否则 fail-closed ``os_user_not_authorized``）。
    - stdin reader：默认有界读取 ``sys.stdin.buffer``（至多 64 KiB+1 字节）。
    """
    from commerce_ops.cli.bootstrap import resolve_config
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization
    from commerce_ops.infrastructure.paths import DataPaths

    runtime_config = config if config is not None else resolve_config()
    paths = DataPaths(runtime_config)
    effective_profile = (
        store_profile
        if store_profile is not None
        else _default_credential_profile(secrets_root=paths.secrets_root)
    )
    return CredentialCommandContext(
        store=CredentialStore(paths.secrets_root, profile=effective_profile),
        authorization=SystemOperatorAuthorization(),
        stdin_reader=read_stdin_bounded,
    )


__all__ = [
    "PROG_CREDENTIAL",
    "CredentialCommandContext",
    "CredentialAuthorization",
    "StdinReader",
    "read_stdin_bounded",
    "metadata_to_public",
    "configure_credential_parser",
    "build_parser",
    "run",
    "credential_command",
    "build_default_context",
]
