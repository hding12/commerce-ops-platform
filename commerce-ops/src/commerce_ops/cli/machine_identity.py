"""Admin-only OS CLI for machine credential lifecycle."""

from __future__ import annotations

import argparse
import json
import os
import pwd
import stat
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source
from commerce_ops.application.contracts.errors import CommerceOpsError, ConfigurationError, InvalidArgumentError
from commerce_ops.application.system.machine_identity import MachineIdentityService
from commerce_ops.cli._errors import ExitCode
from commerce_ops.cli.main import Command
from commerce_ops.infrastructure.caddy.lifecycle import SystemOperatorAuthorization

PROG = "commerce-ops machine-identity"
_ROLE_CHOICES = tuple(role.value for role in Role)
_MAX_TOKEN_BYTES = 512


def _config_error(reason: str, message: str) -> ConfigurationError:
    return ConfigurationError(message, details={"reason": reason})


class OsAuthorization:
    def require_system_operator(self) -> None: ...

    def principal_username(self) -> str: ...


@dataclass(frozen=True, slots=True)
class MachineIdentityCommandContext:
    service: MachineIdentityService
    authorization: OsAuthorization
    actor: Callable[[], str]


def _require_no_symlink_ancestors(path: str) -> None:
    absolute = os.path.abspath(path)
    current = os.path.sep
    for component in absolute.split(os.path.sep)[1:]:
        current = os.path.join(current, component)
        try:
            info = os.lstat(current)
        except OSError as exc:
            raise _config_error("token_file_invalid_path", "token file location is unsafe") from exc
        if stat.S_ISLNK(info.st_mode):
            raise _config_error("token_file_symlink", "token file location is unsafe")


def write_token_file(path: object, token: str) -> None:
    """Create a new private token file without following or replacing any path."""
    if not isinstance(path, str) or not path or not os.path.isabs(path) or any(ord(c) < 0x20 or ord(c) == 0x7f for c in path):
        raise _config_error("token_file_invalid_path", "token file location is unsafe")
    normalized = os.path.normpath(path)
    parent = os.path.dirname(normalized)
    _require_no_symlink_ancestors(parent)
    try:
        parent_info = os.stat(parent, follow_symlinks=False)
    except OSError as exc:
        raise _config_error("token_file_invalid_path", "token file location is unsafe") from exc
    if not stat.S_ISDIR(parent_info.st_mode) or (stat.S_IMODE(parent_info.st_mode) & 0o077):
        raise _config_error("token_file_unsafe_parent", "token file parent directory is not private")
    allowed_owners = {os.geteuid(), 0}
    if os.geteuid() == 0:
        for service_user in ("commerce-ops", "caddy"):
            try:
                allowed_owners.add(pwd.getpwnam(service_user).pw_uid)
            except KeyError:
                pass
    if parent_info.st_uid not in allowed_owners:
        raise _config_error("token_file_unsafe_parent", "token file parent directory is not private")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        parent_fd = os.open(parent, directory_flags)
    except OSError as exc:
        raise _config_error("token_file_invalid_path", "token file location is unsafe") from exc
    try:
        opened_parent_info = os.fstat(parent_fd)
        if (
            (opened_parent_info.st_dev, opened_parent_info.st_ino)
            != (parent_info.st_dev, parent_info.st_ino)
            or not stat.S_ISDIR(opened_parent_info.st_mode)
            or (stat.S_IMODE(opened_parent_info.st_mode) & 0o077)
            or opened_parent_info.st_uid not in allowed_owners
        ):
            raise _config_error("token_file_unsafe_parent", "token file parent directory is not private")
    except OSError as exc:
        os.close(parent_fd)
        raise _config_error("token_file_invalid_path", "token file location is unsafe") from exc
    except BaseException:
        os.close(parent_fd)
        raise
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        try:
            fd = os.open(os.path.basename(normalized), flags, 0o600, dir_fd=parent_fd)
        except FileExistsError as exc:
            raise _config_error("token_file_exists", "token file already exists") from exc
        except OSError as exc:
            raise _config_error("token_file_create_failed", "token file could not be created") from exc
        try:
            os.fchmod(fd, 0o600)
            data = token.encode("ascii") + b"\n"
            if len(data) > _MAX_TOKEN_BYTES:
                raise _config_error("token_file_create_failed", "token file could not be created")
            with os.fdopen(fd, "wb", closefd=True) as stream:
                fd = -1
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(parent_fd)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(os.path.basename(normalized), dir_fd=parent_fd)
            except OSError:
                pass
            raise
    finally:
        os.close(parent_fd)


def _admin_context(actor: str) -> ExecutionContext:
    return ExecutionContext(actor=actor, source=Source.CLI, capabilities=frozenset({Capability.ADMIN}))


