"""Operator-only CLI for reviewing historical Product Ads attribution from stdin."""

import argparse
import json
import sys

from commerce_ops.application.contracts import (
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.finance.ad_review import review_ads
from commerce_ops.cli.bootstrap import open_runtime, resolve_config
from commerce_ops.cli.channel_accounts import build_default_context
from commerce_ops.cli.finance_composition import build_finance_service


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-key", required=True)
    parser.add_argument("--confirm", metavar="PREVIEW_FINGERPRINT")
    args = parser.parse_args(argv)
    try:
        op = build_default_context()
        op.authorization.require_system_operator()
        context = ExecutionContext(
            actor=op.actor(),
            source=Source.CLI,
            capabilities=capabilities_for_role(Role.ADMIN),
            idempotency_key=("ad-review:" + args.confirm)
            if args.confirm is not None
            else None,
        )
        raw = sys.stdin.read(100001)
        if len(raw) > 100000:
            raise ValueError("Review too large")
        decisions = json.loads(raw, object_pairs_hook=unique)
        service = build_finance_service(open_runtime(resolve_config()))
        result = review_ads(
            service, context, args.account_key, decisions, confirm=args.confirm
        )
        print(json.dumps(result))
        return 0
    except (CommerceOpsError, ValueError, TypeError) as exc:
        print(json.dumps({"error": type(exc).__name__}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
