"""Entry point for paris-ops CLI."""

import sys
from paris_ops.cli import build_parser


def main(argv: list[str] | None = None) -> int:
    """Parse and dispatch CLI commands."""
    if argv is None:
        argv = sys.argv[1:]

    parser = build_parser()
    args = parser.parse_args(argv)

    # Compute save_raw_dir from --save-raw flag
    if getattr(args, "save_raw", False):
        from paris_ops.runtime.output import ensure_state_dir
        from datetime import datetime
        args.save_raw_dir = str(ensure_state_dir(
            args.store, "runs", datetime.now().strftime("%Y%m%d_%H%M%S")
        ))
    else:
        args.save_raw_dir = None

    if not hasattr(args, "func"):
        parser.print_help()
        return 1

    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
