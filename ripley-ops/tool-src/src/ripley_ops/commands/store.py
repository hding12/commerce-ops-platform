"""Store-level probe commands."""

from __future__ import annotations

import json
from argparse import Namespace, _SubParsersAction

from ripley_ops.clients.seller_api import SellerApiClient, SellerApiError
from ripley_ops.core.store_probe import run_store_probe
from ripley_ops.runtime.env import load_store_env
from ripley_ops.runtime.output import (
    format_probe_output,
    save_probe_raw,
    save_probe_summary,
)


def register(subparsers: _SubParsersAction) -> None:
    parser = subparsers.add_parser("store", help="Store connectivity and catalog probes")
    store_subparsers = parser.add_subparsers(dest="store_command", help="Store commands")
    store_subparsers.required = True

    probe = store_subparsers.add_parser(
        "probe",
        help="Run seller-side Ripley/Mirakl read-only probes",
    )
    probe.add_argument(
        "--save",
        action="store_true",
        help="Save summary JSON to workspace/state/<store>/probes/",
    )
    probe.add_argument(
        "--save-raw",
        action="store_true",
        help="Save raw response headers and bodies to a timestamped run directory",
    )
    probe.set_defaults(func=run_store_probe_cmd)


def run_store_probe_cmd(args: Namespace) -> int:
    try:
        env = load_store_env(args.store, workspace_dir=args.workspace_dir)
        client = SellerApiClient(
            base_url=env["RIPLEY_API_BASE_URL"],
            api_key=env["RIPLEY_API_KEY"],
        )
        summary, captures = run_store_probe(
            store_key=args.store,
            env=env,
            client=client,
        )
    except (FileNotFoundError, ValueError, SellerApiError) as exc:
        print(f"store probe failed: {exc}")
        return 1

    if args.save:
        save_probe_summary(args.store, summary, workspace_dir=args.workspace_dir)
    if args.save_raw:
        save_probe_raw(args.store, summary, captures, workspace_dir=args.workspace_dir)

    print(format_probe_output(summary, args.format))
    if args.format != "json":
        if args.save:
            print(
                "\nSaved summary:"
                f" workspace/state/{args.store}/probes/store-probe.latest.json"
            )
        if args.save_raw:
            print("Saved raw probe run under workspace/state/<store>/probes/runs/")
    return 0
