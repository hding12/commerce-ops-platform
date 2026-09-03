from __future__ import annotations

import argparse

from oauth_callback_deployer.config import ConfigError, load_env
from oauth_callback_deployer.validate import ensure_ssh_key_permissions, validate_site_config
from oauth_callback_deployer.workflow import apply as apply_workflow
from oauth_callback_deployer.workflow import bootstrap, diagnose, render_files, status


COMMANDS = (
    "check",
    "diagnose",
    "render",
    "bootstrap",
    "apply",
    "status",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="oauth-callback-deploy")
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("config", help="Path to work/sites/<site-id>/site.env")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        values = load_env(args.config)
    except ConfigError as exc:
        print(f"配置解析失败: {exc}")
        return 1

    try:
        permission_message = ensure_ssh_key_permissions(values)
    except OSError as exc:
        print(f"ERROR: SSH 私钥权限自动修正失败: {exc}")
        return 1
    if permission_message:
        print(f"INFO: {permission_message}")

    result = validate_site_config(args.config, values)

    if args.command == "check":
        for warning in result.warnings:
            print(f"WARN: {warning}")
        for error in result.errors:
            print(f"ERROR: {error}")
        if not result.ok:
            return 1
        print(f"OK: 配置校验通过: {args.config}")
        return 0

    if result.errors:
        for error in result.errors:
            print(f"ERROR: {error}")
        return 1

    for warning in result.warnings:
        print(f"WARN: {warning}")

    if args.command == "diagnose":
        return diagnose.run(values)

    if args.command == "render":
        return render_files.run(values, args.config)

    if args.command == "bootstrap":
        return bootstrap.run(values)

    if args.command == "apply":
        return apply_workflow.run(values, args.config)

    if args.command == "status":
        return status.run(values)

    print(f"{args.command}: not implemented yet; config={args.config}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
