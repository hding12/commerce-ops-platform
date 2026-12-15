"""``commerce_ops.cli.channel_accounts`` —— 渠道账户配置 CLI 子树（``channel account``）。

定位与边界（本文件即渠道账户配置 CLI 契约面）：

- 提供统一 ``commerce-ops`` 的 ``channel`` 命令族下的 ``account list`` /
  ``account upsert`` 两个叶：账户配置经既有 Application 服务
  （``ChannelQueryService`` 只读、``ChannelAccountManagementService`` 写）执行，
  CLI **不直接操作 Repository/SQLite/平台 API**，不复制任何校验/幂等/门禁规则。
- ``account upsert`` 需要 Admin 能力（由 Application 服务判定），并在**任何
  Repository IO 之前**经既有 ``MaintenanceWriteGate`` 实时判定维护只读门禁
  （``channel.account.write`` 不在 allowlist 内 → 维护期间一律拒绝）。两个叶都
  先经**真实 OS 用户鉴权**（``SystemOperatorAuthorization``：root 或部署服务用户
  放行，否则 fail-closed ``os_user_not_authorized``），审计 actor 一律取已授权
  的真实 OS 主身份（``principal_username``）——**不接受 ``--actor`` 参数**，绝不
  允许调用方自行铸造 Admin 身份。
- **凭证纪律**：``--credential-ref`` 只接受与 ``CredentialStore`` 同规则的
  **不透明引用**（单路径组件 token）；本 CLI **不接受任何密码/token 值**，
  输出也不承载 secret 值。真实凭证由既有 ``credential`` CLI 写入 CredentialStore。
- **配置输入**：账号默认发布配置（非敏感）可经重复 ``--config KEY=VALUE`` 或
  互斥的 ``--config-json JSON`` 提供；缺省时已存在账号保留既有配置、新账号按
  渠道必填键校验（Mercado：``listing_type_id``；Paris：``public_base_url``）。
- 输出：成功向 stdout 写一行 canonical JSON（``schema_version=1``）；受控失败由
  ``main`` / ``run`` 输出安全公开 message 并映射稳定退出码（配置类 3、运行态 1、
  argparse 用法 2）。未知异常只输出固定安全文案，无 traceback/路径/repr。
- 本模块导入零 env / 文件 / 网络副作用；数据根只在显式调用
  ``build_default_context``（或 ``main`` 首次实际执行 ``channel`` 叶）时解析。
  注册（``register`` / ``channel_command``）与 ``--help`` 零数据根副作用。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.contracts import (
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
)
from commerce_ops.cli._errors import ExitCode

# ---------------------------------------------------------------------------
# 冻结常量（本模块冻结；新增须 Codex 审核）
# ---------------------------------------------------------------------------

#: 统一命令族名（registrar 注册的 ``Command.name``）。
NAME: Final[str] = "channel"
HELP: Final[str] = "渠道账户配置（account list / account upsert）"
PROG_CHANNEL: Final[str] = "commerce-ops channel"

#: 输出 schema 版本与 kind（稳定机器 token）。
_SCHEMA_VERSION: Final[int] = 1
_KIND_LIST: Final[str] = "commerce-ops-channel-account-list"
_KIND_UPSERT: Final[str] = "commerce-ops-channel-account-upsert"
_KIND_DESCRIPTION_PREVIEW: Final[str] = "commerce-ops-channel-description-preview"
_KIND_DESCRIPTION_BACKFILL: Final[str] = "commerce-ops-channel-description-backfill"

_ACTION_DEST: Final[str] = "channel_action"
_ACCOUNT_ACTION_DEST: Final[str] = "channel_account_action"
_DESCRIPTION_ACTION_DEST: Final[str] = "channel_description_action"

_UNEXPECTED_ERROR_TEXT: Final[str] = "发生未预期的内部错误。"

#: 渠道 token 选择（首版两个渠道；精确匹配由 Application ``parse_channel`` 复核）。
CHANNEL_CHOICES: tuple[str, ...] = tuple(channel.value for channel in Channel)
#: 账号状态选择（本地启用/停用）。
STATUS_CHOICES: tuple[str, ...] = tuple(status.value for status in ChannelAccountStatus)


def _config_error(reason: str, message: str, *, field: str) -> ConfigurationError:
    return ConfigurationError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# 注入面（窄 Port + 上下文）
# ---------------------------------------------------------------------------


@runtime_checkable
class ChannelAccountAuthorization(Protocol):
    """真实 OS 用户/root 授权门禁窄面（真实对象 = ``SystemOperatorAuthorization``）。

    每个叶在读取/写入任何运行态之前调用 ``require_system_operator()``；未授权
    fail-closed（``os_user_not_authorized``）。审计 actor 由 ``actor`` 提供（真实
    默认 = 已授权主身份 ``principal_username``），**不接受调用方传入的 actor**。
    """

    def require_system_operator(self) -> None: ...


@runtime_checkable
class ChannelAccountQueryPort(Protocol):
    """只读账号查询窄面（真实对象 = ``ChannelQueryService``）。"""

    def list_accounts(self, context: object) -> Sequence[ChannelAccount]: ...


@runtime_checkable
class ChannelAccountManagementPort(Protocol):
    """账号写窄面（真实对象 = ``ChannelAccountManagementService``）。"""

    def upsert_account(
        self,
        context: object,
        *,
        channel: object,
        channel_account_key: object,
        display_name: object,
        credential_ref: object,
        status: object | None = None,
        config_profile: object | None = None,
    ) -> Any: ...


@runtime_checkable
class ChannelDescriptionPort(Protocol):
    """描述补齐窄面（真实对象 = ``ChannelCommandService``；2026-09-14 修复）。

    只经 Application 服务：``preview_description_backfill``（只读预览）与
    ``backfill_description``（写；需 ``channel.publish`` 能力 + 维护门禁 + 预览
    哈希校验）。CLI 不重提交 publish、不改 Item/价格/图片。
    """

    def preview_description_backfill(
        self, context: object, *, publish_submission_id: object
    ) -> Any: ...

    def backfill_description(
        self,
        context: object,
        *,
        publish_submission_id: object,
        expected_description_sha256: object,
        at: object | None = None,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class ChannelAccountCommandContext:
    """``channel account`` 子树的依赖上下文（构造即窄校验）。

    - ``query``：只读账号查询窄面（``ChannelQueryService``）。
    - ``management``：账号写窄面（``ChannelAccountManagementService``；含 Admin
      能力、维护只读门禁、同事务审计与幂等）。
    - ``authorization``：真实 OS 用户/root 门禁（叶在执行前显式检查）。
    - ``actor``：已授权 OS 主身份解析（真实默认 = ``principal_username``）；调用方
      **不能**经 CLI 参数伪造。

    测试可直接构造本 DTO 注入内存替身；生产经 ``build_default_context`` 从真实
    ``bootstrap.Runtime`` 装配。
    """

    query: ChannelAccountQueryPort
    management: ChannelAccountManagementPort
    authorization: ChannelAccountAuthorization
    actor: Callable[[], str]
    descriptions: ChannelDescriptionPort | None = None
    replacements: Any = None
    review_repairs: Any = None
    paris_description_updates: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.query, ChannelAccountQueryPort):
            raise _config_error(
                "dependency_invalid",
                "the channel account query port is not conforming",
                field="query",
            )
        if not isinstance(self.management, ChannelAccountManagementPort):
            raise _config_error(
                "dependency_invalid",
                "the channel account management port is not conforming",
                field="management",
            )
        if not isinstance(self.authorization, ChannelAccountAuthorization):
            raise _config_error(
                "dependency_invalid",
                "the channel account authorization port is not conforming",
                field="authorization",
            )
        if not callable(self.actor):
            raise _config_error(
                "dependency_invalid", "the actor resolver must be callable", field="actor"
            )
        if self.descriptions is not None and not isinstance(
            self.descriptions, ChannelDescriptionPort
        ):
            raise _config_error(
                "dependency_invalid",
                "the channel description port is not conforming",
                field="descriptions",
            )


# ---------------------------------------------------------------------------
# 输出与配置解析
# ---------------------------------------------------------------------------


def _emit_json(payload: object) -> None:
    """stdout 单行 UTF-8 canonical JSON（紧凑、键排序、ASCII 转义、尾随换行）。"""
    text = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    sys.stdout.write(text + "\n")


def _parse_config_entries(entries: Sequence[str]) -> dict[str, str]:
    """把重复 ``--config KEY=VALUE`` 解析为字符串映射（拒绝缺分隔/空键/重复键）。"""
    result: dict[str, str] = {}
    for entry in entries:
        key, separator, value = entry.partition("=")
        cleaned_key = key.strip()
        if not separator or not cleaned_key:
            raise _config_error(
                "invalid_config_entry",
                "each --config entry must be supplied as KEY=VALUE",
                field="config",
            )
        if cleaned_key in result:
            raise _config_error(
                "duplicate_config_key",
                "a config key must not be supplied more than once",
                field="config",
            )
        result[cleaned_key] = value
    return result


def _resolve_config_profile(namespace: argparse.Namespace) -> dict[str, Any] | None:
    """按互斥输入解析 ``config_profile``：``--config-json`` 优先，其次 ``--config``。

    两者由 argparse 互斥组保证不同时出现；均未提供时返回 ``None``（由
    Application 决定保留既有配置或按渠道必填键校验）。JSON 必须是顶层对象。
    """
    raw_json = getattr(namespace, "config_json", None)
    if raw_json is not None:
        try:
            parsed = json.loads(raw_json)
        except (TypeError, ValueError):
            raise _config_error(
                "invalid_json", "--config-json must be a JSON object", field="config_json"
            ) from None
        if not isinstance(parsed, dict):
            raise _config_error(
                "not_an_object", "--config-json must be a JSON object", field="config_json"
            )
        return parsed
    entries = getattr(namespace, "config", None)
    if entries:
        return _parse_config_entries(entries)
    return None


# ---------------------------------------------------------------------------
# 叶子 handlers（只抛受控错误 / 返回 0；打印只写 stdout JSON）
# ---------------------------------------------------------------------------


def _handle_account_list(
    namespace: argparse.Namespace, context: ChannelAccountCommandContext
) -> int:
    """``channel account list``：列出全部账号（真实 OS 鉴权；只读 ``read`` 上下文）。"""
    context.authorization.require_system_operator()
    read_context = ExecutionContext(
        actor=context.actor(),
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.VIEWER),
    )
    accounts = tuple(context.query.list_accounts(read_context))
    _emit_json(
        {
            "schema_version": _SCHEMA_VERSION,
            "kind": _KIND_LIST,
            "accounts": [account.to_public() for account in accounts],
        }
    )
    return int(ExitCode.OK)


def _handle_account_upsert(
    namespace: argparse.Namespace, context: ChannelAccountCommandContext
) -> int:
    """``channel account upsert``：创建/更新账号配置（真实 OS 鉴权 + Admin）。"""
    context.authorization.require_system_operator()
    admin_context = ExecutionContext(
        actor=context.actor(),
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
    )
    result = context.management.upsert_account(
        admin_context,
        channel=namespace.channel,
        channel_account_key=namespace.key,
        display_name=namespace.display_name,
        credential_ref=namespace.credential_ref,
        status=namespace.status,
        config_profile=_resolve_config_profile(namespace),
    )
    payload: dict[str, Any] = {
        "schema_version": _SCHEMA_VERSION,
        "kind": _KIND_UPSERT,
    }
    payload.update(result.to_public())
    _emit_json(payload)
    return int(ExitCode.OK)


def _handle_description_backfill(
    namespace: argparse.Namespace, context: ChannelAccountCommandContext
) -> int:
    """``channel description backfill``：显式补齐历史发布遗漏的渠道描述。

    默认**只读预览**（Viewer 上下文；不改任何状态）；只有 ``--apply`` 才经
    ``channel.publish`` 能力 + 维护只读门禁写入，并要求回传 ``--expected-sha256``
    与预览哈希一致（防「预览 A、写入 B」）。只补描述：不重提 publish、不改 Item/
    价格/图片/占用。
    """
    context.authorization.require_system_operator()
    if context.descriptions is None:
        raise _config_error(
            "dependency_invalid",
            "the channel description service is not available",
            field="descriptions",
        )
    publish_submission_id = getattr(namespace, "publish_submission_id", None)
    apply_now = bool(getattr(namespace, "apply", False))
    expected = getattr(namespace, "expected_sha256", None)
    if not apply_now:
        viewer_context = ExecutionContext(
            actor=context.actor(),
            source=Source.CLI,
            capabilities=capabilities_for_role(Role.VIEWER),
        )
        preview = context.descriptions.preview_description_backfill(
            viewer_context, publish_submission_id=publish_submission_id
        )
        _emit_json(
            {
                "schema_version": _SCHEMA_VERSION,
                "kind": _KIND_DESCRIPTION_PREVIEW,
                "preview": preview.to_public(),
                "applied": False,
            }
        )
        return int(ExitCode.OK)
    if not isinstance(expected, str) or not expected.strip():
        raise _config_error(
            "missing_expected_sha256",
            "--apply requires --expected-sha256 from a prior preview",
            field="expected_sha256",
        )
    admin_context = ExecutionContext(
        actor=context.actor(),
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
    )
    result = context.descriptions.backfill_description(
        admin_context,
        publish_submission_id=publish_submission_id,
        expected_description_sha256=expected,
    )
    _emit_json(
        {
            "schema_version": _SCHEMA_VERSION,
            "kind": _KIND_DESCRIPTION_BACKFILL,
            "preview": result.preview.to_public(),
            "submission": result.submission.to_public(),
            "job": result.job.to_public(),
            "applied": True,
        }
    )
    return int(ExitCode.OK)


_HANDLERS: dict[str, Callable[[argparse.Namespace, ChannelAccountCommandContext], int]] = {
    "list": _handle_account_list,
    "upsert": _handle_account_upsert,
    "backfill": _handle_description_backfill,
}


# ---------------------------------------------------------------------------
# argparse 组装（独立入口与最终 registrar 接线共用同一 configure）
# ---------------------------------------------------------------------------


def configure_channel_parser(parser: argparse.ArgumentParser) -> None:
    """给 ``channel`` 子命令 parser 追加嵌套 ``account list`` / ``account upsert``。

    ``upsert`` 只接受账号身份/展示名/不透明 ``credential_ref`` 与按渠道明确的
    非敏感 ``config_profile``；**不接受任何密码/token 参数**。
    """
    actions = parser.add_subparsers(
        dest=_ACTION_DEST,
        metavar="ACTION",
        title="渠道操作",
        description="account（渠道账户配置：list / upsert）。",
    )
    from .channel_replacement import configure_parser as configure_replacement
    configure_replacement(actions)
    from .channel_review_repair import configure_parser as configure_review_repair
    configure_review_repair(actions)
    from .channel_paris_description_update import configure_parser as configure_paris_description_update
    configure_paris_description_update(actions)
    account = actions.add_parser(
        "account",
        help="渠道账户配置（list / upsert）",
        description=(
            "渠道账户配置：list 只读列出全部账号；upsert 创建/更新账号（Admin，经"
            "既有写门禁/能力/幂等；credential_ref 只引用 CredentialStore）。"
        ),
    )
    account_actions = account.add_subparsers(
        dest=_ACCOUNT_ACTION_DEST,
        metavar="ACCOUNT_ACTION",
        title="账户操作",
        description="list（只读）/ upsert（创建或更新）。",
    )
    description = actions.add_parser(
        "description",
        help="描述补齐（backfill）",
        description=(
            "渠道描述补齐：从历史成功发布 Submission 关联已确认计划冻结文案，"
            "只补 /items/{id}/description（POST 创建），不改 Item/价格/图片、"
            "不重提 publish。先预览拿 sha256，再 --apply 写入。"
        ),
    )
    description_actions = description.add_subparsers(
        dest=_DESCRIPTION_ACTION_DEST,
        metavar="DESCRIPTION_ACTION",
        title="描述操作",
        description="backfill（预览 / 应用）。",
    )
    backfill = description_actions.add_parser(
        "backfill",
        help="补齐历史发布遗漏的描述（预览 / --apply 写入）",
        description=(
            "默认只读预览：返回目标 listing/account/来源与将写入的纯文本 + "
            "description_sha256；--apply 时必须回传 --expected-sha256 且与预览一致。"
        ),
    )
    backfill.add_argument(
        "--publish-submission-id",
        required=True,
        metavar="SUBMISSION_ID",
        help="来源：已成功的历史 publish Submission（必须已成功且关联已确认计划）",
    )
    backfill.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="真正落库新的描述步骤（需 Admin 能力 + 维护写门禁）",
    )
    backfill.add_argument(
        "--expected-sha256",
        default=None,
        metavar="HEX64",
        help="--apply 必填：预览返回的 description_sha256（防预览/写入不一致）",
    )

    list_parser = account_actions.add_parser(
        "list",
        help="列出全部渠道账号（真实 OS 鉴权）",
        description="列出全部渠道账号（真实 OS 鉴权；含 channel/account key/展示名/状态/配置）。",
    )

    upsert = account_actions.add_parser(
        "upsert",
        help="创建或更新渠道账号配置（Admin）",
        description=(
            "创建/更新渠道账号配置（Admin）。credential_ref 只接受与 CredentialStore"
            " 同规则的不透明引用，绝不接受密码/token；config_profile 经 --config 或"
            " --config-json 提供（Mercado 需 listing_type_id；Paris 需 public_base_url）。"
        ),
    )
    upsert.add_argument(
        "--channel",
        required=True,
        choices=CHANNEL_CHOICES,
        metavar="CHANNEL",
        help="渠道：" + " / ".join(CHANNEL_CHOICES),
    )
    upsert.add_argument(
        "--key",
        required=True,
        metavar="CHANNEL_ACCOUNT_KEY",
        help="外部卖家身份（账号主键；改名即新建账号，不覆盖历史身份）",
    )
    upsert.add_argument(
        "--display-name",
        required=True,
        metavar="NAME",
        help="界面显示名（非敏感）",
    )
    upsert.add_argument(
        "--credential-ref",
        required=True,
        metavar="REF",
        help="CredentialStore 中的不透明引用（非 secret；真实凭证由 credential CLI 维护）",
    )
    upsert.add_argument(
        "--status",
        choices=STATUS_CHOICES,
        default=None,
        metavar="STATUS",
        help="本地启用状态（enabled/disabled；缺省 enabled）",
    )
    config_group = upsert.add_mutually_exclusive_group()
    config_group.add_argument(
        "--config",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help="账号默认发布配置项（可重复；值按字符串处理）",
    )
    config_group.add_argument(
        "--config-json",
        default=None,
        metavar="JSON",
        help="账号默认发布配置 JSON 对象（与 --config 互斥）",
    )


def build_parser(*, prog: str = PROG_CHANNEL) -> argparse.ArgumentParser:
    """独立 ``commerce-ops channel`` 解析器（测试与直接调用入口）。"""
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Commerce Ops Platform 渠道账户配置（account list / account upsert）。",
    )
    configure_channel_parser(parser)
    return parser


# ---------------------------------------------------------------------------
# 分派 / 独立入口 / registrar 接线
# ---------------------------------------------------------------------------


def _dispatch(
    namespace: argparse.Namespace,
    context: ChannelAccountCommandContext | None = None,
) -> int:
    """按命名空间分派到叶子动作（account list / account upsert）。

    ``context=None``（main 默认 registrar 接线形态）时只在**确有动作执行**时才经
    ``build_default_context()`` 惰性构造真实上下文：无动作 / 帮助路径零 env /
    数据根副作用；显式传入 ``context`` 的行为与既有测试一致。
    """
    action = getattr(namespace, _ACTION_DEST, None)
    account_action = getattr(namespace, _ACCOUNT_ACTION_DEST, None)
    description_action = getattr(namespace, _DESCRIPTION_ACTION_DEST, None)
    if action == "account":
        handler = _HANDLERS.get(account_action)
    elif action == "description":
        handler = _HANDLERS.get(description_action)
    elif action == "replacement":
        from .channel_replacement import handle
        handler = handle
    elif action == "review-repair":
        from .channel_review_repair import handle
        handler = handle
    elif action == "paris-description-update":
        from .channel_paris_description_update import handle
        handler = handle
    else:
        handler = None
    if handler is None:
        build_parser().print_help(sys.stdout)
        return int(ExitCode.OK)
    effective = context if context is not None else build_default_context()
    return handler(namespace, effective)


def _map_error(error: CommerceOpsError) -> int:
    if error.code is ErrorCode.CONFIGURATION:
        return int(ExitCode.CONFIGURATION)
    return int(ExitCode.ERROR)


def run(
    argv: Sequence[str] | None = None,
    *,
    context: ChannelAccountCommandContext,
) -> int:
    """独立运行入口：解析 argv 并分派到叶子，映射稳定退出码。

    ``argv=None`` 取 ``sys.argv[1:]``。成功 0；无 ACTION 输出子树帮助并成功；
    ``CommerceOpsError`` → 配置类 3 / 运行态 1（错误只写安全公开 message）；
    argparse 用法错误 2；SIGINT 130；未知异常只输出固定安全文案（1）。
    """
    effective = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        namespace = parser.parse_args(effective)
    except SystemExit as exc:  # argparse -h/用法错误
        code = exc.code
        return int(code) if isinstance(code, int) else (2 if code else 0)
    try:
        return _dispatch(namespace, context)
    except CommerceOpsError as exc:
        sys.stderr.write(exc.message + "\n")
        return _map_error(exc)
    except KeyboardInterrupt:
        return int(ExitCode.SIGINT)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (2 if code else 0)
    except Exception:  # noqa: BLE001 —— 未知异常：安全面，无 traceback/路径/repr
        sys.stderr.write(_UNEXPECTED_ERROR_TEXT + "\n")
        return int(ExitCode.ERROR)


def register(registrar: Any, *, context: ChannelAccountCommandContext | None = None) -> Any:
    """把 ``channel`` 命令注册进 main ``Registrar``（返回同一 registrar）。

    - ``context`` 缺省 / ``None``：真实默认上下文（``build_default_context``）在
      **首次实际执行**叶子动作时才构造——注册、``--help`` 与根帮助零 env / 数据根
      / SQLite 副作用。
    - 显式传入 ``context`` 的行为保持不变（测试注入内存替身）。
    """
    from commerce_ops.cli.main import Command

    registrar.register(
        Command(
            name=NAME,
            help=HELP,
            description="渠道账户配置：account list / account upsert（详见各 ACTION 帮助）。",
            handler=lambda namespace: _dispatch(namespace, context),
            configure=configure_channel_parser,
        )
    )
    return registrar


def channel_command(context: ChannelAccountCommandContext | None = None) -> Any:
    """返回冻结 ``Command``（与 ``register`` 同义，便于显式组合/测试）。"""
    from commerce_ops.cli.main import Command

    return Command(
        name=NAME,
        help=HELP,
        description="渠道账户配置：account list / account upsert（详见各 ACTION 帮助）。",
        handler=lambda namespace: _dispatch(namespace, context),
        configure=configure_channel_parser,
    )


# ---------------------------------------------------------------------------
# 真实默认组合（显式调用才读 env / 打开数据根；测试一律显式注入 fake）
# ---------------------------------------------------------------------------


def build_context(
    *,
    store: Any,
    write_gate: Any,
    audit_repository: Any = None,
    write_lock: Any = None,
    authorized_targets: tuple[tuple[str, str], ...] = (),
    review_repairs: Any = None,
    paris_description_updates: Any = None,
    authorization: Any,
    actor: Any,
) -> ChannelAccountCommandContext:
    """从真实存储/门禁/鉴权装配上下文（Web/CLI 组合与测试共用）。

    只经既有 Application 服务面：``ChannelQueryService``（只读）与
    ``ChannelAccountManagementService``（写；注入审计时为账号行+审计同事务）。
    ``authorization``（真实 OS 门禁）与 ``actor``（已授权主身份解析）必填，禁止
    调用方绕过身份鉴权。构造零 IO。
    """
    from commerce_ops.application.channel.account_management import (
        ChannelAccountManagementService,
    )
    from commerce_ops.application.channel.services import (
        ChannelCommandService,
        ChannelQueryService,
    )

    def replacement_service():
        from commerce_ops.application.channel.replacements import ChannelReplacementService
        return ChannelReplacementService(
            store=store, write_gate=write_gate, audit_repository=audit_repository,
            write_lock=write_lock, authorized_targets=authorized_targets,
        )

    query = ChannelQueryService(store=store)
    return ChannelAccountCommandContext(
        query=query,
        management=ChannelAccountManagementService(
            store=store,
            write_gate=write_gate,
            audit_repository=audit_repository,
        ),
        authorization=authorization,
        actor=actor,
        descriptions=ChannelCommandService(store=store, write_gate=write_gate),
        replacements=replacement_service,
        review_repairs=review_repairs,
        paris_description_updates=paris_description_updates,
    )


def build_default_context(*, config: Any | None = None) -> ChannelAccountCommandContext:
    """真实默认上下文（供 registrar 接线；显式调用才解析 env / 打开数据根）。

    经 ``bootstrap.resolve_config``（显式 ``config`` 优先）解析数据根并
    ``open_runtime``（要求 schema 已 CURRENT；**绝不自动迁移**），复用同一
    ``SQLiteChannelStore``、``MaintenanceWriteGate``、审计仓库与真实
    ``SystemOperatorAuthorization``（root/部署服务用户放行，否则 fail-closed）；
    actor = 已授权 OS 主身份 ``principal_username``。构造零网络/零渠道调用。
    """
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization

    from .channel_replacement_settings import resolve_replacement_targets
    runtime_config = config if config is not None else resolve_config()
    runtime = open_runtime(runtime_config)
    authorization = SystemOperatorAuthorization()
    from commerce_ops.application.channel.paris_review_repair import ParisPublicReviewRepairService as ParisReviewRepairService
    from commerce_ops.cli.channel_composition import _default_credential_resolver
    from commerce_ops.adapters.channel.paris_account_router import ParisAccountRouter
    from commerce_ops.adapters.channel.media_blob_source import ContentAddressedMediaBlobSource
    from commerce_ops.adapters.product_core.channel_media_selection import ProductCorePlanMediaSelectionResolver
    from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
    from commerce_ops.cli.inventory_composition import _InventoryWorkspaceSkuOverlay, _SkuRegistryAllocationGate
    from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository
    from commerce_ops.infrastructure.media import PillowGalleryImageProbe
    from commerce_ops.application.contracts.dto import utc_now

    sku_registry = SQLiteSkuRegistryRepository(
        runtime.database, clock=utc_now,
        write_guard=_SkuRegistryAllocationGate(runtime),
    )
    selection_resolver = ProductCorePlanMediaSelectionResolver(
        products=_InventoryWorkspaceSkuOverlay(
            revision_reader=ProductCoreRevisionAdapter(runtime.revision_files),
            sku_registry=sku_registry,
        ),
        heroes=runtime.hero_versions,
    )
    review_media_blob_source = ContentAddressedMediaBlobSource(
        repository=runtime.media_blob_files, probe=PillowGalleryImageProbe(),
    )
    paris_gateway = ParisAccountRouter(
        resolver=_default_credential_resolver(runtime),
        review_media_blob_source=review_media_blob_source,
    )
    review_repairs = ParisReviewRepairService(
        store=runtime.channel_store,
        gateway=paris_gateway,
        write_gate=runtime.maintenance_gate,
        audit_repository=runtime.audit_repository,
        media_selection_resolver=selection_resolver,
    )
    from commerce_ops.application.channel.paris_description_update import ParisDescriptionUpdateService
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
    from commerce_ops.cli.size_measurements_composition import build_size_measurements_service
    channel_query = ChannelQueryService(store=runtime.channel_store)
    paris_description_updates = ParisDescriptionUpdateService(
        accounts=channel_query, query=channel_query, gateway=paris_gateway,
        store=SQLitePublishedContentRepository(runtime.database), write_gate=runtime.maintenance_gate,
        measurements=build_size_measurements_service(runtime),
    )
    return build_context(
        store=runtime.channel_store,
        write_gate=runtime.maintenance_gate,
        audit_repository=runtime.audit_repository,
        write_lock=runtime.lock,
        authorized_targets=resolve_replacement_targets(),
        review_repairs=review_repairs,
        paris_description_updates=paris_description_updates,
        authorization=authorization,
        actor=authorization.principal_username,
    )


__all__ = [
    "NAME",
    "HELP",
    "PROG_CHANNEL",
    "CHANNEL_CHOICES",
    "STATUS_CHOICES",
    "ChannelAccountAuthorization",
    "ChannelAccountCommandContext",
    "ChannelAccountQueryPort",
    "ChannelAccountManagementPort",
    "ChannelDescriptionPort",
    "configure_channel_parser",
    "build_parser",
    "run",
    "register",
    "channel_command",
    "build_context",
    "build_default_context",
]