def configure_parser(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="action", required=True)
    issue = commands.add_parser("issue", help="签发机器身份凭证")
    issue.add_argument("--name", required=True)
    issue.add_argument("--role", choices=_ROLE_CHOICES, required=True)
    issue.add_argument("--scope", action="append", required=True, dest="scopes")
    issue.add_argument("--expires-in-seconds", type=int, required=True)
    issue.add_argument("--reason", required=True)
    issue.add_argument("--token-file", required=True)
    grant = commands.add_parser("grant", help="为自营应用签发持续授权")
    grant.add_argument("--owner", required=True)
    grant.add_argument("--name", required=True)
    grant.add_argument("--role", choices=_ROLE_CHOICES, required=True)
    grant.add_argument("--scope", action="append", required=True, dest="scopes")
    grant.add_argument("--expires-in-seconds", type=int, required=True)
    grant.add_argument("--reason", required=True)
    grant.add_argument("--token-file", required=True)
    commands.add_parser("grants", help="查看持续授权")
    cancel = commands.add_parser("revoke-grant", help="撤销持续授权")
    cancel.add_argument("--grant-id", dest="credential_id", required=True)
    cancel.add_argument("--reason", required=True)
    listing = commands.add_parser("list", help="列出机器身份凭证")
    listing.add_argument("--json", action="store_true")
    revoke = commands.add_parser("revoke", help="吊销机器身份凭证")
    revoke.add_argument("--credential-id", required=True)
    revoke.add_argument("--reason", required=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description="管理机器身份凭证。")
    configure_parser(parser)
    return parser


def build_default_context() -> MachineIdentityCommandContext:
    """解析数据根与打开运行时仅发生在OS门禁后的真实命令处理阶段。"""
    from commerce_ops.cli import bootstrap
    from commerce_ops.infrastructure.sqlite.machine_identity import SQLiteMachineIdentityStore

    runtime_config = bootstrap.resolve_config()
    runtime = bootstrap.open_runtime(runtime_config)
    authorization = SystemOperatorAuthorization()
    return MachineIdentityCommandContext(
        service=MachineIdentityService(SQLiteMachineIdentityStore(runtime.database), gate=runtime.maintenance_gate),
        authorization=authorization,
        actor=authorization.principal_username,
    )


def _execute(args: argparse.Namespace, context_factory: Callable[[], MachineIdentityCommandContext]) -> int:
    # OS operator gate must run before env resolution, runtime opening, or token-file IO.
    if context_factory is build_default_context:
        authorization: OsAuthorization = SystemOperatorAuthorization()
        authorization.require_system_operator()
        context = context_factory()
        actor = authorization.principal_username()
    else:
        context = context_factory()
        context.authorization.require_system_operator()
        actor = context.actor()
    execution_context = _admin_context(actor)
    sustained = args.action in {"grant", "grants", "revoke-grant"}
    service = context.service.grants if sustained else context.service
    if service is None:
        raise _config_error("grant_unavailable", "持续授权不可用")
    if args.action in {"issue", "grant"}:
        issued = service.issue(
            **({"owner": args.owner} if sustained else {}),
            context=execution_context,
            name=args.name,
            role=args.role,
            scopes=args.scopes,
            expires_in_seconds=args.expires_in_seconds,
            reason=args.reason,
        )
        identifier = issued.credential.grant_id if sustained else issued.credential.credential_id
        try:
            write_token_file(args.token_file, issued.token)
        except BaseException as write_error:
            try:
                service.revoke(
                    context=execution_context,
                    credential_id=identifier,
                    reason="automatic revoke after token file write failure",
                )
            except BaseException:
                raise ConfigurationError(
                    f"token file write failed; revoke machine credential {identifier}",
                    details={
                        "reason": "credential_revoke_required",
                        "credential_id": identifier,
                    },
                ) from None
            raise write_error
        result: Any = {"schema_version": 1, "command": "machine-identity issue", "credential": issued.to_public()}
    elif args.action in {"list", "grants"}:
        credentials = service.list(context=execution_context)
        result = {"schema_version": 1, "command": "machine-identity list", "credentials": [item.to_public() for item in credentials]}
    elif args.action in {"revoke", "revoke-grant"}:
        revoked = service.revoke(context=execution_context, credential_id=args.credential_id, reason=args.reason)
        result = {"schema_version": 1, "command": "machine-identity revoke", "credential": revoked.to_public()}
    else:
        raise InvalidArgumentError("unknown machine identity action", details={"reason": "unknown_action"})
    result["command"] = "machine-identity " + args.action
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    return int(ExitCode.OK)


def run(argv: Sequence[str], context_factory: Callable[[], MachineIdentityCommandContext] | None = None) -> int:
    args = build_parser().parse_args(list(argv))
    try:
        return _execute(args, context_factory or build_default_context)
    except CommerceOpsError as exc:
        sys.stderr.write(exc.message + "\n")
        return int(ExitCode.CONFIGURATION if exc.code.value == "configuration_error" else ExitCode.ERROR)
    except Exception:
        sys.stderr.write("机器身份操作失败。\n")
        return int(ExitCode.RUNTIME_ERROR)


def machine_identity_command(context_factory: Callable[[], MachineIdentityCommandContext] | None = None) -> Command:
    """返回可由最终 registrar 接线的惰性顶层命令。"""
    selected_factory = context_factory or build_default_context

    def handler(args: argparse.Namespace) -> int:
        try:
            return _execute(args, selected_factory)
        except CommerceOpsError:
            raise
        except Exception:
            raise ConfigurationError("machine identity operation failed", details={"reason": "operation_failed"}) from None

    return Command(
        name="machine-identity",
        help="管理机器身份凭证",
        description="仅允许授权 OS 管理员签发、列出或吊销机器身份凭证。",
        handler=handler,
        configure=configure_parser,
    )


__all__ = ["MachineIdentityCommandContext", "write_token_file", "configure_parser", "build_parser", "build_default_context", "run", "machine_identity_command"]
